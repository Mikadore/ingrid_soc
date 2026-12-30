"""Vertical-slice verification of the minimal polled UART RX probe.

DUT: ``ingrid_boot_slice_sim`` with ``build/sw/uart-rx-probe/uart-rx-probe.bin``.
Tests both hardware bring-up modes without interrupts:
  1. Physical loopback (``uart_rx`` driven from ``uart_tx``): verifies
     ``LOOP=PASS``, ``RESULT`` BRAM verdict/bytes/count, and TX summary line.
  2. External adapter mode (``uart_rx`` idle high during Phase 1, then driven
     externally in Phase 2): verifies ``LOOP=NO_RX``, followed by polled RX
     reception and TX/RESULT count reporting for external bytes.
"""

from __future__ import annotations

from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, Timer, with_timeout

from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    PAYLOAD_BASE,
    RESULT,
    RESULT_ACCEPTED,
    UART_BIT_PERIOD_PS,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _probe_bytes() -> bytes:
    return (REPO_ROOT / "build/sw/uart-rx-probe/uart-rx-probe.bin").read_bytes()


async def _capture_uart_until(dut, marker: bytes) -> bytes:
    tx = dut.uart_tx
    buf = bytearray()
    while marker not in buf:
        await FallingEdge(tx)
        await Timer((3 * UART_BIT_PERIOD_PS) // 2, unit="ps")
        value = 0
        for bit in range(8):
            if int(tx.value):
                value |= 1 << bit
            await Timer(UART_BIT_PERIOD_PS, unit="ps")
        assert int(tx.value) == 1, "UART TX stop bit was not high"
        buf.append(value)
    return bytes(buf)


async def _drive_uart_rx(dut, byte: int) -> None:
    await FallingEdge(dut.clk40)
    dut.uart_rx.value = 0
    await Timer(UART_BIT_PERIOD_PS, unit="ps")
    for bit in range(8):
        dut.uart_rx.value = (byte >> bit) & 1
        await Timer(UART_BIT_PERIOD_PS, unit="ps")
    dut.uart_rx.value = 1
    await Timer(UART_BIT_PERIOD_PS, unit="ps")


async def _wire_loopback(dut):
    """Continuously mirror uart_tx onto uart_rx (simulating a D0<->D1 jumper)."""
    dut.uart_rx.value = int(dut.uart_tx.value)
    while True:
        await dut.uart_tx.value_change
        dut.uart_rx.value = int(dut.uart_tx.value)


async def _boot_probe(dut) -> BootSliceBench:
    img = _probe_bytes()
    bench = BootSliceBench(dut)
    bench.load_images(payload_bytes=img)
    await bench.reset()
    await bench.release_core()
    await bench.submit(
        entry=PAYLOAD_BASE,
        img_base=PAYLOAD_BASE,
        img_len=len(img),
        seq=1,
    )
    res = await bench.wait_result(1)
    assert res["result"] == RESULT_ACCEPTED, res
    await bench.wait_pending_clear()
    return bench


@cocotb.test()
async def uart_rx_probe_loopback_pass(dut):
    loop_task = cocotb.start_soon(_wire_loopback(dut))
    try:
        tx_task = cocotb.start_soon(_capture_uart_until(dut, b"fe=0x0\r\n"))
        bench = await _boot_probe(dut)
        tx_bytes = await with_timeout(tx_task, 15_000_000, "ns")
        await bench.wait_result_magic(RESULT["magic"])
    finally:
        loop_task.cancel()

    assert b"RXPROBE LOOP=PASS rx=0x4 got=0x58523555 ovr=0x0 fe=0x0\r\n" in tx_bytes, (
        f"unexpected loopback TX report: {tx_bytes!r}"
    )
    count = bench.responder.mem.read_word64(RESULT["base"] + 0x08)
    verdict_word = bench.responder.mem.read_word64(RESULT["base"] + 0x10)
    packed_rx = bench.responder.mem.read_word64(RESULT["base"] + 0x18)
    assert count == 4, f"expected 4 loopback bytes, got {count}"
    assert (verdict_word & 0xFF) == 1, f"expected PASS verdict=1, got {verdict_word:#x}"
    assert ((verdict_word >> 8) & 0xFF) == 4, f"expected matched=4, got {verdict_word:#x}"
    assert packed_rx == 0x58523555, f"expected packed 'U5RX' (0x58523555), got {packed_rx:#x}"


@cocotb.test()
async def uart_rx_probe_external_rx_polled(dut):
    # No loopback jumper: uart_rx stays idle high through Phase 1.
    tx_phase1 = cocotb.start_soon(_capture_uart_until(dut, b"fe=0x0\r\n"))
    bench = await _boot_probe(dut)
    phase1_bytes = await with_timeout(tx_phase1, 20_000_000, "ns")
    await bench.wait_result_magic(RESULT["magic"])

    assert b"RXPROBE LOOP=NO_RX rx=0x0 got=0x0 ovr=0x0 fe=0x0\r\n" in phase1_bytes, (
        f"unexpected NO_RX TX report: {phase1_bytes!r}"
    )
    verdict_word = bench.responder.mem.read_word64(RESULT["base"] + 0x10)
    assert (verdict_word & 0xFF) == 2, f"expected NO_RX verdict=2, got {verdict_word:#x}"

    # Allow probe to finish TX_IDLE drain and enter Phase 2 polled loop.
    await Timer(200_000, unit="ns")

    tx_phase2 = cocotb.start_soon(_capture_uart_until(dut, b"b=0x5a\r\n"))
    await _drive_uart_rx(dut, 0xA5)
    await _drive_uart_rx(dut, 0x5A)
    phase2_bytes = await with_timeout(tx_phase2, 10_000_000, "ns")

    assert b"RX n=0x1 b=0xa5\r\n" in phase2_bytes, phase2_bytes
    assert b"RX n=0x2 b=0x5a\r\n" in phase2_bytes, phase2_bytes
    count = bench.responder.mem.read_word64(RESULT["base"] + 0x08)
    assert count == 2, f"expected total_rx=2, got {count}"
