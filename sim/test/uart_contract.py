"""UART register/serial contract and bench helpers (``src/uart.spade``).

The final non-16550 contract is defined in this module and is exercised by
``sim/test/test_uart_avmm.py`` against the generated ``ingrid_uart`` entity.

Register map (byte-addressed on an 8-byte aligned grid; all registers use
byte lane 0, wider accesses complete normally with ignored lanes reading 0):

* ``0x00 DATA`` -- write: enqueue lane-0 byte in the 8-entry TX FIFO;
  read: dequeue one RX byte (empty read returns 0 and pops nothing).
* ``0x08 STATUS`` -- RO: bit0 RX_READY, bit1 TX_SPACE, bit2 TX_IDLE,
  bit3 sticky RX_OVERRUN, bit4 sticky FRAME_ERROR.
* ``0x10 IRQ_ENABLE`` -- R/W bits 0..2 (RX-not-empty, RX-overrun,
  frame-error).
* ``0x18 IRQ_PENDING`` -- RO, same conditions as bits 0..2.
* ``0x20 IRQ_CLEAR`` -- W1C for the sticky error bits 1/2 only; bit0 is
  ignored (RX-not-empty is a FIFO level).

``irq_uart`` is the active-high level ``|(IRQ_ENABLE & IRQ_PENDING)``.
Serial format is fixed 8N1, LSB first, idle high, at a fixed divisor of 22
with 16x RX oversampling (352 clocks per bit at 40 MHz, ~113636 baud).
"""

from __future__ import annotations

import json
from pathlib import Path

from cocotb.triggers import FallingEdge, RisingEdge, Timer

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_uart_timing() -> tuple[int, int, int]:
    """Return ``(core_clock_hz, uart_divisor, uart_oversample)`` from platform map."""
    path = REPO_ROOT / "build/generated/ingrid_platform.json"
    if path.is_file():
        data = json.loads(path.read_text())
        return (
            int(data["core_clock_hz"]),
            int(data["uart"]["baud_divisor"]),
            int(data["uart"]["oversample"]),
        )
    from pybuild.config.project import load_project

    pm = load_project(REPO_ROOT).platform_map
    return (pm.core_clock_hz, pm.uart_baud_divisor, pm.uart_oversample)


_CORE_CLOCK_HZ, _UART_DIVISOR, _UART_OVERSAMPLE = _load_uart_timing()
_CLOCK_PERIOD_NS = 1_000_000_000 / _CORE_CLOCK_HZ
_CLOCK_PERIOD_PS = round(1_000_000_000_000 / _CORE_CLOCK_HZ)


CONTRACT = {
    "top": "ingrid_uart",
    "clock_hz": _CORE_CLOCK_HZ,
    "clock_mhz": _CORE_CLOCK_HZ / 1_000_000,
    "clock_period_ns": _CLOCK_PERIOD_NS,
    "clock_period_ps": _CLOCK_PERIOD_PS,
    "reset": "rst",
    "reset_active_high": True,
    "avmm_prefix": "s",
    "data_width": 64,
    "byte_lanes": 8,
    "read_latency_cycles": 0,
    "registers": {
        "DATA": 0x00,
        "STATUS": 0x08,
        "IRQ_ENABLE": 0x10,
        "IRQ_PENDING": 0x18,
        "IRQ_CLEAR": 0x20,
    },
    "status_bits": {
        "RX_READY": 0x01,
        "TX_SPACE": 0x02,
        "TX_IDLE": 0x04,
        "RX_OVERRUN": 0x08,
        "FRAME_ERROR": 0x10,
    },
    "irq_bits": {
        "RX_READY": 0x01,
        "RX_OVERRUN": 0x02,
        "FRAME_ERROR": 0x04,
    },
    "status_reset": 0x06,
    "divisor": _UART_DIVISOR,
    "oversample": _UART_OVERSAMPLE,
    "fifo_depth": 8,
    "format": "8n1",
    "bit_order": "lsb-first",
    "start_bit": 0,
    "stop_bit": 1,
    "idle_tx": 1,
    "tx_pin": "tx",
    "rx_pin": "rx",
    "irq_pin": "irq_uart",
}

