"""Cocotb suite for the standalone Avalon-MM UART peripheral.

The register/serial contract is confirmed in ``sim/uart/README.md`` and
encoded in ``sim/test/uart_contract.py``. ``src/uart.spade`` implements the
single-clock depth-1 UART and is wired as the ``ingrid_uart`` Spade test DUT;
``UART_RTL_AVAILABLE`` is True so the seven active checks run (one ordering
check remains skipped because there is no FIFO). The Rust ``rust-console``
payload and boot-slice integration are covered separately by
``test_ingrid_boot_slice_rust.py``.

All observable checks use the Avalon slave and the serial pins; no internal
RTL signals are inspected.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import RisingEdge, Timer

from sim.test.uart_avmm_bfm import AvmmMaster
from sim.test.uart_contract import (
    ASSUMPTIONS,  # noqa: F401 -- kept visible for the reader
    CONTRACT,
    UART_RTL_AVAILABLE,
    bit_period_ns,
    drive_rx_byte,
    sample_tx_byte,
)


async def _bench(dut):
    # Drive the serial RX pin to its idle level before releasing reset so
    # four-state simulators (Questa) do not inject X into the synchronizer.
    rx = _pin(dut, CONTRACT["rx_pin"])
    rx.value = CONTRACT["idle_tx"]
    m = AvmmMaster(
        dut,
        prefix=CONTRACT["avmm_prefix"],
        clk="clk",
        rst=CONTRACT["reset"],
        data_width=CONTRACT["data_width"],
    )
    await m.start(CONTRACT["clock_period_ns"])
    await m.assert_reset()
    return m


def _pin(dut, name: str):
    return getattr(dut, name)


async def reg_write(m, offset: int, value: int) -> None:
    """Write one byte register: lane `offset` carries the byte value."""
    await m.write(offset, (value & 0xFF) << (8 * offset), byteenable=1 << offset)


async def reg_read(m, offset: int) -> int:
    """Read one byte register from its byte lane."""
    data, _, _ = await m.read(offset, byteenable=1 << offset)
    return (data >> (8 * offset)) & 0xFF


async def _program_divisor(m, divisor: int) -> None:
    """Set the baud divisor through the DLAB alias (assumed formula)."""
    await reg_write(m, CONTRACT["LCR"], CONTRACT["DLAB_BIT"] | CONTRACT["format_8n1"])
    await reg_write(m, CONTRACT["DLL"], divisor & 0xFF)
    await reg_write(m, CONTRACT["DLH"], (divisor >> 8) & 0xFF)
    await reg_write(m, CONTRACT["LCR"], CONTRACT["format_8n1"])


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def reset_and_idle_line(dut):
    """Reset returns every register to its reset value and TX to idle."""
    m = await _bench(dut)
    tx = _pin(dut, CONTRACT["tx_pin"])
    assert int(tx.value) == CONTRACT["idle_tx"], "TX must idle high after reset"

    lsr = await reg_read(m, CONTRACT["LSR"])
    assert lsr & CONTRACT["LSR_THRE"], f"THRE must be set when empty, LSR={lsr:#04x}"
    assert not (lsr & CONTRACT["LSR_DR"]), f"DR must be clear after reset, LSR={lsr:#04x}"
    for offset in (CONTRACT["IER"], CONTRACT["LCR"]):
        assert await reg_read(m, offset) == 0, f"reset value at {offset:#x} is not zero"


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def register_access_including_unsupported(dut):
    """Writable registers hold their values; undefined lanes are ignored."""
    m = await _bench(dut)

    await reg_write(m, CONTRACT["IER"], 0x81)
    assert await reg_read(m, CONTRACT["IER"]) == 0x81
    await reg_write(m, CONTRACT["LCR"], CONTRACT["format_8n1"])
    assert await reg_read(m, CONTRACT["LCR"]) == CONTRACT["format_8n1"]

    divisor = ASSUMPTIONS["divisor_example"]
    await _program_divisor(m, divisor)
    await reg_write(m, CONTRACT["LCR"], CONTRACT["DLAB_BIT"] | CONTRACT["format_8n1"])
    assert await reg_read(m, CONTRACT["DLL"]) == divisor & 0xFF
    assert await reg_read(m, CONTRACT["DLH"]) == (divisor >> 8) & 0xFF
    await reg_write(m, CONTRACT["LCR"], CONTRACT["format_8n1"])

    # Undocumented window: write ignored, read returns zero (explicit
    # assumption, not an invented part of the confirmed contract).
    await m.write(0x08, 0xFF << (8 * 0), byteenable=1 << 0)
    data, _, _ = await m.read(0x08, byteenable=1 << 0)
    assert data == 0, f"unsupported address read {data:#x}, expected 0"


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def transmit_framing(dut):
    """A THR byte appears on TX as start, LSB-first data and stop bits."""
    m = await _bench(dut)
    tx = _pin(dut, CONTRACT["tx_pin"])
    divisor = ASSUMPTIONS["divisor_example"]
    await _program_divisor(m, divisor)

    byte = 0xA5  # alternating bits exercise both data polarities
    await reg_write(m, CONTRACT["THR"], byte)
    await sample_tx_byte(dut, tx, byte, divisor)


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def receive_sampling_and_readback(dut):
    """A framed byte on RX sets DR and is readable through the RBR alias."""
    m = await _bench(dut)
    rx = _pin(dut, CONTRACT["rx_pin"])
    divisor = ASSUMPTIONS["divisor_example"]
    await _program_divisor(m, divisor)

    byte = 0xC3
    await drive_rx_byte(dut, rx, byte, divisor)
    for _ in range(16 * divisor * 16):
        await RisingEdge(dut.clk)
        if await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_DR"]:
            break
    else:
        raise AssertionError("DR never set after a complete RX frame")
    assert await reg_read(m, CONTRACT["RBR"]) == byte
    assert not (await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_DR"]), (
        "DR must clear after reading RBR"
    )


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def status_empty_full_and_ready(dut):
    """THRE and DR track the observable empty/full conditions."""
    m = await _bench(dut)
    tx, rx = _pin(dut, CONTRACT["tx_pin"]), _pin(dut, CONTRACT["rx_pin"])
    divisor = ASSUMPTIONS["divisor_example"]
    await _program_divisor(m, divisor)

    assert await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_THRE"]
    await reg_write(m, CONTRACT["THR"], 0x5A)
    assert not (await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_THRE"]), (
        "THRE must clear while the byte is being transmitted"
    )
    # Wait one full frame (10 bits) past the current edge.
    await Timer(10 * bit_period_ns(divisor) + CONTRACT["clock_period_ns"], unit="ns")
    assert await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_THRE"]

    await drive_rx_byte(dut, rx, 0x3C, divisor)
    await Timer(11 * bit_period_ns(divisor), unit="ns")
    assert await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_DR"]
    await reg_read(m, CONTRACT["RBR"])
    assert not (await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_DR"])


@cocotb.test(skip=True)  # depth-1 contract has no FIFO ordering to check
async def fifo_ordering_and_boundaries(dut):
    """N/A under the confirmed depth-1 contract; enable only if FIFOs exist."""


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def interrupt_assertion_and_clear(dut):
    """The RX interrupt asserts while pending and clears on the RBR read."""
    m = await _bench(dut)
    rx = _pin(dut, CONTRACT["rx_pin"])
    irq = _pin(dut, ASSUMPTIONS["irq_pin"])
    divisor = ASSUMPTIONS["divisor_example"]
    await _program_divisor(m, divisor)
    await reg_write(m, CONTRACT["IER"], 0x01)

    assert int(irq.value) == 0, "IRQ must be clear with no pending RX data"
    await drive_rx_byte(dut, rx, 0x7E, divisor)
    for _ in range(16 * divisor * 16):
        await RisingEdge(dut.clk)
        if int(irq.value):
            break
    else:
        raise AssertionError("UART IRQ never asserted for a received byte")
    await reg_read(m, CONTRACT["RBR"])
    await Timer(CONTRACT["clock_period_ns"], unit="ns")
    assert int(irq.value) == 0, "reading RBR must clear the RX interrupt"


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def back_to_back_and_reset_during_transfer(dut):
    """Back-to-back THR writes and reset during an active transfer."""
    m = await _bench(dut)
    tx = _pin(dut, CONTRACT["tx_pin"])
    divisor = ASSUMPTIONS["divisor_example"]
    await _program_divisor(m, divisor)

    await reg_write(m, CONTRACT["THR"], 0x11)
    await reg_write(m, CONTRACT["THR"], 0x22)  # assumed ignored while busy
    await sample_tx_byte(dut, tx, 0x11, divisor)
    await Timer(10 * bit_period_ns(divisor), unit="ns")
    assert await reg_read(m, CONTRACT["LSR"]) & CONTRACT["LSR_THRE"]

    await reg_write(m, CONTRACT["THR"], 0x33)
    await Timer(bit_period_ns(divisor), unit="ns")
    await m.assert_reset()
    assert int(tx.value) == CONTRACT["idle_tx"], "TX must return to idle on reset"
    lsr = await reg_read(m, CONTRACT["LSR"])
    assert lsr == CONTRACT["LSR_THRE"], f"LSR after reset {lsr:#04x}"
