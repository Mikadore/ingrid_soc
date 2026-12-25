"""Confirmed UART contract + explicit assumptions for the cocotb suite.

The contract shape was confirmed by the user; see ``sim/uart/README.md`` for
the proposal and its provenance.  The UART RTL is still being brought up in
``src/uart.spade``; the assumptions below follow the RTL decisions made so
far (8-entry TX FIFO, fixed divisor 22, byte-lane-0 THR writes).  No item
here is a claim about implemented behavior.

``CONTRACT`` holds the confirmed choices.  ``ASSUMPTIONS`` holds the details
the proposal left to be stated; each is a deliberate test choice that must be
checked against the RTL when it lands.  Nothing is silently implied.
"""

from __future__ import annotations

from cocotb.triggers import RisingEdge, Timer
from cocotb.utils import get_sim_time


CONTRACT = {
    # Top / clock / reset (confirmed proposal).
    "top": "ingrid_uart",
    "clock_mhz": 40,
    "clock_period_ns": 25,
    "reset": "rst",
    "reset_active_high": True,
    # Avalon slave signal names and width (confirmed proposal).
    "avmm_prefix": "s",
    "data_width": 64,
    "byte_lanes": 8,
    "read_latency_cycles": (0, 1),
    "simultaneous_read_write": "unsupported",
    # Registers (confirmed 16550-style layout).
    "THR": 0x00,  # write
    "RBR": 0x00,  # read
    "DLL": 0x00,  # DLAB = 1
    "IER": 0x01,
    "DLH": 0x01,  # DLAB = 1
    "FCR": 0x02,  # write
    "LCR": 0x03,
    "LSR": 0x05,
    "DLAB_BIT": 0x80,
    # Status bits and serial format (confirmed proposal).
    "LSR_DR": 0x01,
    "LSR_THRE": 0x20,
    "format_8n1": 0x03,
    "bit_order": "lsb-first",
    "start_bit": 0,
    "stop_bit": 1,
    "idle_tx": 1,
    # Serial pin names.
    "tx_pin": "tx",
    "rx_pin": "rx",
}

# Details not fixed by the confirmed proposal.  Every one of these must be
# verified against the UART RTL before the gated tests are enabled.
ASSUMPTIONS = {
    "register_reset_values": "all registers reset to 0x00; LSR resets to 0x20 (THRE set, DR clear)",
    "unsupported_access": "write ignored, read returns 0 for addresses >= 0x08 or byteenable outside the single selected lane",
    "baud_formula": "16x oversampling; one baud tick per `divisor` clock cycles; bit period = 16 * divisor clock cycles",
    "divisor_example": 22,  # current RTL reset value: 40 MHz / (16 * 22) = ~113636 baud
    "fifo_depth": 8,  # TX FIFO depth in src/uart.spade
    "back_to_back_write": "THR byte writes are queued in the 8-entry TX FIFO while space remains; s_waitrequest holds the write when the FIFO is full",
    "thr_write_lane": "THR is byte lane 0 at local address 0x00; a core SB store drives s_byteenable == 0x01 and s_writedata[7:0]",
    "write_handshake": "s_waitrequest is high in the s_write request cycle; the held byte is sampled on the next edge when s_waitrequest is low",
    "irq_pin": "irq_uart",
    "irq_level": "active high, level, asserted while the enabled RX condition is pending",
    "irq_clear": "reading RBR clears the RX interrupt",
    "irq_to_core": "feeds irq_external",
    "reset_during_tx": "TX returns to the idle level and LSR returns to its reset value",
}

UART_RTL_AVAILABLE = False  # flip to True once the UART RTL is wired into a fileset


def bit_period_ns(divisor: int, clock_period_ns: int = 25) -> float:
    """Bit time from the assumed 16x oversampling formula."""
    return 16 * int(divisor) * float(clock_period_ns)


async def sample_at(ns: float) -> None:
    """Wait until an absolute simulation time (nanoseconds)."""
    now = float(get_sim_time(units="ns"))
    if ns > now:
        await Timer(ns - now, unit="ns")


async def sample_tx_byte(dut, tx, byte: int, divisor: int, timeout_cycles: int = 4096):
    """Sample a framed byte on the TX pin at ideal bit centers.

    Returns nothing; raises on a framing error.  The start bit is detected
    at a rising clock edge, then centers are computed from the baud divisor,
    so no fixed wall-clock delay is assumed.
    """
    period = bit_period_ns(divisor)
    for _ in range(timeout_cycles):
        await RisingEdge(dut.clk)
        if int(tx.value) == CONTRACT["start_bit"]:
            break
    else:
        raise AssertionError("TX start bit was never observed")

    t_start = float(get_sim_time(units="ns"))
    samples = []
    # 8 data bits, LSB first, then the stop bit.
    for index in range(9):
        await sample_at(t_start + (index + 0.5) * period)
        samples.append(int(tx.value))
    expected = [(byte >> i) & 1 for i in range(8)] + [CONTRACT["stop_bit"]]
    assert samples == expected, (
        f"TX framing for {byte:#04x}: sampled {samples}, expected {expected}"
    )


async def drive_rx_byte(dut, rx, byte: int, divisor: int) -> None:
    """Drive one 8N1 frame on the RX pin at the configured baud.

    Transitions are placed on falling clock edges with a small offset so the
    UART samples each bit at a stable level.
    """
    period = bit_period_ns(divisor)
    bits = [CONTRACT["start_bit"]] + [(byte >> i) & 1 for i in range(8)] + [CONTRACT["stop_bit"]]
    from cocotb.triggers import FallingEdge

    await FallingEdge(dut.clk)
    await Timer(1, unit="ns")
    for bit in bits:
        rx.value = bit
        await Timer(period, unit="ns")
    rx.value = CONTRACT["idle_tx"]
