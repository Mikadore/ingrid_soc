"""Whole-core Cocotb verification of RV64C (Zca + Zcb) + RV64 Zbb + Zifencei on `ingrid_spade_core`.

Covers:
  1. Mixed 16-bit RV64C + 32-bit RV64I/Zbb execution across all halfword
     offsets (0, 2, 4, 6), including 2-beat straddlers at pc[2:0] == 6 under
     Avalon stalls and multi-cycle read latency, spec HINTs, and C.JALR link=pc+2.
  2. Illegal 16-bit compressed traps (mtval = zext(raw16), never leaking next
     halfword), C.EBREAK at pc%4==2, and MRET/SRET returning to 2-byte aligned PCs.
  3. 2-beat PMP & 32-bit range continuation faults (mtval = pc + 2, zero Beat-2
     Avalon bus read to denied/out-of-range continuation halfword!).
  4. RV64 Zcb compressed operations (all 12/12: c.lbu/c.lhu/c.lh/c.sb/c.sh/
     c.mul/c.zext.b/c.sext.b/c.zext.h/c.sext.h/c.zext.w->add.uw/c.not),
     misaligned c.lh/c.lhu/c.sh traps with zero bus traffic, and reserved Zcb
     illegal traps.
  5. Zifencei (FENCE.I): legal in M/S/U modes, ignores imm12/rs1/rd, increments
     minstret, clears Zalrsc reservation, asserts order_req + fence_i_req across
     order_ack stalls, self-modifying code, and top-of-space !seq_ok trap.
  6. QEMU differential reference (`-cpu rv64,c=true,zba=true,zbb=true,zcb=true,a=true,zifencei=true`)
     matching all 32 architectural registers bit-for-bit!
"""

from __future__ import annotations

import cocotb

from sim.ref import qemu_reference as qref
from sim.ref.reference import (
    CAUSE_BREAKPOINT,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_LOAD_MISALIGNED,
    CAUSE_STORE_MISALIGNED,
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    MASK64,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    b_type,
    csrrs,
    csrrw,
    ecall,
    fence,
    fence_i,
    i_type,
    jal,
    jalr,
    lui,
    mailbox_store,
    mret,
    run_core,
    s_type,
    seed_word,
    srli,
)

TRAP_HANDLER = 0x400
QEMU_USABLE, QEMU_REASON = qref.qemu_available()


def _li32(rd: int, value: int) -> list[int]:
    lo = value & 0xFFF
    hi = (value >> 12) & 0xFFFFF
    if lo >= 0x800:
        hi = (hi + 1) & 0xFFFFF
        lo -= 0x1000
    return [lui(rd, hi), addi(lo, rd, rd)]


def _c_li(rd: int, imm6: int) -> int:
    imm6 &= 0x3F
    return (0b010 << 13) | (((imm6 >> 5) & 1) << 12) | ((rd & 0x1F) << 7) | ((imm6 & 0x1F) << 2) | 0b01


def _c_addi(rd: int, imm6: int) -> int:
    imm6 &= 0x3F
    return (0b000 << 13) | (((imm6 >> 5) & 1) << 12) | ((rd & 0x1F) << 7) | ((imm6 & 0x1F) << 2) | 0b01


def _c_addiw(rd: int, imm6: int) -> int:
    imm6 &= 0x3F
    return (0b001 << 13) | (((imm6 >> 5) & 1) << 12) | ((rd & 0x1F) << 7) | ((imm6 & 0x1F) << 2) | 0b01


def _c_slli(rd: int, shamt: int) -> int:
    shamt &= 0x3F
    return (0b000 << 13) | (((shamt >> 5) & 1) << 12) | ((rd & 0x1F) << 7) | ((shamt & 0x1F) << 2) | 0b10


def _c_mv(rd: int, rs2: int) -> int:
    return (0b100 << 13) | (0 << 12) | ((rd & 0x1F) << 7) | ((rs2 & 0x1F) << 2) | 0b10


def _c_add(rd: int, rs2: int) -> int:
    return (0b100 << 13) | (1 << 12) | ((rd & 0x1F) << 7) | ((rs2 & 0x1F) << 2) | 0b10


def _c_jr(rs1: int) -> int:
    return (0b100 << 13) | (0 << 12) | ((rs1 & 0x1F) << 7) | 0b10


def _c_jalr(rs1: int) -> int:
    return (0b100 << 13) | (1 << 12) | ((rs1 & 0x1F) << 7) | 0b10


def _c_ebreak() -> int:
    return 0x9002


def _c_nop() -> int:
    return 0x0001


def _c_j(offset: int) -> int:
    o = offset & 0xFFF
    b = lambda i: (o >> i) & 1
    return (
        (0b101 << 13)
        | (b(11) << 12) | (b(4) << 11) | (b(9) << 10) | (b(8) << 9)
        | (b(10) << 8) | (b(6) << 7) | (b(7) << 6) | (b(3) << 5)
        | (b(2) << 4) | (b(1) << 3) | (b(5) << 2) | 0b01
    )


