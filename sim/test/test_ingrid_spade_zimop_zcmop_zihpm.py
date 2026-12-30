"""Whole-core Cocotb verification of Zimop v1.0, Zcmop v1.0, and Zihpm (hardwired-zero v0)
on `ingrid_spade_core`.

Covers:
  1. Zimop (`MOP.R.0..31` and `MOP.RR.0..7`): writes 0 to `rd` (`rd=x0` pure NOP),
     legal in M/S/U modes, `pc += 4`, `minstret += 1`, 8-byte straddlers under bus
     stalls, and neighboring `SYSTEM funct3=100` encodings trap Illegal (`cause 2`).
  2. Zcmop (`C.MOP.{1,3,5,7,9,11,13,15}`): pure NOP (never modifies `x1/x3/.../x15`),
     legal in M/S/U modes, `pc += 2`, `minstret += 1`, and reserved Q01 `funct3=011`
     `imm6=0` neighbors (`C.LUI x0, 0`, `C.ADDI16SP 0`, even `rd`, and `rd >= 16`)
     trap Illegal (`cause 2`) with `mtval == zext(raw16)`.
  3. Zihpm (hardwired-zero v0): all 29 `mhpmevent3..31` (`0x323..0x33F`) and 29
     `mhpmcounter3..31` (`0xB03..0xB1F`) read 0 / ignore writes in M and trap in S/U;
     all 29 `hpmcounter3..31` (`0xC03..0xC1F`) read 0 in M, trap writes in M/S/U,
     and trap reads in S/U because `mcounteren[31:3]` / `scounteren[31:3]` are WARL-0;
     adjacent gaps (`0x321`, `0x322`, `0xB01`, `0xB20`, `0xC20`) and RV32 `*h`
     (`0xB83`, `0xC83`) trap Illegal in all modes.
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CSR_CYCLE,
    CSR_HPMCOUNTER3,
    CSR_HPMCOUNTER31,
    CSR_INSTRET,
    CSR_MCAUSE,
    CSR_MCOUNTEREN,
    CSR_MCOUNTINHIBIT,
    CSR_MEPC,
    CSR_MHPMCOUNTER3,
    CSR_MHPMCOUNTER31,
    CSR_MHPMEVENT3,
    CSR_MHPMEVENT31,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPADDR0,
    CSR_PMPCFG0,
    CSR_SCOUNTEREN,
    CSR_SEPC,
    CSR_SSTATUS,
    CSR_TIME,
    HPMCOUNTER_CSRS,
    MHPMCOUNTER_CSRS,
    MHPMEVENT_CSRS,
    ZCMOP_INDICES,
    ZIMOP_MOP_RR_COUNT,
    ZIMOP_MOP_R_COUNT,
    encode_c_mop,
    encode_mop_r,
    encode_mop_rr,
)
from sim.test.spade_core_harness import (
    StallPattern,
    addi,
    csrrci,
    csrrc,
    csrrs,
    csrrsi,
    csrrw,
    csrrwi,
    lui,
    mailbox_store,
    mret,
    r_type,
    run_core,
    sret,
    u_type,
)

OP = 0x33
AUIPC = 0x17
TRAP_HANDLER = 0x2000
S_CODE = 0x1000
U_CODE = 0x1400


def _li32(rd: int, value: int) -> list[int]:
    lo = value & 0xFFF
    hi = (value >> 12) & 0xFFFFF
    if lo >= 0x800:
        hi = (hi + 1) & 0xFFFFF
        lo -= 0x1000
    return [lui(rd, hi), addi(lo, rd, rd)]


def _or_reg(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 0b110, rd, OP)


def _c_nop() -> int:
    return 0x0001


def _c_addi(rd: int, imm6: int) -> int:
    imm6 &= 0x3F
    return (0b000 << 13) | (((imm6 >> 5) & 1) << 12) | ((rd & 0x1F) << 7) | ((imm6 & 0x1F) << 2) | 0b01


def _pack_stream(items: list[tuple[int, int]]) -> bytes:
    out = bytearray()
    for width, val in items:
        out += val.to_bytes(width, "little")
    return bytes(out)


def _trap_skip_handler(step_bytes: int) -> list[int]:
    """M-mode trap handler: records mcause(x30), mtval(x27), mepc(x26), ++x29, mepc+=step, MRET."""
    return [
        csrrs(30, CSR_MCAUSE, 0),
        csrrs(27, CSR_MTVAL, 0),
        csrrs(26, CSR_MEPC, 0),
        addi(1, 29, 29),
        addi(step_bytes, 26, 28),
        csrrw(0, CSR_MEPC, 28),
        mret(),
    ]


@cocotb.test()
async def zimop_all_40_ops_in_m_s_u_and_illegal_neighbors(dut):
    """Execute all 32 MOP.R.n + all 8 MOP.RR.n across M/S/U, verify rd=0, minstret+1, and illegal neighbors."""
    m_prog: list[int] = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        # PMP entry 0: 4 GiB NAPOT RWX so S/U can execute and write mailbox.
        addi(-1, 0, 10),
        csrrw(0, CSR_PMPADDR0, 10),
        addi(0x1F, 0, 10),
        csrrw(0, CSR_PMPCFG0, 10),
        # Non-zero rs1/rs2 sources and accumulators.
        *_li32(20, 0x1111_2222),
        *_li32(21, 0x3333_4444),
        addi(0, 0, 22),  # OR-accumulator of MOP.R results (must remain 0)
        addi(0, 0, 23),  # OR-accumulator of MOP.RR results (must remain 0)
        addi(0, 0, 29),  # trap counter
    ]

    # All 32 MOP.R.0..31: pre-load rd=x5 with non-zero sentinel, execute MOP.R.n x5, x20.
    for n in range(ZIMOP_MOP_R_COUNT):
        m_prog += [
            addi(0x100 + n, 0, 5),
            encode_mop_r(n, 5, 20),
            _or_reg(22, 22, 5),
        ]

    # All 8 MOP.RR.0..7: pre-load rd=x6 with non-zero sentinel, execute MOP.RR.n x6, x20, x21.
    for n in range(ZIMOP_MOP_RR_COUNT):
        m_prog += [
            addi(0x200 + n, 0, 6),
            encode_mop_rr(n, 6, 20, 21),
            _or_reg(23, 23, 6),
        ]

    # rd == rs1 case and rd == x0 pure NOP cases + exact minstret delta check.
    m_prog += [
        addi(0x333, 0, 7),
        csrrw(0, CSR_MINSTRET, 0),
        csrrs(1, CSR_MINSTRET, 0),         # x1 == 0 (retires -> 1)
        encode_mop_r(12, 7, 7),            # rd==rs1 -> x7 = 0 (+1 -> 2)
        encode_mop_r(0, 0, 20),            # rd==x0 -> NOP (+1 -> 3)
        encode_mop_rr(7, 0, 20, 21),       # rd==x0 -> NOP (+1 -> 4)
        csrrs(2, CSR_MINSTRET, 0),         # x2 == 4!
    ]

    # Neighboring SYSTEM funct3=100 encodings OUTSIDE Zimop MUST trap Illegal (cause 2)
    # and MUST NOT overwrite rd (x5 stays 0x555)!
    illegal_neighbors = [
        0x01C342F3,  # bit 31 = 0
        0xA1C342F3,  # bit 29 = 1
        0x91C342F3,  # bit 28 = 1
        0x818342F3,  # bit 25 = 0, rs2[4:2] = 110 != 111
        0x81B342F3,  # bit 25 = 0, rs2 = 27 != 28..31
        0x800342F3,  # bit 25 = 0, rs2 = 0
    ]
    m_prog.append(addi(0x555, 0, 5))
    for bad in illegal_neighbors:
        m_prog.append(bad)

    # Enter S-mode at S_CODE via MRET (MPP=S = 0x0800).
    m_prog += [
        *_li32(10, S_CODE),
        csrrw(0, CSR_MEPC, 10),
        *_li32(10, 0x0800),
        csrrw(0, CSR_MSTATUS, 10),
        mret(),
    ]

    s_prog = [
        addi(0x777, 0, 11),
        encode_mop_r(0, 11, 20),           # legal in S-mode -> x11 = 0
        addi(0x778, 0, 12),
        encode_mop_rr(7, 12, 20, 21),      # legal in S-mode -> x12 = 0
        addi(0x123, 0, 13),                # marker: S-mode completed
        *_li32(10, U_CODE),
        csrrw(0, CSR_SEPC, 10),
        csrrw(0, CSR_SSTATUS, 0),          # SPP=0 -> U-mode
        sret(),
    ]

    u_prog = [
        addi(0x779, 0, 14),
        encode_mop_r(31, 14, 20),          # legal in U-mode -> x14 = 0
        addi(0x77A, 0, 15),
        encode_mop_rr(0, 15, 20, 21),      # legal in U-mode -> x15 = 0
        addi(0x456, 0, 16),                # marker: U-mode completed
        mailbox_store(),
    ]

    extra: dict[int, int] = {}
    for i, w in enumerate(_trap_skip_handler(4)):
        extra[TRAP_HANDLER + 4 * i] = w
    for i, w in enumerate(s_prog):
        extra[S_CODE + 4 * i] = w
    for i, w in enumerate(u_prog):
        extra[U_CODE + 4 * i] = w

    res = await run_core(
        dut,
        m_prog,
        extra_words=extra,
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
        max_cycles=12000,
    )
    res.assert_completed()
    assert res.reg(20) == 0x1111_2222 and res.reg(21) == 0x3333_4444
    assert res.reg(22) == 0, f"some MOP.R.n failed to zero rd: {res.reg(22):#x}"
    assert res.reg(23) == 0, f"some MOP.RR.n failed to zero rd: {res.reg(23):#x}"
    assert res.reg(7) == 0, "MOP.R with rd==rs1 failed to zero rd"
    assert res.reg(1) == 0 and res.reg(2) == 4, f"Zimop minstret mismatch: {res.reg(1)} -> {res.reg(2)}"
    assert res.reg(5) == 0x555, "illegal SYSTEM funct3=100 neighbor clobbered rd!"
    assert res.reg(29) == len(illegal_neighbors), f"expected {len(illegal_neighbors)} traps, got {res.reg(29)}"
    assert res.reg(30) == CAUSE_ILLEGAL
    assert res.reg(27) == illegal_neighbors[-1]
    assert res.reg(11) == 0 and res.reg(12) == 0 and res.reg(13) == 0x123
    assert res.reg(14) == 0 and res.reg(15) == 0 and res.reg(16) == 0x456

    # Also test 8-byte straddling MOP.R and MOP.RR at pc%8 == 6 under stalls!
    straddle_stream = _pack_stream([
        (4, addi(0x111, 0, 5)),             # 0x00
        (2, _c_nop()),                      # 0x04 -> next PC = 0x06 (straddles 8B!)
        (4, encode_mop_r(19, 5, 5)),        # 0x06..0x09 -> x5 = 0
        (4, addi(0x222, 0, 6)),             # 0x0A..0x0D
        (4, encode_mop_rr(5, 6, 5, 6)),     # 0x0E..0x11 (straddles 8B!) -> x6 = 0
        (2, _c_nop()),                      # 0x12
        (4, u_type(0, 7, AUIPC)),           # 0x14 -> x7 == 0x14!
        (4, mailbox_store()),               # 0x18
    ])
    res_s = await run_core(
        dut,
        [],
        program_bytes=straddle_stream,
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
    )
    res_s.assert_completed()
    assert res_s.reg(5) == 0 and res_s.reg(6) == 0
    assert res_s.reg(7) == 0x14, f"straddling Zimop PC mismatch: got {res_s.reg(7):#x}"


@cocotb.test()
async def zcmop_all_8_ops_in_m_s_u_preserve_regs_and_reserved_trap(dut):
    """Execute all 8 C.MOP.{1..15} in M/S/U: x1..x15 untouched, pc+=2, minstret+=1; reserved trap."""
    sentinels = {n: 0x100 + n * 0x11 for n in ZCMOP_INDICES}

    m_items: list[tuple[int, int]] = []
    for w in _li32(10, TRAP_HANDLER):
        m_items.append((4, w))
    m_items += [
        (4, csrrw(0, CSR_MTVEC, 10)),
        (4, addi(-1, 0, 10)),
        (4, csrrw(0, CSR_PMPADDR0, 10)),
        (4, addi(0x1F, 0, 10)),
        (4, csrrw(0, CSR_PMPCFG0, 10)),
        (4, addi(0, 0, 29)),  # trap count = 0
    ]
    # Pre-load all 8 odd registers x1, x3, x5, x7, x9, x11, x13, x15 with distinct non-zero sentinels!
    for n, val in sentinels.items():
        m_items.append((4, addi(val, 0, n)))
    # Measure exact pc delta (+2 per C.MOP.n) and minstret delta (+1 per C.MOP.n).
    m_items += [
        (4, csrrw(0, CSR_MINSTRET, 0)),
        (4, csrrs(16, CSR_MINSTRET, 0)),    # x16 == 0 (retires -> 1)
        (4, u_type(0, 18, AUIPC)),          # x18 = pc0 (retires -> 2)
        *[(2, encode_c_mop(n)) for n in ZCMOP_INDICES],  # 8 * 2B = 16B (+8 -> 10)
        (4, u_type(0, 19, AUIPC)),          # x19 = pc0 + 4 + 16 = pc0 + 20 (+1 -> 11)
        (4, csrrs(17, CSR_MINSTRET, 0)),    # x17 == 11!
    ]
    # Enter S-mode at S_CODE.
    for w in _li32(10, S_CODE):
        m_items.append((4, w))
    m_items.append((4, csrrw(0, CSR_MEPC, 10)))
    for w in _li32(10, 0x0800):
        m_items.append((4, w))
    m_items += [(4, csrrw(0, CSR_MSTATUS, 10)), (4, mret())]

    s_items: list[tuple[int, int]] = [
        *[(2, encode_c_mop(n)) for n in ZCMOP_INDICES],
        (4, addi(0x222, 0, 20)),            # marker: S-mode completed
        *[(4, w) for w in _li32(10, U_CODE)],
        (4, csrrw(0, CSR_SEPC, 10)),
        (4, csrrw(0, CSR_SSTATUS, 0)),
        (4, sret()),
    ]
    u_items: list[tuple[int, int]] = [
        *[(2, encode_c_mop(n)) for n in ZCMOP_INDICES],
        (4, addi(0x333, 0, 21)),            # marker: U-mode completed
        (4, mailbox_store()),
    ]

    extra_words = {TRAP_HANDLER + 4 * i: w for i, w in enumerate(_trap_skip_handler(2))}
    res = await run_core(
        dut,
        [],
        program_bytes=_pack_stream(m_items),
        extra_words=extra_words,
        extra_bytes={S_CODE: _pack_stream(s_items), U_CODE: _pack_stream(u_items)},
        stall=StallPattern(period=3, stall=1),
        read_latency=2,
    )
    res.assert_completed()
    assert res.reg(29) == 0, f"unexpected trap during Zcmop execution: count={res.reg(29)}"
    assert res.reg(19) - res.reg(18) == 20, f"C.MOP PC advance mismatch: {res.reg(19) - res.reg(18)}"
    assert res.reg(16) == 0 and res.reg(17) == 11, f"C.MOP minstret mismatch: {res.reg(16)} -> {res.reg(17)}"
    assert res.reg(20) == 0x222 and res.reg(21) == 0x333
    for n, val in sentinels.items():
        assert res.reg(n) == val, f"C.MOP.{n} clobbered x{n}: got {res.reg(n):#x}, exp {val:#x}"

    # Verify reserved Q01 funct3=011 imm6=0 encodings trap Illegal (cause 2) with mtval==zext(raw16)!
    reserved_q01_f3_011 = (
        0x6001,  # C.LUI x0, 0 (reserved)
        0x6101,  # C.ADDI16SP 0 (reserved)
        0x6201,  # rd=4 even, imm=0 (reserved)
        0x6501,  # rd=10 even, imm=0 (reserved)
        0x6701,  # rd=14 even, imm=0 (reserved)
        0x6801,  # rd=16, imm=0 (reserved)
        0x6881,  # rd=17 odd >= 16, imm=0 (reserved)
        0x6F81,  # rd=31 odd >= 16, imm=0 (reserved)
    )
    for bad16 in reserved_q01_f3_011:
        setup = _li32(10, TRAP_HANDLER) + [csrrw(0, CSR_MTVEC, 10), addi(0, 0, 29)]
        fault_pc = len(setup) * 4 + 2  # odd halfword offset (pc % 4 == 2)
        stream = _pack_stream(
            [(4, w) for w in setup]
            + [
                (2, _c_nop()),
                (2, bad16),
                (2, _c_addi(5, 7)),  # MRET resumes here; non-zero bits prove no mtval leak
                (4, mailbox_store()),
            ]
        )
        r = await run_core(dut, [], program_bytes=stream, extra_words=extra_words)
        r.assert_completed()
        assert r.reg(29) == 1, f"{bad16:#06x} did not trap"
        assert r.reg(30) == CAUSE_ILLEGAL
        assert r.reg(26) == fault_pc
        assert r.reg(27) == bad16, f"{bad16:#06x} mtval mismatch/leak: got {r.reg(27):#x}"
        assert r.reg(5) == 7


@cocotb.test()
async def zihpm_whole_core_m_s_u_matrix_and_adjacent_illegal(dut):
    """Verify all 87 hardwired-zero Zihpm CSRs across M/S/U, RO write traps, and adjacent gaps."""
    m_prog: list[int] = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        addi(-1, 0, 10),
        csrrw(0, CSR_PMPADDR0, 10),
        addi(0x1F, 0, 10),
        csrrw(0, CSR_PMPCFG0, 10),
        *_li32(11, 0x1234_5678),  # non-zero write data
        addi(0, 0, 4),            # x4 == 0 (for CSRRS/CSRRC with rs1=x4 != x0!)
        addi(0, 0, 20),           # OR-accumulator of mhpmevent*/mhpmcounter* reads
        addi(0, 0, 21),           # OR-accumulator of hpmcounter* reads
        addi(0, 0, 29),           # trap counter
    ]

    # 1. M-mode: write non-zero & read back all 29 mhpmevent3..31 and all 29 mhpmcounter3..31.
    for addr in MHPMEVENT_CSRS + MHPMCOUNTER_CSRS:
        m_prog += [
            csrrw(5, addr, 11),
            _or_reg(20, 20, 5),
            csrrs(5, addr, 0),
            _or_reg(20, 20, 5),
        ]

    # 2. M-mode: pure read of all 29 hpmcounter3..31 succeeds and returns 0.
    for addr in HPMCOUNTER_CSRS:
        m_prog += [
            csrrs(5, addr, 0),
            _or_reg(21, 21, 5),
        ]

    # 3. Verify mcounteren/scounteren/mcountinhibit WARL masks keep HPM bits [31:3] == 0.
    m_prog += [
        addi(-1, 0, 12),
        csrrw(0, CSR_MCOUNTEREN, 12),
        csrrs(1, CSR_MCOUNTEREN, 0),       # x1 == 0x7
        csrrw(0, CSR_SCOUNTEREN, 12),
        csrrs(2, CSR_SCOUNTEREN, 0),       # x2 == 0x7
        csrrw(0, CSR_MCOUNTINHIBIT, 12),
        csrrs(3, CSR_MCOUNTINHIBIT, 0),    # x3 == 0x5
        csrrw(0, CSR_MCOUNTINHIBIT, 0),
    ]

    # 4. M-mode: all write forms to hpmcounter3/31 MUST trap Illegal (6 traps).
    m_prog += [
        csrrw(0, CSR_HPMCOUNTER3, 0),      # trap 1
        csrrwi(0, CSR_HPMCOUNTER3, 0),     # trap 2
        csrrs(5, CSR_HPMCOUNTER3, 4),      # trap 3 (rs1=x4!=x0 even though x4==0!)
        csrrc(5, CSR_HPMCOUNTER31, 4),     # trap 4
        csrrsi(5, CSR_HPMCOUNTER31, 1),    # trap 5
        csrrci(5, CSR_HPMCOUNTER31, 1),    # trap 6
    ]

    # 5. M-mode: adjacent gaps and RV32 *h high-half counters MUST trap Illegal (7 traps).
    for bad in (0x321, 0x322, 0xB01, 0xB20, 0xC20, 0xB83, 0xC83):
        m_prog.append(csrrs(5, bad, 0))    # traps 7..13

    # 6. Drop to S-mode (with mcounteren=0x7, scounteren=0x7).
    m_prog += [
        *_li32(10, S_CODE),
        csrrw(0, CSR_MEPC, 10),
        *_li32(10, 0x0800),
        csrrw(0, CSR_MSTATUS, 10),
        mret(),
    ]

    # S-mode: cycle/time/instret succeed; mhpmevent*, mhpmcounter*, hpmcounter* ALL trap (10 traps).
    s_prog = [
        csrrs(6, CSR_TIME, 0),             # allowed (mcounteren[1]==1)
        csrrs(5, CSR_CYCLE, 0),            # allowed
        csrrs(5, CSR_INSTRET, 0),          # allowed
        csrrs(5, CSR_MHPMEVENT3, 0),       # trap 14 (M-only)
        csrrw(0, CSR_MHPMEVENT31, 11),     # trap 15 (M-only)
        csrrs(5, CSR_MHPMCOUNTER3, 0),     # trap 16 (M-only)
        csrrw(0, CSR_MHPMCOUNTER31, 11),   # trap 17 (M-only)
        csrrs(5, CSR_HPMCOUNTER3, 0),      # trap 18 (mcounteren[3]==0)
        csrrs(5, 0xC0F, 0),                # trap 19 (hpmcounter15, mcounteren[15]==0)
        csrrs(5, CSR_HPMCOUNTER31, 0),     # trap 20 (mcounteren[31]==0)
        csrrw(0, CSR_HPMCOUNTER3, 0),      # trap 21 (RO write)
        csrrsi(5, 0xC0F, 1),               # trap 22 (RO write)
        csrrw(0, CSR_HPMCOUNTER31, 0),     # trap 23 (RO write)
        *_li32(10, U_CODE),
        csrrw(0, CSR_SEPC, 10),
        csrrw(0, CSR_SSTATUS, 0),          # SPP=0 -> U-mode
        sret(),
    ]

    # U-mode: cycle/time/instret succeed; mhpmevent*, mhpmcounter*, hpmcounter* ALL trap (6 traps).
    u_prog = [
        csrrs(7, CSR_TIME, 0),             # allowed (mcounteren[1] & scounteren[1])
        csrrs(5, CSR_CYCLE, 0),            # allowed
        csrrs(5, CSR_INSTRET, 0),          # allowed
        csrrs(5, CSR_MHPMEVENT3, 0),       # trap 24
        csrrs(5, CSR_MHPMCOUNTER3, 0),     # trap 25
        csrrs(5, CSR_HPMCOUNTER3, 0),      # trap 26
        csrrs(5, CSR_HPMCOUNTER31, 0),     # trap 27
        csrrw(0, CSR_HPMCOUNTER3, 0),      # trap 28
        csrrw(0, CSR_HPMCOUNTER31, 0),     # trap 29
        mailbox_store(),
    ]

    extra: dict[int, int] = {}
    for i, w in enumerate(_trap_skip_handler(4)):
        extra[TRAP_HANDLER + 4 * i] = w
    for i, w in enumerate(s_prog):
        extra[S_CODE + 4 * i] = w
    for i, w in enumerate(u_prog):
        extra[U_CODE + 4 * i] = w

    res = await run_core(
        dut,
        m_prog,
        extra_words=extra,
        mtime_fn=lambda cyc: 0x5000_0000 + cyc,
        max_cycles=15000,
    )
    res.assert_completed()
    assert res.reg(20) == 0, f"mhpmevent*/mhpmcounter* returned non-zero: {res.reg(20):#x}"
    assert res.reg(21) == 0, f"hpmcounter* returned non-zero in M-mode: {res.reg(21):#x}"
    assert res.reg(1) == 0x7 and res.reg(2) == 0x7 and res.reg(3) == 0x5
    assert res.reg(29) == 29, f"expected 29 illegal traps, got {res.reg(29)}"
    assert res.reg(30) == CAUSE_ILLEGAL
    assert 0x5000_0000 < res.reg(6) < res.reg(7)
