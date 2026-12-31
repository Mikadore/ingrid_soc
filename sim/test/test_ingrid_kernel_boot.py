"""Vertical-slice simulation of the standalone Zig RV64IM kernel (Milestone 6).

DUT: ``ingrid_boot_slice_sim`` (bootloader embedded in [0x0000, 0x4000); HPS
stages ``build/kernel/kernel.bin`` into the 96 KiB kernel-private payload
region; ``UART_BAUD_DIVISOR`` defaults to 1 via ``SimConfig.test_params`` for
fast simulation while synthesis stays at 27 / 115200 baud).

Verifies:
  1. Complete M1-M6 baseline:
     - Bootloader handoff succeeds with magic ``INGRIDHO`` and accepted state.
     - Structured CLINT-timestamped ``std.log`` lines for boot, memory layout,
       trap self-tests (``ecall`` + CLINT ``MSI``), 200 us one-shot CLINT timer
       + ``WFI`` wake, and ``INGRIPC1`` channel header publication.
     - 1 ms periodic CLINT heartbeat advancing ``RESULT.COUNTER`` via ``MTI``
       and live UART RX frames waking ``WFI`` via ``MEI`` -> ``onUart``.
     - Ordered, ownership-based HPS<->kernel mailbox IPC over ``0x5000..0x7FFF``:
       ``PING``, ``ECHO``, ``GET_STATS``, 8-slot ring wrap-around, ``HPS_NOTIFY``
       IRQ assertion, out-of-order ``BAD_SEQ`` rejection + recovery, and stray
       ``CMD_BOOT`` doorbell rejection with ``PAYLOAD_ACTIVE``.
  2. Panic path:
     - Corrupting a stack guard word in BRAM while idling in ``WFI`` triggers
       the real Zig ``@panic`` on the next timer wake, emitting
       ``PANIC: stack guard corrupted ra=0x... sp=0x... guard=BAD`` over UART
       and publishing ``INGRIDER`` + return address + panic flags in ``RESULT``.
"""

from __future__ import annotations

import os
import re
import struct
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer, with_timeout

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    CACHE_CTRL,
    CACHE_CTRL_REGS,
    CMD_BOOT,
    CORE_CLOCK_PERIOD_PS,
    MBOX,
    PAYLOAD_BASE,
    PAYLOAD_END,
    PLATFORM,
    REASONS,
    RESULT,
    RESULT_ACCEPTED,
    RESULT_REJECTED,
    UART_BAUD_DIVISOR,
    UART_OVERSAMPLE,
    _decode_reason,
)

CMD_INVAL_ALL = 1 << CACHE_CTRL["bitfields"]["CMD"]["INVAL_ALL"]
ST_BUSY = 1 << CACHE_CTRL["bitfields"]["STATUS"]["BUSY"]
ST_INVAL_DONE = 1 << CACHE_CTRL["bitfields"]["STATUS"]["INVAL_DONE"]

REPO_ROOT = Path(__file__).resolve().parents[2]
SIM_UART_BAUD_DIVISOR = int(
    os.environ.get("INGRID_PARAM_UART_BAUD_DIVISOR", str(UART_BAUD_DIVISOR))
)
SIM_UART_BIT_PERIOD_PS = UART_OVERSAMPLE * SIM_UART_BAUD_DIVISOR * CORE_CLOCK_PERIOD_PS
STACK_SIZE = 8192
STACK_GUARD_SIZE = 64
STACK_BOTTOM = PAYLOAD_END - STACK_SIZE
STACK_GUARD_BOTTOM = STACK_BOTTOM - STACK_GUARD_SIZE
STACK_GUARD_MAGIC = 0xA55A_5AA5_C33C_3CC3
GUARD_STEP_MIX = 0x9E37_79B9_7F4A_7C15
PANIC_MAGIC = 0x494E_4752_4944_4552  # "INGRIDER"