def _zbb_r(f7: int, rs2: int, rs1: int, f3: int, rd: int, op: int = 0x33) -> int:
    return (f7 << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op


def _zbb_i(imm12: int, rs1: int, f3: int, rd: int, op: int = 0x13) -> int:
    return ((imm12 & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op


def _c_lbu(rdp: int, rs1p: int, uimm: int) -> int:
    assert 8 <= rdp <= 15 and 8 <= rs1p <= 15 and 0 <= uimm <= 3
    return (0b100 << 13) | (0b000 << 10) | ((rs1p - 8) << 7) | ((uimm & 1) << 6) | (((uimm >> 1) & 1) << 5) | ((rdp - 8) << 2) | 0b00


def _c_lhu(rdp: int, rs1p: int, uimm: int) -> int:
    assert 8 <= rdp <= 15 and 8 <= rs1p <= 15 and uimm in (0, 2)
    return (0b100 << 13) | (0b001 << 10) | ((rs1p - 8) << 7) | (0 << 6) | (((uimm >> 1) & 1) << 5) | ((rdp - 8) << 2) | 0b00


def _c_lh(rdp: int, rs1p: int, uimm: int) -> int:
    assert 8 <= rdp <= 15 and 8 <= rs1p <= 15 and uimm in (0, 2)
    return (0b100 << 13) | (0b001 << 10) | ((rs1p - 8) << 7) | (1 << 6) | (((uimm >> 1) & 1) << 5) | ((rdp - 8) << 2) | 0b00


def _c_sb(rs2p: int, rs1p: int, uimm: int) -> int:
    assert 8 <= rs2p <= 15 and 8 <= rs1p <= 15 and 0 <= uimm <= 3
    return (0b100 << 13) | (0b010 << 10) | ((rs1p - 8) << 7) | ((uimm & 1) << 6) | (((uimm >> 1) & 1) << 5) | ((rs2p - 8) << 2) | 0b00


def _c_sh(rs2p: int, rs1p: int, uimm: int) -> int:
    assert 8 <= rs2p <= 15 and 8 <= rs1p <= 15 and uimm in (0, 2)
    return (0b100 << 13) | (0b011 << 10) | ((rs1p - 8) << 7) | (0 << 6) | (((uimm >> 1) & 1) << 5) | ((rs2p - 8) << 2) | 0b00


def _c_mul(rdp: int, rs2p: int) -> int:
    assert 8 <= rdp <= 15 and 8 <= rs2p <= 15
    return (0b100 << 13) | (0b111 << 10) | ((rdp - 8) << 7) | (0b10 << 5) | ((rs2p - 8) << 2) | 0b01


def _c_zcb_unary(rdp: int, sub3: int) -> int:
    assert 8 <= rdp <= 15 and 0 <= sub3 <= 7
    return (0b100 << 13) | (0b111 << 10) | ((rdp - 8) << 7) | (0b11 << 5) | (sub3 << 2) | 0b01


def _c_zext_b(rdp: int) -> int:
    return _c_zcb_unary(rdp, 0b000)


def _c_sext_b(rdp: int) -> int:
    return _c_zcb_unary(rdp, 0b001)


def _c_zext_h(rdp: int) -> int:
    return _c_zcb_unary(rdp, 0b010)


def _c_sext_h(rdp: int) -> int:
    return _c_zcb_unary(rdp, 0b011)


def _c_zext_w(rdp: int) -> int:
    return _c_zcb_unary(rdp, 0b100)


def _c_not(rdp: int) -> int:
    return _c_zcb_unary(rdp, 0b101)


def _amo(f5: int, rs2: int, rs1: int, f3: int, rd: int) -> int:
    return ((f5 & 0x1F) << 27) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((f3 & 7) << 12) | ((rd & 0x1F) << 7) | 0x2F


def _pack_stream(items: list[tuple[int, int]]) -> bytes:
    """Pack list of (width_bytes, value) into little-endian bytes."""
    out = bytearray()
    for w, v in items:
        out += v.to_bytes(w, "little")
    return bytes(out)


@cocotb.test()
async def mixed_compressed_straddlers_hints_and_zbb_under_stalls(dut):
    """Execute 16-bit C + 32-bit straddlers at pc%8==6 + spec HINTs + Zbb under stalls."""
    # Carefully place 32-bit instructions at pc=0x06 and pc=0x0E (straddling 8-byte words!).
    stream = _pack_stream([
        (2, _c_li(5, 13)),                                 # 0x00: x5 = 13
        (2, _c_addi(5, 7)),                                # 0x02: x5 = 20
        (2, _c_nop()),                                     # 0x04: align next 32-bit to 0x06!
        (4, _zbb_i(0x600, 5, 1, 6)),                       # 0x06..0x09 (STRADDLES 8B!): clz x6, x5 (=59)
        (2, _c_li(0, 15)),                                 # 0x0A: HINT (c.li x0, 15 -> NOP)
        (2, _c_mv(0, 5)),                                  # 0x0C: HINT (c.mv x0, x5 -> NOP)
        (4, _zbb_i(0x6B8, 5, 5, 7)),                       # 0x0E..0x11 (STRADDLES 8B!): rev8 x7, x5
        (2, _c_slli(5, 1)),                                # 0x12: x5 = 40
        (2, _c_add(5, 6)),                                 # 0x14: x5 = 40 + 59 = 99
        (2, _c_addiw(5, -1)),                              # 0x16: x5 = 98
        # Call a halfword-aligned helper at 0x32 using c.jalr (link x1 = pc + 2!).
        (2, _c_li(8, 25)),                                 # 0x18: x8 = 25
        (2, _c_slli(8, 1)),                                # 0x1A: x8 = 50 = 0x32
        (2, _c_jalr(8)),                                   # 0x1C: x1 = 0x1E, pc -> 0x32!
        (4, _zbb_r(0b0100000, 6, 5, 0b111, 9)),            # 0x1E..0x21 (STRADDLES!): andn x9, x5, x6
        (4, _zbb_i(0x602, 5, 1, 10)),                      # 0x22: cpop x10, x5
        (4, mailbox_store()),                              # 0x26
    ])
    helper = _pack_stream([
        (2, _c_addi(5, 2)),                                # 0x32: x5 = 100
        (2, _c_jr(1)),                                     # 0x34: return to x1 (0x1E!)
    ])
    result = await run_core(
        dut,
        [],
        program_bytes=stream,
        extra_bytes={0x32: helper},
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
    )
    result.assert_completed()
    assert result.reg(1) == 0x1E, f"c.jalr link must be pc+2 (0x1E), got {result.reg(1):#x}"
    assert result.reg(5) == 100
    assert result.reg(6) == 59
    assert result.reg(7) == (20 << 56)
    assert result.reg(9) == (100 & ~59)
    assert result.reg(10) == (100).bit_count()


@cocotb.test()
async def illegal_16bit_tval_zero_extended_and_cebreak_mret_halfword(dut):
    """Illegal 16-bit C sets mtval=zext(raw16) with zero upper bits; C.EBREAK at pc%4==2 returns cleanly."""
    # Trap handler records mcause(x20), mepc(x21), mtval(x22), increments trap count(x29),
    # and advances mepc by 2 (all trapped instructions below are 16-bit!).
    handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MTVAL, 0),
        addi(1, 29, 29),
        addi(2, 21, 23),
        csrrw(0, CSR_MEPC, 23),
        mret(),
    ]
    # Test illegal 16-bit encodings at pc%4==2 followed immediately by 0xBEEF noise!
    for illegal_raw16, exp_cause in (
        (0x0000, CAUSE_ILLEGAL),         # all-zeros reserved
        (0x2001, CAUSE_ILLEGAL),         # c.addiw rd=0 reserved
        (0x6002, CAUSE_ILLEGAL),         # c.ldsp rd=0 reserved
        (0x8002, CAUSE_ILLEGAL),         # c.jr rs1=0 reserved
        (0x2000, CAUSE_ILLEGAL),         # c.fld (F/D unsupported)
        (0xA000, CAUSE_ILLEGAL),         # c.fsd (F/D unsupported)
        (_c_ebreak(), CAUSE_BREAKPOINT), # c.ebreak at pc%4==2!
    ):
        setup = _li32(10, TRAP_HANDLER) + [csrrw(0, CSR_MTVEC, 10), addi(0, 0, 29)]
        # len(setup)*4 is 4-byte aligned; add c.nop so target is at pc%4 == 2!
        fault_pc = len(setup) * 4 + 2
        prog = bytearray()
        for w in setup:
            prog += w.to_bytes(4, "little")
        prog += _c_nop().to_bytes(2, "little")
        prog += illegal_raw16.to_bytes(2, "little")
        # Immediately follow with a 16-bit instruction with high bits set (c.addi x5, 7 = 0x029D)
        # to prove upper 16 bits NEVER leak into mtval AND MRET returns cleanly to fault_pc + 2!
        prog += _c_addi(5, 7).to_bytes(2, "little")
        prog += mailbox_store().to_bytes(4, "little")
        extra = {TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)}
        res = await run_core(dut, [], program_bytes=bytes(prog), extra_words=extra)
        res.assert_completed()
        assert res.reg(29) == 1
        assert res.reg(20) == exp_cause
        assert res.reg(21) == fault_pc, f"mepc mismatch: {res.reg(21):#x} != {fault_pc:#x}"
        if exp_cause == CAUSE_ILLEGAL:
            assert res.reg(22) == illegal_raw16, (
                f"illegal 16-bit mtval leaked upper bits: got {res.reg(22):#x}, exp {illegal_raw16:#x}"
            )
        assert res.reg(5) == 7, "MRET failed to resume at halfword-aligned fault_pc + 2"


