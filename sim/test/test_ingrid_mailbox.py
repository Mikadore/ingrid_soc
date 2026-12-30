"""Cocotb bench for the ingrid_mailbox doorbell peripheral (docs/19 §4).

Drives the flat Avalon-MM ports directly: the 64-bit core view ``s0``
(WORDS addressing) and the 32-bit HPS view ``s1`` (SYMBOLS addressing).
Every transaction is one settled clock edge, in the style of
``sim/test/test_ghrd_onchip_ram.py``: inputs are driven and settled before
the rising edge, registered outputs are sampled after it, so nothing
depends on simulator event ordering.

The register offsets and the ID/CAPS expected values are loaded from the
same authoritative description the RTL package is generated from
(``build.py`` via ``pybuild.config.project.load_project``); they are not
duplicated here.

Covered contract (docs/19 §4.2-§4.4):

  - reset values on both views (ID/CAPS, zeroed protocol state, irq low);
  - HPS staging write/read round-trip with byte-enable merges (single byte,
    lane pair, half addresses), ``byteenable == 0`` ignored;
  - the core reads the SHADOW, not the staging registers;
  - atomic shadow latch on doorbell accept (PENDING, PENDING_SEQ,
    DOORBELL_COUNT), any enabled byte rings, data ignored;
  - doorbell while PENDING refused: sticky OVERRUN, shadow/seq/count
    unchanged; W1C clears OVERRUN; doorbell works again after ACK;
  - seq-checked ACK: correct seq clears PENDING and drops irq; mismatch and
    no-request both set sticky ACK_ERROR; W1C clears it;
  - HPS re-staging while PENDING does not leak into the shadow; the next
    doorbell latches the current staging;
  - CORE_STATUS core->HPS visibility and partial-write merge; HPS writes to
    CORE_STATUS/ACK and core writes to staging/doorbell/W1C/RO ignored;
  - exactly one-cycle registered reads on both views, unmapped reads 0,
    unmapped writes ignored;
  - reset while PENDING clears everything (staging, shadow, counters,
    diagnostics, status, irq);
  - ``irq`` is the level PENDING flag (steady, not a pulse).
"""

import os
import random
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from pybuild.config.project import load_project

# The runner sets INGRID_ROOT so test modules can find the checkout
# regardless of the simulator's cwd; fall back to this file's repo root
# (sim/test/<file>.py -> parents[2]) for any other driver.
_ROOT = Path(os.environ.get("INGRID_ROOT", Path(__file__).resolve().parents[2]))
_PLATFORM = load_project(_ROOT).platform_map

#: HPS-view byte offset per register name (what s1_address carries).
REG = {r.name: r.offset for r in _PLATFORM.mailbox_regs}
#: Core-view 64-bit WORD index per register name (what s0_address carries).
WORD = {name: off >> 3 for name, off in REG.items()}
ID_VALUE = _PLATFORM.mailbox_id
CAPS_VALUE = _PLATFORM.mailbox_caps

#: Registers that must read 0 after reset (and after a reset while pending).
_ZERO_NAMES = (
    "ENTRY_PC", "IMG_BASE", "IMG_LEN", "REQ_META",
    "DOORBELL", "IRQ_STATUS", "ACK", "CORE_STATUS", "DOORBELL_COUNT",
    "HPS_NOTIFY",
)


def _int(value):
    """int(LogicArray) that maps X/Z to None (4-state safety)."""
    try:
        return int(value)
    except ValueError:
        return None


class Mailbox:
    """Flat-port driver for one core-view or HPS-view transaction per call."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = Clock(dut.clk, 10, unit="ns")
        cocotb.start_soon(self.clk.start())

    def drive(self, *, s0_en=0, s0_addr=0, s0_wen=0, s0_wdata=0, s0_be=0xFF,
              s1_en=0, s1_addr=0, s1_wen=0, s1_wdata=0, s1_be=0xF,
              soft_reset=0):
        """Drive both ports' inputs for one cycle (no edge crossed)."""
        d = self.dut
        d.soft_reset.value = bool(soft_reset)
        d.s0_read.value = bool(s0_en and not s0_wen)
        d.s0_write.value = bool(s0_en and s0_wen)
        d.s0_address.value = s0_addr
        d.s0_writedata.value = s0_wdata
        d.s0_byteenable.value = s0_be
        d.s1_read.value = bool(s1_en and not s1_wen)
        d.s1_write.value = bool(s1_en and s1_wen)
        d.s1_address.value = s1_addr
        d.s1_writedata.value = s1_wdata
        d.s1_byteenable.value = s1_be

    async def cycle(self, **kw):
        """Drive one cycle, cross the rising edge, settle, and return both
        registered readdata values (post-edge; no race)."""
        self.drive(**kw)
        await Timer(1, unit="ns")       # settle inputs before the edge
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")       # settle registered outputs
        return (_int(self.dut.s0_readdata.value),
                _int(self.dut.s1_readdata.value))

    async def core_write(self, word, data, be=0xFF):
        """One full core-view write; ``word`` is the 64-bit word index."""
        await self.cycle(s0_en=1, s0_addr=word, s0_wen=1, s0_wdata=data,
                         s0_be=be)

    async def core_read(self, word):
        """One core-view read; returns the post-edge 64-bit data."""
        await self.cycle(s0_en=1, s0_addr=word, s0_wen=0)
        return _int(self.dut.s0_readdata.value)

    async def hps_write(self, offset, data, be=0xF):
        """One HPS-view write; ``offset`` is the byte address."""
        await self.cycle(s1_en=1, s1_addr=offset, s1_wen=1, s1_wdata=data,
                         s1_be=be)

    async def hps_read(self, offset):
        """One HPS-view read; returns the post-edge 32-bit data."""
        await self.cycle(s1_en=1, s1_addr=offset, s1_wen=0)
        return _int(self.dut.s1_readdata.value)

    async def idle(self, cycles=1):
        """Cross ``cycles`` edges with both views deselected."""
        for _ in range(cycles):
            await self.cycle()

    async def reset(self, cycles=3):
        """Hold reset across ``cycles`` settled edges, then release."""
        self.dut.reset.value = 1
        for _ in range(cycles):
            await self.cycle()
        self.dut.reset.value = 0
        await Timer(1, unit="ns")


async def hps_read64(mb, name):
    """Read one 64-bit register through the HPS view (low word, high word)."""
    off = REG[name]
    lo = await mb.hps_read(off)
    hi = await mb.hps_read(off + 4)
    return (hi << 32) | lo


async def hps_write64(mb, name, value):
    """Write one 64-bit register through the HPS view (low word, high word)."""
    off = REG[name]
    await mb.hps_write(off, value & 0xFFFF_FFFF)
    await mb.hps_write(off + 4, (value >> 32) & 0xFFFF_FFFF)


