"""Reusable Avalon-MM master BFM for the (not-yet-existing) UART bench.

This module deliberately implements **only** the project's published
Avalon-MM single-beat rules.  No UART register map, baud divisor, FIFO
geometry, serial-pin polarity or interrupt policy is encoded here, because
none of those are defined by the current RTL or documentation (see
``sim/uart/README.md``).

Rules implemented here, with sources:

* one command at a time, single beat, ``read`` and ``write`` mutually
  exclusive (simultaneous assertion is an unsupported input condition in
  ``rtl/ingrid/ingrid_dpram_avalon.sv``);
* a command is accepted on the rising edge where ``read``/``write`` is high
  and ``waitrequest`` is low at that edge;
* address, controls, ``writedata`` and ``byteenable`` are held unchanged on
  every stalled edge (``docs/09-portable-avalon-verification.md``,
  ``rtl/avalon_mm_fixture.sv``);
* ``readdatavalid`` is a one-edge pulse that carries ``readdata``; latency
  may be zero (the acceptance edge itself) or later;
* reset is synchronous and active-high, clears pending transactions and
  responses, and no command is accepted while it is asserted.

The slave signal prefix, reset signal name and data width are parameters:
the repository uses ``s_*`` in ``rtl/avalon_mm_fixture.sv``, bare names in
``rtl/ingrid/ingrid_dpram_avalon.sv`` and ``avm_*`` in the Spade core.  A UART
top must declare its choice before the BFM can be used against it.
"""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer


class AvmmMaster:
    """Single-beat Avalon-MM master driver/sampler.

    Parameters
    ----------
    dut:
        cocotb handle of the top containing the Avalon slave.
    prefix:
        Slave signal prefix (``s_`` for ``avalon_mm_fixture``; ``""`` for the
        bare-name ``ingrid_dpram_avalon`` interface).
    clk, rst:
        Names of the clock and synchronous active-high reset signals.
    data_width:
        Width of ``writedata``/``readdata``; used only to compute the
        all-lanes ``byteenable`` default.
    """

    def __init__(
        self,
        dut,
        *,
        prefix: str = "s",
        clk: str = "clk",
        rst: str = "reset",
        data_width: int = 64,
    ) -> None:
        self.dut = dut
        self.clk = getattr(dut, clk)
        self.rst = getattr(dut, rst)
        self.s_address = getattr(dut, f"{prefix}_address")
        self.s_read = getattr(dut, f"{prefix}_read")
        self.s_write = getattr(dut, f"{prefix}_write")
        self.s_writedata = getattr(dut, f"{prefix}_writedata")
        self.s_byteenable = getattr(dut, f"{prefix}_byteenable")
        self.s_waitrequest = getattr(dut, f"{prefix}_waitrequest")
        self.s_readdata = getattr(dut, f"{prefix}_readdata")
        self.s_readdatavalid = getattr(dut, f"{prefix}_readdatavalid")
        self.data_width = data_width
        self.all_lanes = (1 << (data_width // 8)) - 1

    async def start(
        self,
        period_ns: int | float = 25,
        *,
        period_ps: int | None = None,
    ) -> None:
        """Start the clock and drive the command bundle to its idle state.

        Accepts either an exact integer ``period_ps`` (preferred for non-integer
        nanosecond periods such as 65 MHz / 15385 ps) or ``period_ns``.
        """
        if period_ps is not None:
            high = period_ps // 2 if period_ps % 2 == 0 else period_ps // 2 + 1
            cocotb.start_soon(
                Clock(self.clk, period_ps, unit="ps", period_high=high).start()
            )
        elif isinstance(period_ns, int):
            # A 25 ns (40 MHz) period is not evenly divisible at Questa's 1 ns
            # time precision, so give an explicit 13 ns high phase (12 ns low).
            # Both simulators then see the same 40 MHz average clock.
            high = period_ns // 2 if period_ns % 2 == 0 else period_ns // 2 + 1
            cocotb.start_soon(
                Clock(self.clk, period_ns, unit="ns", period_high=high).start()
            )
        else:
            ps = round(period_ns * 1000)
            high = ps // 2 if ps % 2 == 0 else ps // 2 + 1
            cocotb.start_soon(
                Clock(self.clk, ps, unit="ps", period_high=high).start()
            )
        await self._idle()

    async def _idle(self) -> None:
        self.s_read.value = 0
        self.s_write.value = 0
        self.s_address.value = 0
        self.s_writedata.value = 0
        self.s_byteenable.value = 0
        await Timer(1, unit="ns")

    async def assert_reset(self, edges: int = 2) -> None:
        """Apply synchronous active-high reset and release it off-edge."""
        await self._idle()
        self.rst.value = 1
        await Timer(1, unit="ns")
        for _ in range(edges):
            await RisingEdge(self.clk)
            await Timer(1, unit="ns")
        await FallingEdge(self.clk)
        self.rst.value = 0
        await Timer(1, unit="ns")

    def _lanes(self, byteenable: int | None) -> int:
        return self.all_lanes if byteenable is None else int(byteenable)

    async def write(
        self,
        address: int,
        data: int,
        byteenable: int | None = None,
        *,
        timeout: int = 32,
    ) -> int:
        """Write one beat; return the number of waitrequest-stalled edges.

        The request bundle is asserted between edges and checked on every
        rising edge until acceptance, including every stalled edge.
        """
        addr, value, be = int(address), int(data), self._lanes(byteenable)
        await FallingEdge(self.clk)
        self.s_address.value = addr
        self.s_writedata.value = value
        self.s_byteenable.value = be
        self.s_read.value = 0
        self.s_write.value = 1
        await Timer(1, unit="ns")

        expected = (addr, value, be)
        stalled = 0
        for _ in range(timeout):
            await RisingEdge(self.clk)
            observed = (
                int(self.s_address.value),
                int(self.s_writedata.value),
                int(self.s_byteenable.value),
            )
            assert observed == expected, (
                f"write request bundle changed before acceptance: {observed} != {expected}"
            )
            assert int(self.s_read.value) == 0 and int(self.s_write.value) == 1, (
                "write request controls changed before acceptance"
            )
            if int(self.s_waitrequest.value) == 0:
                break
            stalled += 1
        else:
            raise AssertionError(f"write at {addr:#x} was never accepted")

        await FallingEdge(self.clk)
        self.s_write.value = 0
        await Timer(1, unit="ns")
        return stalled

    async def read(
        self,
        address: int,
        byteenable: int | None = None,
        *,
        timeout: int = 32,
    ) -> tuple[int, int, int]:
        """Read one beat; return ``(readdata, latency, stalled_edges)``.

        ``latency`` counts rising edges from the acceptance edge to the
        ``readdatavalid`` edge (0 means the acceptance edge itself).  Both
        the acceptance edge and later edges are sampled for the response.
        """
        addr, be = int(address), self._lanes(byteenable)
        await FallingEdge(self.clk)
        self.s_address.value = addr
        self.s_byteenable.value = be
        self.s_writedata.value = 0
        self.s_read.value = 1
        self.s_write.value = 0
        await Timer(1, unit="ns")

        expected = (addr, be)
        stalled = 0
        accepted = False
        for _ in range(timeout):
            await RisingEdge(self.clk)
            observed = (int(self.s_address.value), int(self.s_byteenable.value))
            assert observed == expected, (
                f"read request bundle changed before acceptance: {observed} != {expected}"
            )
            assert int(self.s_write.value) == 0 and int(self.s_read.value) == 1, (
                "read request controls changed before acceptance"
            )
            if int(self.s_waitrequest.value) == 0:
                accepted = True
                if int(self.s_readdatavalid.value):
                    data = int(self.s_readdata.value)
                    await FallingEdge(self.clk)
                    self.s_read.value = 0
                    await Timer(1, unit="ns")
                    return data, 0, stalled
                break
            stalled += 1
        if not accepted:
            raise AssertionError(f"read at {addr:#x} was never accepted")

        await FallingEdge(self.clk)
        self.s_read.value = 0
        await Timer(1, unit="ns")

        for latency in range(1, timeout):
            await RisingEdge(self.clk)
            if int(self.s_readdatavalid.value):
                return int(self.s_readdata.value), latency, stalled
        raise AssertionError(f"read response at {addr:#x} timed out")
