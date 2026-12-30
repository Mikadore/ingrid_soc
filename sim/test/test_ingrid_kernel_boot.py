"""Vertical-slice simulation of the standalone Zig RV64IM kernel (Milestone 5).

DUT: ``ingrid_boot_slice_sim`` (bootloader embedded in [0x0000, 0x4000); HPS
stages ``build/kernel/kernel.bin`` into the 96 KiB kernel-private payload
region; ``UART_BAUD_DIVISOR`` defaults to 1 via ``SimConfig.test_params`` for
fast simulation while synthesis stays at 27 / 115200 baud).

Verifies:
  1. Normal M5 boot + tickless timer + race-free WFI idle + UART RX IRQ:
     - Bootloader handoff succeeds with magic ``INGRIDHO`` and accepted state.
     - Kernel emits structured CLINT-timestamped ``std.log`` lines for boot,
       memory layout, trap self-tests (``ecall`` + CLINT ``MSI``), and the
       200 us one-shot CLINT timer + ``WFI`` wake self-test.
     - Kernel enters its 1 ms periodic heartbeat + ``WFI`` idle loop,
       publishing ``RESULT`` magic ``INGRIDOK`` and advancing ``COUNTER`` on
       each CLINT ``MTI`` tick.
     - Driving two UART RX frames (``'Z'``, ``'!'``) wakes ``WFI`` immediately
       via ``MEI`` -> ``onUart``, logs both bytes, drops ``uart_irq == 0``, and
       continues advancing the periodic timer heartbeat.
  2. Panic path:
     - Corrupting a stack guard word in BRAM while idling in ``WFI`` triggers
       the real Zig ``@panic`` on the next timer wake, emitting
       ``PANIC: stack guard corrupted ra=0x... sp=0x... guard=BAD`` over UART
       and publishing ``INGRIDER`` + return address + panic flags in ``RESULT``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, Timer, with_timeout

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


async def _wait_counter_gt(bench: BootSliceBench, threshold: int, max_ms: int = 3) -> int:
    """Poll RESULT.COUNTER in 50 us steps until it exceeds ``threshold``."""
    counter_addr = RESULT["base"] + RESULT["fields"]["COUNTER"]
    for _ in range(max_ms * 20):
        val = bench.responder.mem.read_word64(counter_addr)
        if val > threshold:
            return val
        await Timer(50_000, unit="ns")
    return bench.responder.mem.read_word64(counter_addr)


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


async def _boot_kernel(dut):
    """Common setup: boot M5 kernel and return (bench, kernel_img, boot_snap, uart_text)."""
    kernel_img = _kernel_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    bench.responder.mem.data[PAYLOAD_BASE + len(kernel_img):PAYLOAD_END] = (
        b"\xaa" * (PAYLOAD_END - PAYLOAD_BASE - len(kernel_img))
    )
    boot_code_snapshot = bytes(bench.responder.mem.data[0:0x3000])

    log_task = cocotb.start_soon(_capture_uart_lines(dut, 4))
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
async def kernel_m5_boots_runs_tickless_timer_wfi_and_uart_irq(dut):
    bench, kernel_img, boot_code_snapshot, uart_text = await _boot_kernel(dut)
    ipc = PLATFORM["ipc"]

    lines = uart_text.split("\r\n")
    assert len(lines) == 5 and lines[4] == "", f"expected 4 CRLF lines, got {uart_text!r}"

    boot_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(boot\): INGRID KERNEL M5 "
        rf"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        rf"clk={int(PLATFORM['core_clock_hz'])}",
        lines[0],
    )
    assert boot_match is not None, f"unexpected M5 boot log line: {lines[0]!r}"

    mem_match = re.fullmatch(
        rf"\[\d+\.\d{{3}}s\] INFO\(mem\): heap=0x([0-9a-f]+)\.\.0x{STACK_GUARD_BOTTOM:x} "
        rf"stack=0x{STACK_BOTTOM:x}\.\.0x{PAYLOAD_END:x} "
        rf"ipc=0x{ipc['base']:x}\.\.0x{ipc['end']:x} guard=ok",
        lines[1],
    )
    assert mem_match is not None, f"unexpected M5 mem log line: {lines[1]!r}"
    heap_base = int(mem_match.group(1), 16)
    assert PAYLOAD_BASE < heap_base < STACK_GUARD_BOTTOM
    assert (heap_base % 16) == 0

    trap_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(trap\): mtvec=0x([0-9a-f]+) ecall=ok msi=1",
        lines[2],
    )
    assert trap_match is not None, f"unexpected M5 trap log line: {lines[2]!r}"
    mtvec_val = int(trap_match.group(1), 16)
    assert PAYLOAD_BASE <= mtvec_val < PAYLOAD_END
    assert (mtvec_val & 0x3) == 0

    timer_match = re.fullmatch(
        r"\[\d+\.\d{3}s\] INFO\(timer\): oneshot=ok wfi_wakes=(\d+)",
        lines[3],
    )
    assert timer_match is not None, f"unexpected M5 timer log line: {lines[3]!r}"
    assert int(timer_match.group(1)) >= 1, "expected at least one WFI wake during one-shot wait"

    await bench.wait_result_magic(RESULT["magic"])
    # Wait for the 1 ms periodic CLINT heartbeat timer to fire at least once.
    counter_1 = await _wait_counter_gt(bench, 0, max_ms=3)
    assert 0 < counter_1 < 100, f"unexpected initial periodic heartbeat counter: {counter_1}"

    # Wake WFI immediately via MEI -> onUart with two bytes ('Z', '!').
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

    # Confirm the 1 ms periodic timer keeps firing after waking WFI for UART RX.
    counter_2 = await _wait_counter_gt(bench, counter_1, max_ms=3)
    assert counter_2 > counter_1, (
        f"periodic timer heartbeat did not advance ({counter_1} -> {counter_2})"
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
        f"kernel sp {sp_val:#x} is outside M5 stack "
        f"[{STACK_BOTTOM:#x}, {PAYLOAD_END:#x}]"
    )
    assert (sp_val % 16) == 0, f"kernel sp {sp_val:#x} is not 16-byte aligned"

    assert bytes(bench.responder.mem.data[0:0x3000]) == boot_code_snapshot, (
        "kernel modified bootloader memory"
    )


@cocotb.test()
async def kernel_m5_panic_reports_uart_and_bram_on_stack_guard_corruption(dut):
    bench, _kernel_img, _boot_snapshot, _uart_text = await _boot_kernel(dut)
    await bench.wait_result_magic(RESULT["magic"])

    # Wait until the first 1 ms periodic timer wake has completed.
    counter_1 = await _wait_counter_gt(bench, 0, max_ms=3)
    assert counter_1 >= 1

    panic_task = cocotb.start_soon(_capture_uart_lines(dut, 1))

    # Corrupt the top guard word; the next 1 ms timer wake from WFI detects it.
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