@cocotb.test()
async def test_reset_values_both_views(dut):
    """Reset: ID/CAPS on both views, everything else zero, irq low."""
    mb = Mailbox(dut)
    await mb.reset()

    assert _int(dut.irq.value) == 0, "irq must be low after reset"
    assert _int(dut.irq_hps.value) == 0, "irq_hps must be low after reset"
    assert (CAPS_VALUE >> 21) & 1 == 1, "CAPS bit 21 (HPS_NOTIFY) must be set"

    assert await mb.core_read(WORD["ID"]) == ID_VALUE
    assert await mb.core_read(WORD["CAPS"]) == CAPS_VALUE
    assert await mb.hps_read(REG["ID"]) == ID_VALUE & 0xFFFF_FFFF
    assert await mb.hps_read(REG["ID"] + 4) == ID_VALUE >> 32
    assert await mb.hps_read(REG["CAPS"]) == CAPS_VALUE & 0xFFFF_FFFF
    assert await mb.hps_read(REG["CAPS"] + 4) == CAPS_VALUE >> 32

    for name in _ZERO_NAMES:
        assert await mb.core_read(WORD[name]) == 0, \
            f"core {name} must read 0 after reset"
        assert await hps_read64(mb, name) == 0, \
            f"HPS {name} must read 0 after reset"


@cocotb.test()
async def test_hps_staging_roundtrip_and_shadow_isolation(dut):
    """Staging is HPS-RW with byte-enable merges; the core reads the shadow."""
    mb = Mailbox(dut)
    await mb.reset()

    # Full low-word and high-word writes.
    await mb.hps_write(REG["ENTRY_PC"], 0x1122_3344)
    await mb.hps_write(REG["ENTRY_PC"] + 4, 0xAABB_CCDD)
    assert await hps_read64(mb, "ENTRY_PC") == 0xAABB_CCDD_1122_3344

    # Byte-enable merge inside the low word: lane 1 only.
    await mb.hps_write(REG["ENTRY_PC"], 0x0000_5500, be=0b0010)
    assert await hps_read64(mb, "ENTRY_PC") == 0xAABB_CCDD_1122_5544

    # Lane-pair merge in the same word: lanes 2 and 3.
    await mb.hps_write(REG["ENTRY_PC"], 0xDEAD_BEEF, be=0b1100)
    expected = 0xAABB_CCDD_DEAD_5544
    assert await hps_read64(mb, "ENTRY_PC") == expected

    # A write with byteenable == 0 is ignored entirely.
    await mb.hps_write(REG["ENTRY_PC"], 0xFFFF_FFFF, be=0b0000)
    assert await hps_read64(mb, "ENTRY_PC") == expected

    # The high half merges independently of the low half (lane 2 of the
    # high word replaces its 0xBB byte, leaving 0xAA99CCDD there).
    await mb.hps_write(REG["ENTRY_PC"] + 4, 0x0099_0000, be=0b0100)
    assert await hps_read64(mb, "ENTRY_PC") == 0xAA99_CCDD_DEAD_5544

    # The other staging registers round-trip too.
    await hps_write64(mb, "IMG_BASE", 0x0000_0000_0000_8000)
    await hps_write64(mb, "IMG_LEN", 0x0000_0000_0001_0000)
    await hps_write64(mb, "REQ_META", 0x0000_002A_0000_0001)
    assert await hps_read64(mb, "IMG_BASE") == 0x8000
    assert await hps_read64(mb, "IMG_LEN") == 0x10000
    assert await hps_read64(mb, "REQ_META") == 0x0000_002A_0000_0001

    # Without a doorbell the core still reads the (zero) shadow copies.
    for name in ("ENTRY_PC", "IMG_BASE", "IMG_LEN", "REQ_META"):
        assert await mb.core_read(WORD[name]) == 0, \
            f"core {name} must read the shadow, not the staging value"

    # The core cannot write the HPS-owned staging registers.
    await mb.core_write(WORD["ENTRY_PC"], 0xFFFF_FFFF_FFFF_FFFF)
    await mb.core_write(WORD["IMG_BASE"], 0xFFFF_FFFF_FFFF_FFFF)
    await mb.core_write(WORD["REQ_META"], 0)
    assert await hps_read64(mb, "ENTRY_PC") == 0xAA99_CCDD_DEAD_5544
    assert await hps_read64(mb, "IMG_BASE") == 0x8000
    assert await hps_read64(mb, "REQ_META") == 0x0000_002A_0000_0001


@cocotb.test()
async def test_doorbell_accept_latches_shadow_atomically(dut):
    """Doorbell accept: shadow, PENDING, PENDING_SEQ, DOORBELL_COUNT."""
    mb = Mailbox(dut)
    await mb.reset()

    entry = 0x0000_0000_0000_1400
    img_base = 0x0000_0000_0000_8000
    img_len = 0x0000_0000_0000_1234
    meta = 0x0000_0005_0000_0001  # seq = 5, cmd = BOOT
    await hps_write64(mb, "ENTRY_PC", entry)
    await hps_write64(mb, "IMG_BASE", img_base)
    await hps_write64(mb, "IMG_LEN", img_len)
    await hps_write64(mb, "REQ_META", meta)

    assert _int(dut.irq.value) == 0
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 0

    # A doorbell write with byteenable == 0 is ignored...
    await mb.hps_write(REG["DOORBELL"], 0xFFFF_FFFF, be=0b0000)
    assert _int(dut.irq.value) == 0
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 0

    # ...but any single enabled byte rings it; the write data is ignored.
    await mb.hps_write(REG["DOORBELL"], 0xDEAD_BEEF, be=0b1000)

    # All four shadow fields latched together; nothing else changed.
    assert await mb.core_read(WORD["ENTRY_PC"]) == entry
    assert await mb.core_read(WORD["IMG_BASE"]) == img_base
    assert await mb.core_read(WORD["IMG_LEN"]) == img_len
    assert await mb.core_read(WORD["REQ_META"]) == meta

    assert _int(dut.irq.value) == 1
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0x1, "PENDING must be set"
    assert status >> 32 == 5, "PENDING_SEQ must be the staged seq"
    assert (status >> 1) & 0x1 == 0, "OVERRUN must stay clear"
    assert (status >> 2) & 0x1 == 0, "ACK_ERROR must stay clear"
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1

    # DOORBELL/ACK read 0 on the views that do not own them, even while
    # PENDING is set.
    assert await mb.core_read(WORD["DOORBELL"]) == 0
    assert await mb.core_read(WORD["ACK"]) == 0
    assert await mb.hps_read(REG["DOORBELL"]) == 0
    assert await mb.hps_read(REG["ACK"]) == 0


