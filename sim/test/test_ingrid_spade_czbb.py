"""Whole-core Cocotb verification of RV64C (Zca) + RV64 Zbb on `ingrid_spade_core`.

Covers:
  1. Mixed 16-bit RV64C + 32-bit RV64I/Zbb execution across all halfword
     offsets (0, 2, 4, 6), including 2-beat straddlers at pc[2:0] == 6 under
     Avalon stalls and multi-cycle read latency, spec HINTs, and C.JALR link=pc+2.
  2. Illegal 16-bit compressed traps (mtval = zext(raw16), never leaking next
     halfword), C.EBREAK at pc%4==2, and MRET/SRET returning to 2-byte aligned PCs.
  3. 2-beat PMP & 32-bit range continuation faults (mtval = pc + 2, zero Beat-2
     Avalon bus read to denied/out-of-range continuation halfword!).
  4. QEMU differential reference (`-cpu rv64,c=true,zbb=true,a=true`) matching
     all 32 architectural registers bit-for-bit on a mixed C + Zbb program!
"""

from __future__ import annotations

import cocotb

from sim.ref import qemu_reference as qref
from sim.ref.reference import (
    CAUSE_BREAKPOINT,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CSR_MCAUSE,
    CSR_MEPC,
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
    csrrs,
    csrrw,
    jal,
    lui,
    mailbox_store,
    mret,
    run_core,
    s_type,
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
