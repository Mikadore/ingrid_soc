"""Cocotb bench for the GHRD on-chip RAM Platform Designer IP.

Exercises the *actual vendor IP* the saved Platform Designer system uses for
the shared HPS/shell memory (`onchip_memory2_0`, altera_avalon_onchip_memory2
128 KiB dual-port 64-bit M10K, single clock, one-cycle reads, OLD_DATA) --
in contrast to sim/test/test_ingrid_dpram.py, which drives the portable
inferred reference RAM.  The DUT is the simulation wrapper
``sim/ip/ghrd_onchip_ram_sim.sv`` around the generated synthesis module
(``ninja platform-generate`` output); the vendor model instantiates
``altsyncram`` and only Questa can elaborate it (precompiled altera_mf_ver
library), so this suite is Questa-only and stays out of the smoke aliases.

Every access is a full port transaction: the driver settles the port inputs
one delay before the rising edge (simulator-safe sampling; no dependence on
event ordering), crosses the edge, then samples after settling.  All checked
locations are initialized through the ports first, so the results do not
depend on the (uninitialized) power-up contents.

The configured contract checked here:
  - a write commits at a rising edge where the port is selected and `write`
    is high; nothing commits without chipselect or without write;
  - a read presented in cycle N (address + chipselect settled before the
    edge) returns its data after that edge -- the configured one-cycle
    synchronous read -- and the data is *registered*: it still shows the
    previous word between settling the new address and the next edge;
  - readdata holds while the address (and even chipselect) is held;
  - byte enables mask individual 8-bit lanes on writes; unselected lanes
    are preserved;
  - both ports share one memory: values written through s1 are visible
    through s2 and vice versa.

Mixed-port behavior covered: simultaneous same-word reads (always
defined) and concurrent access to different words.  NOT covered --
deliberately not asserted -- is any same-edge cross-port access to the
same word with a write on either port.  The IP configures mixed-port
read-during-write as OLD_DATA, but the altera_mf behavioral model
resolves that same-timestep read/write race by internal event ordering
(observed new-data), so no simulator value is a contract here; a
same-edge write-write is undefined for M10K dual-port memory as well
(docs/11-dpram.md collision rule).  Same-port read-during-write is also
left out of the bench.  If a mixed-port same-word read-during-write
value ever matters to the platform, verify it on hardware, not through
this model.
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

BE_ALL = 0xFF


def _int(value):
    """int(LogicArray) that maps X/Z to None (4-state safety)."""
    try:
        return int(value)
    except ValueError:
        return None


class Ram:
    """Flat-port driver; every transaction is one settled clock edge."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = Clock(dut.clk, 10, unit="ns")
        cocotb.start_soon(self.clk.start())

    @staticmethod
    def _sig(port, name):
        return f"{port}_{name}"

    def drive(self, *, p1_en=0, p1_addr=0, p1_wen=0, p1_wdata=0, p1_be=BE_ALL,
              p2_en=0, p2_addr=0, p2_wen=0, p2_wdata=0, p2_be=BE_ALL):
        d = self.dut
        d.s1_chipselect.value = bool(p1_en)
        d.s1_address.value = p1_addr
        d.s1_write.value = bool(p1_wen)
        d.s1_writedata.value = p1_wdata
        d.s1_byteenable.value = p1_be
        d.s2_chipselect.value = bool(p2_en)
        d.s2_address.value = p2_addr
        d.s2_write.value = bool(p2_wen)
        d.s2_writedata.value = p2_wdata
        d.s2_byteenable.value = p2_be

    async def cycle(self, **kw):
        """Drive one cycle, cross the rising edge, return (s1_rdata, s2_rdata)
        settled after the edge (post-edge values, no race)."""
        self.drive(**kw)
        await Timer(1, unit="ns")       # settle inputs before the edge
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")       # settle registered outputs
        return (_int(self.dut.s1_readdata.value), _int(self.dut.s2_readdata.value))

    async def idle(self, cycles=1):
        """Cross ``cycles`` edges with both ports deselected."""
        for _ in range(cycles):
            await self.cycle()

    async def write(self, port, addr, data, be=BE_ALL):
        """One full write transaction through ``port`` ('s1' or 's2')."""
        kw = {f"p{port[-1]}_en": 1, f"p{port[-1]}_addr": addr,
              f"p{port[-1]}_wen": 1, f"p{port[-1]}_wdata": data,
              f"p{port[-1]}_be": be}
        await self.cycle(**kw)

    async def read(self, port, addr):
        """One read transaction; returns the post-edge read data."""
        n = port[-1]
        kw = {f"p{n}_en": 1, f"p{n}_addr": addr, f"p{n}_wen": 0}
        await self.cycle(**kw)
        return _int(getattr(self.dut, f"{port}_readdata").value)


def _lane(byte_index):
    return byte_index * 8