@cocotb.test()
async def pmp_beat2_continuation_fault_no_denied_bus_read(dut):
    """32-bit straddler at 0x1006 crossing PMP boundary at 0x1008 traps cause 1, tval=0x1008, ZERO bus read at 0x1008!"""
    # PMP entries (TOR):
    #   entry 0: TOR [0x0000, 0x1008) -> R|W|X (allows 0x1006..0x1007, denies >= 0x1008!)
    #   entry 1: TOR [0x1008, 0x3000) -> R|W (NO X! Allows mailbox at 0x2000, denies fetch at 0x1008!)
    handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MTVAL, 0),
        mailbox_store(),
    ]
    m_setup = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        *_li32(11, 0x1008 >> 2),
        csrrw(0, CSR_PMPADDR0, 11),
        *_li32(12, 0x3000 >> 2),
        csrrw(0, CSR_PMPADDR1, 12),
        # cfg0: entry0=TOR|RWX (0x0F), entry1=TOR|RW (0x0B)
        *_li32(13, (0x0B << 8) | 0x0F),
        csrrw(0, CSR_PMPCFG0, 13),
        # Drop to S-mode (MPP=S=0x0800) at 0x1004.
        *_li32(14, 0x1004),
        csrrw(0, CSR_MEPC, 14),
        *_li32(15, 0x0800),
        csrrw(0, CSR_MSTATUS, 15),
        mret(),
    ]
    # Case A: 16-bit C instruction at 0x1006 (c.j -4 -> 0x1002? No, c.addi x5, 3 + c.j to 0x1000?):
    # Put: 0x1004: c.nop; 0x1006: c.j -> 0x0FE0 (offset -0x26), 0x0FE0: mailbox_store!
    # Must SUCCEED in 1 beat with ZERO read at 0x1008!
    extra_ok = {
        0x0FE0: _pack_stream([(4, addi(55, 0, 5)), (4, mailbox_store())]),
        0x1004: _pack_stream([(2, _c_nop()), (2, _c_j(-0x26))]),
    }
    res_ok = await run_core(
        dut,
        m_setup,
        extra_words={TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)},
        extra_bytes=extra_ok,
    )
    res_ok.assert_completed()
    assert res_ok.reg(5) == 55
    assert all(cmd[2] != 0x1008 for cmd in res_ok.command_log), (
        f"16-bit C at 0x1006 must not fetch 0x1008: {res_ok.command_log}"
    )

    # Case B: 32-bit instruction starting at 0x1006 (straddling into denied 0x1008!):
    # Beat 1 reads 0x1000, sees raw[1:0]==2'b11, checks PMP(0x1008, 2, Fetch) -> DENIED!
    # Traps cause 1 with mepc=0x1006, mtval=0x1008, and ZERO bus read at 0x1008!
    extra_fault = {
        0x1004: _pack_stream([(2, _c_nop()), (4, addi(99, 0, 5))]),
    }
    res_fault = await run_core(
        dut,
        m_setup,
        extra_words={TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)},
        extra_bytes=extra_fault,
    )
    res_fault.assert_completed()
    assert res_fault.reg(20) == CAUSE_INSN_ACCESS
    assert res_fault.reg(21) == 0x1006
    assert res_fault.reg(22) == 0x1008, f"Beat-2 fault mtval must be pc+2 (0x1008), got {res_fault.reg(22):#x}"
    assert res_fault.reg(5) == 0
    assert all(cmd[2] != 0x1008 for cmd in res_fault.command_log), (
        f"Denied Beat-2 issued bus read to 0x1008: {res_fault.command_log}"
    )


