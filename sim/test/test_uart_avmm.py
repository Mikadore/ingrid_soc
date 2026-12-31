"""Cocotb suite for the final Avalon-MM UART peripheral (``src/uart.spade``).

The authoritative register/serial contract lives in
``sim/test/uart_contract.py`` (and ``docs/23-uart.md``): 64-bit byte-lane-0
DATA/STATUS/IRQ_ENABLE/IRQ_PENDING/IRQ_CLEAR registers on an 8-byte aligned
grid, depth-8 TX/RX FIFOs, fixed divisor 22 with 16x RX oversampling, and a
level interrupt ``|(IRQ_ENABLE & IRQ_PENDING)``.

All checks are black-box: transactions go through the Avalon-MM slave and
serial observations through the ``tx``/``rx``/``irq_uart`` pins.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from sim.test.uart_avmm_bfm import AvmmMaster
from sim.test.uart_contract import (
    ASSUMPTIONS,  # noqa: F401 -- kept visible for the reader
    CONTRACT,
    UART_RTL_AVAILABLE,
    bit_period_ps,
    drive_rx_byte,
    sample_tx_byte,
)

DATA = CONTRACT["registers"]["DATA"]
STATUS = CONTRACT["registers"]["STATUS"]
IRQ_ENABLE = CONTRACT["registers"]["IRQ_ENABLE"]
IRQ_PENDING = CONTRACT["registers"]["IRQ_PENDING"]
IRQ_CLEAR = CONTRACT["registers"]["IRQ_CLEAR"]

SB = CONTRACT["status_bits"]
IB = CONTRACT["irq_bits"]
DIVISOR = CONTRACT["divisor"]
CLK_PS = CONTRACT["clock_period_ps"]
BIT_PS = bit_period_ps()


async def _bench(dut, divisor: int = DIVISOR):
    dut.baud_divisor.value = divisor
    dut.rx.value = CONTRACT["idle_tx"]
    dut.clk.value = 0
    m = AvmmMaster(
        dut,
        prefix=CONTRACT["avmm_prefix"],
        clk="clk",
        rst=CONTRACT["reset"],
        data_width=CONTRACT["data_width"],
    )
    await m.start(period_ps=CLK_PS)
    await m.assert_reset()
    return m


def _pin(dut, name: str):
    return getattr(dut, name)


async def lane0_write(m, offset: int, value: int, *, timeout: int = 32) -> int:
    """Write a register through byte lane 0; return stalled-edge count."""
    return await m.write(offset, value, byteenable=0x01, timeout=timeout)


async def lane0_read_raw(m, offset: int, *, timeout: int = 32) -> tuple[int, int, int]:
    """Read through lane 0 and return ``(readdata, latency, stalled)``."""
    return await m.read(offset, byteenable=0x01, timeout=timeout)


async def lane0_read(m, offset: int) -> int:
    data, latency, stalled = await lane0_read_raw(m, offset)
    assert latency == CONTRACT["read_latency_cycles"], (
        f"read at {offset:#x} latency {latency}, expected same-edge response"
    )
    assert stalled == 0, f"read at {offset:#x} unexpectedly stalled {stalled} edges"
    assert data >> 8 == 0, f"upper lanes at {offset:#x} not zero: {data:#x}"
    return data & 0xFF


async def _wait_tx_idle(m, timeout_cycles: int = 8192) -> None:
    for _ in range(timeout_cycles):
        if await lane0_read(m, STATUS) & SB["TX_IDLE"]:
            return
    raise AssertionError("TX never became idle")


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def reset_and_idle_line(dut):
    """Reset returns documented register values, TX idle, and IRQ low."""
    m = await _bench(dut)
    tx = _pin(dut, CONTRACT["tx_pin"])
    irq = _pin(dut, CONTRACT["irq_pin"])
    assert int(tx.value) == CONTRACT["idle_tx"], "TX must idle high after reset"
    assert int(irq.value) == 0, "IRQ must be low after reset"
    assert await lane0_read(m, STATUS) == CONTRACT["status_reset"]
    assert await lane0_read(m, IRQ_ENABLE) == 0
    assert await lane0_read(m, IRQ_PENDING) == 0
    data, latency, stalled = await lane0_read_raw(m, DATA)
    assert (data, latency, stalled) == (0, 0, 0)
    assert await lane0_read(m, STATUS) == CONTRACT["status_reset"]


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def avalon_handshake_register_access_and_unsupported(dut):
    """Avalon handshake, R/W registers, lane gating, and reserved offsets."""
    m = await _bench(dut)

    # IRQ_ENABLE implements bits 0..2 only and is R/W via lane 0.
    await lane0_write(m, IRQ_ENABLE, 0xFF)
    assert await lane0_read(m, IRQ_ENABLE) == 0x07
    await m.write(IRQ_ENABLE, 0xFFFF_FFFF_FFFF_FFF5, byteenable=0xFF)
    assert await lane0_read(m, IRQ_ENABLE) == 0x05
    await m.write(IRQ_ENABLE, 0x00, byteenable=0xFE)  # lane 0 disabled
    assert await lane0_read(m, IRQ_ENABLE) == 0x05
    await lane0_write(m, IRQ_ENABLE, 0x00)
    assert await lane0_read(m, IRQ_ENABLE) == 0

    # STATUS and IRQ_PENDING are read-only.
    before = await lane0_read(m, STATUS)
    await lane0_write(m, STATUS, 0xFF)
    await lane0_write(m, IRQ_PENDING, 0x07)
    assert await lane0_read(m, STATUS) == before
    assert await lane0_read(m, IRQ_PENDING) == 0

    # Unsupported register offsets ignore writes and read zero.
    await lane0_write(m, 0x28, 0xFF)
    await lane0_write(m, 0x38, 0xFF)
    assert await lane0_read(m, 0x28) == 0
    assert await lane0_read(m, 0x38) == 0

    # DATA reads are lane-0 only; wider reads expose zero in upper lanes.
    data, latency, stalled = await m.read(DATA, byteenable=0xFF)
    assert (data, latency, stalled) == (0, 0, 0)

    # A DATA write with lane 0 disabled must not enqueue a byte.
    tx = _pin(dut, CONTRACT["tx_pin"])
    await m.write(DATA, 0x41, byteenable=0x02)
    for _ in range(10):
        await RisingEdge(dut.clk)
        assert int(tx.value) == CONTRACT["idle_tx"]
    assert await lane0_read(m, STATUS) == CONTRACT["status_reset"]


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def transmit_framing_and_idle_status(dut):
    """A DATA lane-0 write appears on TX as 8N1 LSB-first; status tracks it."""
    m = await _bench(dut)
    tx = _pin(dut, CONTRACT["tx_pin"])

    # Full-width write with the low byte in lane 0 still enqueues that byte.
    await m.write(DATA, 0x1234_5678_9ABC_DEA5, byteenable=0xFF)
    await sample_tx_byte(dut, tx, 0xA5, DIVISOR)

    # After the frame the serializer and FIFO are both empty.
    await Timer((6 * BIT_PS) // 10, unit="ps")
    status = await lane0_read(m, STATUS)
    assert status & SB["TX_IDLE"] and status & SB["TX_SPACE"]
    assert status & (SB["RX_OVERRUN"] | SB["FRAME_ERROR"]) == 0

    # A second byte with both polarities reversed verifies bit order again.
    await lane0_write(m, DATA, 0x5A)
    await sample_tx_byte(dut, tx, 0x5A, DIVISOR)
    await Timer((6 * BIT_PS) // 10, unit="ps")
    assert await lane0_read(m, STATUS) & SB["TX_IDLE"]


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def tx_fifo_ordering_backpressure_and_reset(dut):
    """Depth-8 TX FIFO orders bytes, stalls when full, and resets cleanly."""
    m = await _bench(dut)
    tx = _pin(dut, CONTRACT["tx_pin"])
    expected = [0x10 + index for index in range(10)]

    received: list[int] = []

    async def collect() -> None:
        for value in expected:
            await sample_tx_byte(dut, tx, value, DIVISOR)
            received.append(value)

    sampler = cocotb.start_soon(collect())

    # First byte starts transmitting; the next eight fill the FIFO.
    stalled = await lane0_write(m, DATA, expected[0])
    assert stalled == 0
    for value in expected[1:9]:
        stalled = await lane0_write(m, DATA, value)
        assert stalled == 0, "write stalled before the FIFO was full"

    status = await lane0_read(m, STATUS)
    assert not (status & SB["TX_SPACE"]), f"TX_SPACE must clear when full: {status:#x}"
    assert not (status & SB["TX_IDLE"]), "TX_IDLE must clear while transmitting"

    # The tenth byte must see waitrequest until one byte drains.
    before = await lane0_read(m, STATUS)
    assert not (before & SB["TX_SPACE"])
    stalled = await lane0_write(m, DATA, expected[9], timeout=8192)
    assert stalled > 100, f"expected TX backpressure stall, got {stalled} edges"

    await sampler
    assert received == expected

    await _wait_tx_idle(m)
    assert await lane0_read(m, STATUS) & SB["TX_SPACE"]

    # Reset during an active transfer returns TX idle and drops queued data.
    # The all-zero byte keeps TX low through the start and data bits.
    await lane0_write(m, DATA, 0x00)
    for _ in range(64):
        await RisingEdge(dut.clk)
        if int(tx.value) == CONTRACT["start_bit"]:
            break
    else:
        raise AssertionError("TX start bit never observed before reset")
    await Timer(2 * BIT_PS, unit="ps")
    assert int(tx.value) == CONTRACT["start_bit"]
    await m.assert_reset()
    assert int(tx.value) == CONTRACT["idle_tx"], "TX must return idle on reset"
    assert await lane0_read(m, STATUS) == CONTRACT["status_reset"]
    # No stale frame may emerge after reset.
    for _ in range(32):
        await RisingEdge(dut.clk)
        assert int(tx.value) == CONTRACT["idle_tx"]


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def receive_fifo_empty_reads_and_overrun(dut):
    """RX FIFO ordering, empty reads, lane gating, overrun with discard."""
    m = await _bench(dut)
    rx = _pin(dut, CONTRACT["rx_pin"])

    # Empty DATA read returns zero and pops nothing.
    assert await lane0_read(m, DATA) == 0
    assert await lane0_read(m, STATUS) == CONTRACT["status_reset"]

    # One received byte is readable once; a second read sees empty.
    await drive_rx_byte(dut, rx, 0xC3, DIVISOR)
    status = await lane0_read(m, STATUS)
    assert status & SB["RX_READY"], f"RX_READY not set: {status:#x}"
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_READY"]
    assert await lane0_read(m, DATA) == 0xC3
    assert not (await lane0_read(m, STATUS) & SB["RX_READY"])
    assert await lane0_read(m, IRQ_PENDING) == 0
    assert await lane0_read(m, DATA) == 0

    # A read with lane 0 disabled returns zero and does not pop the byte.
    await drive_rx_byte(dut, rx, 0x5A, DIVISOR)
    data, latency, stalled = await m.read(DATA, byteenable=0x02)
    assert (data, latency, stalled) == (0, 0, 0)
    assert await lane0_read(m, STATUS) & SB["RX_READY"]
    assert await lane0_read(m, DATA) == 0x5A
    assert not (await lane0_read(m, STATUS) & SB["RX_READY"])

    # Fill the depth-8 RX FIFO and confirm no overrun until the ninth byte.
    values = [0x80 + index for index in range(8)]
    for value in values:
        await drive_rx_byte(dut, rx, value, DIVISOR)
    status = await lane0_read(m, STATUS)
    assert status & SB["RX_READY"]
    assert not (status & SB["RX_OVERRUN"])
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_READY"]

    # The ninth byte is discarded and sets sticky RX_OVERRUN.
    await drive_rx_byte(dut, rx, 0xEE, DIVISOR)
    status = await lane0_read(m, STATUS)
    assert status & SB["RX_OVERRUN"], f"RX_OVERRUN not set: {status:#x}"
    assert await lane0_read(m, IRQ_PENDING) == (
        IB["RX_READY"] | IB["RX_OVERRUN"]
    )
    for value in values:
        assert await lane0_read(m, DATA) == value
    assert not (await lane0_read(m, STATUS) & SB["RX_READY"])
    assert await lane0_read(m, DATA) == 0
    # Overrun is sticky across draining and ignores IRQ_CLEAR bit 0.
    assert await lane0_read(m, STATUS) & SB["RX_OVERRUN"]
    await lane0_write(m, IRQ_CLEAR, IB["RX_READY"])
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_OVERRUN"]
    assert await lane0_read(m, STATUS) & SB["RX_OVERRUN"]
    await lane0_write(m, IRQ_CLEAR, IB["RX_OVERRUN"])
    assert await lane0_read(m, IRQ_PENDING) == 0
    assert not (await lane0_read(m, STATUS) & SB["RX_OVERRUN"])


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def interrupt_enable_pending_and_clear(dut):
    """IRQ level = |(enable & pending) for RX, overrun, and frame error."""
    m = await _bench(dut)
    rx = _pin(dut, CONTRACT["rx_pin"])
    irq = _pin(dut, CONTRACT["irq_pin"])
    assert int(irq.value) == 0

    # RX-not-empty: pending is visible when masked, IRQ asserts when enabled,
    # IRQ_CLEAR bit 0 cannot clear the FIFO-level condition, pop clears it.
    await lane0_write(m, IRQ_ENABLE, IB["RX_READY"])
    await drive_rx_byte(dut, rx, 0x7E, DIVISOR)
    assert int(irq.value) == 1
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_READY"]
    await lane0_write(m, IRQ_CLEAR, IB["RX_READY"])
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_READY"]
    assert int(irq.value) == 1
    await lane0_write(m, IRQ_ENABLE, 0)
    await Timer(CLK_PS, unit="ps")
    assert int(irq.value) == 0, "mask must deassert IRQ"
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_READY"]
    await lane0_write(m, IRQ_ENABLE, IB["RX_READY"])
    await Timer(CLK_PS, unit="ps")
    assert int(irq.value) == 1
    assert await lane0_read(m, DATA) == 0x7E
    await Timer(CLK_PS, unit="ps")
    assert int(irq.value) == 0
    assert await lane0_read(m, IRQ_PENDING) == 0

    # Overrun: enable bit 1 only; IRQ follows the sticky overrun condition.
    await lane0_write(m, IRQ_ENABLE, IB["RX_OVERRUN"])
    for index in range(9):
        await drive_rx_byte(dut, rx, 0x20 + index, DIVISOR)
    assert int(irq.value) == 1
    assert await lane0_read(m, IRQ_PENDING) == (
        IB["RX_READY"] | IB["RX_OVERRUN"]
    )
    await lane0_write(m, IRQ_CLEAR, IB["FRAME_ERROR"])
    assert await lane0_read(m, IRQ_PENDING) & IB["RX_OVERRUN"]
    assert int(irq.value) == 1
    await lane0_write(m, IRQ_CLEAR, IB["RX_OVERRUN"])
    await Timer(CLK_PS, unit="ps")
    assert int(irq.value) == 0, "cleared overrun must deassert masked IRQ"
    assert await lane0_read(m, IRQ_PENDING) == IB["RX_READY"]
    for _ in range(8):
        await lane0_read(m, DATA)
    assert await lane0_read(m, IRQ_PENDING) == 0

    # Frame error: malformed stop bit sets status/pending and discards byte.
    await lane0_write(m, IRQ_ENABLE, IB["FRAME_ERROR"])
    await drive_rx_byte(
        dut, rx, 0x55, DIVISOR, stop_bit=CONTRACT["start_bit"], malformed_stop=True
    )
    status = await lane0_read(m, STATUS)
    assert status & SB["FRAME_ERROR"], f"FRAME_ERROR not set: {status:#x}"
    assert not (status & SB["RX_READY"]), "malformed byte must be discarded"
    assert await lane0_read(m, IRQ_PENDING) == IB["FRAME_ERROR"]
    assert int(irq.value) == 1
    await lane0_write(m, IRQ_CLEAR, IB["RX_OVERRUN"])
    assert await lane0_read(m, IRQ_PENDING) == IB["FRAME_ERROR"]
    await lane0_write(m, IRQ_CLEAR, IB["FRAME_ERROR"])
    await Timer(CLK_PS, unit="ps")
    assert int(irq.value) == 0
    assert await lane0_read(m, IRQ_PENDING) == 0
    assert not (await lane0_read(m, STATUS) & SB["FRAME_ERROR"])

    # Receiver recovers after the malformed frame and accepts a valid byte.
    await drive_rx_byte(dut, rx, 0x66, DIVISOR)
    assert await lane0_read(m, DATA) == 0x66

    # Reset clears IRQ_ENABLE and sticky errors.
    await lane0_write(m, IRQ_ENABLE, 0x07)
    for index in range(9):
        await drive_rx_byte(dut, rx, 0x30 + index, DIVISOR)
    await drive_rx_byte(
        dut, rx, 0xAA, DIVISOR, stop_bit=CONTRACT["start_bit"], malformed_stop=True
    )
    status = await lane0_read(m, STATUS)
    assert status & (SB["RX_OVERRUN"] | SB["FRAME_ERROR"])
    await m.assert_reset()
    assert int(irq.value) == 0
    assert await lane0_read(m, IRQ_ENABLE) == 0
    assert await lane0_read(m, IRQ_PENDING) == 0
    assert await lane0_read(m, STATUS) == CONTRACT["status_reset"]


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def parameterized_baud_divisor(dut):
    """UART adapts TX/RX framing to the ``baud_divisor`` input and clamps 0 -> 1."""
    alt_divisor = 10
    m = await _bench(dut, divisor=alt_divisor)
    tx = _pin(dut, CONTRACT["tx_pin"])
    rx = _pin(dut, CONTRACT["rx_pin"])

    # Verify TX and RX at the alternate divisor.
    tx_task = cocotb.start_soon(sample_tx_byte(dut, tx, 0x3C, alt_divisor))
    await lane0_write(m, DATA, 0x3C)
    await tx_task
    await _wait_tx_idle(m)

    await drive_rx_byte(dut, rx, 0x96, alt_divisor)
    assert await lane0_read(m, DATA) == 0x96

    # Defensive clamp: divisor 0 behaves as divisor 1 rather than wedging.
    dut.baud_divisor.value = 0
    await m.assert_reset()
    tx_task = cocotb.start_soon(sample_tx_byte(dut, tx, 0xA1, 1))
    await lane0_write(m, DATA, 0xA1)
    await tx_task
    await _wait_tx_idle(m)


@cocotb.test(skip=not UART_RTL_AVAILABLE)
async def byte_address_bits_decode_same_register_grid_word(dut):
    """The UART register decode uses the shared 8-byte register-grid mask:
    byte-address bits [2:0] select no extra register within a word.
    """
    m = await _bench(dut)
    await lane0_write(m, IRQ_ENABLE + 3, 0x05)
    assert await lane0_read(m, IRQ_ENABLE + 5) == 0x05
    assert await lane0_read(m, STATUS + 7) == CONTRACT["status_reset"]
    await lane0_write(m, IRQ_ENABLE + 6, 0)
    assert await lane0_read(m, IRQ_ENABLE) == 0
    await lane0_write(m, 0x2F, 0xFF)
    assert await lane0_read(m, 0x28) == 0
