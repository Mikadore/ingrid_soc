"""ingrid_dpram functional tests (docs/11-dpram.md).

Direct port drivers on the byte-enabled true dual-port RAM.  Every access is
a full port transaction: the driver settles the port inputs one delay before
the rising edge (simulator-safe sampling; no dependence on event ordering),
crosses the edge, then samples the registered read data after settling.  All
checked locations are initialized through the ports first, so 2-state
(Verilator) and 4-state (Questa) simulators agree.

The RAM adds exactly one cycle of read latency: an enabled read presented in
cycle N appears on `*_rdata` during cycle N+1 and holds while the port is
disabled.

Groups:
  1. writes and synchronous reads on both ports, byte-enable preservation,
     no-write cases (wen without en, byte_en with wen but en low),
  2. same-port read-first behavior on that port's own write,
  3. both ports reading the same word simultaneously,
  4. independent simultaneous accesses to different words, including
     concurrent writes on A and B and write/read in both directions,
  5. output hold while a port is disabled,
  6. the integration demonstration: port B (future HPS load path) writes
     bytes, then port A (core side) reads them back, and the converse.

The unsupported same-word cross-port write collision is covered separately
by sim/test_ingrid_dpram_collision.py, run as an explicit expected-failure
Ninja edge (the RAM boundary check stops the simulation with
INGRID_DPRAM_COLLISION; docs/11-dpram.md).
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

DATA_WIDTH = 64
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

    def drive(self, *, a_en=0, a_addr=0, a_wen=0, a_wdata=0, a_be=0,
              b_en=0, b_addr=0, b_wen=0, b_wdata=0, b_be=0):
        d = self.dut
        d.a_en.value = bool(a_en)
        d.a_addr.value = a_addr
        d.a_wen.value = bool(a_wen)
        d.a_wdata.value = a_wdata
        d.a_byte_en.value = a_be
        d.b_en.value = bool(b_en)
        d.b_addr.value = b_addr
        d.b_wen.value = bool(b_wen)
        d.b_wdata.value = b_wdata
        d.b_byte_en.value = b_be

    async def cycle(self, **kw):
        """Drive one cycle, cross the rising edge, return (a_rdata, b_rdata)
        settled after the edge (post-edge values, no race)."""
        self.drive(**kw)
        await Timer(1, unit="ns")       # settle inputs before the edge
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")       # settle registered outputs
        return (_int(self.dut.a_rdata.value), _int(self.dut.b_rdata.value))

    async def idle(self, cycles=1):
        """Cross ``cycles`` edges with both ports disabled."""
        for _ in range(cycles):
            await self.cycle()

    async def write(self, port, addr, data, be=BE_ALL):
        """One full write transaction through ``port`` ('a' or 'b')."""
        kw = {f"{port}_en": 1, f"{port}_addr": addr,
              f"{port}_wen": 1, f"{port}_wdata": data, f"{port}_be": be}
        await self.cycle(**kw)

    async def read(self, port, addr):
        """One read transaction; returns the post-edge read data."""
        kw = {f"{port}_en": 1, f"{port}_addr": addr, f"{port}_wen": 0}
        await self.cycle(**kw)
        return _int(getattr(self.dut, f"{port}_rdata").value)


def _lane(byte_index):
    return byte_index * 8


@cocotb.test()
async def test_a_write_read_and_byte_enables(dut):
    """Port A: full-word write/read, byte-enable preservation, no-write."""
    ram = Ram(dut)
    W = 0x10

    # Full-word write and synchronous read back through A.
    word = 0xA1B2C3D4E5F60718
    await ram.write("a", W, word)
    rdata = await ram.read("a", W)
    assert rdata == word, f"A full-word readback: {rdata:#x} != {word:#x}"

    # A write enable without port enable must not commit.
    blocked = 0xDEADBEEFCAFEF00D
    await ram.cycle(a_en=0, a_addr=W, a_wen=1, a_wdata=blocked, a_be=BE_ALL)
    rdata = await ram.read("a", W)
    assert rdata == word, "wen without en must not write"

    # A byte enable with no lanes selected must not write either.
    await ram.cycle(a_en=1, a_addr=W, a_wen=1, a_wdata=blocked, a_be=0)
    rdata = await ram.read("a", W)
    assert rdata == word, "wen with an empty byte mask must not write"

    # Partial byte write preserves the untouched lanes: overwrite lane 2.
    lane_data = word & ~(0xFF << _lane(2))
    lane_data |= 0x5A << _lane(2)
    await ram.write("a", W, 0x5A << _lane(2), be=1 << 2)
    rdata = await ram.read("a", W)
    assert rdata == lane_data, f"lane-2 write: {rdata:#x} != {lane_data:#x}"

    # Two disjoint lanes at once (0 and 6).
    two_lanes = lane_data & ~((0xFF << _lane(0)) | (0xFF << _lane(6)))
    two_lanes |= (0x7E << _lane(0)) | (0xC3 << _lane(6))
    await ram.write("a", W, (0x7E << _lane(0)) | (0xC3 << _lane(6)),
                    be=(1 << 0) | (1 << 6))
    rdata = await ram.read("a", W)
    assert rdata == two_lanes, f"lanes 0+6 write: {rdata:#x} != {two_lanes:#x}"


@cocotb.test()
async def test_b_write_read_and_byte_enables(dut):
    """Port B has the identical contract: full-word and byte writes."""
    ram = Ram(dut)
    W = 0x11

    word = 0x0F1E2D3C4B5A6978
    await ram.write("b", W, word)
    rdata = await ram.read("b", W)
    assert rdata == word, f"B full-word readback: {rdata:#x} != {word:#x}"

    # Byte-enable preservation on B: overwrite lanes 1 and 7.
    expect = (word & ~((0xFF << _lane(1)) | (0xFF << _lane(7)))) \
        | (0x96 << _lane(1)) | (0x69 << _lane(7))
    await ram.write("b", W, (0x96 << _lane(1)) | (0x69 << _lane(7)),
                    be=(1 << 1) | (1 << 7))
    rdata = await ram.read("b", W)
    assert rdata == expect, f"B lanes 1+7 write: {rdata:#x} != {expect:#x}"

    # A write enable without port enable must not commit on B either.
    await ram.cycle(b_en=0, b_addr=W, b_wen=1, b_wdata=0xFFFFFFFFFFFFFFFF,
                    b_be=BE_ALL)
    rdata = await ram.read("b", W)
    assert rdata == expect, "B: wen without en must not write"


@cocotb.test()
async def test_same_port_read_first(dut):
    """An enabled port reading the word it also writes shows the pre-write
    value (read-first), then the new value on the next read."""
    ram = Ram(dut)
    W = 0x20
    old, new = 0x1111111111111111, 0x2222222222222222

    await ram.write("a", W, old)
    a_rdata, _ = await ram.cycle(a_en=1, a_addr=W, a_wen=1, a_wdata=new,
                                 a_be=BE_ALL)
    assert a_rdata == old, f"same-port read-first: {a_rdata:#x} != {old:#x}"

    rdata = await ram.read("a", W)
    assert rdata == new, f"post-write readback: {rdata:#x} != {new:#x}"

    # Read-first also holds for a partial write: the whole pre-edge word is
    # returned while only the masked lanes commit.
    partial = 0x00000000000000AB
    expect = new & ~(0xFF << _lane(0)) | partial
    a_rdata, _ = await ram.cycle(a_en=1, a_addr=W, a_wen=1, a_wdata=partial,
                                 a_be=1 << 0)
    assert a_rdata == new, f"partial-write read-first: {a_rdata:#x} != {new:#x}"
    rdata = await ram.read("a", W)
    assert rdata == expect, f"partial-write readback: {rdata:#x} != {expect:#x}"


@cocotb.test()
async def test_both_ports_read_same_word(dut):
    """Simultaneous same-word reads on both ports are allowed and agree."""
    ram = Ram(dut)
    W = 0x30
    word = 0x00F1F2F3F4F5F6F7

    await ram.write("b", W, word)
    a_rdata, b_rdata = await ram.cycle(a_en=1, a_addr=W, b_en=1, b_addr=W)
    assert a_rdata == word, f"A same-word read: {a_rdata:#x} != {word:#x}"
    assert b_rdata == word, f"B same-word read: {b_rdata:#x} != {word:#x}"


@cocotb.test()
async def test_independent_different_word_accesses(dut):
    """Both ports active on different words in the same cycle: reads while
    the other writes, and concurrent writes, in both directions."""
    ram = Ram(dut)
    WA, WB = 0x40, 0x41
    pa, pb = 0x0A0A0A0A0A0A0A0A, 0x0B0B0B0B0B0B0B0B
    await ram.write("a", WA, pa)
    await ram.write("b", WB, pb)

    # A writes while B reads a different word.
    new_a = 0x5A5A5A5A5A5A5A5A
    _, b_rdata = await ram.cycle(a_en=1, a_addr=WA, a_wen=1, a_wdata=new_a,
                                 a_be=BE_ALL, b_en=1, b_addr=WB)
    assert b_rdata == pb, f"B read during A write: {b_rdata:#x} != {pb:#x}"
    assert await ram.read("a", WA) == new_a

    # B writes while A reads a different word.
    new_b = 0xB6B6B6B6B6B6B6B6
    a_rdata, _ = await ram.cycle(b_en=1, b_addr=WB, b_wen=1, b_wdata=new_b,
                                 b_be=BE_ALL, a_en=1, a_addr=WA)
    assert a_rdata == new_a, f"A read during B write: {a_rdata:#x} != {new_a:#x}"
    assert await ram.read("b", WB) == new_b

    # Concurrent writes on A and B to different words, then read both back.
    wa2, wb2 = 0x7777777777777777, 0x8888888888888888
    _, _ = await ram.cycle(a_en=1, a_addr=WA, a_wen=1, a_wdata=wa2, a_be=BE_ALL,
                           b_en=1, b_addr=WB, b_wen=1, b_wdata=wb2, b_be=BE_ALL)
    assert await ram.read("a", WA) == wa2
    assert await ram.read("b", WB) == wb2

    # Concurrent reads of each other's words.
    a_rdata, b_rdata = await ram.cycle(a_en=1, a_addr=WB, b_en=1, b_addr=WA)
    assert a_rdata == wb2 and b_rdata == wa2


@cocotb.test()
async def test_output_hold_while_disabled(dut):
    """A disabled port holds its registered read data."""
    ram = Ram(dut)
    W = 0x50
    word = 0x1234567890ABCDEF
    await ram.write("a", W, word)

    _ = await ram.read("a", W)          # load a_rdata with `word`
    # Note: every *enabled* cycle re-samples that port's read (read-first),
    # so the unrelated activity runs on port B only, then both go quiet.
    await ram.write("b", W + 1, 0x5555555555555555)
    await ram.idle(cycles=3)            # both ports disabled
    assert _int(dut.a_rdata.value) == word, \
        f"A must hold while disabled: {dut.a_rdata.value}"

    # Same for B: load b_rdata, then disable B while A keeps reading.
    _ = await ram.read("b", W + 1)      # load b_rdata
    for _ in range(3):
        await ram.cycle(a_en=1, a_addr=W + 1)
    assert _int(dut.b_rdata.value) == 0x5555555555555555, \
        f"B must hold while disabled: {dut.b_rdata.value}"


@cocotb.test()
async def test_b_load_bytes_then_a_readback(dut):
    """Integration demonstration (docs/11-dpram.md, load-in-reset policy):

    Port B plays the future HPS load path and streams a small multi-word
    image in byte-level beats -- every byte of every checked word is written
    (a partial-beat stream leaves never-written lanes X on 4-state
    simulators, so checked words are fully covered, like a real loader).
    Afterwards port A plays the core side and reads every word back.  Then
    the converse: A stores words, B reads them back.  As a testbench-level
    nod to the reset policy, a core-side write with the port enable
    suppressed (what the future wrapper asserts while the core is held in
    reset) commits nothing.
    """
    ram = Ram(dut)
    base = 0x80

    # HPS-side byte beats: (word, data, byte_en) -- full words, split halves,
    # and a byte-by-byte stream, exactly like a loader streaming bytes.
    w1_low, w1_high = 0x00009876, 0x00005678
    w2_bytes = [0x10, 0x32, 0x54, 0x76, 0x98, 0xBA, 0xDC, 0xFE]
    w3 = 0xFFFFFFFFFFFFFFFF
    beats = [
        (0, 0x0000000000130293, BE_ALL),
        (1, w1_low, 0x0F),
        (1, w1_high << 32, 0xF0),
        *[(2, v << _lane(i), 1 << i) for i, v in enumerate(w2_bytes)],
        (3, w3, BE_ALL),
    ]
    for word_index, data, be in beats:
        await ram.write("b", base + word_index, data, be=be)

    # Core-side readback through port A after the writes are complete.
    expect = [0x0000000000130293, w1_low | (w1_high << 32),
              int.from_bytes(bytes(w2_bytes), "little"), w3]
    for i, word in enumerate(expect):
        rdata = await ram.read("a", base + i)
        assert rdata == word, \
            f"A readback of B-loaded word {i}: {rdata:#x} != {word:#x}"

    # A store with the port enable low must not corrupt the loaded image
    # (testbench stand-in for the future wrapper's reset suppression).
    await ram.cycle(a_en=0, a_addr=base, a_wen=1,
                    a_wdata=0xDEADBEEFDEADBEEF, a_be=BE_ALL)
    rdata = await ram.read("a", base)
    assert rdata == expect[0], f"suppressed A write corrupted the image: {rdata:#x}"

    # Converse direction: the core (A) stores results, the HPS path (B)
    # reads them back.
    results = [0x0C0FFEE0_0C0FFEE1, 0x0BADF00D_0BADF00D, 0x1234_56789ABCDEF0]
    for i, data in enumerate(results):
        await ram.write("a", base + 0x10 + i, data)
    for i, data in enumerate(results):
        rdata = await ram.read("b", base + 0x10 + i)
        assert rdata == data, \
            f"B readback of A-stored word {i}: {rdata:#x} != {data:#x}"
