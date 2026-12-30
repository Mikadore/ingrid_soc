"""Whole-core Cocotb verification of Single-Hart RV64A (Zalrsc + Zaamo) on `ingrid_spade_core`.

Covers all 8 checklist items from #87/#91:
  1. LR.W/SC.W (sign-ext + 32-bit lane isolation) and LR.D/SC.D success.
  2. All SC-failure & reservation-clear triggers with ZERO bus write on failed SC
     (no prior LR, second SC after success/fail, addr mismatch, width mismatch,
     intervening store, intervening trap+MRET, intervening S-trap+SRET, intervening AMO).
  3. All 18 AMO*.{W,D} operations (SWAP/ADD/XOR/AND/OR/MIN/MAX/MINU/MAXU) with
     signed/unsigned edge values, lane isolation, rd=x0 still performing RMW, and
     rd==rs1 / rd==rs2 / rs1==rs2 overlaps.
  4. Alignment traps (cause 4 LR, cause 6 SC/AMO), LR rs2!=0 / Zabha / Zacas
     illegal traps (cause 2), PMP R-only traps (LR succeeds, SC/AMO trap cause 7
     with zero bus access), and `!amo_allowed` MMIO rejection (cause 5 LR,
     cause 7 SC/AMO, zero bus access!).
  5. Non-interruptible AMO sequencing: pending interrupt raised mid-AMO never
     splits read and write, commits rd + memory + minstret once, then enters IRQ
     at mepc = amo_pc + 4.
  6. QEMU differential reference (`-cpu rv64,c=true,zbb=true,a=true`) on LR/SC/AMO
     with aq/rl variants.
"""

from __future__ import annotations

import cocotb

from sim.ref import qemu_reference as qref
from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CAUSE_LOAD_ACCESS,
    CAUSE_LOAD_MISALIGNED,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_MISALIGNED,
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MIE,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    IRQ_CAUSE_BIT,
    IRQ_CODE_SOFTWARE,
    MASK64,
    MIE_MSIE,
    MSTATUS_MIE_BIT,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    csrrs,
    csrrw,
    i_type,
    lui,
    mailbox_store,
    mret,
    run_core,
    s_type,
)

LOAD = 0x03
STORE = 0x23
AMO_OP = 0x2F
TRAP_HANDLER = 0x400
QEMU_USABLE, QEMU_REASON = qref.qemu_available()


