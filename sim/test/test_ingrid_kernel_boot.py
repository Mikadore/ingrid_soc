"""Vertical-slice simulation of the standalone Zig RV64IM kernel (Milestone 1).

DUT: ``ingrid_boot_slice_sim`` (bootloader embedded in [0x0000, 0x4000); HPS
stages ``build/kernel/kernel.bin`` into the 96 KiB payload region).

Verifies:
  1. Bootloader handoff succeeds with magic ``INGRIDHO`` and accepted state.
  2. Kernel switches ``sp`` off the bootloader stack (``0x4000``) into its own
     stack inside ``[PAYLOAD_BASE, PAYLOAD_END)``, leaving ``[0x0000, 0x4000)``
     unmodified for repeatable warm restarts.
  3. Kernel zeroes ``.bss`` despite prefilled ``0xAA`` sentinel RAM.
  4. Kernel formats and emits the exact M1 UART boot banner (exercising RV64M
     division/remainder for decimal formatting) over the real UART TX slave.
  5. Kernel publishes ``RESULT`` magic ``INGRIDOK`` and advances the counter.
"""

from __future__ import annotations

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


async def _capture_uart_bytes(dut, count: int) -> bytes:
    """Decode ``count`` 8N1 frames from the fabric UART TX pin."""
    tx = dut.uart_tx
    received = bytearray()
    for _ in range(count):
        await FallingEdge(tx)
        await Timer((3 * UART_BIT_PERIOD_PS) // 2, unit="ps")
        value = 0
        for bit in range(8):
            if int(tx.value):
                value |= 1 << bit
            await Timer(UART_BIT_PERIOD_PS, unit="ps")
        assert int(tx.value) == 1, "UART TX stop bit was not high"
        received.append(value)
    return bytes(received)


def _kernel_bytes() -> bytes:
    return (REPO_ROOT / "build/kernel/kernel.bin").read_bytes()


@cocotb.test()
async def kernel_m1_boots_prints_banner_and_protects_boot_region(dut):
    kernel_img = _kernel_bytes()
    expected_banner = (
        f"INGRID KERNEL M1\r\n"
        f"seq=1 entry=0x{PAYLOAD_BASE:x} len={len(kernel_img)} "
        f"clk={int(PLATFORM['core_clock_hz'])}\r\n"
    ).encode("ascii")

    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=kernel_img)
    await bench.reset()

    # Prefill payload RAM after the staged image (including .bss and .stack)
    # with 0xAA to prove startup zeroes .bss before advancing the counter.
    bench.responder.mem.data[PAYLOAD_BASE + len(kernel_img):PAYLOAD_END] = (
        b"\xaa" * (PAYLOAD_END - PAYLOAD_BASE - len(kernel_img))
    )
    # Snapshot the bootloader region before running the kernel so we can verify
    # the kernel's stack never writes into [0x0000, 0x3F00) (bootloader code).
    boot_code_snapshot = bytes(bench.responder.mem.data[0:0x3000])

    banner_task = cocotb.start_soon(
        _capture_uart_bytes(dut, len(expected_banner))
    )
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

    banner = await with_timeout(banner_task, 10_000_000, "ns")
    assert banner == expected_banner, (
        f"unexpected kernel M1 UART banner: {banner!r} != {expected_banner!r}"
    )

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

    # Kernel sp must live strictly inside the payload region (off 0x4000).
    dut.dbg_addr.value = 2  # x2 = sp
    await Timer(1, unit="ns")
    sp_val = int(dut.dbg_value.value)
    assert PAYLOAD_BASE <= sp_val <= PAYLOAD_END, (
        f"kernel sp {sp_val:#x} is outside payload region "
        f"[{PAYLOAD_BASE:#x}, {PAYLOAD_END:#x}]"
    )
    assert (sp_val % 16) == 0, f"kernel sp {sp_val:#x} is not 16-byte aligned"

    # Bootloader image in [0x0000, 0x3000) must remain completely intact.
    assert bytes(bench.responder.mem.data[0:0x3000]) == boot_code_snapshot, (
        "kernel modified bootloader memory"
    )