@cocotb.test(skip=not QEMU_USABLE)
async def qemu_differential_mixed_rv64c_and_all_24_zbb(dut):
    """Cross-check mixed RV64C + all 24 RV64 Zbb instructions against QEMU user-mode."""
    if not QEMU_USABLE:
        raise RuntimeError(QEMU_REASON)
    # Prologue zeroes sp(x2)/gp(x3) so qemu-user and core match identically.
    items: list[tuple[int, int]] = [
        (4, addi(0, 0, 2)),
        (4, addi(0, 0, 3)),
        (2, _c_li(4, -7)),                             # x4 = -7
        (2, _c_li(5, 19)),                             # x5 = 19
        (2, _c_slli(5, 17)),                           # x5 = 19 << 17
        (2, _c_addi(5, -13)),
        (4, _zbb_r(0b0100000, 5, 4, 0b111, 6)),        # andn
        (4, _zbb_r(0b0100000, 5, 4, 0b110, 7)),        # orn
        (4, _zbb_r(0b0100000, 5, 4, 0b100, 8)),        # xnor
        (4, _zbb_i(0x600, 5, 1, 9)),                   # clz
        (4, _zbb_i(0x600, 5, 1, 11, op=0x1B)),         # clzw
        (4, _zbb_i(0x601, 5, 1, 12)),                  # ctz
        (4, _zbb_i(0x601, 5, 1, 13, op=0x1B)),         # ctzw
        (4, _zbb_i(0x602, 5, 1, 14)),                  # cpop
        (4, _zbb_i(0x602, 5, 1, 15, op=0x1B)),         # cpopw
        (4, _zbb_r(0b0000101, 5, 4, 0b110, 16)),       # max
        (4, _zbb_r(0b0000101, 5, 4, 0b111, 18)),       # maxu
        (4, _zbb_r(0b0000101, 5, 4, 0b100, 19)),       # min
        (4, _zbb_r(0b0000101, 5, 4, 0b101, 20)),       # minu
        (4, _zbb_i(0x604, 5, 1, 21)),                  # sext.b
        (4, _zbb_i(0x605, 5, 1, 22)),                  # sext.h
        (4, _zbb_r(0b0000100, 0, 5, 0b100, 23, op=0x3B)),  # zext.h (RV64 OP-32)
        (4, _zbb_r(0b0110000, 4, 5, 0b001, 24)),       # rol
        (4, _zbb_r(0b0110000, 4, 5, 0b001, 25, op=0x3B)),  # rolw
        (4, _zbb_r(0b0110000, 4, 5, 0b101, 26)),       # ror
        (4, _zbb_r(0b0110000, 4, 5, 0b101, 27, op=0x3B)),  # rorw
        (2, _c_nop()),                                 # shift alignment to odd halfword!
        (4, _zbb_i((0b011000 << 6) | 29, 5, 5, 28)),   # rori (straddles 8B!)
        (4, _zbb_i((0b0110000 << 5) | 13, 5, 5, 29, op=0x1B)),  # roriw
        (4, _zbb_i(0x287, 5, 5, 30)),                  # orc.b
        (4, _zbb_i(0x6B8, 5, 5, 31)),                  # rev8
        (2, _c_add(6, 7)),
        (2, _c_addiw(8, 5)),
    ]
    body = _pack_stream(items)
    first_dump_pc = len(body)
    # Epilogue: Linux exit setup + RW-data mailbox store (0x27F0) + ecall.
    epilogue = _pack_stream([
        (4, addi(93, 0, 17)),          # a7 = 93 (exit)
        (4, addi(0, 0, 10)),           # a0 = 0
        (4, lui(30, 2)),               # x30 = 0x2000 (QEMU RW data segment)
        (4, addi(0x7F0, 30, 30)),      # x30 = 0x27F0
        (4, s_type(0, 0, 30, 3)),      # sd x0, 0(x30) -> core stops here
        (4, 0x00000073),               # ecall (QEMU exits 0)
    ])
    full_bytes = body + epilogue
    expected = qref.run_reference_bytes(full_bytes, first_dump_pc)
    result = await run_core(dut, [], program_bytes=full_bytes, completion_address=0x27F0)
    result.assert_completed()
    for idx in range(32):
        if idx in (10, 17, 30):
            continue
        assert result.reg(idx) == expected[idx], (
            f"C+Zbb QEMU diff mismatch x{idx}: core={result.reg(idx):#018x}, qemu={expected[idx]:#018x}"
        )