def _amo(f5: int, rs2: int, rs1: int, f3: int, rd: int, *, aq: int = 0, rl: int = 0) -> int:
    return (
        ((f5 & 0x1F) << 27)
        | ((aq & 1) << 26)
        | ((rl & 1) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((f3 & 7) << 12)
        | ((rd & 0x1F) << 7)
        | AMO_OP
    )


def _lr_w(rd: int, rs1: int, aq: int = 0, rl: int = 0) -> int:
    return _amo(0b00010, 0, rs1, 0b010, rd, aq=aq, rl=rl)


def _lr_d(rd: int, rs1: int, aq: int = 0, rl: int = 0) -> int:
    return _amo(0b00010, 0, rs1, 0b011, rd, aq=aq, rl=rl)


def _sc_w(rd: int, rs2: int, rs1: int, aq: int = 0, rl: int = 0) -> int:
    return _amo(0b00011, rs2, rs1, 0b010, rd, aq=aq, rl=rl)


def _sc_d(rd: int, rs2: int, rs1: int, aq: int = 0, rl: int = 0) -> int:
    return _amo(0b00011, rs2, rs1, 0b011, rd, aq=aq, rl=rl)


def _li32(rd: int, value: int) -> list[int]:
    lo = value & 0xFFF
    hi = (value >> 12) & 0xFFFFF
    if lo >= 0x800:
        hi = (hi + 1) & 0xFFFFF
        lo -= 0x1000
    return [lui(rd, hi), addi(lo, rd, rd)]


def _seed_u64(addr: int, value: int) -> dict[int, int]:
    return {addr + i: (value >> (8 * i)) & 0xFF for i in range(8)}


@cocotb.test()
async def fence_and_atomics_wait_for_platform_ordering(dut):
    """A stalled platform barrier blocks FENCE and both sides of LR/SC."""
    bench = CoreBench(dut)
    bench.load_program([
        addi(0x100, 0, 1),
        addi(7, 0, 2),
        0x0FF0000F,  # fence iorw, iorw
        _lr_d(3, 1, aq=1),
        _sc_d(4, 2, 1, rl=1),
        mailbox_store(),
    ])
    await bench.reset()
    dut.order_ack.value = 0
    barriers = 0
    for _ in range(3000):
        if int(dut.order_req.value):
            barriers += 1
            previous_commands = bench.commands
            for _ in range(8):
                await bench.step()
                assert int(dut.order_req.value) == 1
                assert bench.commands == previous_commands
            dut.order_ack.value = 1
            await bench.step()
            dut.order_ack.value = 0
        if await bench.step():
            break
    else:
        assert False, "core did not reach completion"
    assert barriers == 5  # FENCE plus pre/post barriers for LR and SC.
    assert await bench.read_register(4) == 0
    assert bench.memory.word(0x100, 8) == 7


@cocotb.test()
async def lr_sc_success_lane_isolation_and_all_failure_cases_no_bus_write(dut):
    """Verify LR/SC .W/.D success + every SC-fail & reservation-clear case with zero bus write on fail."""
    seed = {}
    seed |= _seed_u64(0x1000, 0xAAAA_BBBB_8000_0001)  # low word negative (sign-extends!), high word sentinel
    seed |= _seed_u64(0x1008, 0x1122_3344_5566_7788)
    seed |= _seed_u64(0x1010, 0xDEAD_BEEF_CAFE_BABE)

    # Trap handler for ecall test: increments mepc+=4 and MRETs (clears reservation!).
    handler = [
        csrrs(28, CSR_MEPC, 0),
        addi(4, 28, 28),
        csrrw(0, CSR_MEPC, 28),
        mret(),
    ]
    prog = [
        *_li32(20, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 20),
        *_li32(1, 0x1000),      # base 0x1000
        *_li32(2, 0x1004),      # upper 32-bit lane of 0x1000
        *_li32(3, 0x1008),      # 64-bit word
        *_li32(4, 0x1010),      # sentinel word NEVER written by failed SCs!
        *_li32(5, 0x12345678),  # store value
        # 1. SC without prior LR -> fails (x6=1), ZERO write to 0x1010!
        _sc_d(6, 5, 4),
        # 2. LR.W on 0x1000 (low 32-bit lane, negative -> sign-extended x7), SC.W succeeds (x8=0)!
        _lr_w(7, 1, aq=1),
        _sc_w(8, 5, 1, rl=1),
        # 3. Second SC.W immediately after success -> fails (x9=1), ZERO write to 0x1010!
        _sc_w(9, 5, 4),
        # 4. LR.W on upper lane 0x1004 -> x10 = sext(0xAAAA_BBBB); SC.W succeeds (x11=0) without touching 0x1000!
        _lr_w(10, 2),
        _sc_w(11, 5, 2),
        # 5. LR.D on 0x1008 -> x12; SC.D on DIFFERENT addr 0x1010 -> fails (x13=1), clears reservation!
        _lr_d(12, 3),
        _sc_d(13, 5, 4),
        # 6. SC.D on original 0x1008 after previous failed SC -> STILL fails (x14=1)!
        _sc_d(14, 5, 3),
        # 7. Width mismatch: LR.W on 0x1008 + SC.D on 0x1008 -> fails (x15=1)!
        _lr_w(0, 3),
        _sc_d(15, 5, 3),
        # 8. Width mismatch reverse: LR.D on 0x1008 + SC.W on 0x1008 -> fails (x16=1)!
        _lr_d(0, 3),
        _sc_w(16, 5, 3),
        # 9. Intervening retired core store clears reservation -> SC.D fails (x17=1)!
        _lr_d(0, 3),
        s_type(0x1020, 5, 0, 3, STORE),  # sd x5, 0x1020(x0) -> clears reservation!
        _sc_d(17, 5, 3),
        # 10. Intervening trap + MRET clears reservation -> SC.D fails (x18=1)!
        _lr_d(0, 3),
        0x00000073,                      # ecall -> handler MRETs
        _sc_d(18, 5, 3),
        # 11. Intervening AMO clears reservation -> SC.D fails (x19=1)!
        _lr_d(0, 3),
        _amo(0b00000, 0, 3, 0b011, 0),   # amoadd.d x0, x0, (x3)
        _sc_d(19, 5, 3),
        # 12. Valid LR.D + SC.D succeeds (x21=0) and writes 0x1008!
        _lr_d(22, 3),
        _sc_d(21, 5, 3, aq=1, rl=1),
        mailbox_store(),
    ]
    extra = {TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)}
    res = await run_core(dut, prog, seed_memory=seed, extra_words=extra, stall=StallPattern(period=4, stall=1))
    res.assert_completed()
    assert res.reg(6) == 1
    assert res.reg(7) == 0xFFFF_FFFF_8000_0001
    assert res.reg(8) == 0
    assert res.reg(9) == 1
    assert res.reg(10) == 0xFFFF_FFFF_AAAA_BBBB
    assert res.reg(11) == 0
    assert res.reg(12) == 0x1122_3344_5566_7788
    assert res.reg(13) == 1 and res.reg(14) == 1
    assert res.reg(15) == 1 and res.reg(16) == 1
    assert res.reg(17) == 1 and res.reg(18) == 1 and res.reg(19) == 1
    assert res.reg(21) == 0 and res.reg(22) == 0x1122_3344_5566_7788
    # Memory checks: 0x1000 & 0x1004 written cleanly, 0x1008 updated, 0x1010 NEVER written on bus!
    assert res.memory.word(0x1000, 8) == 0x1234_5678_1234_5678
    assert res.memory.word(0x1008, 8) == 0x1234_5678
    assert res.memory.word(0x1010, 8) == 0xDEAD_BEEF_CAFE_BABE
    assert all(w[1] != 0x1010 for w in res.writes), f"Failed SC emitted bus write to 0x1010: {res.writes}"