@cocotb.test()
async def test_doorbell_while_pending_refused_overrun_w1c(dut):
    """Refused doorbell: sticky OVERRUN, shadow/seq/count unchanged."""
    mb = Mailbox(dut)
    await mb.reset()

    seq_a, seq_b = 0x11, 0x22
    await hps_write64(mb, "ENTRY_PC", 0x1000)
    await hps_write64(mb, "REQ_META", (seq_a << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1

    # Stage request B, then ring while A is pending: refused.
    await hps_write64(mb, "ENTRY_PC", 0x2000)
    await hps_write64(mb, "REQ_META", (seq_b << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)

    assert await mb.core_read(WORD["ENTRY_PC"]) == 0x1000, \
        "a refused doorbell must not relatch the shadow"
    assert await mb.core_read(WORD["REQ_META"]) == (seq_a << 32) | 1
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0x1
    assert (status >> 1) & 0x1 == 0x1, \
        "OVERRUN must set on a doorbell while PENDING"
    assert (status >> 2) & 0x1 == 0, "ACK_ERROR must stay clear"
    assert status >> 32 == seq_a, "PENDING_SEQ must stay the accepted seq"
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1, \
        "a refused doorbell must not count"
    assert await hps_read64(mb, "IRQ_STATUS") == status, \
        "both views must agree on IRQ_STATUS"

    # W1C clears OVERRUN; PENDING and PENDING_SEQ survive.
    await mb.hps_write(REG["IRQ_STATUS"], 0b010)
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert (status >> 1) & 0x1 == 0, "W1C must clear OVERRUN"
    assert status & 0x1 == 0x1 and status >> 32 == seq_a

    # ACK A, then a doorbell works again and picks up request B.
    await mb.core_write(WORD["ACK"], seq_a << 32)
    assert _int(dut.irq.value) == 0
    await mb.hps_write(REG["DOORBELL"], 0x1, be=0b1000)
    assert _int(dut.irq.value) == 1
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 2
    assert await mb.core_read(WORD["ENTRY_PC"]) == 0x2000
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status >> 32 == seq_b
    assert (status >> 1) & 0x1 == 0, "OVERRUN stays cleared"


@cocotb.test()
async def test_ack_protocol_seq_check_and_ack_error(dut):
    """ACK: exact seq match clears PENDING; anything else sets ACK_ERROR."""
    mb = Mailbox(dut)
    await mb.reset()

    seq = 0x0000_0007
    await hps_write64(mb, "REQ_META", (seq << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)

    # Wrong seq: ACK_ERROR sets, PENDING and PENDING_SEQ unchanged.
    await mb.core_write(WORD["ACK"], 0x1234_5678 << 32)
    assert _int(dut.irq.value) == 1
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0x1
    assert (status >> 2) & 0x1 == 0x1, "ACK_ERROR must set on a seq mismatch"
    assert status >> 32 == seq

    # Correct seq clears PENDING and drops irq; ACK_ERROR stays sticky.
    await mb.core_write(WORD["ACK"], seq << 32)
    assert _int(dut.irq.value) == 0
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0, "a matching ACK must clear PENDING"
    assert (status >> 1) & 0x1 == 0, "OVERRUN untouched by the ACK path"
    assert (status >> 2) & 0x1 == 0x1, "ACK_ERROR stays sticky"

    # HPS W1C clears ACK_ERROR.
    await mb.hps_write(REG["IRQ_STATUS"], 0b100)
    assert ((await mb.core_read(WORD["IRQ_STATUS"])) >> 2) & 0x1 == 0

    # ACK with no pending request: ACK_ERROR again, nothing else changes.
    await mb.core_write(WORD["ACK"], seq << 32)
    assert _int(dut.irq.value) == 0
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0
    assert (status >> 2) & 0x1 == 0x1, "ACK with no PENDING must set ACK_ERROR"
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1

    # An ACK write with byteenable == 0 does nothing at all (PENDING_SEQ
    # stays latched, but no ACK_ERROR is raised).
    await mb.hps_write(REG["IRQ_STATUS"], 0b100)  # clear ACK_ERROR first
    await mb.core_write(WORD["ACK"], 0, be=0x00)
    assert await mb.core_read(WORD["IRQ_STATUS"]) == seq << 32


@cocotb.test()
async def test_restage_while_pending_then_new_doorbell(dut):
    """Re-staging while PENDING is invisible to the core; the next doorbell
    latches the current staging."""
    mb = Mailbox(dut)
    await mb.reset()

    # Request A accepted.
    await hps_write64(mb, "ENTRY_PC", 0x1000)
    await hps_write64(mb, "IMG_BASE", 0x8000)
    await hps_write64(mb, "IMG_LEN", 0x100)
    await hps_write64(mb, "REQ_META", (0x41 << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)

    # Stage request B while A is pending: the shadow must keep A.
    await hps_write64(mb, "ENTRY_PC", 0x2000)
    await hps_write64(mb, "IMG_BASE", 0x8100)
    await hps_write64(mb, "IMG_LEN", 0x200)
    await hps_write64(mb, "REQ_META", (0x42 << 32) | 1)
    assert await mb.core_read(WORD["ENTRY_PC"]) == 0x1000
    assert await mb.core_read(WORD["IMG_BASE"]) == 0x8000
    assert await mb.core_read(WORD["IMG_LEN"]) == 0x100
    assert await mb.core_read(WORD["REQ_META"]) == (0x41 << 32) | 1
    assert (await mb.core_read(WORD["IRQ_STATUS"])) >> 32 == 0x41
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1

    # ACK A; the next doorbell latches exactly the current staging (B).
    await mb.core_write(WORD["ACK"], 0x41 << 32)
    await mb.hps_write(REG["DOORBELL"], 0x1)
    assert await mb.core_read(WORD["ENTRY_PC"]) == 0x2000
    assert await mb.core_read(WORD["IMG_BASE"]) == 0x8100
    assert await mb.core_read(WORD["IMG_LEN"]) == 0x200
    assert await mb.core_read(WORD["REQ_META"]) == (0x42 << 32) | 1
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0x1 and status >> 32 == 0x42
    assert (status >> 1) & 0x1 == 0, "no overrun: the prior request was acked"
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 2


@cocotb.test()
async def test_core_status_visibility_and_write_ownership(dut):
    """CORE_STATUS is core-owned and HPS-visible; owner writes are ignored."""
    mb = Mailbox(dut)
    await mb.reset()

    # Core writes are visible to the HPS on both halves.
    value = 0x0000_0009_0000_0003  # LAST_SEQ 9, CORE_READY|CORE_BUSY
    await mb.core_write(WORD["CORE_STATUS"], value)
    assert await hps_read64(mb, "CORE_STATUS") == value
    assert await mb.core_read(WORD["CORE_STATUS"]) == value

    # Partial core writes merge enabled lanes into the current value.
    await mb.core_write(WORD["CORE_STATUS"], 0x0000_0000_0000_00AA, be=0x01)
    merged = (value & ~0xFF) | 0xAA
    assert await hps_read64(mb, "CORE_STATUS") == merged

    # HPS writes to CORE_STATUS are ignored.
    await hps_write64(mb, "CORE_STATUS", 0xFFFF_FFFF_FFFF_FFFF)
    assert await mb.core_read(WORD["CORE_STATUS"]) == merged

    # HPS writes to ACK are ignored: PENDING stays, no ACK_ERROR either.
    seq = 0x33
    await hps_write64(mb, "REQ_META", (seq << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)
    await mb.hps_write(REG["ACK"], 0xFFFF_FFFF)
    await mb.hps_write(REG["ACK"] + 4, 0xFFFF_FFFF)
    assert _int(dut.irq.value) == 1, "an HPS ACK write must not clear PENDING"
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert status & 0x1 == 0x1 and (status >> 2) & 0x1 == 0

    # Core writes to the HPS-owned staging registers are ignored.
    await mb.core_write(WORD["ENTRY_PC"], 0xDEAD_BEEF_DEAD_BEEF)
    await mb.core_write(WORD["IMG_LEN"], 0xDEAD_BEEF_DEAD_BEEF)
    assert await hps_read64(mb, "ENTRY_PC") == 0
    assert await hps_read64(mb, "IMG_LEN") == 0

    # A core write to the DOORBELL neither rings nor overruns.
    await mb.core_write(WORD["DOORBELL"], 0xFFFF_FFFF_FFFF_FFFF)
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1
    assert (await mb.core_read(WORD["IRQ_STATUS"])) == status

    # Core writes cannot W1C the diagnostics, and RO registers stay RO.
    await mb.hps_write(REG["DOORBELL"], 0x1)  # refused -> OVERRUN
    assert (await mb.core_read(WORD["IRQ_STATUS"]) >> 1) & 0x1 == 1
    await mb.core_write(WORD["IRQ_STATUS"], 0xFFFF_FFFF_FFFF_FFFF)
    await mb.core_write(WORD["ID"], 0xFFFF_FFFF_FFFF_FFFF)
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert (status >> 1) & 0x1 == 1, "core writes must not clear OVERRUN"
    assert status & 0x1 == 0x1
    assert await mb.core_read(WORD["ID"]) == ID_VALUE
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1


@cocotb.test()
async def test_read_latency_and_unmapped_access(dut):
    """Registered one-cycle reads; unmapped reads 0; unmapped/RO writes
    ignored."""
    mb = Mailbox(dut)
    await mb.reset()

    # Core view: registered, one-cycle.
    await mb.core_read(WORD["ID"])  # leaves ID_VALUE in s0_readdata
    assert _int(dut.s0_readdata.value) == ID_VALUE
    mb.drive(s0_en=1, s0_addr=WORD["CAPS"], s0_wen=0)
    await Timer(1, unit="ns")
    assert _int(dut.s0_readdata.value) == ID_VALUE, \
        "readdata must be registered, not combinational"
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")
    assert _int(dut.s0_readdata.value) == CAPS_VALUE
    await mb.idle(3)
    assert _int(dut.s0_readdata.value) == CAPS_VALUE, \
        "readdata must hold between reads"

    # HPS view: same registered behavior, half-selected word.
    await mb.hps_read(REG["ID"])
    assert _int(dut.s1_readdata.value) == ID_VALUE & 0xFFFF_FFFF
    mb.drive(s1_en=1, s1_addr=REG["ID"] + 4)
    await Timer(1, unit="ns")
    assert _int(dut.s1_readdata.value) == ID_VALUE & 0xFFFF_FFFF, \
        "HPS readdata must be registered too"
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")
    assert _int(dut.s1_readdata.value) == ID_VALUE >> 32
    await mb.idle(2)
    assert _int(dut.s1_readdata.value) == ID_VALUE >> 32

    # Unmapped offsets read 0 on both views (0x58/word 11 is HPS_NOTIFY)...
    for word in (12, 13, 31):
        assert await mb.core_read(word) == 0, f"core word {word} must read 0"
    for off in (0x60, 0x64, 0x90, 0xFC):
        assert await mb.hps_read(off) == 0, f"HPS offset {off:#x} must read 0"

    # ...and unmapped writes change nothing observable.
    await mb.core_write(12, 0xFFFF_FFFF_FFFF_FFFF)
    await mb.hps_write(0x60, 0xFFFF_FFFF)
    assert _int(dut.irq.value) == 0
    assert _int(dut.irq_hps.value) == 0
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 0
    assert await mb.core_read(WORD["HPS_NOTIFY"]) == 0

    # Writes to read-only registers are ignored on both views.
    await mb.core_write(WORD["ID"], 0)
    await mb.core_write(WORD["CAPS"], 0)
    await mb.hps_write(REG["ID"], 0)
    await mb.hps_write(REG["CAPS"] + 4, 0)
    assert await mb.core_read(WORD["ID"]) == ID_VALUE
    assert await mb.core_read(WORD["CAPS"]) == CAPS_VALUE


@cocotb.test()
async def test_w1c_byteenable_rule(dut):
    """OVERRUN/ACK_ERROR are W1C when byte 0 of the low word is enabled."""
    mb = Mailbox(dut)
    await mb.reset()

    # Set OVERRUN (refused doorbell) and ACK_ERROR (bad ACK).
    await mb.hps_write(REG["DOORBELL"], 0x1)             # accepted (seq 0)
    await mb.hps_write(REG["DOORBELL"], 0x1)             # refused -> OVERRUN
    await mb.core_write(WORD["ACK"], 0xDEAD << 32)       # mismatch -> ACK_ERROR
    status = await mb.hps_read(REG["IRQ_STATUS"])
    assert status & 0b111 == 0b111, \
        f"expected PENDING|OVERRUN|ACK_ERROR, got {status:#x}"

    # A write that does not enable byte 0 cannot W1C anything.
    await mb.hps_write(REG["IRQ_STATUS"], 0b110, be=0b0100)
    assert (await mb.hps_read(REG["IRQ_STATUS"])) & 0b110 == 0b110

    # byteenable[0] alone still recognizes writedata[1]/[2].
    await mb.hps_write(REG["IRQ_STATUS"], 0b010, be=0b0001)
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 1) & 0x1 == 0
    await mb.hps_write(REG["IRQ_STATUS"], 0b100, be=0b0001)
    assert (await mb.hps_read(REG["IRQ_STATUS"])) & 0b110 == 0

    # A high-word write whose byte 0 is enabled must NOT W1C the low-word
    # flags (the diagnostics live in the low word; docs/19 section 4.2).
    await mb.hps_write(REG["DOORBELL"], 0x1, be=0b0001)  # refused -> OVERRUN
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 1) & 0x1 == 1
    await mb.hps_write(REG["IRQ_STATUS"] + 4, 0b010, be=0b0001)
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 1) & 0x1 == 1
    await mb.hps_write(REG["IRQ_STATUS"], 0b010, be=0b0001)
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 1) & 0x1 == 0

    # Data bits clear: the W1C write leaves the flags set.
    await mb.core_write(WORD["ACK"], 0xDEAD << 32)  # ACK_ERROR again
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 2) & 0x1 == 1
    await mb.hps_write(REG["IRQ_STATUS"], 0b000, be=0b1111)
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 2) & 0x1 == 1

    # A full-word W1C with both bits clears both diagnostics at once.
    await mb.hps_write(REG["DOORBELL"], 0x1, be=0b0001)  # refused -> OVERRUN
    assert ((await mb.hps_read(REG["IRQ_STATUS"])) >> 1) & 0x1 == 1
    await mb.hps_write(REG["IRQ_STATUS"], 0b110, be=0b1111)
    assert (await mb.hps_read(REG["IRQ_STATUS"])) & 0b110 == 0