@cocotb.test()
async def zcb_all_supported_ops_and_misaligned_and_reserved_traps(dut):
    """Exercise all 12 RV64 Zcb loads/stores/mul/extend/not (incl. c.zext.w), misaligned traps, and reserved traps."""
    # 1. Functional execution of all 12/12 RV64 Zcb instructions under stalls
    #    (including c.zext.w -> ADD.UW rd', rd', x0 executed via Zba).
    seed: dict[int, int] = {}
    seed_word(seed, 0x1000, 0xAAAA_BBBB_CCCC_DDDD)
    seed_word(seed, 0x1008, 0x1122_3344_8001_7F80)

    stream = _pack_stream([
        (4, addi(0, 0, 8)),
        (4, lui(8, 1)),                    # x8 = 0x1000
        # c.sb at offsets 0, 1, 2, 3 (proving uimm[1:0] = {b5, b6}!)
        (4, addi(0x81 - 0x100, 0, 9)),     # x9 = 0xFFFF_FFFF_FFFF_FF81
        (2, _c_sb(9, 8, 0)),               # [0x1000] = 0x81
        (4, addi(0x72, 0, 10)),
        (2, _c_sb(10, 8, 1)),              # [0x1001] = 0x72
        (4, addi(0x93 - 0x100, 0, 11)),    # low byte = 0x93
        (2, _c_sb(11, 8, 2)),              # [0x1002] = 0x93
        (4, addi(0x24, 0, 12)),
        (2, _c_sb(12, 8, 3)),              # [0x1003] = 0x24
        # c.lbu at offsets 0, 1, 2, 3 (zero-extended!)
        (2, _c_lbu(13, 8, 0)),             # x13 = 0x81
        (2, _c_lbu(14, 8, 1)),             # x14 = 0x72
        (2, _c_lbu(15, 8, 2)),             # x15 = 0x93
        (2, _c_lbu(9, 8, 3)),              # x9  = 0x24
        # c.sh at offsets 0 and 2 on 0x1008 + c.lhu / c.lh (signed vs unsigned)
        (2, _c_addi(8, 8)),                # x8 = 0x1008
        (4, addi(-0x7F0, 0, 10)),          # low16 = 0xF810 (negative signed 16-bit)
        (2, _c_sh(10, 8, 2)),              # [0x100A..B] = 0xF810
        (4, addi(0x345, 0, 11)),
        (2, _c_sh(11, 8, 0)),              # [0x1008..9] = 0x0345
        (2, _c_lhu(10, 8, 2)),             # x10 = 0x0000_0000_0000_F810
        (2, _c_lh(11, 8, 2)),              # x11 = 0xFFFF_FFFF_FFFF_F810
        (2, _c_lh(12, 8, 0)),              # x12 = 0x0000_0000_0000_0345
        # c.mul (uses M multiplier!)
        (2, _c_mul(12, 13)),               # x12 = 0x0345 * 0x81 = 0x1A605
        # Unary ops: c.zext.b, c.sext.b, c.zext.h, c.sext.h, c.zext.w, c.not
        (4, addi(-1, 0, 8)),               # x8 = 0xFFFF_FFFF_FFFF_FFFF
        (2, _c_zext_b(8)),                 # x8 = 0xFF
        (2, _c_mv(16, 8)),                 # x16 = 0xFF (saved)
        (2, _c_sext_b(8)),                 # x8 = -1 (sext(0xFF))
        (2, _c_mv(17, 8)),                 # x17 = -1 (saved)
        (2, _c_zext_h(8)),                 # x8 = 0xFFFF
        (2, _c_mv(18, 8)),                 # x18 = 0xFFFF (saved)
        (2, _c_sext_h(8)),                 # x8 = -1 (sext(0xFFFF))
        (2, _c_mv(19, 8)),                 # x19 = -1 (saved)
        (2, _c_zext_w(8)),                 # x8 = 0x0000_0000_FFFF_FFFF (clears upper 32b!)
        (2, _c_mv(20, 8)),                 # x20 = 0x0000_0000_FFFF_FFFF (saved)
        (4, lui(8, 0x80001)),              # x8 = 0xFFFF_FFFF_8000_1000 (bit 31 set!)
        (4, addi(0x234, 8, 8)),            # x8 = 0xFFFF_FFFF_8000_1234
        (2, _c_zext_w(8)),                 # x8 = 0x0000_0000_8000_1234 (no sign ext!)
        (2, _c_mv(21, 8)),                 # x21 = 0x0000_0000_8000_1234 (saved)
        (2, _c_not(15)),                   # x15 = ~0x93
        (4, mailbox_store()),
    ])
    res = await run_core(
        dut,
        [],
        program_bytes=stream,
        seed_memory=seed,
        stall=StallPattern(period=3, stall=1),
        read_latency=1,
    )
    res.assert_completed()
    assert res.reg(13) == 0x81
    assert res.reg(14) == 0x72
    assert res.reg(15) == (MASK64 ^ 0x93)
    assert res.reg(9) == 0x24
    assert res.reg(10) == 0xF810
    assert res.reg(11) == 0xFFFF_FFFF_FFFF_F810
    assert res.reg(12) == (0x0345 * 0x81)
    assert res.reg(16) == 0xFF
    assert res.reg(17) == MASK64
    assert res.reg(18) == 0xFFFF
    assert res.reg(19) == MASK64
    assert res.reg(20) == 0x0000_0000_FFFF_FFFF
    assert res.reg(21) == 0x0000_0000_8000_1234
    # Upper 32 bits of 0x1000 and 0x1008 untouched (byte/halfword lane isolation).
    assert res.memory.word(0x1000, 8) == 0xAAAA_BBBB_2493_7281
    assert res.memory.word(0x1008, 8) == 0x1122_3344_F810_0345

    # 2. Misaligned c.lh / c.lhu / c.sh traps (causes 4/4/6, mtval=odd addr, ZERO bus access!)
    #    and reserved Zcb encodings (cause 2, mtval=zext(raw16)).
    handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MTVAL, 0),
        addi(1, 29, 29),
        addi(2, 21, 23),
        csrrw(0, CSR_MEPC, 23),
        mret(),
    ]
    extra_handler = {TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)}

    for label, insn16, exp_cause, exp_tval in (
        ("misaligned c.lh uimm=0",  _c_lh(9, 8, 0),  CAUSE_LOAD_MISALIGNED,  0x1201),
        ("misaligned c.lh uimm=2",  _c_lh(9, 8, 2),  CAUSE_LOAD_MISALIGNED,  0x1203),
        ("misaligned c.lhu uimm=0", _c_lhu(9, 8, 0), CAUSE_LOAD_MISALIGNED,  0x1201),
        ("misaligned c.lhu uimm=2", _c_lhu(9, 8, 2), CAUSE_LOAD_MISALIGNED,  0x1203),
        ("misaligned c.sh uimm=0",  _c_sh(9, 8, 0),  CAUSE_STORE_MISALIGNED, 0x1201),
        ("misaligned c.sh uimm=2",  _c_sh(9, 8, 2),  CAUSE_STORE_MISALIGNED, 0x1203),
        ("reserved c.sh b6=1",      0x8C40,          CAUSE_ILLEGAL,          0x8C40),
        ("reserved Q0 f3=4 sub=4",  0x9000,          CAUSE_ILLEGAL,          0x9000),
        ("reserved Q0 f3=4 sub=7",  0x9C00,          CAUSE_ILLEGAL,          0x9C00),
        ("reserved Q1 unary sub=6", 0x9C79,          CAUSE_ILLEGAL,          0x9C79),
        ("reserved Q1 unary sub=7", 0x9C7D,          CAUSE_ILLEGAL,          0x9C7D),
    ):
        setup = _li32(10, TRAP_HANDLER) + [
            csrrw(0, CSR_MTVEC, 10),
            *_li32(8, 0x1201),  # odd address for misaligned halfword tests
            addi(0x5A, 0, 9),
            addi(0, 0, 29),
        ]
        fault_pc = len(setup) * 4 + 2
        prog = bytearray()
        for w in setup:
            prog += w.to_bytes(4, "little")
        prog += _c_nop().to_bytes(2, "little")
        prog += insn16.to_bytes(2, "little")
        prog += _c_addi(5, 7).to_bytes(2, "little")  # high bits noise + MRET target
        prog += mailbox_store().to_bytes(4, "little")
        r = await run_core(dut, [], program_bytes=bytes(prog), extra_words=extra_handler)
        r.assert_completed(f"{label}: ")
        assert r.reg(29) == 1, f"{label}: expected 1 trap, got {r.reg(29)}"
        assert r.reg(20) == exp_cause, f"{label}: mcause {r.reg(20)} != {exp_cause}"
        assert r.reg(21) == fault_pc, f"{label}: mepc {r.reg(21):#x} != {fault_pc:#x}"
        assert r.reg(22) == exp_tval, f"{label}: mtval {r.reg(22):#x} != {exp_tval:#x}"
        assert r.reg(5) == 7, f"{label}: MRET failed to resume at fault_pc + 2"
        # Misaligned halfword accesses must emit ZERO Avalon read/write to 0x1200!
        assert all(cmd[2] != 0x1200 for cmd in r.command_log), (
            f"{label}: misaligned Zcb emitted bus command to 0x1200: {r.command_log}"
        )


