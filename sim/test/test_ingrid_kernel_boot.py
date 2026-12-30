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
from cocotb.triggers import FallingEdge, Timer, with_timeout

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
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

# M6 IPC constants (matching kernel/src/ipc.zig and kernel/src/mailbox.zig).
IPC_BASE = PLATFORM["ipc"]["base"]
IPC_MAGIC = 0x494E_4752_4950_4331  # "INGRIPC1"
IPC_REQ_BASE = IPC_BASE + 0x40
IPC_RSP_BASE = IPC_BASE + 0x840
IPC_SLOT_COUNT = 8
IPC_SLOT_SIZE = 256
IPC_OWNER_FREE = 0
IPC_OWNER_READY = 1
IPC_MSG_PING = 1
IPC_MSG_ECHO = 2
IPC_MSG_GET_STATS = 3
IPC_STATUS_OK = 0
IPC_STATUS_BAD_SEQ = 1
CMD_IPC = 2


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


def _write_u64_bram(bench: BootSliceBench, addr: int, val: int) -> None:
    bench.responder.mem.data[addr:addr + 8] = struct.pack("<Q", val)


def _submit_ipc_req(
    bench: BootSliceBench, slot: int, seq: int, msg_type: int, payload: bytes = b""
) -> None:
    base = IPC_REQ_BASE + slot * IPC_SLOT_SIZE
    assert bench.responder.mem.read_word64(base + 0x00) == IPC_OWNER_FREE
    _write_u64_bram(bench, base + 0x08, seq)
    _write_u64_bram(bench, base + 0x10, msg_type)
    _write_u64_bram(bench, base + 0x18, len(payload))
    if payload:
        bench.responder.mem.data[base + 0x20:base + 0x20 + len(payload)] = payload
    # Publish owner LAST after metadata + payload writes.
    _write_u64_bram(bench, base + 0x00, IPC_OWNER_READY)


async def _ring_ipc_doorbell(bench: BootSliceBench, doorbell_seq: int) -> None:
    await bench.mbox.write64(MBOX["REQ_META"], (doorbell_seq << 32) | CMD_IPC)
    await bench.mbox.write32(MBOX["DOORBELL"], 1)


async def _wait_ipc_rsp(
    bench: BootSliceBench, slot: int, max_ms: int = 3
) -> tuple[int, int, int, bytes]:
    base = IPC_RSP_BASE + slot * IPC_SLOT_SIZE
    for _ in range(max_ms * 40):
        if bench.responder.mem.read_word64(base + 0x00) == IPC_OWNER_READY:
            seq = bench.responder.mem.read_word64(base + 0x08)
            ts = bench.responder.mem.read_word64(base + 0x10)
            lf = bench.responder.mem.read_word64(base + 0x18)
            msg_type = ts & 0xFFFF_FFFF
            status = (ts >> 32) & 0xFFFF_FFFF
            length = lf & 0xFFFF_FFFF
            payload = bytes(bench.responder.mem.data[base + 0x20:base + 0x20 + length])
            # Release reply slot ownership back to kernel LAST.
            _write_u64_bram(bench, base + 0x00, IPC_OWNER_FREE)
            return seq, msg_type, status, payload
        await Timer(25_000, unit="ns")
    raise AssertionError(f"timed out waiting for IPC reply in slot {slot}")


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


