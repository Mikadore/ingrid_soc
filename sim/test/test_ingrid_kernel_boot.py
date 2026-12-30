"""Vertical-slice simulation of the standalone Zig RV64IM kernel (Milestone 3).

DUT: ``ingrid_boot_slice_sim`` (bootloader embedded in [0x0000, 0x4000); HPS
stages ``build/kernel/kernel.bin`` into the 96 KiB kernel-private payload
region).

Verifies:
  1. Normal M3 boot:
     - Bootloader handoff succeeds with magic ``INGRIDHO`` and accepted state.
     - Kernel switches ``sp`` into its dedicated 8 KiB top-of-payload stack
       ``[0x1E000, 0x20000)``, leaving ``[0x0000, 0x3000)`` untouched.
     - Kernel zeroes ``.bss``, arms the 64 B stack guard at
       ``[0x1DFC0, 0x1E000)``, exercises its ``FixedBufferAllocator`` heap and
       volatile ``ipc`` region ``[0x5000, 0x8000)``.
     - Kernel emits structured CLINT-timestamped ``std.log`` output over UART
       and publishes ``RESULT`` magic ``INGRIDOK`` + advancing heartbeat.
  2. Panic path:
     - Corrupting a stack guard word in BRAM triggers the real Zig ``@panic``
       -> ``std.debug.FullPanic`` -> ``kernel.panic.handle`` path, emitting
       ``PANIC: stack guard corrupted ra=0x... sp=0x... guard=BAD`` over UART
       and publishing ``INGRIDER`` + return address + panic flags in ``RESULT``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer, with_timeout

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    CORE_CLOCK_PERIOD_PS,
    PAYLOAD_BASE,
    PAYLOAD_END,
    PLATFORM,
    RESULT,
    RESULT_ACCEPTED,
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


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


async def _boot_kernel(dut):
    """Common setup: boot M3 kernel and return (bench, kernel_img, uart_lines)."""
    kernel_img = _kernel_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    bench.responder.mem.data[PAYLOAD_BASE + len(kernel_img):PAYLOAD_END] = (
        b"\xaa" * (PAYLOAD_END - PAYLOAD_BASE - len(kernel_img))
    )
    boot_code_snapshot = bytes(bench.responder.mem.data[0:0x3000])

    log_task = cocotb.start_soon(_capture_uart_lines(dut, 2))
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
async def kernel_m3_boots_logs_via_std_log_and_protects_boot_region(dut):
    bench, kernel_img, boot_code_snapshot, uart_text = await _boot_kernel(dut)
    ipc = PLATFORM["ipc"]

    lines = uart_text.split("\r\n")
    assert len(lines) == 3 and lines[2] == "", f"expected 2 CRLF lines, got {uart_text!r}"

    boot_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(boot\): INGRID KERNEL M3 "
        rf"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        rf"clk={int(PLATFORM['core_clock_hz'])}",
        lines[0],
    )
    assert boot_match is not None, f"unexpected M3 boot log line: {lines[0]!r}"

    mem_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(mem\): heap=0x([0-9a-f]+)\.\.0x{STACK_GUARD_BOTTOM:x} "
        rf"stack=0x{STACK_BOTTOM:x}\.\.0x{PAYLOAD_END:x} "
        rf"ipc=0x{ipc['base']:x}\.\.0x{ipc['end']:x} guard=ok",
        lines[1],
    )
    assert mem_match is not None, f"unexpected M3 mem log line: {lines[1]!r}"
    heap_base = int(mem_match.group(1), 16)
    assert PAYLOAD_BASE < heap_base < STACK_GUARD_BOTTOM
    assert (heap_base % 16) == 0

    await bench.wait_result_magic(RESULT["magic"])
    counter_1 = 0
    for _ in range(200):
        counter_1 = bench.responder.mem.read_word64(
            RESULT["base"] + RESULT["fields"]["COUNTER"]
        )
        if counter_1 != 0:
            break
        await RisingEdge(dut.clk50)
    assert 0 < counter_1 < 0x10000, (
        f"kernel heartbeat counter started uninitialized: {counter_1:#x}"
    )
    counter_2 = counter_1
    for _ in range(2000):
        await RisingEdge(dut.clk50)
        counter_2 = bench.responder.mem.read_word64(
            RESULT["base"] + RESULT["fields"]["COUNTER"]
        )
        if counter_2 > counter_1:
            break
    assert counter_2 > counter_1, (
        f"kernel heartbeat counter did not advance ({counter_1:#x} -> {counter_2:#x})"
    )

    for idx in range(STACK_GUARD_SIZE // 8):
        got = bench.responder.mem.read_word64(STACK_GUARD_BOTTOM + idx * 8)
        expected = STACK_GUARD_MAGIC ^ ((idx * GUARD_STEP_MIX) & 0xFFFF_FFFF_FFFF_FFFF)
        assert got == expected, (
            f"stack guard word {idx} mismatch: got {got:#x}, expected {expected:#x}"
        )

    dut.dbg_addr.value = 2  # x2 = sp
    await Timer(1, unit="ns")
    sp_val = int(dut.dbg_value.value)
    assert STACK_BOTTOM <= sp_val <= PAYLOAD_END, (
        f"kernel sp {sp_val:#x} is outside M3 stack "
        f"[{STACK_BOTTOM:#x}, {PAYLOAD_END:#x}]"
    )
    assert (sp_val % 16) == 0, f"kernel sp {sp_val:#x} is not 16-byte aligned"

    assert bytes(bench.responder.mem.data[0:0x3000]) == boot_code_snapshot, (
        "kernel modified bootloader memory"
    )


@cocotb.test()
async def kernel_m3_panic_reports_uart_and_bram_on_stack_guard_corruption(dut):
    bench, _kernel_img, _boot_snapshot, _uart_text = await _boot_kernel(dut)
    await bench.wait_result_magic(RESULT["magic"])

    # Wait until the heartbeat loop is actively running.
    for _ in range(200):
        if bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]) > 0:
            break
        await RisingEdge(dut.clk50)

    panic_task = cocotb.start_soon(_capture_uart_lines(dut, 1))

    # Corrupt the top 64-bit word of the stack guard band to trigger @panic.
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

    # Verify headless RESULT BRAM crash evidence matches the UART report.
    magic = bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["MAGIC"])
    panic_pc = bench.responder.mem.read_word64(RESULT["base"] + 0x10)
    panic_flags = bench.responder.mem.read_word64(RESULT["base"] + 0x18)

    assert magic == PANIC_MAGIC, f"expected INGRIDER ({PANIC_MAGIC:#x}), got {magic:#x}"
    assert panic_pc == uart_ra, f"BRAM panic_pc {panic_pc:#x} != UART ra {uart_ra:#x}"
    assert PAYLOAD_BASE <= panic_pc < PAYLOAD_END, f"panic_pc {panic_pc:#x} outside kernel"
    assert (panic_flags & 0x3) == 0x1, (
        f"expected stack_guard_bad=1 double_panic=0, got flags {panic_flags:#x}"
    )
    assert (panic_flags >> 32) == (uart_sp & 0xFFFF_FFFF), (
        f"BRAM panic sp {panic_flags >> 32:#x} != UART sp {uart_sp:#x}"
    )
    assert STACK_BOTTOM <= uart_sp <= PAYLOAD_END, f"panic sp {uart_sp:#x} outside stack"
