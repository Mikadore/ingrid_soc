"""Cocotb scaffold for a standalone Spade timer.

This is a scaffold only: ``src/timer.spade`` is an empty stub (no timer logic),
so this test is wired into the Spade suite but should not be reported as
passing until the timer is implemented.

DUT (stub exists; no timer logic implemented yet)::

    #[no_mangle(all)]
    entity ingrid_spade_timer(
        clk: clock,
        rst: bool,          // active-high synchronous reset
        compare: uint<64>,  // 64-bit compare value
        mtime: inv uint<64>,    // 64-bit free-running time counter
        irq_timer: inv bool,    // timer interrupt output
    )

The prompt names the time output "time"; this scaffold uses ``mtime`` to avoid
the Verilog ``time`` keyword in the generated port name. Confirm the final port
names when the entity is implemented.

Wiring (already in place for the scaffold):
- ``src/timer.spade`` is listed in ``build.py`` Spade sources and declared as a
  module in ``src/main.spade`` (Swim emits it into ``build/spade.sv``).
- ``build.py`` has the ``ingrid_spade_timer`` fileset and the
  ``("test_spade_timer", "ingrid_spade_timer")`` entry in ``SimConfig.spade_tests``.

Run as part of the Spade suite (existing flow):
    uv run ingrid test spade --sim verilator

Run only the timer test (filtered):
    uv run python -m pybuild.sim.runner --root . --sim verilator \
        --dut ingrid_spade_timer --test-module test_spade_timer

TODOs (keep small / confirm when implementing):
- TODO: confirm reset behavior when reset is asserted during counting.
- TODO: confirm irq_timer polarity/contract details beyond the cases below
  (this scaffold assumes irq_timer is asserted when mtime >= compare).
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


MAX_U64 = (1 << 64) - 1


async def step(dut, cycles: int = 1) -> None:
    """Advance one or more rising clock edges and sample away from the edge."""
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await Timer(1, unit="ns")


def start_clock(dut) -> None:
    """Start a 40 MHz clock accepted by both Verilator and Questa.

    Questa's 1 ns time precision cannot halve an odd 25 ns period, so the
    clock uses an explicit 13 ns high / 12 ns low phase (40 MHz on average).
    """
    cocotb.start_soon(Clock(dut.clk, 25, unit="ns", period_high=13).start())


def drive_defaults(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    dut.compare.value = MAX_U64


@cocotb.test()
async def timer_resets_and_counts_to_fifty(dut):
    """Reset clears time; counter reaches the 49->50 edge boundary."""
    drive_defaults(dut)
    start_clock(dut)  # 40 MHz

    # Active-high synchronous reset: hold it across edges, then release.
    await step(dut, 2)
    assert int(dut.mtime.value) == 0
    assert int(dut.irq_timer.value) == 0

    # Release reset away from a clock edge so the next sampled edge is clean.
    dut.rst.value = 0
    await Timer(1, unit="ns")

    # Walk to the 49th counted edge, then over the 49->50 boundary.
    await step(dut, 49)
    assert int(dut.mtime.value) == 49

    await step(dut, 1)
    assert int(dut.mtime.value) == 50


@cocotb.test()
async def timer_compare_controls_irq(dut):
    """Compare asserts/deasserts irq_timer and stays high when behind time."""
    drive_defaults(dut)
    start_clock(dut)  # 40 MHz

    # Reset to a known state before the compare scenario.
    dut.compare.value = 2
    await step(dut, 2)
    assert int(dut.mtime.value) == 0

    dut.rst.value = 0
    await Timer(1, unit="ns")

    # Advance to time==2: compare==2 should assert irq_timer at that point.
    await step(dut, 2)
    assert int(dut.mtime.value) == 2
    assert int(dut.irq_timer.value) == 1

    # Move compare above current time: irq_timer should deassert.
    # Sample after a delay (no clock edge) so this checks the compare change,
    # not a new count/compare equality at the next time value.
    dut.compare.value = 3
    await Timer(1, unit="ns")
    assert int(dut.mtime.value) == 2
    assert int(dut.irq_timer.value) == 0

    # Move compare below current time: irq_timer should remain asserted.
    dut.compare.value = 1
    await Timer(1, unit="ns")
    assert int(dut.mtime.value) == 2
    assert int(dut.irq_timer.value) == 1