async def _boot_kernel(dut):
    """Common setup: boot M6 kernel and return (bench, kernel_img, boot_snap, uart_text)."""
    kernel_img = _kernel_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    bench.responder.mem.data[PAYLOAD_BASE + len(kernel_img):PAYLOAD_END] = (
        b"\xaa" * (PAYLOAD_END - PAYLOAD_BASE - len(kernel_img))
    )
    boot_code_snapshot = bytes(bench.responder.mem.data[0:0x3000])

    log_task = cocotb.start_soon(_capture_uart_lines(dut, 5))
    await bench.release_core()
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(kernel_img),
        seq=1,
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
        rf"\[\d+\.\d{{3}}s\] INFO\(boot\): INGRID KERNEL M6 "
        rf"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        rf"clk={int(PLATFORM['core_clock_hz'])}",
        lines[0],
    ), f"unexpected M6 boot log line: {lines[0]!r}"

    mem_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(mem\): heap=0x([0-9a-f]+)\.\.0x{STACK_GUARD_BOTTOM:x} "
        rf"stack=0x{STACK_BOTTOM:x}\.\.0x{PAYLOAD_END:x} "
        rf"ipc=0x{ipc_cfg['base']:x}\.\.0x{ipc_cfg['end']:x} guard=ok",
        lines[1],
    )
    assert mem_match is not None, f"unexpected M6 mem log line: {lines[1]!r}"
    heap_base = int(mem_match.group(1), 16)
    assert PAYLOAD_BASE < heap_base < STACK_GUARD_BOTTOM and (heap_base % 16) == 0

    trap_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(trap\): mtvec=0x([0-9a-f]+) ecall=ok msi=1",
        lines[2],
    )
    assert trap_match is not None, f"unexpected M6 trap log line: {lines[2]!r}"
    assert (int(trap_match.group(1), 16) & 0x3) == 0

    timer_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(timer\): oneshot=ok wfi_wakes=(\d+)",
        lines[3],
    )
    assert timer_match is not None and int(timer_match.group(1)) >= 1

    assert re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(ipc\): magic=INGRIPC1 slots=8 slot_bytes=256 "
        rf"req=0x{IPC_REQ_BASE:x} rsp=0x{IPC_RSP_BASE:x}",
        lines[4],
    ), f"unexpected M6 ipc log line: {lines[4]!r}"

    # Verify IPC channel header in shared BRAM.
    assert bench.responder.mem.read_word64(IPC_BASE + 0x00) == IPC_MAGIC
    assert bench.responder.mem.read_word64(IPC_BASE + 0x08) == 1
    assert bench.responder.mem.read_word64(IPC_BASE + 0x10) == (IPC_SLOT_COUNT | (IPC_SLOT_SIZE << 32))

    await bench.wait_result_magic(RESULT["magic"])
    counter_1 = await _wait_counter_gt(bench, 0, max_ms=3)
    assert 0 < counter_1 < 100

    # Wake WFI via UART RX ('Z', '!').
    irq_log_task = cocotb.start_soon(_capture_uart_lines(dut, 2))
    await _drive_uart_rx(dut, ord("Z"))
    await _drive_uart_rx(dut, ord("!"))
    irq_lines = (await with_timeout(irq_log_task, 15_000_000, "ns")).decode("ascii").split("\r\n")
    assert re.fullmatch(r"\[\d+\.\d{3}s\] INFO\(irq\): uart rx=0x5a count=1", irq_lines[0])
    assert re.fullmatch(r"\[\d+\.\d{3}s\] INFO\(irq\): uart rx=0x21 count=2", irq_lines[1])
    assert int(dut.uart_irq.value) == 0

    # Clear boot HPS_NOTIFY before testing IPC reply notifications.
    await bench.ack_hps_notify()
    assert int(dut.mailbox_hps_irq.value) == 0

    # M6 IPC Test 1: PING (slot 0, seq 1) -> wakes WFI, asserts HPS_NOTIFY.
    _submit_ipc_req(bench, 0, 1, IPC_MSG_PING)
    await _ring_ipc_doorbell(bench, 2)
    seq, mtype, status, payload = await _wait_ipc_rsp(bench, 0)
    assert (seq, mtype, status, len(payload)) == (1, IPC_MSG_PING, IPC_STATUS_OK, 8)
    assert struct.unpack("<Q", payload)[0] > 0
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # M6 IPC Test 2: ECHO (slot 1, seq 2).
    _submit_ipc_req(bench, 1, 2, IPC_MSG_ECHO, b"ingrid-m6-ipc")
    await _ring_ipc_doorbell(bench, 3)
    seq, mtype, status, payload = await _wait_ipc_rsp(bench, 1)
    assert (seq, mtype, status, payload) == (2, IPC_MSG_ECHO, IPC_STATUS_OK, b"ingrid-m6-ipc")
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # M6 IPC Test 3: GET_STATS (slot 2, seq 3).
    _submit_ipc_req(bench, 2, 3, IPC_MSG_GET_STATS)
    await _ring_ipc_doorbell(bench, 4)
    seq, mtype, status, payload = await _wait_ipc_rsp(bench, 2)
    assert (seq, mtype, status, len(payload)) == (3, IPC_MSG_GET_STATS, IPC_STATUS_OK, 48)
    uptime, hb, heap_used, heap_rem, wfi_wakes, uart_rx = struct.unpack("<6Q", payload)
    assert uptime > 0 and hb >= 1 and heap_used == 0 and heap_rem > 4096
    assert wfi_wakes >= 1 and uart_rx == 2
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # M6 IPC Test 4: 7-message burst wrapping past slot 7 back into slots 0..1 (seqs 4..10).
    for i in range(7):
        slot = (3 + i) % IPC_SLOT_COUNT
        msg = f"wrap-{i}".encode("ascii")
        _submit_ipc_req(bench, slot, 4 + i, IPC_MSG_ECHO, msg)
    await _ring_ipc_doorbell(bench, 5)
    for i in range(7):
        slot = (3 + i) % IPC_SLOT_COUNT
        seq, mtype, status, payload = await _wait_ipc_rsp(bench, slot)
        assert (seq, mtype, status, payload) == (
            4 + i, IPC_MSG_ECHO, IPC_STATUS_OK, f"wrap-{i}".encode("ascii")
        )
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # M6 IPC Test 5: out-of-order seq=99 -> BAD_SEQ, then valid seq=11 succeeds.
    _submit_ipc_req(bench, 2, 99, IPC_MSG_PING)
    await _ring_ipc_doorbell(bench, 6)
    seq, mtype, status, payload = await _wait_ipc_rsp(bench, 2)
    assert (seq, mtype, status, payload) == (99, IPC_MSG_PING, IPC_STATUS_BAD_SEQ, b"")
    assert bench.responder.mem.read_word64(IPC_BASE + 0x38) == 1  # ERR_COUNT == 1
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    _submit_ipc_req(bench, 3, 11, IPC_MSG_PING)
    await _ring_ipc_doorbell(bench, 7)
    seq, mtype, status, payload = await _wait_ipc_rsp(bench, 3)
    assert (seq, mtype, status, len(payload)) == (11, IPC_MSG_PING, IPC_STATUS_OK, 8)
    await bench.wait_hps_irq(1)
    await bench.ack_hps_notify()

    # M6 IPC Test 6: stray CMD_BOOT after re-copying kernel.bin into BRAM while
    # the kernel is running -> PAYLOAD_ACTIVE rejection AND heartbeat survives
    # (regression for live DE10-Nano restage bug where .data overwrote timer_queue).
    bench.responder.mem.data[PAYLOAD_BASE:PAYLOAD_BASE + len(kernel_img)] = kernel_img
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(kernel_img),
        seq=8,
        cmd=CMD_BOOT,
    )
    boot_rej = await bench.wait_result(8)
    assert boot_rej["result"] == RESULT_REJECTED
    assert boot_rej["reason"] == REASONS["PAYLOAD_ACTIVE"]

    # Confirm periodic heartbeat timer still advances cleanly after BRAM restage + rejection.
    counter_post_rej = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    counter_after = await _wait_counter_gt(bench, counter_post_rej, max_ms=3)
    assert counter_after > counter_post_rej and counter_after > counter_1

    for idx in range(STACK_GUARD_SIZE // 8):
        got = bench.responder.mem.read_word64(STACK_GUARD_BOTTOM + idx * 8)
        expected = STACK_GUARD_MAGIC ^ ((idx * GUARD_STEP_MIX) & 0xFFFF_FFFF_FFFF_FFFF)
        assert got == expected

    dut.dbg_addr.value = 2  # x2 = sp
    await Timer(1, unit="ns")
    sp_val = int(dut.dbg_value.value)
    assert STACK_BOTTOM <= sp_val <= PAYLOAD_END and (sp_val % 16) == 0
    assert bytes(bench.responder.mem.data[0:0x3000]) == boot_code_snapshot


@cocotb.test()
async def kernel_m6_panic_reports_uart_and_bram_on_stack_guard_corruption(dut):
    bench, _kernel_img, _boot_snapshot, _uart_text = await _boot_kernel(dut)
    await bench.wait_result_magic(RESULT["magic"])

    counter_1 = await _wait_counter_gt(bench, 0, max_ms=3)
    assert counter_1 >= 1

    panic_task = cocotb.start_soon(_capture_uart_lines(dut, 1))

    top_guard_addr = STACK_GUARD_BOTTOM + STACK_GUARD_SIZE - 8
    bench.responder.mem.data[top_guard_addr] ^= 0x01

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