# Additional fixed implementation details; these are pinned by explicit
# assertions rather than left as open assumptions.
ASSUMPTIONS = {
    "register_reset_values": (
        "STATUS resets to 0x06 (TX_SPACE|TX_IDLE); IRQ_ENABLE=0; "
        "IRQ_PENDING=0; DATA reads 0 when empty"
    ),
    "lane_semantics": (
        "only lane 0 (byteenable bit 0) participates in register reads and "
        "writes; other lanes read zero and writes with lane 0 disabled are "
        "ignored"
    ),
    "write_handshake": (
        "s_waitrequest is high while reset is asserted or while a DATA lane-0 "
        "write targets a full TX FIFO; the bundle is held until accepted"
    ),
    "read_handshake": (
        "reads never stall and complete on the acceptance edge with "
        "s_readdatavalid; data is valid for that edge"
    ),
    "baud_formula": (
        "16x RX oversampling; bit period = oversample * baud_divisor clocks; "
        "divisor is derived from PlatformMapConfig.core_clock_hz and bound at "
        "ingrid_uart_wrapper via ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR"
    ),
    "fifo_depth": 8,
    "tx_backpressure": "DATA writes waitrequest-stall only when the TX FIFO is full",
    "empty_rx_read": "reading DATA with the RX FIFO empty returns 0 and pops nothing",
    "overrun": "a byte received while the RX FIFO is full sets sticky RX_OVERRUN and is discarded",
    "frame_error": "a malformed stop bit sets sticky FRAME_ERROR and discards the byte",
    "irq": "active-high level |(IRQ_ENABLE & IRQ_PENDING); synchronous reset deasserts",
    "irq_clear": "IRQ_CLEAR clears only sticky error bits 1/2; new error wins over simultaneous clear",
    "reset_during_tx": "reset returns TX idle high, clears FIFOs and sticky errors, and clears IRQ_ENABLE",
}

UART_RTL_AVAILABLE = True


def bit_period_ps(
    divisor: int = CONTRACT["divisor"],
    clock_period_ps: int = CONTRACT["clock_period_ps"],
) -> int:
    """One 8N1 bit period in picoseconds from the 16x oversampling formula."""
    return CONTRACT["oversample"] * int(divisor) * int(clock_period_ps)


def bit_period_ns(
    divisor: int = CONTRACT["divisor"],
    clock_period_ns: float = CONTRACT["clock_period_ns"],
) -> float:
    """One 8N1 bit period from the 16x oversampling formula."""
    return CONTRACT["oversample"] * int(divisor) * float(clock_period_ns)


async def sample_tx_byte(
    dut,
    tx,
    byte: int,
    divisor: int = CONTRACT["divisor"],
    timeout_cycles: int = 8192,
):
    """Sample one framed byte on TX at ideal bit centers.

    Waits for the start bit (a low level at a rising clock edge), then
    samples the eight LSB-first data bits and the stop bit at bit centers.
    Returns nothing; raises AssertionError on a framing error.
    """
    period_ps = bit_period_ps(divisor)
    for _ in range(timeout_cycles):
        await RisingEdge(dut.clk)
        if int(tx.value) == CONTRACT["start_bit"]:
            break
    else:
        raise AssertionError("TX start bit was never observed")

    # The detection edge lies within one clock of the start-bit transition;
    # the first data bit center is 1.5 bit periods after that transition.
    await Timer((3 * period_ps) // 2, unit="ps")
    samples = [int(tx.value)]
    for _ in range(8):
        await Timer(period_ps, unit="ps")
        samples.append(int(tx.value))
    expected = [(byte >> i) & 1 for i in range(8)] + [CONTRACT["stop_bit"]]
    assert samples == expected, (
        f"TX framing for {byte:#04x}: sampled {samples}, expected {expected}"
    )


async def drive_rx_byte(
    dut,
    rx,
    byte: int,
    divisor: int = CONTRACT["divisor"],
    *,
    stop_bit: int = CONTRACT["stop_bit"],
    malformed_stop: bool = False,
) -> None:
    """Drive one 8N1 frame on RX at the configured baud rate.

    ``malformed_stop=True`` drives a low stop bit just past the receiver's
    stop-bit sample point and then returns the line high before the next bit
    boundary, so a frame error is recorded without forging a new start bit.
    """
    period_ps = bit_period_ps(divisor)
    data_bits = [(byte >> i) & 1 for i in range(8)]
    await FallingEdge(dut.clk)
    await Timer(1, unit="ns")
    rx.value = CONTRACT["start_bit"]
    await Timer(period_ps, unit="ps")
    for bit in data_bits:
        rx.value = bit
        await Timer(period_ps, unit="ps")
    rx.value = stop_bit
    if malformed_stop:
        # Stop sample is at the bit middle; release shortly after it.
        await Timer((3 * period_ps) // 4, unit="ps")
        rx.value = CONTRACT["idle_tx"]
        await Timer(period_ps // 4, unit="ps")
    else:
        await Timer(period_ps, unit="ps")
        rx.value = CONTRACT["idle_tx"] if stop_bit == CONTRACT["stop_bit"] else stop_bit