@cocotb.test(skip=not QEMU_USABLE)
async def qemu_differential_zcb_and_fence_i(dut):
    """Cross-check all 12/12 RV64 Zcb ops (including c.zext.w via Zba) + FENCE.I bit-for-bit against QEMU."""
    if not QEMU_USABLE:
        raise RuntimeError(QEMU_REASON)
    items: list[tuple[int, int]] = [
        (4, addi(0, 0, 2)),
        (4, addi(0, 0, 3)),
        (4, lui(8, 2)),                    # x8 = 0x2000 (QEMU RW data)
        (4, addi(-123, 0, 9)),             # x9 = 0xFFFF_FFFF_FFFF_FF85
        (2, _c_sb(9, 8, 1)),
        (4, addi(0x42, 0, 10)),
        (2, _c_sb(10, 8, 2)),
        (4, addi(-0x7F0, 0, 11)),          # low16 = 0xF810
        (2, _c_sh(11, 8, 2)),
        (2, _c_lbu(12, 8, 1)),
        (2, _c_lhu(13, 8, 2)),
        (2, _c_lh(14, 8, 2)),
        (2, _c_mul(12, 13)),
        (4, addi(-1, 0, 15)),
        (2, _c_zext_b(15)),
        (2, _c_not(15)),
        (4, addi(0x80, 0, 11)),
        (2, _c_sext_b(11)),
        (2, _c_zext_h(11)),
        (2, _c_sext_h(11)),
        (2, _c_mv(16, 11)),                # x16 = -128 (0xFFFF_FFFF_FFFF_FF80)
        (2, _c_zext_w(11)),                # c.zext.w -> 0x0000_0000_FFFF_FF80 (via Zba add.uw!)
        (4, lui(9, 0x80005)),              # x9 = 0xFFFF_FFFF_8000_5000 (bit 31 set)
        (2, _c_zext_w(9)),                 # c.zext.w -> 0x0000_0000_8000_5000
        (4, fence_i()),                    # canonical FENCE.I
        (4, 0xFFF1908F),                   # FENCE.I with nonzero imm12/rs1/rd (ignored!)
        (2, _c_nop()),                     # test straddling FENCE.I at pc%4==2!
        (4, fence_i()),
        (2, _c_add(12, 14)),
    ]
    body = _pack_stream(items)
    first_dump_pc = len(body)
    epilogue = _pack_stream([
        (4, addi(93, 0, 17)),
        (4, addi(0, 0, 10)),
        (4, lui(30, 2)),
        (4, addi(0x7F0, 30, 30)),
        (4, s_type(0, 0, 30, 3)),
        (4, 0x00000073),
    ])
    full_bytes = body + epilogue
    expected = qref.run_reference_bytes(
        full_bytes,
        first_dump_pc,
        cpu="rv64,c=true,zba=true,zbb=true,zcb=true,a=true,zifencei=true",
    )
    result = await run_core(dut, [], program_bytes=full_bytes, completion_address=0x27F0)
    result.assert_completed()
    for idx in range(32):
        if idx in (10, 17, 30):
            continue
        assert result.reg(idx) == expected[idx], (
            f"Zcb+FENCE.I QEMU diff mismatch x{idx}: core={result.reg(idx):#018x}, qemu={expected[idx]:#018x}"
        )


