"""Harness validation for the UART Aval-MM BFM (NOT UART coverage).

There is no UART RTL in this checkout, so the BFM cannot yet be pointed at a
UART slave.  This module validates the BFM's transaction discipline against
the repository's known-good portable Avalon slave, ``avalon_mm_fixture``
(``rtl/avalon_mm_fixture.sv``, ``docs/09-portable-avalon-verification.md``).

It is deliberately NOT wired into ``SimConfig``: it is run manually with the
project's existing runner using the ``--dut``/``--test-module`` pair::

    uv run python -m pybuild.sim.runner --root . --sim verilator \
        --dut avalon_mm_fixture --test-module test_uart_avmm_bfm_smoke

Clock is 25 ns (40 MHz), matching the current single-clock convention.  The
fixture's documented timing is: aligned access accepted with zero stalls;
``address[3:2] != 0`` adds 1..3 waitrequest edges; ``address[5:4]`` adds
0..3 read-latency edges; reset clears protocol state but not RAM contents.
"""

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from sim.test.uart_avmm_bfm import AvmmMaster


CLK_NS = 25  # 40 MHz


async def _bench(dut):
    m = AvmmMaster(dut, prefix="s", rst="reset", data_width=32)
    await m.start(CLK_NS)
    await m.assert_reset()
    return m


@cocotb.test()
async def bfm_reset_basic_write_and_read(dut):
    """BFM reset, zero-stall write and one-edge read latency on the fixture."""
    m = await _bench(dut)

    stalls = await m.write(0x00, 0xDEADBEEF)
    assert stalls == 0, f"aligned write stalled {stalls} edges, expected 0"

    data, latency, read_stalls = await m.read(0x00)
    assert read_stalls == 0, f"aligned read stalled {read_stalls} edges"
    assert data == 0xDEADBEEF, f"readback {data:#010x}, expected DEADBEEF"
    assert latency == 1, f"read latency {latency}, expected 1"


@cocotb.test()
async def bfm_holds_request_through_waitrequest(dut):
    """BFM holds the whole request bundle across 1 and 2 stall edges."""
    m = await _bench(dut)

    for address, expected_stalls, value in (
        (0x04, 1, 0x11223344),
        (0x08, 2, 0xAABBCCDD),
    ):
        stalls = await m.write(address, value)
        assert stalls == expected_stalls, (
            f"write {address:#x}: {stalls} stalls, expected {expected_stalls}"
        )
        data, _, read_stalls = await m.read(address)
        assert read_stalls == expected_stalls, (
            f"read {address:#x}: {read_stalls} stalls, expected {expected_stalls}"
        )
        assert data == value, f"readback {data:#010x}, expected {value:#010x}"


@cocotb.test()
async def bfm_respects_byteenable_lanes(dut):
    """BFM drives byteenable; the fixture updates only selected lanes."""
    m = await _bench(dut)

    await m.write(0x00, 0x00000000)  # known starting word (RAM is not reset)
    await m.write(0x00, 0xAABBCCDD, byteenable=0b0101)
    data, _, _ = await m.read(0x00)
    assert data == 0x00BB00DD, f"partial write readback {data:#010x}, expected 00BB00DD"


@cocotb.test()
async def bfm_samples_documented_read_latency(dut):
    """BFM samples readdata on the readdatavalid edge, not a fixed latency."""
    m = await _bench(dut)

    for address, expected_latency, value in (
        (0x10, 2, 0x11111111),
        (0x20, 3, 0x22222222),
        (0x30, 4, 0x33333333),
    ):
        await m.write(address, value)
        data, latency, _ = await m.read(address)
        assert data == value, f"{address:#x}: read {data:#010x}, expected {value:#010x}"
        assert latency == expected_latency, (
            f"{address:#x}: latency {latency}, expected {expected_latency}"
        )


@cocotb.test()
async def bfm_reset_drops_protocol_state_but_keeps_ram(dut):
    """BFM's reset sequence matches the fixture's documented reset contract."""
    m = await _bench(dut)
    await m.write(0x00, 0x5A5A5A5A)

    m.rst.value = 1
    await Timer(1, unit="ns")
    for _ in range(2):
        await RisingEdge(m.clk)
        assert int(m.s_waitrequest.value) == 1, "waitrequest must be high in reset"
        assert int(m.s_readdatavalid.value) == 0, "no read response may appear in reset"
    await FallingEdge(m.clk)
    m.rst.value = 0
    await Timer(1, unit="ns")

    data, _, _ = await m.read(0x00)
    assert data == 0x5A5A5A5A, (
        f"RAM word changed across reset: {data:#010x}, expected 5A5A5A5A"
    )
