"""Whole-core RV64 Zicond (v1.0) verification suite (`ingrid_spade_core`).

Verifies both ratified Zicond instructions (`czero.eqz` and `czero.nez`):
  1. Directed boundary & corner-case matrix (`rs2 == 0`, `rs2 == 1`, `rs2 == 1<<63`,
     `rs2 == -1`, `rs1 == 0`, `rd == x0`, register aliasing `rd == rs1`/`rd == rs2`/
     `rs1 == rs2`, branchless conditional select `czero.eqz` + `czero.nez` + `or`,
     exact `minstret` +1 accounting, under Avalon `waitrequest` stalls & latencies).
  2. Illegal Instruction trap (cause 2, `mtval = raw encoding`) for reserved `OP`
     `funct7=0x07` `funct3` in `{0, 1, 2, 3, 4, 6}` and `OP-32` `funct7=0x07`
     `funct3` in `{5, 7}` (no word forms in Zicond), leaving destination register
     untouched.
  3. QEMU differential verification (`qemu-riscv64 -cpu rv64,...,zicond=true`)
     cross-checking all 32 architectural registers `x0..x31` bit-for-bit on a
     randomized + edge-case Zicond program.
"""

from __future__ import annotations

import random

import cocotb

from sim.ref import qemu_reference
from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MINSTRET,
    CSR_MTVAL,
    MASK64,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    add,
    addi,
    csrrs,
    csrrw,
    czero_eqz,
    czero_nez,
    li_words,
    mailbox_store,
    mret,
    mtvec_setup_words,
    r_type,
    run_core,
)

M_HANDLER = 0x1000


def _or(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 0b110, rd, 0x33)