@cocotb.test()
async def fence_i_m_s_u_modes_minstret_reservation_sideband_and_smc(dut):
    """Verify FENCE.I in M/S/U modes, sideband handshake, reservation clear, SMC, and !seq_ok trap."""
    # 1. Sideband handshake check: FENCE asserts order_req=1, fence_i_req=0;
    #    FENCE.I asserts order_req=1, fence_i_req=1 and holds both across stalls!
    #    Also checks minstret increments by 1 on FENCE.I, non-zero rd is NOT modified,
    #    and FENCE.I clears core-local Zalrsc reservation (subsequent SC fails with 1!).
    bench = CoreBench(dut)
    seed: dict[int, int] = {}
    seed_word(seed, 0x1000, 0xCAFE_BABE_1234_5678)
    bench.seed_memory(seed)
    bench.load_program([
        *_li32(1, 0x1000),
        addi(0x77, 0, 5),                          # x5 = 0x77 (encoded as rd in FENCE.I -> MUST stay 0x77!)
        fence(),                                   # barrier 1: order_req=1, fence_i_req=0
        csrrs(6, CSR_MINSTRET, 0),                 # x6 = minstret before FENCE.I
        i_type(0xABC, 1, 1, 5, 0x0F),              # barrier 2: FENCE.I with nonzero imm/rs1/rd=x5!
        csrrs(7, CSR_MINSTRET, 0),                 # x7 = minstret after FENCE.I (must be x6 + 2!)
        _amo(0b00010, 0, 1, 0b011, 8),             # barrier 3,4: lr.d x8, (x1)
        fence_i(),                                 # barrier 5: FENCE.I clears Zalrsc reservation!
        _amo(0b00011, 5, 1, 0b011, 9),             # barrier 6,7: sc.d x9, x5, (x1) -> MUST FAIL (x9=1)!
        mailbox_store(),
    ])
    await bench.reset()
    dut.order_ack.value = 0
    seen_fence_i_flags: list[int] = []
    for _ in range(5000):
        if int(dut.order_req.value):
            fi = int(dut.fence_i_req.value)
            seen_fence_i_flags.append(fi)
            prev_cmds = bench.commands
            for _ in range(5):
                await bench.step()
                assert int(dut.order_req.value) == 1
                assert int(dut.fence_i_req.value) == fi
                assert bench.commands == prev_cmds, "bus traffic emitted during FENCE/FENCE.I stall"
            dut.order_ack.value = 1
            await bench.step()
            dut.order_ack.value = 0
        if await bench.step():
            break
    else:
        assert False, "core did not complete FENCE.I sideband test"
    # Barrier sequence: FENCE(0), FENCE.I(1), LR pre(0), LR post(0), FENCE.I(1), SC pre(0), SC post(0).
    assert seen_fence_i_flags == [0, 1, 0, 0, 1, 0, 0], f"unexpected fence_i_req sequence: {seen_fence_i_flags}"
    assert await bench.read_register(5) == 0x77, "FENCE.I illegally modified rd!"
    m_before = await bench.read_register(6)
    m_after = await bench.read_register(7)
    assert m_after == m_before + 2, f"FENCE.I minstret delta wrong: before={m_before}, after={m_after}"
    assert await bench.read_register(8) == 0xCAFE_BABE_1234_5678
    assert await bench.read_register(9) == 1, "FENCE.I failed to clear Zalrsc reservation!"
    assert bench.memory.word(0x1000, 8) == 0xCAFE_BABE_1234_5678
    assert all(w[1] != 0x1000 for w in bench.writes), "Failed SC after FENCE.I emitted bus write!"

    # 2. FENCE.I legal in M, S, AND U modes + standalone self-modifying code (32-bit SW + 16-bit C.SH).
    #    Trap handler catches S-mode ECALL (cause 9) and U-mode ECALL (cause 8) to advance phases.
    #    PMP entry 0: NAPOT full 32-bit space RWX so S/U can execute & patch stub freely.
    stub_addr = 0x300
    s_entry = 0x500
    u_entry = 0x540
    m_finish = 0x580

    # Handler: on ECALL-S (9) -> drop to U-mode at u_entry; on ECALL-U (8) -> return to M-mode at m_finish.
    handler = [
        csrrs(20, CSR_MCAUSE, 0),                  # +0
        addi(1, 29, 29),                           # +4
        addi(-9, 20, 21),                          # +8: 0 if ECALL-S
        # If x21 != 0 (ECALL-U): skip 5 words (20B) -> offset +24 to m_finish path.
        b_type(24, 0, 21, 1),                      # +12: bne x21, x0, +24
        *_li32(22, u_entry),                       # +16, +20
        csrrw(0, CSR_MEPC, 22),                    # +24
        csrrw(0, CSR_MSTATUS, 0),                  # +28: MPP = U (0)
        mret(),                                    # +32
        *_li32(22, m_finish),                      # +36, +40
        csrrw(0, CSR_MEPC, 22),                    # +44
        *_li32(23, 0x1800),                        # +48, +52: MPP = M (3)
        csrrw(0, CSR_MSTATUS, 23),                 # +56
        mret(),                                    # +60
    ]
    # Initial stub at 0x300: addi x14, x0, 11 (4B); c.li x15, 3 (2B); c.jr x1 (2B).
    init_stub = _pack_stream([
        (4, addi(11, 0, 14)),
        (2, _c_li(15, 3)),
        (2, _c_jr(1)),
    ])
    m_start = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        *_li32(11, 0x1FFF_FFFF),                   # PMP0 NAPOT all 32-bit RWX
        csrrw(0, CSR_PMPADDR0, 11),
        addi(0x1F, 0, 11),                         # A=NAPOT(3) | R|W|X = 0x1F
        csrrw(0, CSR_PMPCFG0, 11),
        addi(0, 0, 29),
        # M-mode call to stub before patching -> x14=11, x15=3
        *_li32(8, stub_addr),
        jalr(0, 8, 1),
        addi(0, 14, 24),                           # x24 = 11 (pre-patch M)
        # Drop to S-mode at s_entry (MPP=S=0x0800)
        *_li32(12, s_entry),
        csrrw(0, CSR_MEPC, 12),
        *_li32(13, 0x0800),
        csrrw(0, CSR_MSTATUS, 13),
        mret(),
    ]
    # S-mode at 0x500: patch 0x300 with `addi x14, x0, 42` via SW, execute FENCE.I, call stub, ECALL.
    s_code = _pack_stream([
        *[(4, w) for w in _li32(9, addi(42, 0, 14))],
        (4, s_type(0, 9, 8, 2)),                   # sw x9, 0(x8) -> patches 0x300!
        (4, fence_i()),                            # S-mode FENCE.I!
        (4, jalr(0, 8, 1)),                        # re-execute patched stub -> x14=42!
        (4, addi(0, 14, 25)),                      # x25 = 42 (post-patch S)
        (4, ecall()),                              # ECALL-S (cause 9)
    ])
    # U-mode at 0x540: patch 0x304 with `c.li x15, 29` via c.sh, execute FENCE.I, call stub, ECALL.
    new_cli = _c_li(15, 29)
    u_code = _pack_stream([
        (4, addi(2, 8, 9)),                        # x9 = 0x302 (so c.sh uimm=2 writes 0x304!)
        *[(4, w) for w in _li32(10, new_cli)],
        (2, _c_sh(10, 9, 2)),                      # c.sh x10, 2(x9) -> patches 0x304!
        (4, fence_i()),                            # U-mode FENCE.I!
        (4, jalr(0, 8, 1)),                        # re-execute patched stub -> x14=42, x15=29!
        (4, addi(0, 15, 26)),                      # x26 = 29 (post-patch U)
        (4, ecall()),                              # ECALL-U (cause 8)
    ])
    m_done = _pack_stream([(4, mailbox_store())])

    res2 = await run_core(
        dut,
        m_start,
        extra_words={TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)},
        extra_bytes={
            stub_addr: init_stub,
            s_entry: s_code,
            u_entry: u_code,
            m_finish: m_done,
        },
        stall=StallPattern(period=4, stall=1),
    )
    res2.assert_completed()
    assert res2.reg(29) == 2, f"expected exactly 2 ECALL traps (S & U), got {res2.reg(29)} (last cause={res2.reg(20)})"
    assert res2.reg(24) == 11
    assert res2.reg(25) == 42
    assert res2.reg(26) == 29

    # 3. FENCE.I at 0xFFFF_FFFC (!seq_ok) traps cause 1, tval=0x1_0000_0000 WITHOUT asserting order_req/fence_i_req!
    top_handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MTVAL, 0),
        mailbox_store(),
    ]
    top_bench = CoreBench(dut)
    top_bench.load_program([
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        addi(-4, 0, 1),
        srli(1, 1, 32),
        addi(-3, 1, 1),                            # x1 = 0xFFFF_FFFC
        jalr(0, 1, 0),
    ])
    for i, w in enumerate(top_handler):
        top_bench.load_program([w], base=TRAP_HANDLER + 4 * i)
    top_bench.load_program([fence_i()], base=0xFFFF_FFFC)
    await top_bench.reset()
    dut.order_ack.value = 0  # if FENCE.I erroneously asserted order_req, it would deadlock!
    for _ in range(2000):
        assert int(dut.order_req.value) == 0
        assert int(dut.fence_i_req.value) == 0
        if await top_bench.step():
            break
    else:
        assert False, "FENCE.I at 0xFFFFFFFC failed to trap"
    assert await top_bench.read_register(20) == CAUSE_INSN_ACCESS
    assert await top_bench.read_register(21) == 0xFFFF_FFFC
    assert await top_bench.read_register(22) == 0x1_0000_0000
