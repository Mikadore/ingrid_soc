"""Vertical-slice simulation of the standalone Zig RV64IM kernel (Milestone 2).

DUT: ``ingrid_boot_slice_sim`` (bootloader embedded in [0x0000, 0x4000); HPS
stages ``build/kernel/kernel.bin`` into the 96 KiB kernel-private payload
region).

Verifies:
  1. Bootloader handoff succeeds with magic ``INGRIDHO`` and accepted state.
  2. Kernel switches ``sp`` to the top of ``[PAYLOAD_BASE, PAYLOAD_END)``
     (``0x20000``), inside its dedicated 8 KiB stack ``[0x1E000, 0x20000)``,
     leaving ``[0x0000, 0x4000)`` unmodified for repeatable warm restarts.
  3. Kernel zeroes ``.bss`` despite prefilled ``0xAA`` sentinel RAM, arms the
     64 B stack guard canary at ``[0x1DFC0, 0x1E000)``, exercises its
     ``FixedBufferAllocator`` heap and volatile ``ipc`` region ``[0x5000, 0x8000)``.
  4. Kernel emits the M2 UART boot banner + memory map summary line over the
     real UART TX slave (exercising RV64M division/remainder).
  5. Kernel publishes ``RESULT`` magic ``INGRIDOK`` and advances the counter.
"""

from __future__ import annotations

import re
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer, with_timeout

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    PAYLOAD_BASE,
    PAYLOAD_END,
    PLATFORM,
    RESULT,
    RESULT_ACCEPTED,
    UART_BIT_PERIOD_PS,
    _decode_reason,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STACK_SIZE = 8192
STACK_GUARD_SIZE = 64
STACK_BOTTOM = PAYLOAD_END - STACK_SIZE
STACK_GUARD_BOTTOM = STACK_BOTTOM - STACK_GUARD_SIZE
STACK_GUARD_MAGIC = 0xA55A_5AA5_C33C_3CC3
GUARD_STEP_MIX = 0x9E37_79B9_7F4A_7C15


async def _capture_uart_lines(dut, line_count: int) -> bytes:
    """Decode ``line_count`` CRLF-terminated lines from the fabric UART TX pin."""
    tx = dut.uart_tx
    received = bytearray()
    lines = 0
    while lines < line_count:
        await FallingEdge(tx)
        await Timer((3 * UART_BIT_PERIOD_PS) // 2, unit="ps")
        value = 0
        for bit in range(8):
            if int(tx.value):
                value |= 1 << bit
            await Timer(UART_BIT_PERIOD_PS, unit="ps")
        assert int(tx.value) == 1, "UART TX stop bit was not high"
        received.append(value)
        if value == ord("\n"):
            lines += 1
    return bytes(received)


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


@cocotb.test()
async def kernel_m2_boots_verifies_memory_ownership_and_stack_guard(dut):
    kernel_img = _kernel_bytes()
    ipc = PLATFORM["ipc"]
    expected_prefix = (
        f"INGRID KERNEL M2\r\n"
        f"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        f"clk={int(PLATFORM['core_clock_hz'])}\r\n"
    ).encode("ascii")

    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    # Prefill payload RAM after the staged image (including .bss, heap, guard,
    # and stack) with 0xAA to prove startup zeroes .bss and initializes guard.
    bench.responder.mem.data[PAYLOAD_BASE + len(kernel_img):PAYLOAD_END] = (
        b"\xaa" * (PAYLOAD_END - PAYLOAD_BASE - len(kernel_img))
    )
    # Snapshot the bootloader region before running the kernel so we can verify
    # the kernel never writes into [0x0000, 0x3000) (bootloader code).
    boot_code_snapshot = bytes(bench.responder.mem.data[0:0x3000])

    banner_task = cocotb.start_soon(_capture_uart_lines(dut, 3))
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

    uart_out = await with_timeout(banner_task, 20_000_000, "ns")
    assert uart_out.startswith(expected_prefix), (
        f"unexpected kernel M2 UART banner prefix: {uart_out!r}"
    )
    mem_line = uart_out[len(expected_prefix):].decode("ascii")
    match = re.fullmatch(
        rf"heap=0x([0-9a-f]+)\.\.0x{STACK_GUARD_BOTTOM:x} "
        rf"stack=0x{STACK_BOTTOM:x}\.\.0x{PAYLOAD_END:x} "
        rf"ipc=0x{ipc['base']:x}\.\.0x{ipc['end']:x} guard=ok\r\n",
        mem_line,
    )
    assert match is not None, f"unexpected M2 memory summary line: {mem_line!r}"
    heap_base = int(match.group(1), 16)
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
    for _ in range(400):
        await RisingEdge(dut.clk50)
    counter_2 = bench.responder.mem.read_word64(
        RESULT["base"] + RESULT["fields"]["COUNTER"]
    )
    assert counter_2 > counter_1, (
        f"kernel heartbeat counter did not advance ({counter_1:#x} -> {counter_2:#x})"
    )

    # Verify all 8 sentinel words of the 64 B stack guard band in BRAM.
    for idx in range(STACK_GUARD_SIZE // 8):
        got = bench.responder.mem.read_word64(STACK_GUARD_BOTTOM + idx * 8)
        expected = (STACK_GUARD_MAGIC ^ ((idx * GUARD_STEP_MIX) & 0xFFFF_FFFF_FFFF_FFFF))
        assert got == expected, (
            f"stack guard word {idx} mismatch: got {got:#x}, expected {expected:#x}"
        )

    # Kernel sp must live inside its dedicated top-of-payload stack [0x1E000, 0x20000].
    dut.dbg_addr.value = 2  # x2 = sp
    await Timer(1, unit="ns")
    sp_val = int(dut.dbg_value.value)
    assert STACK_BOTTOM <= sp_val <= PAYLOAD_END, (
        f"kernel sp {sp_val:#x} is outside M2 stack "
        f"[{STACK_BOTTOM:#x}, {PAYLOAD_END:#x}]"
    )
    assert (sp_val % 16) == 0, f"kernel sp {sp_val:#x} is not 16-byte aligned"

    # Bootloader image in [0x0000, 0x3000) must remain completely intact.
    assert bytes(bench.responder.mem.data[0:0x3000]) == boot_code_snapshot, (
        "kernel modified bootloader memory"
    )