# IPC v2 constants (matching kernel/src/ipc_v2.zig and kernel/src/mailbox.zig).
IPC_BASE = PLATFORM["ipc"]["base"]
IPC_MAGIC = 0x494E_4752_4950_4331  # "INGRIPC1"
IPC_VERSION = 2
IPC_H2F_REQ_OFFSET = 0x0080
IPC_F2H_RSP_OFFSET = 0x0880
IPC_F2H_REQ_OFFSET = 0x1080
IPC_H2F_RSP_OFFSET = 0x1880
IPC_H2F_REQ_BASE = IPC_BASE + IPC_H2F_REQ_OFFSET
IPC_F2H_RSP_BASE = IPC_BASE + IPC_F2H_RSP_OFFSET
IPC_F2H_REQ_BASE = IPC_BASE + IPC_F2H_REQ_OFFSET
IPC_H2F_RSP_BASE = IPC_BASE + IPC_H2F_RSP_OFFSET
IPC_SLOT_COUNT = 8
IPC_SLOT_SIZE = 256
IPC_OWNER_FREE = 0
IPC_OWNER_READY = 1
IPC_KIND_REQUEST = 1
IPC_KIND_RESPONSE = 2
IPC_KIND_EVENT = 3
IPC_OP_PING = 0x0001
IPC_OP_ECHO = 0x0002
IPC_OP_GET_STATS = 0x0003
IPC_OP_TEST_CALL_HPS = 0x0004
IPC_OP_EVT_BOOT_READY = 0x0101
IPC_OP_EVT_HEARTBEAT = 0x0102
IPC_OP_EVT_HOST_CALL_DONE = 0x0103
IPC_OP_EVT_USB_TX_DONE = 0x8003
IPC_OP_HOST_ECHO = 0x0201
IPC_STATUS_OK = 0
IPC_STATUS_BAD_SEQ = 1
IPC_HOST_CALL_OK = 0
CMD_IPC = PLATFORM["mailbox"]["commands"]["IPC"]
CMD_EVENT = PLATFORM["mailbox"]["commands"]["EVENT"]
BOOT_FLAG_SMODE = PLATFORM["mailbox"]["boot_flag_smode"]
M2S = PLATFORM["m2s_events"]
M2S_EVENT_USB_TX_DATA = M2S["event_ids"]["USB_TX_DATA"]


def _fnv1a64(data: bytes) -> int:
    h = 0xCBF2_9CE4_8422_2325
    for b in data:
        h ^= b
        h = (h * 0x0000_0100_0000_01B3) & 0xFFFF_FFFF_FFFF_FFFF
    return h


