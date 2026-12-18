"""Smoke test: AXI4 memory slave with backpressure and variable R latency.

Writes bursts, reads them back at various lengths/addresses, and checks that
the DUT applies backpressure (W ready low at least once mid-flow) and that
read latency varies with address.
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, FallingEdge
from cocotb.utils import get_sim_time

import random

from cocotbext.axi import AxiBus, AxiMaster

random.seed(1234)


def words_to_bytes(words: list[int]) -> bytes:
    return b"".join(w.to_bytes(4, "little") for w in words)


def resp_words(resp) -> list[int]:
    data = resp.data
    assert len(data) % 4 == 0
    return [int.from_bytes(data[i:i+4], "little") for i in range(0, len(data), 4)]


@cocotb.test()
async def test_axi_mem_rw(dut):
    clk = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clk.start())

    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)

    axi = AxiMaster(AxiBus.from_prefix(dut, "s_axi"), dut.clk,
                    dut.rst_n, reset_active_level=False)

    # --- write bursts of various lengths ---
    n_beats = 8
    data = [random.randrange(2**32) for _ in range(n_beats)]
    await axi.write(0x000, words_to_bytes(data))
    await axi.write(0x100, words_to_bytes([0xA55A5A5A] * 4))
    await axi.write(0x3F0, words_to_bytes(data[:4]))  # near end of 4 KiB space

    # --- read back single words and bursts ---
    for addr, ref in ((0x000, data[0]), (0x004, data[1]),
                      (0x100, 0xA55A5A5A), (0x3F0, data[0])):
        val = resp_words(await axi.read(addr, 4))[0]
        assert val == ref, f"readback @{addr:#x}: {val:#x} != {ref:#x}"

    burst = resp_words(await axi.read(0x000, 4 * n_beats))
    for i, ref in enumerate(data):
        assert burst[i] == ref, f"burst[{i}] @{0x000+4*i:#x}: {burst[i]:#x} != {ref:#x}"

    burst = resp_words(await axi.read(0x100, 16))
    assert all(x == 0xA55A5A5A for x in burst), "burst readback @0x100 mismatch"

    dut._log.info("AXI4 memory smoke test PASSED")


@cocotb.test()
async def test_axi_backpressure_and_latency(dut):
    """Observe the write-data channel for deasserted WREADY (backpressure)
    and verify RVALID latency varies between transactions."""
    clk = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clk.start())

    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)

    axi = AxiMaster(AxiBus.from_prefix(dut, "s_axi"), dut.clk,
                    dut.rst_n, reset_active_level=False)

    # Monitor W backpressure during a burst write
    wready_low_cycles = 0
    stop = False

    async def count_wready_low():
        nonlocal wready_low_cycles
        while not stop:
            await RisingEdge(dut.clk)
            if int(dut.s_axi_wready.value) == 0:
                wready_low_cycles += 1

    mon = cocotb.start_soon(count_wready_low())
    await axi.write(0x020, words_to_bytes([random.randrange(2**32) for _ in range(8)]))
    stop = True
    await mon
    assert wready_low_cycles > 0, \
        "W backpressure never observed; DUT stall logic not exercised"

    # Measure latency of RVALID after AR handshake for different addresses,
    # by observing master-driven reads (the master owns the AR/R channels).
    latencies = []
    for addr in (0x000, 0x040, 0x080, 0x0C0, 0x100, 0x140, 0x180, 0x1C0):
        await axi.write(addr, words_to_bytes([0xBEEF0000 | addr]))

        async def measure():
            # cycle C: arvalid asserted (mid-cycle sample at falling edge)
            await RisingEdge(dut.s_axi_arvalid)
            await FallingEdge(dut.clk)
            while int(dut.s_axi_arready.value) == 0:
                await RisingEdge(dut.clk)
                await FallingEdge(dut.clk)
            # the next rising edge completes the AR handshake
            await RisingEdge(dut.clk)
            t0 = get_sim_time(unit="ns")
            await RisingEdge(dut.s_axi_rvalid)
            lat = get_sim_time(unit="ns") - t0
            dut._log.info("measure: AR handshake at %d, rvalid at +%d", t0, lat)
            return lat

        task = cocotb.start_soon(measure())
        # issue the read through the master so its ID bookkeeping stays happy
        resp_words(await axi.read(addr, 4))
        lat = await task
        assert lat is not None and lat < 200, f"bad latency @{addr:#x}: {lat}"
        latencies.append(lat)

    assert len(set(latencies)) > 1, \
        f"RVALID latency did not vary: {latencies}"

    dut._log.info("AXI4 backpressure/latency smoke test PASSED (latencies: %s)",
                  latencies)
