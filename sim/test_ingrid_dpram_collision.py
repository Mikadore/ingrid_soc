"""ingrid_dpram same-word cross-port write collision (expected failure).

The RAM contract makes a simultaneous same-word access with a write on
either port an UNSUPPORTED INPUT CONDITION when both ports are enabled
(including disjoint byte writes): the result is undefined, and the RAM's
simulation-only boundary check must flag it with the INGRID_DPRAM_COLLISION
message (src/rtl/ingrid/ingrid_dpram.sv).  Nothing about the resulting data
may be treated as defined, so this test asserts nothing about the memory
contents after the collision.

This module is deliberately NOT part of the smoke suite: the boundary check
stops Verilator's simulation and Questa logs the error, so the Ninja graph
runs it as a separate explicit expected-failure edge
(``build/test/ingrid_dpram-<sim>-xfail.stamp``; docs/11-dpram.md).  That edge
only stamps when the run failed *and* the log names the boundary condition --
an unexpectedly passing run fails the edge.
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


@cocotb.test()
async def test_cross_port_same_word_write_collision_is_flagged(dut):
    """Trigger the unsupported condition; the boundary check must flag it.

    Outcome per simulator:
      - Verilator: the plain procedural $error is fatal -- the simulation
        stops at the colliding edge, so this cocotb test never completes and
        the run exits nonzero.
      - Questa (4-state): the $error is logged and the simulation continues,
        so this test fails explicitly below; nothing about the collision
        result is asserted because the contract leaves it undefined.
    """
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start())

    # Initialize the target word through port A first, like every other
    # checked access (2-state/4-state agreement).
    d = dut
    d.a_en.value = 1
    d.a_addr.value = 0
    d.a_wen.value = 1
    d.a_wdata.value = 0x0123456789ABCDEF
    d.a_byte_en.value = 0xFF
    d.b_en.value = 0
    d.b_addr.value = 0
    d.b_wen.value = 0
    d.b_wdata.value = 0
    d.b_byte_en.value = 0
    await Timer(1, unit="ns")
    await RisingEdge(d.clk)
    await Timer(1, unit="ns")

    # The unsupported condition: both ports enabled on the same word, port A
    # writing (a disjoint-byte write would be equally unsupported).
    d.a_en.value = 1
    d.a_addr.value = 0
    d.a_wen.value = 1
    d.a_wdata.value = 0xFFFFFFFFFFFFFFFF
    d.a_byte_en.value = 0xFF
    d.b_en.value = 1
    d.b_addr.value = 0
    d.b_wen.value = 0
    await Timer(1, unit="ns")
    await RisingEdge(d.clk)
    await Timer(1, unit="ns")

    # Reached only under a simulator where the $error did not stop the run
    # (Questa): fail explicitly so the expected-failure edge stays
    # meaningful on every simulator.  The boundary check's message is in the
    # simulation log.
    raise AssertionError(
        "cross-port same-word write collision was driven; the "
        "INGRID_DPRAM_COLLISION boundary check must have flagged it in the "
        "sim log (the collision result is undefined by contract)"
    )