async def _capture_uart_lines(dut, line_count: int) -> bytes:
    """Decode ``line_count`` CRLF-terminated lines from the fabric UART TX pin."""
    tx = dut.uart_tx
    received = bytearray()
    lines = 0
    while lines < line_count:
        await FallingEdge(tx)
        await Timer((3 * SIM_UART_BIT_PERIOD_PS) // 2, unit="ps")
        value = 0
        for bit in range(8):
            if int(tx.value):
                value |= 1 << bit
            await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")
        assert int(tx.value) == 1, "UART TX stop bit was not high"
        received.append(value)
        if value == ord("\n"):
            lines += 1
    return bytes(received)


async def _drive_uart_rx(dut, byte: int) -> None:
    """Drive one 8N1 frame LSB-first onto ``dut.uart_rx``."""
    dut.uart_rx.value = 0
    await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")
    for bit in range(8):
        dut.uart_rx.value = (byte >> bit) & 1
        await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")
    dut.uart_rx.value = 1
    await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")


async def _wait_counter_gt(bench: BootSliceBench, threshold: int, max_ms: int = 3) -> int:
    """Poll RESULT.COUNTER in 50 us steps until it exceeds ``threshold``."""
    counter_addr = RESULT["base"] + RESULT["fields"]["COUNTER"]
    for _ in range(max_ms * 20):
        val = bench.responder.mem.read_word64(counter_addr)
        if val > threshold:
            return val
        await Timer(50_000, unit="ns")
    return bench.responder.mem.read_word64(counter_addr)


def _write_u32_bram(bench: BootSliceBench, addr: int, val: int) -> None:
    bench.responder.mem.data[addr:addr + 4] = struct.pack("<I", val)


def _read_u32_bram(bench: BootSliceBench, addr: int) -> int:
    return struct.unpack("<I", bench.responder.mem.data[addr:addr + 4])[0]


def _write_u64_bram(bench: BootSliceBench, addr: int, val: int) -> None:
    bench.responder.mem.data[addr:addr + 8] = struct.pack("<Q", val)


def _submit_v2_slot(
    bench: BootSliceBench,
    ring_base: int,
    slot: int,
    ring_seq: int,
    corr_id: int,
    opcode: int,
    kind: int,
    status: int = 0,
    payload: bytes = b"",
) -> None:
    base = ring_base + slot * IPC_SLOT_SIZE
    assert _read_u32_bram(bench, base + 0x00) == IPC_OWNER_FREE
    _write_u32_bram(bench, base + 0x04, 0)
    _write_u32_bram(bench, base + 0x08, ring_seq)
    _write_u32_bram(bench, base + 0x0C, corr_id)
    _write_u32_bram(bench, base + 0x10, (opcode & 0xFFFF) | ((kind & 0xFF) << 16))
    _write_u32_bram(bench, base + 0x14, (status & 0xFFFF) | ((len(payload) & 0xFFFF) << 16))
    _write_u64_bram(bench, base + 0x18, 0)
    if payload:
        bench.responder.mem.data[base + 0x20:base + 0x20 + len(payload)] = payload
    # Publish atomic 32-bit owner LAST after metadata + payload writes.
    _write_u32_bram(bench, base + 0x00, IPC_OWNER_READY)


async def _ring_ipc_doorbell(bench: BootSliceBench, doorbell_seq: int) -> None:
    await bench.mbox.write64(MBOX["REQ_META"], (doorbell_seq << 32) | CMD_IPC)
    await bench.mbox.write32(MBOX["DOORBELL"], 1)


async def _wait_v2_slot(
    bench: BootSliceBench, ring_base: int, slot: int, max_ms: int = 4
) -> tuple[int, int, int, int, int, bytes]:
    base = ring_base + slot * IPC_SLOT_SIZE
    for _ in range(max_ms * 40):
        if _read_u32_bram(bench, base + 0x00) == IPC_OWNER_READY:
            ring_seq = _read_u32_bram(bench, base + 0x08)
            corr_id = _read_u32_bram(bench, base + 0x0C)
            op_kind = _read_u32_bram(bench, base + 0x10)
            st_len = _read_u32_bram(bench, base + 0x14)
            opcode = op_kind & 0xFFFF
            kind = (op_kind >> 16) & 0xFF
            status = st_len & 0xFFFF
            length = (st_len >> 16) & 0xFFFF
            payload = bytes(bench.responder.mem.data[base + 0x20:base + 0x20 + length])
            # Release 32-bit owner LAST.
            _write_u32_bram(bench, base + 0x00, IPC_OWNER_FREE)
            return ring_seq, corr_id, opcode, kind, status, payload
        await Timer(25_000, unit="ns")
    raise AssertionError(f"timed out waiting for IPC v2 slot {slot} at 0x{ring_base:x}")


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


async def _boot_kernel(dut):
    """Common setup: boot M6 kernel and return (bench, kernel_img, boot_snap, uart_text)."""
    kernel_img = _kernel_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    # Prefill DDR .bss, heap probe region (>128 KiB), and stack guard/stack with 0xAA.
    bench.ddr.fill(PAYLOAD_BASE + len(kernel_img), 0x40000, 0xAA)
    bench.ddr.fill(STACK_GUARD_BOTTOM, PAYLOAD_END - STACK_GUARD_BOTTOM, 0xAA)
    boot_code_len = len((REPO_ROOT / "build/sw/bootloader/bootloader.bin").read_bytes())
    boot_code_snapshot = bytes(bench.responder.mem.data[0:boot_code_len])

    log_task = cocotb.start_soon(_capture_uart_lines(dut, 5))
    await bench.release_core()
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(kernel_img),
        seq=1,
        flags=BOOT_FLAG_SMODE,
    )

    result = await bench.wait_result(1)
    assert result["result"] == RESULT_ACCEPTED, (
        f"expected accepted, got {result} ({_decode_reason(result['reason'])})"
    )
    assert result["ready"] == 1 and result["busy"] == 0

    await bench.wait_pending_clear()
    handoff = await bench.wait_handoff(1)
    assert handoff["state"] == RESULT_ACCEPTED
    assert handoff["entry_pc"] == PAYLOAD_BASE
    assert handoff["img_len"] == len(kernel_img)

    uart_out = await with_timeout(log_task, 25_000_000, "ns")
    return bench, kernel_img, boot_code_snapshot, uart_out.decode("ascii")


