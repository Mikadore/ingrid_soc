"""Whole-core Cocotb verification of RV64 Zba + RV64 Zbs on `ingrid_spade_core`.

Covers:
  1. All 8 RV64 Zba instructions (add.uw / zext.w, sh1add, sh2add, sh3add,
     sh1add.uw, sh2add.uw, sh3add.uw, slli.uw) across negative upper-32-bit
     inputs, 64-bit overflow (no 32-bit sign extension), shamt 0/1/31/32/63,
     rd=x0, minstret retirement, mixed 16-bit C / 8-byte straddlers, and
     Avalon stalls / multi-cycle read latency.
  2. All 8 RV64 Zbs instructions (bclr, bclri, bext, bexti, binv, binvi,
     bset, bseti) across bit positions 0/31/32/63, rs2>=64 wraparound,
     rd=x0, minstret retirement, and Avalon stalls / multi-cycle read latency.
  3. Illegal neighboring encodings (Zbc clmul/clmulr/clmulh and invalid
     funct7/funct6/funct3 neighbors) trapping Illegal Instruction (cause 2)
     with exact mtval and zero rd clobber.
  4. QEMU differential cross-check (`-cpu rv64,c=true,zba=true,zbb=true,zbs=true,a=true`)
     matching all architectural registers bit-for-bit across two edge corpora.
"""

from __future__ import annotations

import cocotb

from sim.ref import qemu_reference as qref
from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MINSTRET,
    CSR_MTVAL,
    CSR_MTVEC,
    MASK64,
)
from sim.test.spade_core_harness import (
    StallPattern,
    addi,
    csrrs,
    csrrw,
    lui,
    mailbox_store,
    mret,
    r_type,
    run_core,
    s_type,
    slli,
)

TRAP_HANDLER = 0x400
MASK32 = 0xFFFF_FFFF
QEMU_USABLE, QEMU_REASON = qref.qemu_available()
QEMU_CPU = "rv64,c=true,zba=true,zbb=true,zbs=true,a=true"


def _li32(rd: int, value: int) -> list[int]:
    """Load a signed 32-bit value (sign-extended to 64 bits) into rd."""
    lo = value & 0xFFF
    hi = (value >> 12) & 0xFFFFF
    if lo >= 0x800:
        hi = (hi + 1) & 0xFFFFF
        lo -= 0x1000
    return [lui(rd, hi), addi(lo, rd, rd)]


def _li64(rd: int, value: int) -> list[int]:
    """Load an arbitrary 64-bit constant into rd using RV64I base instructions."""
    value &= MASK64
    hi32 = (value >> 32) & MASK32
    lo32 = value & MASK32
    # Construct hi32, shift up, then insert lo32 in 11-bit chunks (unsigned addi).
    insns = _li32(rd, hi32)
    insns.append(slli(rd, rd, 11))
    insns.append(addi((lo32 >> 21) & 0x7FF, rd, rd))
    insns.append(slli(rd, rd, 11))
    insns.append(addi((lo32 >> 10) & 0x7FF, rd, rd))
    insns.append(slli(rd, rd, 10))
    insns.append(addi(lo32 & 0x3FF, rd, rd))
    return insns


def _c_nop() -> int:
    return 0x0001


def _pack_stream(items: list[tuple[int, int]]) -> bytes:
    out = bytearray()
    for w, v in items:
        out += v.to_bytes(w, "little")
    return bytes(out)


# --- RV64 Zba encoders ---
def _add_uw(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0000100, rs2, rs1, 0b000, rd, 0x3B)


def _zext_w(rd: int, rs1: int) -> int:
    return _add_uw(rd, rs1, 0)


def _sh1add(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010000, rs2, rs1, 0b010, rd, 0x33)


def _sh2add(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010000, rs2, rs1, 0b100, rd, 0x33)


def _sh3add(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010000, rs2, rs1, 0b110, rd, 0x33)


def _sh1add_uw(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010000, rs2, rs1, 0b010, rd, 0x3B)


def _sh2add_uw(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010000, rs2, rs1, 0b100, rd, 0x3B)