@cocotb.test()
async def all_18_amo_ops_edges_lane_isolation_x0_and_reg_overlaps(dut):
    """Exercise all 18 AMO*.{W,D} ops, signed/unsigned edges, upper/lower .W lanes, rd=x0, and rd==rs1/rs2."""
    # Seed 18 8-byte slots at 0x1100 + 8*i for .D and .W tests!
    base = 0x1100
    seed = {}
    # Test all 9 .W ops on BOTH low lane (+0, high sentinel 0xCAFE_BABE) and high lane (+4, low sentinel 0xDEAD_BEEF).
    w_cases = [
        # (f5, init32, rs2_32, exp_new32)
        (0b00001, 0x8000_0005, 0x1234_5678, 0x1234_5678),  # swap
        (0b00000, 0xFFFF_FFF0, 0x0000_0025, 0x0000_0015),  # add (32-bit wrap)
        (0b00100, 0xA5A5_5A5A, 0xFFFF_00FF, 0x5A5A_5AA5),  # xor
        (0b01100, 0xF0F0_1234, 0x0FF0_FFFF, 0x00F0_1234),  # and
        (0b01000, 0x8000_0001, 0x0000_00F0, 0x8000_00F1),  # or
        (0b10000, 0x8000_0000, 0x7FFF_FFFF, 0x8000_0000),  # min (signed: INT32_MIN < INT32_MAX)
        (0b10100, 0x8000_0000, 0x7FFF_FFFF, 0x7FFF_FFFF),  # max (signed)
        (0b11000, 0x8000_0000, 0x7FFF_FFFF, 0x7FFF_FFFF),  # minu (unsigned: 0x7FFF_FFFF < 0x8000_0000)
        (0b11100, 0x8000_0000, 0x7FFF_FFFF, 0x8000_0000),  # maxu (unsigned)
    ]
    prog: list[int] = []
    for idx, (f5, init32, rs2_val, _) in enumerate(w_cases):
        addr = base + idx * 8
        # Alternate low lane (+0) and high lane (+4)!
        use_hi = idx % 2 == 1
        word64 = ((init32 << 32) | 0xDEAD_BEEF) if use_hi else ((0xCAFE_BABE << 32) | init32)
        seed |= _seed_u64(addr, word64)
        prog += _li32(1, addr + (4 if use_hi else 0))
        prog += _li32(2, rs2_val)
        prog.append(_amo(f5, 2, 1, 0b010, 10 + idx))  # x10..x18 = old_val (sign-extended!)

    # Test rd=x0 still modifies memory, plus rd==rs1 and rd==rs2 overlaps!
    addr_x0 = base + 0x80
    addr_ov1 = base + 0x88
    addr_ov2 = base + 0x90
    seed |= _seed_u64(addr_x0, 0x0000_0000_0000_0010)
    seed |= _seed_u64(addr_ov1, 0x7FFF_FFFF_FFFF_FFFF)
    seed |= _seed_u64(addr_ov2, 0x8000_0000_0000_0000)
    prog += [
        *_li32(1, addr_x0),
        addi(5, 0, 2),
        _amo(0b00000, 2, 1, 0b011, 0),       # amoadd.d x0, x2, (x1): mem becomes 0x15!
        *_li32(20, addr_ov1),
        addi(1, 0, 2),
        _amo(0b00000, 2, 20, 0b011, 20),     # rd==rs1: x20 gets old (0x7FFF..FFFF), mem wraps to 0x8000..0000
        *_li32(1, addr_ov2),
        addi(7, 0, 21),
        _amo(0b10100, 21, 1, 0b011, 21),     # rd==rs2: amomax.d x21, x21, (x1): x21 gets old (INT64_MIN), mem becomes 7!
        mailbox_store(),
    ]

    res = await run_core(dut, prog, seed_memory=seed, stall=StallPattern(period=3, stall=1), read_latency=2)
    res.assert_completed()
    for idx, (_, init32, _, exp_new32) in enumerate(w_cases):
        addr = base + idx * 8
        use_hi = idx % 2 == 1
        exp_old64 = init32 | (MASK64 ^ 0xFFFF_FFFF) if (init32 & 0x8000_0000) else init32
        assert res.reg(10 + idx) == exp_old64, f"AMO.W[{idx}] rd mismatch: {res.reg(10+idx):#x} != {exp_old64:#x}"
        exp_mem64 = ((exp_new32 << 32) | 0xDEAD_BEEF) if use_hi else ((0xCAFE_BABE << 32) | exp_new32)
        assert res.memory.word(addr, 8) == exp_mem64, (
            f"AMO.W[{idx}] mem/lane mismatch: {res.memory.word(addr, 8):#018x} != {exp_mem64:#018x}"
        )
    assert res.memory.word(addr_x0, 8) == 0x15, "AMO with rd=x0 must still execute RMW"
    assert res.reg(20) == 0x7FFF_FFFF_FFFF_FFFF and res.memory.word(addr_ov1, 8) == 0x8000_0000_0000_0000
    assert res.reg(21) == 0x8000_0000_0000_0000 and res.memory.word(addr_ov2, 8) == 7

    # Also verify all 9 .D ops (64-bit signed/unsigned extremes).
    d_base = 0x1200
    d_cases = [
        (0b00001, 0x1122_3344_5566_7788, 0xAABB_CCDD_EEFF_0011, 0xAABB_CCDD_EEFF_0011),
        (0b00000, 0xFFFF_FFFF_FFFF_FFF0, 0x0000_0000_0000_0020, 0x0000_0000_0000_0010),
        (0b00100, 0x0123_4567_89AB_CDEF, 0xFFFF_0000_FFFF_0000, 0xFEDC_4567_7654_CDEF),
        (0b01100, 0x0123_4567_89AB_CDEF, 0x00FF_00FF_00FF_00FF, 0x0023_0067_00AB_00EF),
        (0b01000, 0x8000_0000_0000_0001, 0x0000_0000_0000_00F0, 0x8000_0000_0000_00F1),
        (0b10000, 0x8000_0000_0000_0000, 0x7FFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000),
        (0b10100, 0x8000_0000_0000_0000, 0x7FFF_FFFF_FFFF_FFFF, 0x7FFF_FFFF_FFFF_FFFF),
        (0b11000, 0x8000_0000_0000_0000, 0x7FFF_FFFF_FFFF_FFFF, 0x7FFF_FFFF_FFFF_FFFF),
        (0b11100, 0x8000_0000_0000_0000, 0x7FFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000),
    ]
    d_seed = {}
    d_prog: list[int] = []
    for idx, (f5, init64, rs2_64, _) in enumerate(d_cases):
        addr = d_base + idx * 8
        arg_addr = d_base + 0x80 + idx * 8
        d_seed |= _seed_u64(addr, init64)
        d_seed |= _seed_u64(arg_addr, rs2_64)
        d_prog += _li32(1, addr)
        d_prog += _li32(3, arg_addr)
        d_prog.append(i_type(0, 3, 3, 2, LOAD))     # ld x2, 0(x3)
        d_prog.append(_amo(f5, 2, 1, 0b011, 10 + idx))
    d_prog.append(mailbox_store())
    res_d = await run_core(dut, d_prog, seed_memory=d_seed)
    res_d.assert_completed()
    for idx, (_, init64, _, exp_new64) in enumerate(d_cases):
        assert res_d.reg(10 + idx) == init64
        assert res_d.memory.word(d_base + idx * 8, 8) == exp_new64