@cocotb.test()
async def test_s1_write_read_and_byte_enables(dut):
    """Port s1: full-word write/read, no-write cases, byte-enable lanes."""
    ram = Ram(dut)
    W = 0x10

    word = 0xA1B2C3D4E5F60718
    await ram.write("s1", W, word)
    rdata = await ram.read("s1", W)
    assert rdata == word, f"s1 full-word readback: {rdata:#x} != {word:#x}"

    # A write without chipselect must not commit.
    blocked = 0xDEADBEEFCAFEF00D
    await ram.cycle(p1_en=0, p1_addr=W, p1_wen=1, p1_wdata=blocked)
    rdata = await ram.read("s1", W)
    assert rdata == word, "s1: write without chipselect must not commit"

    # A selected cycle with write low must not commit either.
    await ram.cycle(p1_en=1, p1_addr=W, p1_wen=0, p1_wdata=blocked)
    rdata = await ram.read("s1", W)
    assert rdata == word, "s1: cycle without write must not commit"

    # Partial byte write preserves the untouched lanes: overwrite lane 2.
    lane_data = word & ~(0xFF << _lane(2))
    lane_data |= 0x5A << _lane(2)
    await ram.write("s1", W, 0x5A << _lane(2), be=1 << 2)
    rdata = await ram.read("s1", W)
    assert rdata == lane_data, f"s1 lane-2 write: {rdata:#x} != {lane_data:#x}"

    # Two disjoint lanes at once (0 and 6).
    two_lanes = lane_data & ~((0xFF << _lane(0)) | (0xFF << _lane(6)))
    two_lanes |= (0x7E << _lane(0)) | (0xC3 << _lane(6))
    await ram.write("s1", W, (0x7E << _lane(0)) | (0xC3 << _lane(6)),
                    be=(1 << 0) | (1 << 6))
    rdata = await ram.read("s1", W)
    assert rdata == two_lanes, f"s1 lanes 0+6 write: {rdata:#x} != {two_lanes:#x}"


@cocotb.test()
async def test_s2_write_read_and_byte_enables(dut):
    """Port s2 has the identical contract: full-word and byte writes."""
    ram = Ram(dut)
    W = 0x11

    word = 0x0F1E2D3C4B5A6978
    await ram.write("s2", W, word)
    rdata = await ram.read("s2", W)
    assert rdata == word, f"s2 full-word readback: {rdata:#x} != {word:#x}"

    # Byte-enable preservation on s2: overwrite lanes 1 and 7.
    expect = (word & ~((0xFF << _lane(1)) | (0xFF << _lane(7)))) \
        | (0x96 << _lane(1)) | (0x69 << _lane(7))
    await ram.write("s2", W, (0x96 << _lane(1)) | (0x69 << _lane(7)),
                    be=(1 << 1) | (1 << 7))
    rdata = await ram.read("s2", W)
    assert rdata == expect, f"s2 lanes 1+7 write: {rdata:#x} != {expect:#x}"

    # A write without chipselect must not commit on s2 either.
    await ram.cycle(p2_en=0, p2_addr=W, p2_wen=1, p2_wdata=0xFFFFFFFFFFFFFFFF)
    rdata = await ram.read("s2", W)
    assert rdata == expect, "s2: write without chipselect must not commit"


@cocotb.test()
async def test_read_latency_and_hold(dut):
    """The configured one-cycle synchronous read and registered output.

    An enabled read presented in cycle N returns its data after the edge
    that ends cycle N.  Between settling a new address and the next edge
    the output still shows the previous word (no combinational read
    path), and the output holds while the address -- even with the port
    deselected -- is held.
    """
    ram = Ram(dut)
    WA, WB = 0x20, 0x21
    wa, wb = 0x1111111111111111, 0x2222222222222222
    assert wa != wb
    await ram.write("s1", WA, wa)
    await ram.write("s1", WB, wb)

    # Present the WA read; data appears after the edge.
    rdata = await ram.read("s1", WA)
    assert rdata == wa, f"s1 read after edge: {rdata:#x} != {wa:#x}"

    # Registered output: settling a new address must NOT update the data
    # before the next rising edge.
    ram.drive(p1_en=1, p1_addr=WB, p1_wen=0)
    await Timer(1, unit="ns")
    pre = _int(dut.s1_readdata.value)
    assert pre == wa, f"pre-edge readdata must still hold the old word: {pre:#x}"
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")
    post = _int(dut.s1_readdata.value)
    assert post == wb, f"s1 read of WB after edge: {post:#x} != {wb:#x}"

    # Data holds while the address is held, even with the port deselected.
    for _ in range(3):
        await ram.cycle(p1_en=0, p1_addr=WB)
    assert _int(dut.s1_readdata.value) == wb, \
        f"s1 must hold while deselected: {dut.s1_readdata.value}"