@cocotb.test()
async def test_reset_while_pending_clears_state(dut):
    """Reset with PENDING set: everything returns to the reset values."""
    mb = Mailbox(dut)
    await mb.reset()

    await hps_write64(mb, "ENTRY_PC", 0x1234)
    await hps_write64(mb, "IMG_BASE", 0x8000)
    await hps_write64(mb, "IMG_LEN", 0x100)
    await hps_write64(mb, "REQ_META", (0x42 << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)             # accepted
    await mb.hps_write(REG["DOORBELL"], 0x1)             # refused -> OVERRUN
    await mb.core_write(WORD["ACK"], 0x9999_9999 << 32)  # mismatch -> ACK_ERROR
    await mb.core_write(WORD["CORE_STATUS"], 0xABC)
    assert _int(dut.irq.value) == 1
    status = await mb.core_read(WORD["IRQ_STATUS"])
    assert (status >> 1) & 0x1 == 1 and (status >> 2) & 0x1 == 1
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1

    # Hold reset for two edges with PENDING set; irq drops while reset is
    # still asserted.
    dut.reset.value = 1
    await mb.cycle()
    assert _int(dut.irq.value) == 0, "reset must drop irq"
    await mb.cycle()
    dut.reset.value = 0
    await Timer(1, unit="ns")

    assert _int(dut.irq.value) == 0
    assert await mb.core_read(WORD["ID"]) == ID_VALUE
    assert await mb.core_read(WORD["CAPS"]) == CAPS_VALUE
    for name in _ZERO_NAMES:
        assert await mb.core_read(WORD[name]) == 0, \
            f"core {name} must be reset"
        assert await hps_read64(mb, name) == 0, f"HPS {name} must be reset"

    # The protocol still works from the cleared state: staging is zero, so
    # the first doorbell after reset latches zeros and counts from zero.
    await mb.hps_write(REG["DOORBELL"], 0x1)
    assert _int(dut.irq.value) == 1
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1
    assert await mb.core_read(WORD["ENTRY_PC"]) == 0
    assert (await mb.core_read(WORD["IRQ_STATUS"])) >> 32 == 0


@cocotb.test()
async def test_irq_is_level_flag_of_pending(dut):
    """irq is exactly the PENDING level: steady, not a pulse."""
    mb = Mailbox(dut)
    await mb.reset()

    # Low and steady before any request.
    for _ in range(4):
        await mb.cycle()
        assert _int(dut.irq.value) == 0
    assert await mb.hps_read(REG["IRQ_STATUS"]) == 0

    # The level rises with the accepted doorbell and stays high while
    # PENDING is set; it always equals IRQ_STATUS bit 0.
    await hps_write64(mb, "REQ_META", (0x77 << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 0x1)
    for _ in range(4):
        assert _int(dut.irq.value) == 1
        assert (await mb.hps_read(REG["IRQ_STATUS"])) & 0x1 == 0x1
        assert (await mb.core_read(WORD["IRQ_STATUS"])) & 0x1 == 0x1
        await mb.cycle()

    # A refused doorbell keeps the level high (no pulse/edge behavior).
    await mb.hps_write(REG["DOORBELL"], 0x1)
    for _ in range(3):
        assert _int(dut.irq.value) == 1
        assert (await mb.hps_read(REG["IRQ_STATUS"])) & 0x1 == 0x1
        await mb.cycle()

    # The matching ACK drops the level, and it stays low while PENDING is
    # clear.
    await mb.core_write(WORD["ACK"], 0x77 << 32)
    for _ in range(4):
        assert _int(dut.irq.value) == 0
        assert (await mb.hps_read(REG["IRQ_STATUS"])) & 0x1 == 0
        await mb.cycle()

    # And it can rise again for the next accepted request.
    await mb.hps_write(REG["DOORBELL"], 0x1)
    assert _int(dut.irq.value) == 1


@cocotb.test()
async def test_hps_notify_basic_and_write_immunity(dut):
    """HPS_NOTIFY: core W1S sets pending + increments count; HPS W1C clears
    pending while count persists; byte-enable, data-0, and high-word writes
    are properly guarded."""
    mb = Mailbox(dut)
    await mb.reset()

    assert _int(dut.irq_hps.value) == 0
    assert await mb.core_read(WORD["HPS_NOTIFY"]) == 0
    assert await hps_read64(mb, "HPS_NOTIFY") == 0

    # Core writes with byte 0 disabled or bit 0 clear must have no effect.
    await mb.core_write(WORD["HPS_NOTIFY"], 0xFFFF_FFFF_FFFF_FFFF, be=0x00)
    await mb.core_write(WORD["HPS_NOTIFY"], 0xFFFF_FFFF_FFFF_FFFF, be=0xFE)
    await mb.core_write(WORD["HPS_NOTIFY"], 0xFFFF_FFFF_FFFF_FFFE, be=0xFF)
    await mb.core_write(WORD["HPS_NOTIFY"], 0, be=0xFF)
    assert _int(dut.irq_hps.value) == 0
    assert await mb.core_read(WORD["HPS_NOTIFY"]) == 0

    # Valid core W1S (only byte 0 enabled is sufficient) asserts irq_hps and
    # increments the upper 32-bit monotonic NOTIFY_COUNT without touching irq.
    await mb.core_write(WORD["HPS_NOTIFY"], 0x1, be=0x01)
    assert _int(dut.irq_hps.value) == 1
    assert _int(dut.irq.value) == 0
    assert await mb.core_read(WORD["HPS_NOTIFY"]) == (1 << 32) | 1
    assert await mb.hps_read(REG["HPS_NOTIFY"]) == 1
    assert await mb.hps_read(REG["HPS_NOTIFY"] + 4) == 1

    # HPS high-word writes must neither clear pending nor overwrite RO count.
    await mb.hps_write(REG["HPS_NOTIFY"] + 4, 0xFFFF_FFFF, be=0xF)
    await mb.hps_write(REG["HPS_NOTIFY"] + 4, 0x0000_0000, be=0xF)
    assert _int(dut.irq_hps.value) == 1
    assert await hps_read64(mb, "HPS_NOTIFY") == (1 << 32) | 1

    # HPS low-word writes with byte 0 disabled or bit 0 clear must not clear.
    await mb.hps_write(REG["HPS_NOTIFY"], 0xFFFF_FFFF, be=0x0)
    await mb.hps_write(REG["HPS_NOTIFY"], 0xFFFF_FFFF, be=0xE)
    await mb.hps_write(REG["HPS_NOTIFY"], 0xFFFF_FFFE, be=0xF)
    await mb.hps_write(REG["HPS_NOTIFY"], 0x0000_0000, be=0xF)
    assert _int(dut.irq_hps.value) == 1
    assert await hps_read64(mb, "HPS_NOTIFY") == (1 << 32) | 1

    # Valid HPS W1C clears pending & drops irq_hps; NOTIFY_COUNT persists.
    await mb.hps_write(REG["HPS_NOTIFY"], 0x1, be=0x1)
    assert _int(dut.irq_hps.value) == 0
    assert _int(dut.irq.value) == 0
    assert await hps_read64(mb, "HPS_NOTIFY") == (1 << 32) | 0
    assert await mb.core_read(WORD["HPS_NOTIFY"]) == (1 << 32) | 0


@cocotb.test()
async def test_hps_notify_same_edge_set_wins_and_coalescing(dut):
    """Coalescing bursts increment count once per set; simultaneous core W1S
    and HPS W1C lets set win so no notification is ever lost."""
    mb = Mailbox(dut)
    await mb.reset()

    # Coalescing burst of 7 core W1S events before any HPS W1C.
    for i in range(1, 8):
        await mb.core_write(WORD["HPS_NOTIFY"], 1)
        assert _int(dut.irq_hps.value) == 1
        assert await mb.hps_read(REG["HPS_NOTIFY"] + 4) == i

    # Single HPS W1C clears pending while count remains 7.
    await mb.hps_write(REG["HPS_NOTIFY"], 1)
    assert _int(dut.irq_hps.value) == 0
    assert await hps_read64(mb, "HPS_NOTIFY") == (7 << 32) | 0

    # Same-edge core W1S + HPS W1C starting from pending == 0: set wins.
    await mb.cycle(
        s0_en=1, s0_addr=WORD["HPS_NOTIFY"], s0_wen=1, s0_wdata=1, s0_be=0x01,
        s1_en=1, s1_addr=REG["HPS_NOTIFY"], s1_wen=1, s1_wdata=1, s1_be=0x1,
    )
    assert _int(dut.irq_hps.value) == 1
    assert await hps_read64(mb, "HPS_NOTIFY") == (8 << 32) | 1

    # Same-edge core W1S + HPS W1C starting from pending == 1: set wins.
    await mb.cycle(
        s0_en=1, s0_addr=WORD["HPS_NOTIFY"], s0_wen=1, s0_wdata=1, s0_be=0xFF,
        s1_en=1, s1_addr=REG["HPS_NOTIFY"], s1_wen=1, s1_wdata=1, s1_be=0xF,
    )
    assert _int(dut.irq_hps.value) == 1
    assert await hps_read64(mb, "HPS_NOTIFY") == (9 << 32) | 1

    # Hard reset clears pending and count together.
    await mb.reset()
    assert _int(dut.irq_hps.value) == 0
    assert await hps_read64(mb, "HPS_NOTIFY") == 0


@cocotb.test()
async def test_soft_reset_clears_all_state_and_keeps_s1_reads_live(dut):
    """Synchronous soft_reset wipes all protocol state (including HPS_NOTIFY)
    and suppresses writes on both ports while keeping s1 ID/CAPS reads live."""
    mb = Mailbox(dut)
    await mb.reset()

    # Populate every single piece of protocol state.
    await hps_write64(mb, "ENTRY_PC", 0x1122_3344_5566_7788)
    await hps_write64(mb, "IMG_BASE", 0x0000_0000_0000_8000)
    await hps_write64(mb, "IMG_LEN", 0x0000_0000_0000_0400)
    await hps_write64(mb, "REQ_META", (0x55 << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 1)           # accepted -> pending
    await mb.hps_write(REG["DOORBELL"], 1)           # refused -> overrun
    await mb.core_write(WORD["ACK"], 0x99 << 32)     # mismatch -> ack_error
    await mb.core_write(WORD["CORE_STATUS"], 0xCAFE_BABE_0000_0001)
    for _ in range(3):
        await mb.core_write(WORD["HPS_NOTIFY"], 1)

    assert _int(dut.irq.value) == 1
    assert _int(dut.irq_hps.value) == 1
    assert await mb.hps_read(REG["HPS_NOTIFY"] + 4) == 3

    # Cycle 1 of soft_reset: concurrent s1 read of IRQ_STATUS must return 0
    # immediately, while concurrent s0 write to HPS_NOTIFY is suppressed.
    s0_r, s1_r = await mb.cycle(
        soft_reset=1,
        s0_en=1, s0_addr=WORD["HPS_NOTIFY"], s0_wen=1, s0_wdata=1,
        s1_en=1, s1_addr=REG["IRQ_STATUS"], s1_wen=0,
    )
    assert s0_r == 0
    assert s1_r == 0, "cleared protocol registers must read 0 during soft_reset"
    assert _int(dut.irq.value) == 0, "soft_reset must drop irq"
    assert _int(dut.irq_hps.value) == 0, "soft_reset must drop irq_hps"

    # Cycles 2..5 of soft_reset: ID and CAPS remain readable on s1 with zero
    # stall while concurrent s0 writes are ignored.
    for addr, expected in (
        (REG["ID"], ID_VALUE & 0xFFFF_FFFF),
        (REG["ID"] + 4, ID_VALUE >> 32),
        (REG["CAPS"], CAPS_VALUE & 0xFFFF_FFFF),
        (REG["CAPS"] + 4, CAPS_VALUE >> 32),
        (REG["CORE_STATUS"], 0),
        (REG["HPS_NOTIFY"], 0),
        (REG["HPS_NOTIFY"] + 4, 0),
    ):
        _, s1_r = await mb.cycle(
            soft_reset=1,
            s0_en=1, s0_addr=WORD["CORE_STATUS"], s0_wen=1,
            s0_wdata=0xDEAD_BEEF_DEAD_BEEF,
            s1_en=1, s1_addr=addr, s1_wen=0,
        )
        assert s1_r == expected, f"soft_reset s1 read {addr:#x} got {s1_r:#x}"

    # Concurrent s1 writes during soft_reset must also be suppressed.
    await mb.cycle(
        soft_reset=1,
        s1_en=1, s1_addr=REG["ENTRY_PC"], s1_wen=1, s1_wdata=0x1234_5678,
    )
    await mb.cycle(
        soft_reset=1,
        s1_en=1, s1_addr=REG["DOORBELL"], s1_wen=1, s1_wdata=1,
    )

    # Release soft_reset: all protocol registers must be zero and usable again.
    await mb.idle(1)
    assert _int(dut.irq.value) == 0
    assert _int(dut.irq_hps.value) == 0
    for name in _ZERO_NAMES:
        assert await mb.core_read(WORD[name]) == 0, f"core {name} not cleared"
        assert await hps_read64(mb, name) == 0, f"HPS {name} not cleared"

    # Fresh doorbell + HPS_NOTIFY work from zeroed counters.
    await hps_write64(mb, "REQ_META", (1 << 32) | 1)
    await mb.hps_write(REG["DOORBELL"], 1)
    await mb.core_write(WORD["HPS_NOTIFY"], 1)
    assert _int(dut.irq.value) == 1
    assert _int(dut.irq_hps.value) == 1
    assert await mb.core_read(WORD["DOORBELL_COUNT"]) == 1
    assert await hps_read64(mb, "HPS_NOTIFY") == (1 << 32) | 1


@cocotb.test()
async def test_bidirectional_randomized_torture_5000_cycles(dut):
    """5000-cycle reproducible randomized scoreboard exercising concurrent
    HPS->core doorbells/ACKs, core->HPS notifications/W1C, reads on both
    ports, partial byte enables, soft_reset, and hard reset."""
    mb = Mailbox(dut)
    await mb.reset()

    rng = random.Random(0x50C1_B1D1)

    def merge_bytes(cur, be, data):
        out = cur
        for lane in range(8):
            if (be >> lane) & 1:
                mask = 0xFF << (8 * lane)
                out = (out & ~mask) | (data & mask)
        return out

    # Reference model state matching ingrid_mailbox.sv exactly.
    st = {
        "stage_entry_pc": 0,
        "stage_img_base": 0,
        "stage_img_len": 0,
        "stage_req_meta": 0,
        "shadow_entry_pc": 0,
        "shadow_img_base": 0,
        "shadow_img_len": 0,
        "shadow_req_meta": 0,
        "pending": 0,
        "pending_seq": 0,
        "overrun": 0,
        "ack_error": 0,
        "core_status": 0,
        "doorbell_count": 0,
        "hps_pending": 0,
        "hps_notify_count": 0,
        "s0_readdata": 0,
        "s1_readdata": 0,
    }

    def s0_comb(word):
        if word == WORD["ID"]:
            return ID_VALUE
        if word == WORD["CAPS"]:
            return CAPS_VALUE
        if word == WORD["ENTRY_PC"]:
            return st["shadow_entry_pc"]
        if word == WORD["IMG_BASE"]:
            return st["shadow_img_base"]
        if word == WORD["IMG_LEN"]:
            return st["shadow_img_len"]
        if word == WORD["REQ_META"]:
            return st["shadow_req_meta"]
        if word == WORD["IRQ_STATUS"]:
            return (
                (st["pending_seq"] << 32)
                | (st["ack_error"] << 2)
                | (st["overrun"] << 1)
                | st["pending"]
            )
        if word == WORD["CORE_STATUS"]:
            return st["core_status"]
        if word == WORD["DOORBELL_COUNT"]:
            return st["doorbell_count"]
        if word == WORD["HPS_NOTIFY"]:
            return (st["hps_notify_count"] << 32) | st["hps_pending"]
        return 0

    def s1_comb(addr):
        idx = (addr >> 3) & 0x1F
        high = (addr >> 2) & 1
        if idx == WORD["ID"]:
            val = ID_VALUE
        elif idx == WORD["CAPS"]:
            val = CAPS_VALUE
        elif idx == WORD["ENTRY_PC"]:
            val = st["stage_entry_pc"]
        elif idx == WORD["IMG_BASE"]:
            val = st["stage_img_base"]
        elif idx == WORD["IMG_LEN"]:
            val = st["stage_img_len"]
        elif idx == WORD["REQ_META"]:
            val = st["stage_req_meta"]
        elif idx == WORD["IRQ_STATUS"]:
            val = (
                (st["pending_seq"] << 32)
                | (st["ack_error"] << 2)
                | (st["overrun"] << 1)
                | st["pending"]
            )
        elif idx == WORD["CORE_STATUS"]:
            val = st["core_status"]
        elif idx == WORD["DOORBELL_COUNT"]:
            val = st["doorbell_count"]
        elif idx == WORD["HPS_NOTIFY"]:
            val = (st["hps_notify_count"] << 32) | st["hps_pending"]
        else:
            val = 0
        return (val >> 32) if high else (val & 0xFFFF_FFFF)

    s0_words = list(WORD.values()) + [12, 31]
    s1_addrs = [off + h for off in REG.values() for h in (0, 4)] + [0x60, 0xFC]

    for cyc in range(5000):
        hard_rst = 1 if rng.randrange(400) == 0 else 0
        soft_rst = 1 if (not hard_rst and rng.randrange(140) == 0) else 0

        # Choose s0 op (bias toward active protocol ops + reads).
        r0 = rng.randrange(10)
        if r0 < 2:
            s0_en, s0_wen, s0_addr, s0_wdata, s0_be = 0, 0, 0, 0, 0xFF
        elif r0 < 5:
            s0_en, s0_wen = 1, 0
            s0_addr = rng.choice(s0_words)
            s0_wdata, s0_be = 0, 0xFF
        else:
            s0_en, s0_wen = 1, 1
            op = rng.randrange(5)
            if op == 0:
                s0_addr = WORD["HPS_NOTIFY"]
                s0_wdata = rng.choice([0, 1, 0xFFFF_FFFF_FFFF_FFFE, 0xFFFF_FFFF_FFFF_FFFF])
                s0_be = rng.choice([0x00, 0x01, 0x02, 0xFE, 0xFF])
            elif op == 1:
                s0_addr = WORD["ACK"]
                # Bias 60% toward matching pending_seq so doorbells cycle rapidly.
                seq = st["pending_seq"] if rng.randrange(5) < 3 else rng.getrandbits(32)
                s0_wdata = (seq << 32) | rng.getrandbits(32)
                s0_be = rng.choice([0x00, 0xFF])
            elif op == 2:
                s0_addr = WORD["CORE_STATUS"]
                s0_wdata = rng.getrandbits(64)
                s0_be = rng.randrange(256)
            else:
                s0_addr = rng.choice(s0_words)
                s0_wdata = rng.getrandbits(64)
                s0_be = rng.randrange(256)

        # Choose s1 op.
        r1 = rng.randrange(10)
        if r1 < 2:
            s1_en, s1_wen, s1_addr, s1_wdata, s1_be = 0, 0, 0, 0, 0xF
        elif r1 < 5:
            s1_en, s1_wen = 1, 0
            s1_addr = rng.choice(s1_addrs)
            s1_wdata, s1_be = 0, 0xF
        else:
            s1_en, s1_wen = 1, 1
            op = rng.randrange(6)
            if op == 0:
                s1_addr = REG["HPS_NOTIFY"] + rng.choice([0, 0, 0, 4])
                s1_wdata = rng.choice([0, 1, 0xFFFF_FFFE, 0xFFFF_FFFF])
                s1_be = rng.choice([0x0, 0x1, 0x2, 0xE, 0xF])
            elif op == 1:
                s1_addr = REG["DOORBELL"] + rng.choice([0, 4])
                s1_wdata = rng.getrandbits(32)
                s1_be = rng.choice([0x0, 0x1, 0x8, 0xF])
            elif op == 2:
                s1_addr = REG["IRQ_STATUS"] + rng.choice([0, 0, 4])
                s1_wdata = rng.choice([0, 0b010, 0b100, 0b110, 0xFFFF_FFFF])
                s1_be = rng.choice([0x0, 0x1, 0x2, 0xF])
            elif op == 3:
                s1_addr = rng.choice([
                    REG["ENTRY_PC"], REG["ENTRY_PC"] + 4,
                    REG["IMG_BASE"], REG["IMG_BASE"] + 4,
                    REG["IMG_LEN"], REG["IMG_LEN"] + 4,
                    REG["REQ_META"], REG["REQ_META"] + 4,
                ])
                s1_wdata = rng.getrandbits(32)
                s1_be = rng.randrange(16)
            else:
                s1_addr = rng.choice(s1_addrs)
                s1_wdata = rng.getrandbits(32)
                s1_be = rng.randrange(16)

        dut.reset.value = hard_rst
        s0_obs, s1_obs = await mb.cycle(
            s0_en=s0_en, s0_addr=s0_addr, s0_wen=s0_wen, s0_wdata=s0_wdata, s0_be=s0_be,
            s1_en=s1_en, s1_addr=s1_addr, s1_wen=s1_wen, s1_wdata=s1_wdata, s1_be=s1_be,
            soft_reset=soft_rst,
        )

        # Advance reference model using pre-edge snapshot.
        nxt = dict(st)
        if hard_rst:
            for k in nxt:
                nxt[k] = 0
        elif soft_rst:
            for k in nxt:
                if k != "s1_readdata":
                    nxt[k] = 0
            if s1_en and not s1_wen:
                idx = (s1_addr >> 3) & 0x1F
                if idx in (WORD["ID"], WORD["CAPS"]):
                    nxt["s1_readdata"] = s1_comb(s1_addr)
                else:
                    nxt["s1_readdata"] = 0
        else:
            if s0_en and not s0_wen:
                nxt["s0_readdata"] = s0_comb(s0_addr)
            if s1_en and not s1_wen:
                nxt["s1_readdata"] = s1_comb(s1_addr)

            # s1 writes
            if s1_en and s1_wen and s1_be != 0:
                idx = (s1_addr >> 3) & 0x1F
                high = (s1_addr >> 2) & 1
                be64 = (s1_be << 4) if high else s1_be
                wd64 = (s1_wdata << 32) if high else s1_wdata
                if idx == WORD["ENTRY_PC"]:
                    nxt["stage_entry_pc"] = merge_bytes(st["stage_entry_pc"], be64, wd64)
                elif idx == WORD["IMG_BASE"]:
                    nxt["stage_img_base"] = merge_bytes(st["stage_img_base"], be64, wd64)
                elif idx == WORD["IMG_LEN"]:
                    nxt["stage_img_len"] = merge_bytes(st["stage_img_len"], be64, wd64)
                elif idx == WORD["REQ_META"]:
                    nxt["stage_req_meta"] = merge_bytes(st["stage_req_meta"], be64, wd64)
                elif idx == WORD["DOORBELL"]:
                    if not st["pending"]:
                        nxt["shadow_entry_pc"] = st["stage_entry_pc"]
                        nxt["shadow_img_base"] = st["stage_img_base"]
                        nxt["shadow_img_len"] = st["stage_img_len"]
                        nxt["shadow_req_meta"] = st["stage_req_meta"]
                        nxt["pending"] = 1
                        nxt["pending_seq"] = (st["stage_req_meta"] >> 32) & 0xFFFF_FFFF
                        nxt["doorbell_count"] = (st["doorbell_count"] + 1) & 0xFFFF_FFFF_FFFF_FFFF
                    else:
                        nxt["overrun"] = 1
                elif idx == WORD["IRQ_STATUS"]:
                    if not high and (s1_be & 1):
                        if (s1_wdata >> 1) & 1:
                            nxt["overrun"] = 0
                        if (s1_wdata >> 2) & 1:
                            nxt["ack_error"] = 0

            # s0 writes (evaluated after s1 in always_ff)
            if s0_en and s0_wen and s0_be != 0:
                if s0_addr == WORD["ACK"]:
                    if st["pending"] and (((s0_wdata >> 32) & 0xFFFF_FFFF) == st["pending_seq"]):
                        nxt["pending"] = 0
                    else:
                        nxt["ack_error"] = 1
                elif s0_addr == WORD["CORE_STATUS"]:
                    nxt["core_status"] = merge_bytes(st["core_status"], s0_be, s0_wdata)

            # HPS_NOTIFY (core set wins over HPS W1C)
            core_set = (
                s0_en and s0_wen and s0_addr == WORD["HPS_NOTIFY"]
                and (s0_be & 1) and (s0_wdata & 1)
            )
            hps_clr = (
                s1_en and s1_wen and ((s1_addr >> 3) & 0x1F) == WORD["HPS_NOTIFY"]
                and (((s1_addr >> 2) & 1) == 0) and (s1_be & 1) and (s1_wdata & 1)
            )
            if core_set:
                nxt["hps_pending"] = 1
                nxt["hps_notify_count"] = (st["hps_notify_count"] + 1) & 0xFFFF_FFFF
            elif hps_clr:
                nxt["hps_pending"] = 0

        st = nxt
        assert _int(dut.irq.value) == st["pending"], f"cycle {cyc}: irq mismatch"
        assert _int(dut.irq_hps.value) == st["hps_pending"], f"cycle {cyc}: irq_hps mismatch"
        assert s0_obs == st["s0_readdata"], (
            f"cycle {cyc}: s0_readdata {s0_obs:#x} != {st['s0_readdata']:#x}"
        )
        assert s1_obs == st["s1_readdata"], (
            f"cycle {cyc}: s1_readdata {s1_obs:#x} != {st['s1_readdata']:#x}"
        )

    dut.reset.value = 0
    dut.soft_reset.value = 0