def _sd(imm: int, rs2: int, rs1: int) -> int:
    imm &= 0xFFF
    return ((imm >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (0b011 << 12) | ((imm & 0x1F) << 7) | 0x23


@cocotb.test()
async def test_zicond_directed_edges_aliasing_and_branchless_select(dut):
    """Verify czero.eqz and czero.nez on edge values, x0/aliasing, minstret, and stalls."""
    v_a = 0xDEAD_BEEF_CAFE_BABE
    v_b = 0x1234_5678_9ABC_DEF0
    v_hi = 0x8000_0000_0000_0000
    v_lo32_zero_hi = 0x0000_0001_0000_0000  # non-zero only in upper 32 bits!

    prog: list[int] = [
        *li_words(1, v_a),
        *li_words(2, v_b),
        *li_words(3, 0),
        *li_words(4, 1),
        *li_words(5, v_hi),
        *li_words(6, MASK64),
        *li_words(7, v_lo32_zero_hi),
        # Snapshot minstret before 12 Zicond + 1 OR instructions.
        csrrs(28, CSR_MINSTRET, 0),
        # czero.eqz: rd = (rs2 == 0) ? 0 : rs1
        czero_eqz(10, 1, 3),   # rs2=0       -> 0
        czero_eqz(11, 1, 4),   # rs2=1       -> v_a
        czero_eqz(12, 1, 5),   # rs2=1<<63   -> v_a
        czero_eqz(13, 1, 6),   # rs2=-1      -> v_a
        czero_eqz(14, 1, 7),   # rs2=1<<32   -> v_a (full 64-bit zero check!)
        # czero.nez: rd = (rs2 != 0) ? 0 : rs1
        czero_nez(15, 1, 3),   # rs2=0       -> v_a
        czero_nez(16, 1, 4),   # rs2=1       -> 0
        czero_nez(17, 1, 5),   # rs2=1<<63   -> 0
        czero_nez(18, 1, 6),   # rs2=-1      -> 0
        czero_nez(19, 1, 7),   # rs2=1<<32   -> 0 (full 64-bit non-zero check!)
        # Branchless ternary: cond != 0 ? v_a : v_b  (with cond = v_lo32_zero_hi -> v_a)
        czero_eqz(20, 1, 7),   # v_a
        czero_nez(21, 2, 7),   # 0
        _or(22, 20, 21),       # v_a
        csrrs(29, CSR_MINSTRET, 0),
        # Branchless ternary with cond = 0 -> v_b
        czero_eqz(23, 1, 3),   # 0
        czero_nez(24, 2, 3),   # v_b
        _or(25, 23, 24),       # v_b
        # Destination x0 must remain 0; rs1/rs2 == x0 work cleanly.
        czero_eqz(0, 1, 4),
        czero_nez(0, 1, 0),
        czero_eqz(26, 0, 4),   # rs1=x0, rs2=1 -> 0
        czero_nez(27, 2, 0),   # rs1=v_b, rs2=x0 -> v_b
        # Register aliasing: rd == rs1 and rd == rs2 and rs1 == rs2.
        *li_words(8, v_a),
        czero_eqz(8, 8, 8),    # v_a != 0 -> stays v_a
        *li_words(9, v_b),
        czero_nez(9, 9, 9),    # v_b != 0 -> becomes 0
        mailbox_store(),
    ]

    for stall, latency in (
        (StallPattern(period=1000, stall=0), 0),
        (StallPattern(period=5, stall=2), 2),
    ):
        res = await run_core(dut, prog, stall=stall, read_latency=latency)
        res.assert_completed()
        assert res.reg(0) == 0
        assert res.reg(10) == 0
        assert res.reg(11) == v_a
        assert res.reg(12) == v_a
        assert res.reg(13) == v_a
        assert res.reg(14) == v_a
        assert res.reg(15) == v_a
        assert res.reg(16) == 0
        assert res.reg(17) == 0
        assert res.reg(18) == 0
        assert res.reg(19) == 0
        assert res.reg(22) == v_a
        assert res.reg(25) == v_b
        assert res.reg(26) == 0
        assert res.reg(27) == v_b
        assert res.reg(8) == v_a
        assert res.reg(9) == 0
        # 13 instructions between the two csrrs minstret reads (+1 for first csrrs itself = 14).
        assert res.reg(29) - res.reg(28) == 14


@cocotb.test()
async def test_zicond_reserved_encodings_trap_illegal(dut):
    """Reserved OP funct7=0x07 funct3!=5,7 and OP-32 funct7=0x07 must trap Illegal (cause 2)."""
    bad_insns = [
        r_type(0b0000111, 2, 1, f3, 10, 0x33) for f3 in (0, 1, 2, 3, 4, 6)
    ] + [
        r_type(0b0000111, 2, 1, f3, 10, 0x3B) for f3 in (5, 7)
    ]

    # Trap handler logs (mcause, mtval) at 0x600 + 16*x29, increments x29, skips 4B via mepc+4.
    handler = [
        csrrs(30, CSR_MCAUSE, 0),
        csrrs(31, CSR_MTVAL, 0),
        _sd(0, 30, 28),
        _sd(8, 31, 28),
        addi(16, 28, 28),
        addi(1, 29, 29),
        csrrs(30, CSR_MEPC, 0),
        addi(4, 30, 30),
        csrrw(0, CSR_MEPC, 30),
        mret(),
    ]

    sentinel = 0x5A5A_A5A5_1234_5678
    prog = (
        mtvec_setup_words(M_HANDLER)
        + li_words(1, 0x1111_2222_3333_4444)
        + li_words(2, 0x0)
        + li_words(10, sentinel)
        + li_words(28, 0x600)
        + [addi(0, 0, 29)]
        + bad_insns
        + [mailbox_store()]
    )

    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(prog)
    bench.load_program(handler, base=M_HANDLER)
    res = await bench.run_until_completion(max_cycles=10000)
    res.assert_completed()
    assert res.reg(10) == sentinel, "illegal Zicond-neighbor modified rd!"
    assert res.reg(29) == len(bad_insns)
    for idx, raw in enumerate(bad_insns):
        cause = res.memory.word(0x600 + 16 * idx, 8)
        tval = res.memory.word(0x600 + 16 * idx + 8, 8)
        assert cause == CAUSE_ILLEGAL, f"idx {idx}: cause {cause} != {CAUSE_ILLEGAL}"
        assert tval == raw, f"idx {idx}: mtval {tval:#010x} != {raw:#010x}"


@cocotb.test()
async def test_zicond_matches_qemu_reference(dut):
    """Differential check: Zicond program matches qemu-riscv64 across all 32 registers."""
    usable, reason = qemu_reference.qemu_available()
    if not usable:
        dut._log.warning("skipping QEMU differential Zicond test: %s", reason)
        return

    rng = random.Random(0x21C0_AD01)
    # Zero x2..x31 first so QEMU's pre-set sp (x2) matches RTL reset state.
    body: list[int] = [addi(0, 0, r) for r in range(1, 32)]
    # Seed registers x1..x15 with deterministic edge + random 64-bit values.
    edges = [
        0,
        1,
        MASK64,
        0x8000_0000_0000_0000,
        0x0000_0001_0000_0000,
        0x0000_0000_FFFF_FFFF,
        0xFFFF_FFFF_0000_0000,
        0x0123_4567_89AB_CDEF,
    ]
    for r in range(1, 9):
        body.extend(li_words(r, edges[r - 1]))
    for r in range(9, 16):
        body.extend(li_words(r, rng.getrandbits(64)))

    # 80 pseudo-random Zicond + ADD/OR operations across x1..x31.
    for step in range(80):
        rd = rng.randint(1, 31)
        rs1 = rng.randint(0, 31)
        rs2 = rng.randint(0, 31)
        if step % 3 == 0:
            body.append(czero_eqz(rd, rs1, rs2))
        elif step % 3 == 1:
            body.append(czero_nez(rd, rs1, rs2))
        else:
            body.append(_or(rd, rs1, rs2) if (step & 1) else add(rd, rs1, rs2))

    first_dump_pc = len(body) * 4
    # QEMU exit sequence: li a7, 93; li a0, 0; ecall.
    qemu_prog = body + [addi(93, 0, 17), addi(0, 0, 10), 0x00000073]
    rtl_prog = body + [mailbox_store()]

    qemu_regs = qemu_reference.run_reference(qemu_prog, first_dump_pc)
    rtl_res = await run_core(dut, rtl_prog, stall=StallPattern(period=7, stall=2), read_latency=1)
    rtl_res.assert_completed()

    for idx in range(32):
        assert rtl_res.reg(idx) == qemu_regs[idx], (
            f"x{idx}: RTL={rtl_res.reg(idx):#018x} != QEMU={qemu_regs[idx]:#018x}"
        )