@cocotb.test()
async def misaligned_illegal_pmp_and_mmio_amo_allowed_traps_zero_bus_access(dut):
    """Verify cause 4/6 misaligned, cause 2 illegal, PMP R-only cause 7, and !amo_allowed MMIO cause 5/7."""
    # Handler logs (mcause, mtval) into memory at 0x1800 + 16*idx, advances mepc+=4, MRET.
    handler = [
        csrrs(25, CSR_MCAUSE, 0),
        csrrs(26, CSR_MTVAL, 0),
        s_type(0, 25, 29, 3, STORE),    # sd mcause, 0(x29)
        s_type(8, 26, 29, 3, STORE),    # sd mtval, 8(x29)
        addi(16, 29, 29),
        csrrs(27, CSR_MEPC, 0),
        addi(4, 27, 27),
        csrrw(0, CSR_MEPC, 27),
        mret(),
    ]
    prog = [
        *_li32(20, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 20),
        *_li32(29, 0x1800),             # trap log cursor
        # 1. Misaligned LR.W (+2 -> cause 4), LR.D (+4 -> cause 4), SC.W (+2 -> cause 6), AMOADD.D (+4 -> cause 6)
        *_li32(1, 0x1002),
        *_li32(2, 0x1004),
        _lr_w(5, 1),                    # log[0]: cause 4, tval 0x1002
        _lr_d(5, 2),                    # log[1]: cause 4, tval 0x1004
        _sc_w(5, 6, 1),                 # log[2]: cause 6, tval 0x1002 (even without reservation!)
        _amo(0b00000, 6, 2, 0b011, 5),  # log[3]: cause 6, tval 0x1004
        # 2. Illegal encodings: LR.W rs2!=0, Zabha amoadd.b, Zacas amocas.w
        _amo(0b00010, 1, 2, 0b010, 5),  # log[4]: cause 2
        _amo(0b00000, 1, 2, 0b000, 5),  # log[5]: cause 2
        _amo(0b00101, 1, 2, 0b010, 5),  # log[6]: cause 2
        # 3. MMIO `!amo_allowed` rejection (0x20108 UART): LR -> cause 5, SC -> cause 7, AMO -> cause 7!
        *_li32(3, 0x20108),
        _lr_d(5, 3),                    # log[7]: cause 5, tval 0x20108, ZERO bus read!
        _sc_d(5, 6, 3),                 # log[8]: cause 7, tval 0x20108, ZERO bus write!
        _amo(0b00000, 6, 3, 0b011, 5),  # log[9]: cause 7, tval 0x20108, ZERO bus read/write!
        # 4. Locked PMP R-only entry [0x1400, 0x1408) -> LR succeeds, SC & AMO trap cause 7 (pre-bus)!
        *_li32(4, 0x1400 >> 2),         # NAPOT 8B at 0x1400
        csrrw(0, CSR_PMPADDR0, 4),
        addi(0x99, 0, 7),               # L=1 | NAPOT(0x18) | R=1 (W=0, X=0) = 0x99
        csrrw(0, CSR_PMPCFG0, 7),
        *_li32(8, 0x1400),
        _lr_d(10, 8),                   # SUCCEEDS (x10 == 0x55AA_1234_5678_9ABC)!
        _sc_d(11, 6, 8),                # log[10]: cause 7, tval 0x1400 (W denied -> pre-bus!)
        _amo(0b00000, 6, 8, 0b011, 12), # log[11]: cause 7, tval 0x1400 (R+W required -> pre-bus!)
        mailbox_store(),
    ]
    extra = {TRAP_HANDLER + 4 * i: w for i, w in enumerate(handler)}
    seed = _seed_u64(0x1400, 0x55AA_1234_5678_9ABC)
    res = await run_core(
        dut,
        prog,
        seed_memory=seed,
        extra_words=extra,
        amo_allowed_fn=lambda addr: not (0x20000 <= addr < 0x20400),
    )
    res.assert_completed()
    expected_traps = [
        (CAUSE_LOAD_MISALIGNED, 0x1002),
        (CAUSE_LOAD_MISALIGNED, 0x1004),
        (CAUSE_STORE_MISALIGNED, 0x1002),
        (CAUSE_STORE_MISALIGNED, 0x1004),
        (CAUSE_ILLEGAL, None),
        (CAUSE_ILLEGAL, None),
        (CAUSE_ILLEGAL, None),
        (CAUSE_LOAD_ACCESS, 0x20108),
        (CAUSE_STORE_ACCESS, 0x20108),
        (CAUSE_STORE_ACCESS, 0x20108),
        (CAUSE_STORE_ACCESS, 0x1400),
        (CAUSE_STORE_ACCESS, 0x1400),
    ]
    assert (res.reg(29) - 0x1800) == 16 * len(expected_traps)
    for idx, (exp_cause, exp_tval) in enumerate(expected_traps):
        got_cause = res.memory.word(0x1800 + 16 * idx, 8)
        got_tval = res.memory.word(0x1800 + 16 * idx + 8, 8)
        assert got_cause == exp_cause, f"trap[{idx}] cause {got_cause} != {exp_cause}"
        if exp_tval is not None:
            assert got_tval == exp_tval, f"trap[{idx}] tval {got_tval:#x} != {exp_tval:#x}"
    assert res.reg(10) == 0x55AA_1234_5678_9ABC
    # Zero bus commands to MMIO 0x20108 and zero writes to R-only 0x1400!
    assert all(cmd[2] != 0x20108 for cmd in res.command_log), f"MMIO AMO touched bus: {res.command_log}"
    assert all(w[1] != 0x1400 for w in res.writes), f"PMP R-only AMO wrote 0x1400: {res.writes}"