@cocotb.test()
async def kernel_m6_boots_runs_timers_wfi_uart_irq_and_ipc_protocol(dut):
    bench, kernel_img, boot_code_snapshot, uart_text = await _boot_kernel(dut)
    ipc_cfg = PLATFORM["ipc"]

    lines = uart_text.split("\r\n")
    assert len(lines) == 6 and lines[5] == "", f"expected 5 CRLF lines, got {uart_text!r}"

    assert re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(boot\): INGRID KERNEL S-MODE "
        rf"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        rf"clk={int(PLATFORM['core_clock_hz'])} satp=0x0",
        lines[0],
    ), f"unexpected S-mode boot log line: {lines[0]!r}"

    mem_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(mem\): heap=0x([0-9a-f]+)\.\.0x{STACK_GUARD_BOTTOM:x} "
        rf"stack=0x{STACK_BOTTOM:x}\.\.0x{PAYLOAD_END:x} "
        rf"m2s=0x{M2S['base']:x}\.\.0x{M2S['end']:x} "
        rf"ipc=0x{ipc_cfg['base']:x}\.\.0x{ipc_cfg['end']:x} guard=ok",
        lines[1],
    )
    assert mem_match is not None, f"unexpected S-mode mem log line: {lines[1]!r}"
    heap_base = int(mem_match.group(1), 16)
    assert PAYLOAD_BASE < heap_base < STACK_GUARD_BOTTOM and (heap_base % 16) == 0

    trap_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(trap\): stvec=0x([0-9a-f]+) sbi=ok u_ecall=ok "
        r"neg_probes=(\d+) ssi=1 mon_traps=(\d+)",
        lines[2],
    )
    assert trap_match is not None, f"unexpected S-mode trap log line: {lines[2]!r}"
    assert (int(trap_match.group(1), 16) & 0x3) == 0
    assert int(trap_match.group(2)) >= 4 and int(trap_match.group(3)) >= 2

    # Verify M->S event queue header published by resident M-mode monitor.
    assert bench.responder.mem.read_word64(M2S["base"] + 0x00) == M2S["magic"]
    assert bench.responder.mem.read_word64(M2S["base"] + 0x08) == M2S["version"]
    assert bench.responder.mem.read_word64(M2S["base"] + 0x10) == M2S["slot_count"]
    assert bench.responder.mem.read_word64(M2S["base"] + 0x18) == M2S["slot_size"]

    timer_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(timer\): oneshot=ok wfi_wakes=(\d+)",
        lines[3],
    )
    assert timer_match is not None and int(timer_match.group(1)) >= 1

    assert re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(ipc\): magic=INGRIPC1 ver=2 slots=8 slot_bytes=256 "
        rf"h2f_req=0x{IPC_H2F_REQ_BASE:x} f2h_rsp=0x{IPC_F2H_RSP_BASE:x} "
        rf"f2h_req=0x{IPC_F2H_REQ_BASE:x} h2f_rsp=0x{IPC_H2F_RSP_BASE:x}",
        lines[4],
    ), f"unexpected IPC v2 log line: {lines[4]!r}"

    # Verify IPC v2 channel header in shared BRAM.
    assert bench.responder.mem.read_word64(IPC_BASE + 0x00) == IPC_MAGIC
    assert bench.responder.mem.read_word64(IPC_BASE + 0x08) == IPC_VERSION
    assert bench.responder.mem.read_word64(IPC_BASE + 0x10) == (IPC_SLOT_COUNT | (IPC_SLOT_SIZE << 32))
    assert bench.responder.mem.read_word64(IPC_BASE + 0x18) == IPC_H2F_REQ_OFFSET
    assert bench.responder.mem.read_word64(IPC_BASE + 0x20) == IPC_F2H_RSP_OFFSET
    assert bench.responder.mem.read_word64(IPC_BASE + 0x28) == IPC_F2H_REQ_OFFSET
    assert bench.responder.mem.read_word64(IPC_BASE + 0x30) == IPC_H2F_RSP_OFFSET

    await bench.wait_result_magic(RESULT["magic"])
    counter_1 = await _wait_counter_gt(bench, 0, max_ms=3)
    assert 0 < counter_1 < 100

    # Flow 2: Drain unsolicited EVT_BOOT_READY and at least one EVT_HEARTBEAT from f2h_req.
    f2h_req_tail = 0
    f2h_req_expected_seq = 1
    ev_seq, ev_cid, ev_op, ev_kind, ev_st, ev_pay = await _wait_v2_slot(
        bench, IPC_F2H_REQ_BASE, f2h_req_tail
    )
    assert (ev_seq, ev_cid, ev_op, ev_kind, ev_st, len(ev_pay)) == (
        f2h_req_expected_seq, 0, IPC_OP_EVT_BOOT_READY, IPC_KIND_EVENT, IPC_STATUS_OK, 8
    )
    assert struct.unpack("<Q", ev_pay)[0] > 0
    f2h_req_tail = (f2h_req_tail + 1) % IPC_SLOT_COUNT
    f2h_req_expected_seq += 1

    hb_seq, hb_cid, hb_op, hb_kind, hb_st, hb_pay = await _wait_v2_slot(
        bench, IPC_F2H_REQ_BASE, f2h_req_tail
    )
    assert (hb_seq, hb_cid, hb_op, hb_kind, hb_st, len(hb_pay)) == (
        f2h_req_expected_seq, 0, IPC_OP_EVT_HEARTBEAT, IPC_KIND_EVENT, IPC_STATUS_OK, 16
    )
    hb_uptime, hb_cnt = struct.unpack("<2Q", hb_pay)
    assert hb_uptime > 0 and hb_cnt >= 1
    f2h_req_tail = (f2h_req_tail + 1) % IPC_SLOT_COUNT
    f2h_req_expected_seq += 1

    # Wake WFI via UART RX ('Z', '!').
    irq_log_task = cocotb.start_soon(_capture_uart_lines(dut, 2))
    await _drive_uart_rx(dut, ord("Z"))
    await _drive_uart_rx(dut, ord("!"))
    irq_lines = (await with_timeout(irq_log_task, 15_000_000, "ns")).decode("ascii").split("\r\n")
    assert re.fullmatch(r"\[\d+\.\d{3}s\] INFO\(irq\): uart rx=0x5a count=1", irq_lines[0])
    assert re.fullmatch(r"\[\d+\.\d{3}s\] INFO\(irq\): uart rx=0x21 count=2", irq_lines[1])
    assert int(dut.uart_irq.value) == 0

    # Clear boot/event HPS_NOTIFY before testing IPC reply notifications.
    await bench.ack_hps_notify()

    # Flow 1 Test 1: PING (slot 0, ring_seq=1, corr_id=101).
    _submit_v2_slot(bench, IPC_H2F_REQ_BASE, 0, 1, 101, IPC_OP_PING, IPC_KIND_REQUEST)
    await _ring_ipc_doorbell(bench, 2)
    seq, cid, op, kind, status, payload = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 0)
    assert (seq, cid, op, kind, status, len(payload)) == (
        1, 101, IPC_OP_PING, IPC_KIND_RESPONSE, IPC_STATUS_OK, 8
    )
    assert struct.unpack("<Q", payload)[0] > 0
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # Flow 1 Test 2: ECHO (slot 1, ring_seq=2, corr_id=102).
    _submit_v2_slot(bench, IPC_H2F_REQ_BASE, 1, 2, 102, IPC_OP_ECHO, IPC_KIND_REQUEST, 0, b"ingrid-v2-ipc")
    await _ring_ipc_doorbell(bench, 3)
    seq, cid, op, kind, status, payload = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 1)
    assert (seq, cid, op, kind, status, payload) == (
        2, 102, IPC_OP_ECHO, IPC_KIND_RESPONSE, IPC_STATUS_OK, b"ingrid-v2-ipc"
    )
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # Flow 1 Test 3: GET_STATS (slot 2, ring_seq=3, corr_id=103).
    _submit_v2_slot(bench, IPC_H2F_REQ_BASE, 2, 3, 103, IPC_OP_GET_STATS, IPC_KIND_REQUEST)
    await _ring_ipc_doorbell(bench, 4)
    seq, cid, op, kind, status, payload = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 2)
    assert (seq, cid, op, kind, status, len(payload)) == (
        3, 103, IPC_OP_GET_STATS, IPC_KIND_RESPONSE, IPC_STATUS_OK, 48
    )
    uptime, hb, heap_used, heap_rem, wfi_wakes, uart_rx = struct.unpack("<6Q", payload)
    assert uptime > 0 and hb >= 1 and heap_used == 0 and heap_rem > 4096
    assert wfi_wakes >= 1 and uart_rx == 2
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # Flow 1 Test 4: 7-message burst wrapping past slot 7 back into slots 0..1 (ring_seqs 4..10).
    for i in range(7):
        slot = (3 + i) % IPC_SLOT_COUNT
        msg = f"wrap-{i}".encode("ascii")
        _submit_v2_slot(bench, IPC_H2F_REQ_BASE, slot, 4 + i, 200 + i, IPC_OP_ECHO, IPC_KIND_REQUEST, 0, msg)
    await _ring_ipc_doorbell(bench, 5)
    for i in range(7):
        slot = (3 + i) % IPC_SLOT_COUNT
        seq, cid, op, kind, status, payload = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, slot)
        assert (seq, cid, op, kind, status, payload) == (
            4 + i, 200 + i, IPC_OP_ECHO, IPC_KIND_RESPONSE, IPC_STATUS_OK, f"wrap-{i}".encode("ascii")
        )
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # Flow 3 Test: Trigger 2 concurrent Kernel->HPS HOST_ECHO requests via TEST_CALL_HPS,
    # then reply OUT OF ORDER on h2f_rsp and verify EVT_HOST_CALL_DONE for both.
    _submit_v2_slot(
        bench, IPC_H2F_REQ_BASE, 2, 11, 301, IPC_OP_TEST_CALL_HPS, IPC_KIND_REQUEST, 0,
        struct.pack("<I", 50) + b"call-first",
    )
    _submit_v2_slot(
        bench, IPC_H2F_REQ_BASE, 3, 12, 302, IPC_OP_TEST_CALL_HPS, IPC_KIND_REQUEST, 0,
        struct.pack("<I", 50) + b"call-second",
    )
    await _ring_ipc_doorbell(bench, 6)

    _, cid_a, _, _, st_a, pay_a = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 2)
    _, cid_b, _, _, st_b, pay_b = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 3)
    assert (cid_a, st_a, len(pay_a)) == (301, IPC_STATUS_OK, 4)
    assert (cid_b, st_b, len(pay_b)) == (302, IPC_STATUS_OK, 4)
    host_cid_a = struct.unpack("<I", pay_a)[0]
    host_cid_b = struct.unpack("<I", pay_b)[0]
    assert host_cid_a != 0 and host_cid_b != 0 and host_cid_a != host_cid_b

    # Drain f2h_req (skipping any interleaved EVT_HEARTBEAT) until both HOST_ECHO requests arrive.
    seen_host_reqs: dict[int, bytes] = {}
    while len(seen_host_reqs) < 2:
        rseq, rcid, rop, rkind, rst, rpay = await _wait_v2_slot(bench, IPC_F2H_REQ_BASE, f2h_req_tail)
        assert rseq == f2h_req_expected_seq and rst == IPC_STATUS_OK
        f2h_req_tail = (f2h_req_tail + 1) % IPC_SLOT_COUNT
        f2h_req_expected_seq += 1
        if rkind == IPC_KIND_REQUEST:
            assert rop == IPC_OP_HOST_ECHO
            seen_host_reqs[rcid] = rpay
        else:
            assert rkind == IPC_KIND_EVENT and rop == IPC_OP_EVT_HEARTBEAT
    assert seen_host_reqs[host_cid_a] == b"call-first"
    assert seen_host_reqs[host_cid_b] == b"call-second"

    # Reply OUT OF ORDER: host_cid_b first (ring_seq=1), then host_cid_a (ring_seq=2).
    _submit_v2_slot(
        bench, IPC_H2F_RSP_BASE, 0, 1, host_cid_b, IPC_OP_HOST_ECHO, IPC_KIND_RESPONSE,
        IPC_STATUS_OK, b"call-second",
    )
    _submit_v2_slot(
        bench, IPC_H2F_RSP_BASE, 1, 2, host_cid_a, IPC_OP_HOST_ECHO, IPC_KIND_RESPONSE,
        IPC_STATUS_OK, b"call-first",
    )
    await _ring_ipc_doorbell(bench, 7)

    # Collect EVT_HOST_CALL_DONE for both (expecting b before a).
    done_order: list[tuple[int, int, bytes]] = []
    while len(done_order) < 2:
        rseq, rcid, rop, rkind, rst, rpay = await _wait_v2_slot(bench, IPC_F2H_REQ_BASE, f2h_req_tail)
        assert rseq == f2h_req_expected_seq and rst == IPC_STATUS_OK and rkind == IPC_KIND_EVENT
        f2h_req_tail = (f2h_req_tail + 1) % IPC_SLOT_COUNT
        f2h_req_expected_seq += 1
        if rop == IPC_OP_EVT_HOST_CALL_DONE:
            d_cid, d_out, d_rem, d_len = struct.unpack("<IHHI", rpay[:12])
            assert d_rem == IPC_STATUS_OK
            done_order.append((d_cid, d_out, rpay[12:12 + d_len]))
        else:
            assert rop == IPC_OP_EVT_HEARTBEAT
    assert done_order == [
        (host_cid_b, IPC_HOST_CALL_OK, b"call-second"),
        (host_cid_a, IPC_HOST_CALL_OK, b"call-first"),
    ]
    await bench.ack_hps_notify()

    # Option A error recovery: out-of-order ring_seq=99 -> BAD_SEQ, then valid ring_seq=13 succeeds.
    _submit_v2_slot(bench, IPC_H2F_REQ_BASE, 4, 99, 401, IPC_OP_PING, IPC_KIND_REQUEST)
    await _ring_ipc_doorbell(bench, 8)
    seq, cid, op, kind, status, payload = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 4)
    assert (cid, op, kind, status, payload) == (401, IPC_OP_PING, IPC_KIND_RESPONSE, IPC_STATUS_BAD_SEQ, b"")
    assert bench.responder.mem.read_word64(IPC_BASE + 0x48) == 1  # kernel_err_count == 1
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    _submit_v2_slot(bench, IPC_H2F_REQ_BASE, 5, 13, 402, IPC_OP_PING, IPC_KIND_REQUEST)
    await _ring_ipc_doorbell(bench, 9)
    seq, cid, op, kind, status, payload = await _wait_v2_slot(bench, IPC_F2H_RSP_BASE, 5)
    assert (cid, op, kind, status, len(payload)) == (402, IPC_OP_PING, IPC_KIND_RESPONSE, IPC_STATUS_OK, 8)
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # Stray CMD_BOOT while kernel is active -> PAYLOAD_ACTIVE rejection.
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(kernel_img),
        seq=10,
        cmd=CMD_BOOT,
    )
    boot_rej = await bench.wait_result(10)
    assert boot_rej["result"] == RESULT_REJECTED
    assert boot_rej["reason"] == REASONS["PAYLOAD_ACTIVE"]

    # Mailbox -> M-monitor -> SSIP -> S-handler USB_TX_DATA event proof:
    # Stage payload in uncached BRAM USB_TX_BUF, ring CMD_EVENT(USB_TX_DATA),
    # and verify exact FNV-1a checksum in m2s_events header + UART log + OP_EVT_USB_TX_DONE.
    await bench.wait_pending_clear()
    await bench.ack_hps_notify()
    usb_payload = b"INGRID-SMODE-USB-TX-PROOF-0123456789"
    usb_offset = 16
    usb_cookie = 0xCAFE_1234_5678_9ABC
    expected_fnv = _fnv1a64(usb_payload)
    buf_addr = M2S["usb_tx_buf_base"] + usb_offset
    bench.responder.mem.data[buf_addr:buf_addr + len(usb_payload)] = usb_payload
    usb_log_task = cocotb.start_soon(_capture_uart_lines(dut, 1))
    await bench.submit(
        entry=usb_cookie,
        img_base=usb_offset,
        img_len=len(usb_payload),
        seq=11,
        cmd=CMD_EVENT,
        flags=M2S_EVENT_USB_TX_DATA,
    )
    await bench.wait_pending_clear()
    usb_line = (await with_timeout(usb_log_task, 15_000_000, "ns")).decode("ascii")
    assert f"usb_tx done " in usb_line and f"cookie=0x{usb_cookie:x}" in usb_line and f"fnv=0x{expected_fnv:x}" in usb_line, (
        f"unexpected USB_TX_DATA log line: {usb_line!r}"
    )
    assert bench.responder.mem.read_word64(M2S["base"] + 0x50) == 1  # usb_tx_done_count
    assert bench.responder.mem.read_word64(M2S["base"] + 0x58) == usb_cookie
    assert bench.responder.mem.read_word64(M2S["base"] + 0x60) == len(usb_payload)
    assert bench.responder.mem.read_word64(M2S["base"] + 0x68) == expected_fnv

    # Malformed CMD_EVENT (unknown event_id=99) -> rejected by M-monitor (malformed_count++).
    # Note: the M-monitor ACKs the hardware doorbell before validating flags/bounds
    # and writing hdr_malformed_count (+0x40), so poll briefly after pending clears.
    malformed_before = bench.responder.mem.read_word64(M2S["base"] + 0x40)
    await bench.submit(entry=0, img_base=0, img_len=8, seq=12, cmd=CMD_EVENT, flags=99)
    await bench.wait_pending_clear()
    for _ in range(5000):
        if bench.responder.mem.read_word64(M2S["base"] + 0x40) == malformed_before + 1:
            break
        await RisingEdge(dut.clk40)
    assert bench.responder.mem.read_word64(M2S["base"] + 0x40) == malformed_before + 1

    # Confirm periodic heartbeat timer still advances cleanly after IPC + USB_TX_DATA + rejection.
    counter_after = await _wait_counter_gt(
        bench,
        bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]),
        max_ms=3,
    )
    assert counter_after > counter_1

    for idx in range(STACK_GUARD_SIZE // 8):
        got = bench.ddr.read_word64(STACK_GUARD_BOTTOM + idx * 8)
        expected = STACK_GUARD_MAGIC ^ ((idx * GUARD_STEP_MIX) & 0xFFFF_FFFF_FFFF_FFFF)
        assert got == expected

    # Verify DDR execution/stack/heap observability published in RESULT+0x20..0x38.
    obs_pc = bench.responder.mem.read_word64(RESULT["base"] + 0x20)
    obs_sp = bench.responder.mem.read_word64(RESULT["base"] + 0x28)
    obs_heap_base = bench.responder.mem.read_word64(RESULT["base"] + 0x30)
    obs_heap_size = bench.responder.mem.read_word64(RESULT["base"] + 0x38)
    assert PAYLOAD_BASE <= obs_pc < PAYLOAD_END, f"kernel PC not in DDR: {obs_pc:#x}"
    assert STACK_BOTTOM <= obs_sp <= PAYLOAD_END, f"kernel SP not in DDR: {obs_sp:#x}"
    assert obs_heap_base == heap_base, f"heap base mismatch: {obs_heap_base:#x} != {heap_base:#x}"
    assert obs_heap_size == STACK_GUARD_BOTTOM - heap_base

    # Poll x2 (sp) briefly so we wait out any active M-mode SBI `ecall` trap
    # frame on the BRAM monitor stack (`0x4000 - 288 = 0x3EE0`) before checking
    # that S-mode execution rests cleanly on its 16-byte-aligned DDR stack.
    dut.dbg_addr.value = 2  # x2 = sp
    sp_val = 0
    for _ in range(512):
        await Timer(1, unit="ns")
        sp_val = int(dut.dbg_value.value)
        if STACK_BOTTOM <= sp_val <= PAYLOAD_END:
            break
        await RisingEdge(dut.clk40)
    assert STACK_BOTTOM <= sp_val <= PAYLOAD_END and (sp_val % 16) == 0, (
        f"kernel sp outside DDR stack or misaligned after polling: {sp_val:#x}"
    )
    assert bytes(bench.responder.mem.data[0:len(boot_code_snapshot)]) == boot_code_snapshot


@cocotb.test()
async def kernel_m6_panic_reports_uart_and_bram_on_stack_guard_corruption(dut):
    bench, _kernel_img, _boot_snapshot, _uart_text = await _boot_kernel(dut)
    await bench.wait_result_magic(RESULT["magic"])

    counter_1 = await _wait_counter_gt(bench, 0, max_ms=3)
    assert counter_1 >= 1

    panic_task = cocotb.start_soon(_capture_uart_lines(dut, 1))

    top_guard_addr = STACK_GUARD_BOTTOM + STACK_GUARD_SIZE - 8
    bench.ddr.xor_byte(top_guard_addr, 0x01)
    # Invalidate ingrid_cache_l1_v0 after mutating backing DDR directly from
    # the HPS side so the next heartbeat stack-guard check observes the
    # injected corruption instead of hitting the cached clean L1 line.
    await bench.cache_ctrl.write32(CACHE_CTRL_REGS["CMD"], CMD_INVAL_ALL)
    st = 0
    for _ in range(200):
        st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
        if (st & ST_BUSY) == 0:
            break
    assert (st & ST_INVAL_DONE) == ST_INVAL_DONE, (
        f"CACHE_CTRL.CMD.INVAL_ALL did not complete cleanly: status={st:#x}"
    )

    panic_line = (await with_timeout(panic_task, 15_000_000, "ns")).decode("ascii")
    match = re.fullmatch(
        r"PANIC: stack guard corrupted ra=0x([0-9a-f]+) sp=0x([0-9a-f]+) guard=BAD\r\n",
        panic_line,
    )
    assert match is not None, f"unexpected panic UART line: {panic_line!r}"
    uart_ra = int(match.group(1), 16)
    uart_sp = int(match.group(2), 16)

    magic = bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"])
    panic_pc = bench.responder.mem.read_word64(RESULT["base"] + 0x10)
    panic_flags = bench.responder.mem.read_word64(RESULT["base"] + 0x18)

    assert magic == PANIC_MAGIC
    assert panic_pc == uart_ra and PAYLOAD_BASE <= panic_pc < PAYLOAD_END
    assert (panic_flags & 0x3) == 0x1
    assert (panic_flags >> 32) == (uart_sp & 0xFFFF_FFFF)
    assert STACK_BOTTOM <= uart_sp <= PAYLOAD_END
