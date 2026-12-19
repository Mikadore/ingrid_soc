"""Cocotb testbench for the hand-written avmm_wait_slave mock.

COMPLEMENTARY (not Altera IP): exercises waitrequest/backpressure and
variable read latency behaviours that the selected real on-chip-memory IP
did not exhibit in the generated bridge topology. The real-IP verification
is in test_avmm_ocm.py.
"""
from __future__ import annotations

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, ReadOnly, RisingEdge
from cocotb.utils import get_sim_time

from cocotbext.avalon.avalon_mm import AvalonMMBus, AvalonMMMasterBFM


async def init(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.reset.value = 1
    dut.s_address.value = 0
    dut.s_writedata.value = 0
    dut.s_write.value = 0
    dut.s_read.value = 0
    dut.s_byteenable.value = 0xF
    await ClockCycles(dut.clk, 5)
    dut.reset.value = 0
    await ClockCycles(dut.clk, 2)


def make_master(dut) -> AvalonMMMasterBFM:
    bus = AvalonMMBus.from_prefix(dut, "s")
    return AvalonMMMasterBFM(bus, dut.clk)


@cocotb.test()
async def test_basic_write_read(dut):
    await init(dut)
    mst = make_master(dut)

    # addresses chosen so ws=0, rlat=0 (bits [5:2] == 0)
    for addr, val in [(0x000, 0x11223344), (0x080, 0xDEADBEEF), (0x100, 0)]:
        await mst.write(addr, val, timeout_cycles=200)
        got = await mst.read(addr, timeout_cycles=200)
        assert got == val, f"@0x{addr:x} got 0x{got:08x} expected 0x{val:08x}"


@cocotb.test()
async def test_byteenable(dut):
    await init(dut)
    mst = make_master(dut)
    addr = 0x080  # ws=0 rlat=0
    await mst.write(addr, 0xAABBCCDD, byteenable=0xF, timeout_cycles=200)
    await mst.write(addr, 0x00000011, byteenable=0x1, timeout_cycles=200)
    got = await mst.read(addr, timeout_cycles=200)
    assert got == 0xAABBCC11, f"byteenable failed: 0x{got:08x}"


@cocotb.test()
async def test_waitrequest_backpressure(dut):
    """Addresses with non-zero ws bits [3:2] force wait states before accept."""
    await init(dut)
    mst = make_master(dut)

    saw_wait = 0

    async def monitor():
        nonlocal saw_wait
        for _ in range(500):
            await RisingEdge(dut.clk)
            await ReadOnly()
            try:
                if int(dut.s_waitrequest.value):
                    saw_wait += 1
            except Exception:
                pass

    mon = cocotb.start_soon(monitor())

    # ws field is addr[3:2]: values 0..3. Use several addresses that exercise it.
    # 0x004 -> ws=1, 0x008 -> ws=2, 0x00C -> ws=3, 0x014 -> ws=1 etc.
    addrs = [0x004, 0x008, 0x00C, 0x014, 0x018, 0x01C]
    for i, a in enumerate(addrs):
        await mst.write(a, 0x5000 + i, timeout_cycles=500)

    for i, a in enumerate(addrs):
        got = await mst.read(a, timeout_cycles=500)
        assert got == 0x5000 + i, f"@0x{a:x} got 0x{got:08x}"

    await ClockCycles(dut.clk, 5)
    mon.cancel()

    assert saw_wait >= 6, f"expected waitrequest assertions from wait-stated accesses, saw {saw_wait}"


@cocotb.test()
async def test_variable_read_latency(dut):
    """Read latency depends on addr[5:4] (0..3 cycles) per the mock's contract."""
    await init(dut)
    mst = make_master(dut)

    # pick addresses with ws=0 (bits [3:2]=0) and varying rlat=addr[5:4]
    cases = [
        (0x000, 0),  # rlat 0
        (0x010, 1),  # rlat 1
        (0x020, 2),  # rlat 2
        (0x030, 3),  # rlat 3
    ]
    for addr, _ in cases:
        await mst.write(addr, 0xA000 + addr, timeout_cycles=200)

    latencies = []
    for addr, expected_rlat in cases:
        # issue read and measure cycles from command accept to readdatavalid
        # We align to a clock edge, then start.
        await RisingEdge(dut.clk)
        # Drive read manually through BFM? Easier: use read() but measure around it.
        t0 = get_sim_time("ns")
        # Count cycles by sampling readdatavalid around the BFM read.
        # Simpler: do it at signal level.
        # Launch monitor then perform read.
        done = {"v": False, "lat": None}

        async def measure():
            # wait for read to be asserted
            await RisingEdge(dut.clk)
            # detect acceptance (read asserted and waitrequest low)
            for _ in range(50):
                await ReadOnly()
                try:
                    r = int(dut.s_read.value)
                    wr = int(dut.s_waitrequest.value)
                except Exception:
                    r, wr = 0, 1
                if r == 1 and wr == 0:
                    # accepted this cycle; now count until readdatavalid
                    lat = 0
                    while True:
                        await RisingEdge(dut.clk)
                        await ReadOnly()
                        try:
                            rv = int(dut.s_readdatavalid.value)
                        except Exception:
                            rv = 0
                        if rv == 1:
                            done["lat"] = lat
                            return
                        lat += 1
                        if lat > 20:
                            return
                await RisingEdge(dut.clk)

        mon = cocotb.start_soon(measure())
        got = await mst.read(addr, timeout_cycles=200)
        assert got == 0xA000 + addr
        await ClockCycles(dut.clk, 2)
        mon.cancel()
        assert done["lat"] is not None, f"did not observe readdatavalid for addr 0x{addr:x}"
        latencies.append((addr, expected_rlat, done["lat"]))
        dut._log.info("addr=0x%03x expected_rlat=%d observed_cycles=%d", addr, expected_rlat, done["lat"])

    # variable latency: not all the same
    observed = [x[2] for x in latencies]
    assert len(set(observed)) >= 2, f"read latency did not vary: {latencies}"
    # and it should be monotonic/non-decreasing with configured rlat (same acceptance)
    for (_, er, obs), (_, er2, obs2) in zip(latencies, latencies[1:]):
        assert obs2 >= obs, f"latency not monotonic: {latencies}"


@cocotb.test()
async def test_reset_behavior(dut):
    """During reset waitrequest/readdatavalid idle; after reset transactions work."""
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.reset.value = 1
    dut.s_address.value = 0
    dut.s_writedata.value = 0
    dut.s_write.value = 0
    dut.s_read.value = 0
    dut.s_byteenable.value = 0xF
    await ClockCycles(dut.clk, 4)
    # While in reset, outputs should be idle
    assert int(dut.s_readdatavalid.value) == 0
    assert int(dut.s_waitrequest.value) == 0

    dut.reset.value = 0
    await ClockCycles(dut.clk, 3)
    mst = make_master(dut)
    await mst.write(0x040, 0x55AA55AA, timeout_cycles=100)
    got = await mst.read(0x040, timeout_cycles=100)
    assert got == 0x55AA55AA