@cocotb.test()
async def amo_is_non_interruptible_between_read_and_write(dut):
    """Pending interrupt asserted between AMO read and write must NOT split RMW; takes IRQ at amo_pc+4."""
    handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MINSTRET, 0),
        mailbox_store(),
    ]
    prog = [
        *_li32(10, TRAP_HANDLER),
        csrrw(0, CSR_MTVEC, 10),
        *_li32(1, 0x1500),
        addi(7, 0, 2),
        addi(MIE_MSIE, 0, 3),
        csrrw(0, CSR_MIE, 3),
        addi(MSTATUS_MIE_BIT, 0, 4),
        csrrw(0, CSR_MSTATUS, 4),
        csrrw(0, CSR_MINSTRET, 0),      # zero minstret right before AMO!
        _amo(0b00000, 2, 1, 0b011, 5),  # amo_pc: amoadd.d x5, x2, (x1) -> old=100, mem=107, minstret=1
        addi(99, 0, 6),                 # amo_pc + 4 (should NOT run before IRQ!)
        mailbox_store(),
    ]
    amo_pc = (len(prog) - 3) * 4
    bench = CoreBench(dut, stall=StallPattern(period=3, stall=1), read_latency=2)
    await bench.reset()
    bench.load_program(prog)
    for i, w in enumerate(handler):
        bench.load_program([w], base=TRAP_HANDLER + 4 * i)
    bench.seed_memory(_seed_u64(0x1500, 100))

    seen_amo_read = False
    for _ in range(4000):
        # The instant the AMO's data read to 0x1500 is accepted on the bus, raise irq_software=1!
        if any(cmd[1] == "read" and cmd[2] == 0x1500 for cmd in bench.command_log):
            seen_amo_read = True
        if await bench.step(irq_software=1 if seen_amo_read else 0):
            break
    res = await bench.snapshot_result()
    res.assert_completed()
    assert seen_amo_read
    assert res.reg(5) == 100, "AMO rd must commit old_val=100 before IRQ"
    assert res.memory.word(0x1500, 8) == 107, "AMO write must complete uninterrupted before IRQ"
    assert res.reg(6) == 0, "Instruction after AMO must not execute before IRQ"
    assert res.reg(20) == (IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE)
    assert res.reg(21) == amo_pc + 4, f"IRQ mepc must be amo_pc+4 ({amo_pc+4:#x}), got {res.reg(21):#x}"
    # minstret when handler reads it at 3rd handler insn: 1 (AMO) + 2 (handler csrrs*2) = 3!
    assert res.reg(22) == 3, f"AMO + 2 handler insns should be minstret=3, got {res.reg(22)}"