@cocotb.test()
async def test_both_ports_read_same_word(dut):
    """Simultaneous same-word reads on both ports are allowed and agree."""
    ram = Ram(dut)
    W = 0x30
    word = 0x00F1F2F3F4F5F6F7

    await ram.write("s2", W, word)
    r1, r2 = await ram.cycle(p1_en=1, p1_addr=W, p2_en=1, p2_addr=W)
    assert r1 == word, f"s1 same-word read: {r1:#x} != {word:#x}"
    assert r2 == word, f"s2 same-word read: {r2:#x} != {word:#x}"


@cocotb.test()
async def test_cross_port_visibility_and_byte_enables(dut):
    """One shared memory: writes through one port are visible through the
    other, including partial byte writes."""
    ram = Ram(dut)
    base = 0x40

    # s1 writes, s2 reads back -- the GHRD HPS-load / shell-read pattern.
    word = 0x0C0FFEE00C0FFEE1
    await ram.write("s1", base, word)
    assert await ram.read("s2", base) == word, "s2 must see the s1 write"

    # s2 byte-enable write, s1 readback shows the preserved lanes.
    expect = (word & ~((0xFF << _lane(3)) | (0xFF << _lane(5)))) \
        | (0x77 << _lane(3)) | (0x99 << _lane(5))
    await ram.write("s2", base, (0x77 << _lane(3)) | (0x99 << _lane(5)),
                    be=(1 << 3) | (1 << 5))
    assert await ram.read("s1", base) == expect, \
        f"s1 readback of s2 partial write: {_int(dut.s1_readdata.value):#x}"

    # Converse direction: s2 stores, s1 reads back.
    results = [0x0BADF00D_0BADF00D, 0x1234_56789ABCDEF0]
    for i, data in enumerate(results):
        await ram.write("s2", base + 0x10 + i, data)
    for i, data in enumerate(results):
        assert await ram.read("s1", base + 0x10 + i) == data, \
            f"s1 readback of s2-stored word {i}"


@cocotb.test()
async def test_independent_concurrent_access(dut):
    """Both ports active on different words in the same cycle: reads while
    the other writes, and concurrent writes, in both directions."""
    ram = Ram(dut)
    WA, WB = 0x50, 0x51
    pa, pb = 0x0A0A0A0A0A0A0A0A, 0x0B0B0B0B0B0B0B0B
    await ram.write("s1", WA, pa)
    await ram.write("s2", WB, pb)

    # s1 writes while s2 reads a different word.
    new_a = 0x5A5A5A5A5A5A5A5A
    _, r2 = await ram.cycle(p1_en=1, p1_addr=WA, p1_wen=1, p1_wdata=new_a,
                            p2_en=1, p2_addr=WB)
    assert r2 == pb, f"s2 read during s1 write: {r2:#x} != {pb:#x}"
    assert await ram.read("s1", WA) == new_a

    # s2 writes while s1 reads a different word.
    new_b = 0xB6B6B6B6B6B6B6B6
    r1, _ = await ram.cycle(p2_en=1, p2_addr=WB, p2_wen=1, p2_wdata=new_b,
                            p1_en=1, p1_addr=WA)
    assert r1 == new_a, f"s1 read during s2 write: {r1:#x} != {new_a:#x}"
    assert await ram.read("s2", WB) == new_b

    # Concurrent writes to different words, then read both back.
    wa2, wb2 = 0x7777777777777777, 0x8888888888888888
    await ram.cycle(p1_en=1, p1_addr=WA, p1_wen=1, p1_wdata=wa2,
                    p2_en=1, p2_addr=WB, p2_wen=1, p2_wdata=wb2)
    assert await ram.read("s1", WA) == wa2
    assert await ram.read("s2", WB) == wb2

    # Concurrent reads of each other's words.
    r1, r2 = await ram.cycle(p1_en=1, p1_addr=WB, p2_en=1, p2_addr=WA)
    assert r1 == wb2 and r2 == wa2


@cocotb.test()
async def test_cross_port_write_read_visibility(dut):
    """A cross-port write commits and the other port sees it afterwards.

    This checks only the defined sequencing (write at edge N, read after
    edge N): the same-edge cross-port read-during-write value is NOT
    asserted here -- the IP configures OLD_DATA, but the behavioral model
    resolves that same-timestep race by internal event ordering (see the
    module docstring and docs/11-dpram.md)."""
    ram = Ram(dut)
    W = 0x60
    old, new = 0x1234567890ABCDEF, 0xFEDCBA9876543210

    await ram.write("s2", W, old)
    # s1 must still see the old contents before s2's write commits.
    assert await ram.read("s1", W) == old, "s1 must see the pre-write value"
    # s2 writes W; s1 reads the same word in a later cycle and must see
    # the committed value.
    await ram.write("s2", W, new)
    assert await ram.read("s1", W) == new, "write must commit after the edge"
