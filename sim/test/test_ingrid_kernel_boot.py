"""Vertical-slice simulation of the standalone Zig RV64IM kernel (Milestone 4).

DUT: ``ingrid_boot_slice_sim`` (bootloader embedded in [0x0000, 0x4000); HPS
stages ``build/kernel/kernel.bin`` into the 96 KiB kernel-private payload
region; ``UART_BAUD_DIVISOR`` defaults to 1 via ``SimConfig.test_params`` for
fast simulation while synthesis stays at 27 / 115200 baud).

Verifies:
  1. Normal M4 boot + live trap/IRQ handling:
     - Bootloader handoff succeeds with magic ``INGRIDHO`` and accepted state.
     - Kernel switches ``sp`` into its dedicated 8 KiB top-of-payload stack
       ``[0x1E000, 0x20000)``, leaving ``[0x0000, 0x3000)`` untouched.
     - Kernel emits structured CLINT-timestamped ``std.log`` lines for boot,
       memory layout, and trap vector self-tests (synchronous M-mode ``ecall``
       + asynchronous CLINT ``MSI``).
     - Driving a real UART RX frame into ``dut.uart_rx`` triggers ``MEI``,
       demuxes to ``onUart``, drains the RX FIFO, drops ``uart_irq`` cleanly,
       and logs ``INFO(irq): uart rx=0x5a count=1``.
     - Kernel publishes ``RESULT`` magic ``INGRIDOK`` + advancing heartbeat.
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


async def _drive_uart_rx(dut, byte: int) -> None:
    """Drive one 8N1 frame LSB-first onto ``dut.uart_rx``."""
    dut.uart_rx.value = 0
    await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")
    for bit in range(8):
        dut.uart_rx.value = (byte >> bit) & 1
        await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")
    dut.uart_rx.value = 1
    await Timer(SIM_UART_BIT_PERIOD_PS, unit="ps")


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


async def _boot_kernel(dut):
    """Common setup: boot M4 kernel and return (bench, kernel_img, boot_snap, uart_text)."""
    kernel_img = _kernel_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    bench.responder.mem.data[PAYLOAD_BASE + len(kernel_img):PAYLOAD_END] = (
        b"\xaa" * (PAYLOAD_END - PAYLOAD_BASE - len(kernel_img))
    )
    boot_code_snapshot = bytes(bench.responder.mem.data[0:0x3000])

    log_task = cocotb.start_soon(_capture_uart_lines(dut, 3))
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
async def kernel_m4_boots_runs_trap_self_tests_and_handles_uart_rx_irq(dut):
    bench, kernel_img, boot_code_snapshot, uart_text = await _boot_kernel(dut)
    ipc = PLATFORM["ipc"]

    lines = uart_text.split("\r\n")
    assert len(lines) == 4 and lines[3] == "", f"expected 3 CRLF lines, got {uart_text!r}"

    boot_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(boot\): INGRID KERNEL M4 "
        rf"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        rf"clk={int(PLATFORM['core_clock_hz'])}",
        lines[0],
    )
    assert boot_match is not None, f"unexpected M4 boot log line: {lines[0]!r}"

    mem_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(mem\): heap=0x([0-9a-f]+)\.\.0x{STACK_GUARD_BOTTOM:x} "
        rf"stack=0x{STACK_BOTTOM:x}\.\.0x{PAYLOAD_END:x} "
        rf"ipc=0x{ipc['base']:x}\.\.0x{ipc['end']:x} guard=ok",
        lines[1],
    )
    assert mem_match is not None, f"unexpected M4 mem log line: {lines[1]!r}"
    heap_base = int(mem_match.group(1), 16)
    assert PAYLOAD_BASE < heap_base < STACK_GUARD_BOTTOM
    assert (heap_base % 16) == 0

    trap_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(trap\): mtvec=0x([0-9a-f]+) ecall=ok msi=1",
        lines[2],
    )
    assert trap_match is not None, f"unexpected M4 trap log line: {lines[2]!r}"
    mtvec_val = int(trap_match.group(1), 16)
    assert PAYLOAD_BASE <= mtvec_val < PAYLOAD_END
    assert (mtvec_val & 0x3) == 0, f"mtvec {mtvec_val:#x} is not Direct-mode 4B aligned"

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

    # Exercise live MEI -> onUart IRQ dispatch with two bytes ('Z', '!').
    irq_log_task = cocotb.start_soon(_capture_uart_lines(dut, 2))
    await _drive_uart_rx(dut, ord("Z"))
    await _drive_uart_rx(dut, ord("!"))
    irq_lines = (await with_timeout(irq_log_task, 15_000_000, "ns")).decode("ascii").split("\r\n")
    assert len(irq_lines) == 3 and irq_lines[2] == "", f"unexpected irq lines: {irq_lines!r}"
    assert re.fullmatch(r"\[\d+\.\d{3}s\] INFO\(irq\): uart rx=0x5a count=1", irq_lines[0]), (
        f"unexpected first uart irq log: {irq_lines[0]!r}"
    )
    assert re.fullmatch(r"\[\d+\.\d{3}s\] INFO\(irq\): uart rx=0x21 count=2", irq_lines[1]), (
        f"unexpected second uart irq log: {irq_lines[1]!r}"
    )
    assert int(dut.uart_irq.value) == 0, "uart_irq level remained asserted after ISR drain"

    # Verify heartbeat continues advancing after servicing interrupts.
    counter_after_irq_1 = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    counter_after_irq_2 = counter_after_irq_1
    for _ in range(2000):
        await RisingEdge(dut.clk50)
        counter_after_irq_2 = bench.responder.mem.read_word64(
            RESULT["base"] + RESULT["fields"]["COUNTER"]
        )
        if counter_after_irq_2 > counter_after_irq_1:
            break
    assert counter_after_irq_2 > counter_after_irq_1, (
        f"kernel heartbeat stalled after IRQ ({counter_after_irq_1:#x} -> {counter_after_irq_2:#x})"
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
        f"kernel sp {sp_val:#x} is outside M4 stack "
        f"[{STACK_BOTTOM:#x}, {PAYLOAD_END:#x}]"
    )
    assert (sp_val % 16) == 0, f"kernel sp {sp_val:#x} is not 16-byte aligned"

    assert bytes(bench.responder.mem.data[0:0x3000]) == boot_code_snapshot, (
        "kernel modified bootloader memory"
    )


@cocotb.test()
async def kernel_m4_panic_reports_uart_and_bram_on_stack_guard_corruption(dut):
    bench, _kernel_img, _boot_snapshot, _uart_text = await _boot_kernel(dut)
    await bench.wait_result_magic(RESULT["magic"])

    for _ in range(200):
        if bench.responder.mem.read_word64(RESULT["base"] + RESULT["fields"]["COUNTER"]) > 0:
            break
        await RisingEdge(dut.clk50)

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