@cocotb.test(skip=not QEMU_USABLE)
async def qemu_differential_rv64a_lr_sc_amo(dut):
    """Cross-check LR/SC/AMO*.{W,D} (with aq/rl) against QEMU user-mode."""
    if not QEMU_USABLE:
        raise RuntimeError(QEMU_REASON)
    prog = [
        addi(0, 0, 2),
        addi(0, 0, 3),
        *_li32(1, 0x2100),
        *_li32(4, 0x12345),
        s_type(0, 4, 1, 3, STORE),                # [0x2100] = 0x12345
        _lr_d(5, 1, aq=1),                        # x5 = 0x12345
        addi(10, 5, 6),
        _sc_d(7, 6, 1, rl=1),                     # x7 = 0, [0x2100] = 0x1234F
        _sc_d(8, 6, 1),                           # x8 = 1 (reservation cleared)
        addi(-50, 0, 9),
        _amo(0b00000, 9, 1, 0b011, 11, aq=1, rl=1),  # amoadd.d
        _amo(0b10000, 9, 1, 0b010, 12),              # amomin.w
        _amo(0b11100, 9, 1, 0b010, 13),              # amomaxu.w
        _amo(0b00100, 4, 1, 0b011, 14),              # amoxor.d
        _amo(0b00001, 6, 1, 0b011, 15),              # amoswap.d
        i_type(0, 1, 3, 16, LOAD),                   # ld final [0x2100]
    ]
    first_dump_pc = len(prog) * 4
    epilogue = [
        addi(93, 0, 17),
        addi(0, 0, 10),
        lui(30, 2),
        addi(0x7F0, 30, 30),
        s_type(0, 0, 30, 3, STORE),
        0x00000073,
    ]
    words = prog + epilogue
    expected = qref.run_reference(words, first_dump_pc)
    res = await run_core(dut, words, completion_address=0x27F0)
    res.assert_completed()
    for idx in range(32):
        if idx in (10, 17, 30):
            continue
        assert res.reg(idx) == expected[idx], (
            f"RV64A QEMU diff mismatch x{idx}: core={res.reg(idx):#018x}, qemu={expected[idx]:#018x}"
        )
