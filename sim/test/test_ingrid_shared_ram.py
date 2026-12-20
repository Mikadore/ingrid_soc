"""Avalon-MM arbitration and shared-memory tests for ingrid_shared_ram."""

import cocotb
from cocotb.triggers import Timer


def read(address):
    return {"address": address, "read": 1}


def write(address, data, lanes):
    return {"address": address, "write": 1, "writedata": data, "byteenable": lanes}


async def cycle(dut, *, core=None, hps=None, rst=0, core_rst=0):
    """Drive both hosts and sample bus values at the next acceptance edge."""
    dut.clk.value = 0
    dut.rst.value = rst
    dut.core_rst.value = core_rst
    for side, command in (("core", core), ("hps", hps)):
        for name in ("address", "read", "write", "writedata", "byteenable"):
            signal = getattr(dut, f"{side}_{name}")
            default = (1 << len(signal)) - 1 if name == "byteenable" else 0
            signal.value = 0 if command is None else command.get(name, default)

    await Timer(5, unit="ns")

    def status(side):
        stalled = bool(getattr(dut, f"{side}_waitrequest").value)
        valid = bool(getattr(dut, f"{side}_readdatavalid").value)
        return stalled, int(getattr(dut, f"{side}_readdata").value) if valid else None

    sampled = status("core"), status("hps")
    dut.clk.value = 1
    await Timer(5, unit="ns")
    return sampled


@cocotb.test()
async def test_hps_write_stalls_fetch_and_returns_updated_word(dut):
    await cycle(dut, rst=1)
    await cycle(dut, core=write(0, 0x12345678, 0xFF))
    fetch = read(0)
    assert await cycle(dut, core=fetch, hps=write(4, 0x89ABCDEF, 0xF)) == (
        (True, None), (False, None)
    )
    assert await cycle(dut, core=fetch) == ((False, None), (False, None))
    assert await cycle(dut) == ((False, 0x89ABCDEF12345678), (False, None))
    assert await cycle(dut) == ((False, None), (False, None))


@cocotb.test()
async def test_hps_wins_same_word_writes_until_core_can_retry(dut):
    await cycle(dut, rst=1)
    await cycle(dut, core=write(0, 0, 0xFF))
    store = write(0, 0xAB, 0x01)
    for data in (0x12345678, 0x9ABCDEF0):
        # Writes to disjoint lanes still conflict at RAM-word granularity.
        assert await cycle(dut, core=store, hps=write(4, data, 0xF)) == (
            (True, None), (False, None)
        )

    # The core write may proceed on this edge alongside a different word.
    assert await cycle(dut, core=store, hps=write(8, 0x5A, 0xF)) == (
        (False, None), (False, None)
    )
    # Both ports can read the same word concurrently.
    await cycle(dut, core=read(0), hps=read(0))
    assert await cycle(dut, hps=read(8)) == (
        (False, 0x9ABCDEF0000000AB), (False, 0xAB)
    )
    assert await cycle(dut) == ((False, None), (False, 0x5A))


@cocotb.test()
async def test_hps_read_waits_for_same_word_core_write(dut):
    await cycle(dut, rst=1)
    get = read(4)
    assert await cycle(dut, core=write(0, 0x1357246800000000, 0xFF), hps=get) == (
        (False, None), (True, None)
    )
    assert await cycle(dut, hps=get) == ((False, None), (False, None))
    assert await cycle(dut) == ((False, None), (False, 0x13572468))


@cocotb.test()
async def test_hps_can_load_during_core_reset(dut):
    assert await cycle(dut, rst=1) == ((True, None), (True, None))
    await cycle(dut, hps=write(0, 0x1234, 0xF), core_rst=1)
    assert await cycle(
        dut, core=write(0, 0xFFFFFFFFFFFFFFFF, 0xFF),
        hps=write(4, 0x5678, 0xF), core_rst=1
    ) == ((True, None), (False, None))
    await cycle(dut, core=read(0))
    assert await cycle(dut) == ((False, 0x0000567800001234), (False, None))