def _sh3add_uw(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010000, rs2, rs1, 0b110, rd, 0x3B)


def _slli_uw(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return (0b000010 << 26) | (shamt << 20) | (rs1 << 15) | (0b001 << 12) | (rd << 7) | 0x1B


# --- RV64 Zbs encoders ---
def _bclr(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0100100, rs2, rs1, 0b001, rd, 0x33)


def _bext(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0100100, rs2, rs1, 0b101, rd, 0x33)


def _binv(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0110100, rs2, rs1, 0b001, rd, 0x33)


def _bset(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0010100, rs2, rs1, 0b001, rd, 0x33)


def _bclri(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return (0b010010 << 26) | (shamt << 20) | (rs1 << 15) | (0b001 << 12) | (rd << 7) | 0x13


def _bexti(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return (0b010010 << 26) | (shamt << 20) | (rs1 << 15) | (0b101 << 12) | (rd << 7) | 0x13


def _binvi(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return (0b011010 << 26) | (shamt << 20) | (rs1 << 15) | (0b001 << 12) | (rd << 7) | 0x13


def _bseti(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return (0b001010 << 26) | (shamt << 20) | (rs1 << 15) | (0b001 << 12) | (rd << 7) | 0x13


@cocotb.test()
async def zba_all_8_ops_edges_uw_zextw_rd_x0_and_straddlers_under_stalls(dut):
    """Execute all 8 RV64 Zba ops with negative upper 32 bits, 64-bit wrap, rd=x0, and C straddlers."""
    a = 0xFFFF_FFFF_8000_0005  # negative upper 32 bits + bit 31 set
    b = 0x7FFF_FFFF_FFFF_FFF0  # exercises 64-bit carry out of bit 63
    c = 0xDEAD_BEEF_FFFF_FFFF  # garbage upper 32 bits + all-ones low 32 bits

    items: list[tuple[int, int]] = []
    for w in _li64(4, a):
        items.append((4, w))
    for w in _li64(5, b):
        items.append((4, w))
    for w in _li64(6, c):
        items.append((4, w))

    # Capture minstret before the Zba sequence so we verify exact 1-per-insn retirement.
    items.append((4, csrrs(28, CSR_MINSTRET, 0)))

    zba_seq: list[tuple[int, int]] = [
        (2, _c_nop()),                     # shift to halfword alignment (straddlers at pc%8==6!)
        (4, _zext_w(7, 4)),                # zext.w (add.uw rd, rs1, x0)
        (4, _add_uw(8, 6, 5)),             # add.uw with 64-bit wrap, no 32-bit sext
        (4, _sh1add(9, 4, 5)),             # sh1add
        (4, _sh2add(10, 4, 5)),            # sh2add
        (4, _sh3add(11, 4, 5)),            # sh3add
        (4, _sh1add_uw(12, 4, 5)),         # sh1add.uw (upper 32 of x4 zeroed)
        (4, _sh2add_uw(13, 4, 5)),         # sh2add.uw
        (4, _sh3add_uw(14, 4, 5)),         # sh3add.uw
        (4, _slli_uw(15, 4, 0)),           # slli.uw shamt=0
        (4, _slli_uw(16, 4, 1)),           # slli.uw shamt=1 (bit 31 -> bit 32)
        (4, _slli_uw(17, 4, 31)),          # slli.uw shamt=31
        (4, _slli_uw(18, 4, 32)),          # slli.uw shamt=32 (6-bit shamt!)
        (4, _slli_uw(19, 4, 63)),          # slli.uw shamt=63 (bit 0 -> bit 63)
        (4, _add_uw(0, 4, 5)),             # rd=x0 discarded, minstret+=1
        (4, _sh3add(0, 4, 5)),             # rd=x0 discarded, minstret+=1
        (4, _slli_uw(0, 6, 32)),           # rd=x0 discarded, minstret+=1
        (2, _c_nop()),                     # restore 4-byte alignment
    ]
    items.extend(zba_seq)
    items.append((4, csrrs(29, CSR_MINSTRET, 0)))
    items.append((4, mailbox_store()))

    res = await run_core(
        dut,
        [],
        program_bytes=_pack_stream(items),
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
    )
    res.assert_completed()

    a_uw = a & MASK32
    c_uw = c & MASK32
    assert res.reg(0) == 0
    assert res.reg(7) == a_uw == 0x0000_0000_8000_0005
    assert res.reg(8) == ((c_uw + b) & MASK64)
    assert res.reg(9) == ((((a << 1) & MASK64) + b) & MASK64)
    assert res.reg(10) == ((((a << 2) & MASK64) + b) & MASK64)
    assert res.reg(11) == ((((a << 3) & MASK64) + b) & MASK64)
    assert res.reg(12) == ((((a_uw << 1) & MASK64) + b) & MASK64)
    assert res.reg(13) == ((((a_uw << 2) & MASK64) + b) & MASK64)
    assert res.reg(14) == ((((a_uw << 3) & MASK64) + b) & MASK64)
    assert res.reg(15) == a_uw
    assert res.reg(16) == ((a_uw << 1) & MASK64)
    assert res.reg(17) == ((a_uw << 31) & MASK64)
    assert res.reg(18) == ((a_uw << 32) & MASK64)
    assert res.reg(19) == ((a_uw << 63) & MASK64)
    # minstret delta = csrrs(x28) itself (1) + len(zba_seq) instructions.
    assert res.reg(29) - res.reg(28) == len(zba_seq) + 1


@cocotb.test()
async def zbs_all_8_ops_edges_wraparound_rd_x0_and_straddlers_under_stalls(dut):
    """Execute all 8 RV64 Zbs ops across bit 0/31/32/63, rs2>=64 wraparound, rd=x0, and C straddlers."""
    base = 0x8000_0001_8000_0001  # bits 0, 31, 32, 63 set
    idx64 = 64                    # wraps to 0
    idx95 = 95                    # wraps to 31
    idx96 = 96                    # wraps to 32
    idx_neg1 = MASK64             # -1 wraps to 63
    idx_big = 0x1234_5678_0000_0045  # wraps to 5

    items: list[tuple[int, int]] = []
    for reg, val in (
        (4, base),
        (5, idx64),
        (6, idx95),
        (7, idx96),
        (8, idx_neg1),
        (9, idx_big),
    ):
        for w in _li64(reg, val):
            items.append((4, w))

    items.append((4, csrrs(28, CSR_MINSTRET, 0)))

    zbs_seq: list[tuple[int, int]] = [
        (2, _c_nop()),                    # shift to halfword alignment (straddlers!)
        # Register forms with rs2 >= 64 wraparound
        (4, _bclr(10, 4, 5)),             # clear bit 64%64 = 0
        (4, _bclr(11, 4, 8)),             # clear bit (-1)%64 = 63
        (4, _bset(12, 4, 9)),             # set bit 5 (from 0x1234_5678_0000_0045)
        (4, _binv(13, 4, 6)),             # invert bit 95%64 = 31 (1 -> 0)
        (4, _binv(14, 13, 6)),            # invert bit 31 again (0 -> 1, restores base!)
        (4, _bext(15, 4, 7)),             # extract bit 96%64 = 32 (-> 1)
        (4, _bext(16, 4, 9)),             # extract bit 5 (-> 0)
        (4, _bext(17, 4, 8)),             # extract bit 63 (-> 1, strictly 0/1 not sign-ext!)
        # Immediate forms on bit 0, 31, 32, 63
        (4, _bclri(18, 4, 32)),           # clear bit 32
        (4, _bseti(19, 0, 63)),           # set bit 63 in x0 -> 0x8000_0000_0000_0000
        (4, _binvi(20, 4, 0)),            # invert bit 0
        (4, _binvi(21, 4, 63)),           # invert bit 63
        (4, _bexti(22, 4, 0)),            # extract bit 0 (-> 1)
        (4, _bexti(23, 4, 31)),           # extract bit 31 (-> 1)
        (4, _bexti(24, 4, 62)),           # extract bit 62 (-> 0)
        (4, _bexti(25, 4, 63)),           # extract bit 63 (-> 1)
        # rd=x0 discarded
        (4, _bset(0, 4, 5)),
        (4, _bclri(0, 4, 0)),
        (4, _binvi(0, 4, 63)),
        (4, _bexti(0, 4, 63)),
        (2, _c_nop()),
    ]
    items.extend(zbs_seq)
    items.append((4, csrrs(29, CSR_MINSTRET, 0)))
    items.append((4, mailbox_store()))

    res = await run_core(
        dut,
        [],
        program_bytes=_pack_stream(items),
        stall=StallPattern(period=4, stall=1),
        read_latency=2,
    )
    res.assert_completed()

    assert res.reg(0) == 0
    assert res.reg(10) == (base & ~(1 << 0))
    assert res.reg(11) == (base & ~(1 << 63))
    assert res.reg(12) == (base | (1 << 5))
    assert res.reg(13) == (base ^ (1 << 31))
    assert res.reg(14) == base
    assert res.reg(15) == 1
    assert res.reg(16) == 0
    assert res.reg(17) == 1
    assert res.reg(18) == (base & ~(1 << 32))
    assert res.reg(19) == (1 << 63)
    assert res.reg(20) == (base ^ (1 << 0))
    assert res.reg(21) == (base ^ (1 << 63))
    assert res.reg(22) == 1
    assert res.reg(23) == 1
    assert res.reg(24) == 0
    assert res.reg(25) == 1
    assert res.reg(29) - res.reg(28) == len(zbs_seq) + 1


@cocotb.test()
async def illegal_neighboring_zba_zbs_and_zbc_encodings_trap_cause2(dut):
    """Zbc (clmul*) and non-matching Zba/Zbs neighbors trap Illegal (cause 2) without clobbering rd."""
    handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MTVAL, 0),
        addi(1, 29, 29),
        addi(4, 21, 23),
        csrrw(0, CSR_MEPC, 23),
        mret(),
    ]
    illegal_cases = [
        ("zbc clmul", r_type(0b0000101, 3, 2, 0b001, 5, 0x33)),
        ("zbc clmulr", r_type(0b0000101, 3, 2, 0b010, 5, 0x33)),
        ("zbc clmulh", r_type(0b0000101, 3, 2, 0b011, 5, 0x33)),
        ("op zba f7=0010000 f3=000", r_type(0b0010000, 3, 2, 0b000, 5, 0x33)),
        ("op zba f7=0010000 f3=001", r_type(0b0010000, 3, 2, 0b001, 5, 0x33)),
        ("op zba f7=0010000 f3=011", r_type(0b0010000, 3, 2, 0b011, 5, 0x33)),
        ("op zba f7=0010000 f3=101", r_type(0b0010000, 3, 2, 0b101, 5, 0x33)),
        ("op zba f7=0010000 f3=111", r_type(0b0010000, 3, 2, 0b111, 5, 0x33)),
        ("op-32 f7=0000100 f3=001", r_type(0b0000100, 3, 2, 0b001, 5, 0x3B)),
        ("op-32 f7=0000100 f3=010", r_type(0b0000100, 3, 2, 0b010, 5, 0x3B)),
        ("op-32 f7=0010000 f3=000", r_type(0b0010000, 3, 2, 0b000, 5, 0x3B)),
        ("op-32 f7=0010000 f3=001", r_type(0b0010000, 3, 2, 0b001, 5, 0x3B)),
        ("op-32 f7=0010000 f3=101", r_type(0b0010000, 3, 2, 0b101, 5, 0x3B)),
        ("op-imm-32 f6=000010 f3=101", (0b000010 << 26) | (5 << 20) | (2 << 15) | (0b101 << 12) | (5 << 7) | 0x1B),
        ("op-imm-32 f6=000011 f3=001", (0b000011 << 26) | (5 << 20) | (2 << 15) | (0b001 << 12) | (5 << 7) | 0x1B),
        ("op zbs f7=0010100 f3=101", r_type(0b0010100, 3, 2, 0b101, 5, 0x33)),
        ("op zbs f7=0110100 f3=101", r_type(0b0110100, 3, 2, 0b101, 5, 0x33)),
        ("op zbs f7=0100100 f3=000", r_type(0b0100100, 3, 2, 0b000, 5, 0x33)),
        ("op-imm f6=001010 f3=101 shamt=0", (0b001010 << 26) | (0 << 20) | (2 << 15) | (0b101 << 12) | (5 << 7) | 0x13),
        ("op-imm f6=011010 f3=101 shamt=0", (0b011010 << 26) | (0 << 20) | (2 << 15) | (0b101 << 12) | (5 << 7) | 0x13),
        ("op-imm f6=010011 f3=001", (0b010011 << 26) | (7 << 20) | (2 << 15) | (0b001 << 12) | (5 << 7) | 0x13),
        ("op-imm f6=010011 f3=101", (0b010011 << 26) | (7 << 20) | (2 << 15) | (0b101 << 12) | (5 << 7) | 0x13),
    ]
    extra = {TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)}
    for label, bad_word in illegal_cases:
        setup = _li32(10, TRAP_HANDLER) + [
            csrrw(0, CSR_MTVEC, 10),
            addi(0, 0, 29),
            addi(0x555, 0, 5),  # sentinel in rd=x5 must survive the illegal trap
            addi(0x123, 0, 2),
            addi(0x456, 0, 3),
        ]
        fault_pc = len(setup) * 4
        prog = setup + [bad_word, mailbox_store()]
        res = await run_core(dut, prog, extra_words=extra)
        res.assert_completed()
        assert res.reg(29) == 1, f"{label}: expected 1 trap, got {res.reg(29)}"
        assert res.reg(20) == CAUSE_ILLEGAL, f"{label}: mcause={res.reg(20)} != {CAUSE_ILLEGAL}"
        assert res.reg(21) == fault_pc, f"{label}: mepc={res.reg(21):#x} != {fault_pc:#x}"
        assert res.reg(22) == bad_word, f"{label}: mtval={res.reg(22):#x} != {bad_word:#x}"
        assert res.reg(5) == 0x555, f"{label}: trapped instruction clobbered rd x5={res.reg(5):#x}"


async def _run_qemu_diff(dut, body_items: list[tuple[int, int]], label: str) -> None:
    if not QEMU_USABLE:
        raise RuntimeError(QEMU_REASON)
    body = _pack_stream(body_items)
    first_dump_pc = len(body)
    epilogue = _pack_stream([
        (4, addi(93, 0, 17)),          # a7 = 93 (exit)
        (4, addi(0, 0, 10)),           # a0 = 0
        (4, lui(30, 2)),               # x30 = 0x2000 (QEMU RW data segment)
        (4, addi(0x7F0, 30, 30)),      # x30 = 0x27F0
        (4, s_type(0, 0, 30, 3)),      # sd x0, 0(x30) -> core stops here
        (4, 0x00000073),               # ecall (QEMU exits 0)
    ])
    full_bytes = body + epilogue
    expected = qref.run_reference_bytes(full_bytes, first_dump_pc, cpu=QEMU_CPU)
    res = await run_core(dut, [], program_bytes=full_bytes, completion_address=0x27F0)
    res.assert_completed()
    for idx in range(32):
        if idx in (10, 17, 30):
            continue
        assert res.reg(idx) == expected[idx], (
            f"{label} QEMU diff mismatch x{idx}: "
            f"core={res.reg(idx):#018x}, qemu={expected[idx]:#018x}"
        )


@cocotb.test(skip=not QEMU_USABLE)
async def qemu_differential_all_16_zba_zbs_with_mixed_c_and_edges(dut):
    """Cross-check all 16 RV64 Zba + Zbs instructions against QEMU bit-for-bit."""
    items: list[tuple[int, int]] = [
        # Zero sp(x2)/gp(x3) so qemu-user and core start identically.
        (4, addi(0, 0, 2)),
        (4, addi(0, 0, 3)),
    ]
    for reg, val in (
        (4, 0xFFFF_FFFF_8000_0005),  # negative upper 32 bits, bit 31 = 1
        (5, 0x7FFF_FFFF_FFFF_FFF0),  # near-overflow 64-bit value
        (6, 0xDEAD_BEEF_CAFE_BABE),  # mixed upper & lower 32 bits
        (7, 95),                     # rs2 >= 64 -> wraps to bit 31
        (8, 0xFFFF_FFFF_FFFF_FFC0),  # wraps to bit 0
        (9, 127),                    # wraps to bit 63
    ):
        for w in _li64(reg, val):
            items.append((4, w))

    items.extend([
        # All 8 Zba ops (+ zext.w)
        (4, _add_uw(11, 4, 5)),
        (4, _zext_w(12, 6)),
        (4, _sh1add(13, 4, 5)),
        (4, _sh2add(14, 4, 5)),
        (4, _sh3add(15, 4, 5)),
        (2, _c_nop()),               # shift alignment so following 32-bit insns straddle 8B!
        (4, _sh1add_uw(16, 4, 5)),
        (4, _sh2add_uw(18, 4, 5)),
        (4, _sh3add_uw(19, 4, 5)),
        (4, _slli_uw(20, 4, 33)),
        # All 8 Zbs ops
        (4, _bclr(21, 6, 7)),        # clear bit 31
        (4, _bclri(22, 6, 63)),      # clear bit 63
        (4, _bext(23, 4, 9)),        # extract bit 63 (-> 1)
        (4, _bexti(24, 6, 32)),      # extract bit 32
        (4, _binv(25, 6, 8)),        # invert bit 0
        (4, _binvi(26, 4, 31)),      # invert bit 31
        (4, _bset(27, 4, 7)),        # set bit 31
        (4, _bseti(28, 6, 0)),       # set bit 0
        # Boundary slli.uw shamt=63 and bext bit 0
        (4, _slli_uw(29, 4, 63)),
        (4, _bext(31, 4, 8)),
        (2, _c_nop()),               # keep epilogue 4-byte aligned
    ])
    await _run_qemu_diff(dut, items, "Zba+Zbs corpus 1")


@cocotb.test(skip=not QEMU_USABLE)
async def qemu_differential_zba_zbs_second_edge_corpus(dut):
    """Cross-check Zba/Zbs corner operands (0, -1, bit 31/32, shamt 0/31/32/63) against QEMU."""
    items: list[tuple[int, int]] = [
        (4, addi(0, 0, 2)),
        (4, addi(0, 0, 3)),
    ]
    for reg, val in (
        (4, 0xFFFF_FFFF_FFFF_FFFF),
        (5, 0x8000_0000_0000_0000),
        (6, 0x0000_0001_7FFF_FFFF),
        (7, 96),                     # wraps to bit 32
        (8, 64),                     # wraps to bit 0
        (9, 0x5555_AAAA_0000_003F),  # wraps to bit 63
    ):
        for w in _li64(reg, val):
            items.append((4, w))

    items.extend([
        (4, _add_uw(11, 4, 4)),
        (4, _sh1add(12, 5, 4)),
        (4, _sh2add(13, 6, 5)),
        (4, _sh3add(14, 4, 6)),
        (4, _sh1add_uw(15, 4, 5)),
        (4, _sh2add_uw(16, 4, 5)),
        (4, _sh3add_uw(18, 4, 5)),
        (4, _slli_uw(19, 4, 0)),
        (4, _slli_uw(20, 4, 31)),
        (4, _slli_uw(21, 4, 32)),
        (4, _bclr(22, 4, 7)),
        (4, _bclri(23, 4, 0)),
        (4, _bext(24, 5, 9)),
        (4, _bexti(25, 6, 31)),
        (4, _binv(26, 5, 8)),
        (4, _binvi(27, 5, 63)),
        (4, _bset(28, 0, 7)),
        (4, _bseti(29, 0, 32)),
        (4, _bexti(31, 5, 32)),
    ])
    await _run_qemu_diff(dut, items, "Zba+Zbs corpus 2")
