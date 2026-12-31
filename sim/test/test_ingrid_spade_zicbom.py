"""Whole-core Cocotb verification of RISC-V Zicbom (v1.0) on `ingrid_spade_core`.

Covers the full Zicbom v1.0 architectural contract:
  1. M-mode execution of `cbo.inval` (cbo_op=1), `cbo.clean` (cbo_op=2), and
     `cbo.flush` (cbo_op=3) with unaligned `rs1[4:0]` and `rs1 = x0`, 4-phase
     `cbo_req`/`cbo_ack` stall tolerance, zero bus traffic, and `minstret`
     accounting (independent of `menvcfg`/`senvcfg` being 0).
  2. Illegal instruction traps (`cause 2`, `mtval = raw_insn`) for `cbo.zero`
     (`imm12 = 0x004`, Zicboz), reserved `imm12` values, and `rd != 0`.
  3. Full M/S/U `menvcfg` (`0x30A`) / `senvcfg` (`0x10A`) privilege gating and
     `CBIE`/`CBCFE` matrix, including `CBIE=01` overriding `11` to flush
     semantics (`cbo_op = 3`), S-mode trap delegation (`medeleg`), and
     illegal-instruction priority over address/PMP/PMA faults.
  4. Effective address (`rs1`), high-64b address (`rs1[63:32] != 0`), MMIO
     (`!amo_allowed`), and PMP fault semantics (`Store/AMO Access Fault`,
     `cause 7`, unmasked `mtval`/`stval = rs1`): R+W allowed, R-only allowed
     (CMO v1.0 Section 2.5.2), X-only denied, no-access/unmatched denied,
     locked-entry M-mode enforcement, and sub-32-byte NA4 granule denial
     inside a 32-byte cache block.
  5. `Zalrsc` reservation clearing on `cbo.inval`/`cbo.clean`/`cbo.flush`, and
     non-interruptible `cbo.*` completion before servicing a pending IRQ.
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CAUSE_STORE_ACCESS,
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MENVCFG,
    CSR_MEPC,
    CSR_MIE,
    CSR_MINSTRET,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPADDR2,
    CSR_PMPADDR3,
    CSR_PMPCFG0,
    CSR_SCAUSE,
    CSR_SENVCFG,
    CSR_SEPC,
    CSR_SSTATUS,
    CSR_STVAL,
    CSR_STVEC,
    IRQ_CAUSE_BIT,
    IRQ_CODE_SOFTWARE,
    MASK64,
    MIE_MSIE,
    MSTATUS_MIE_BIT,
    MSTATUS_MPP_S,
    MSTATUS_MPP_U,
    MSTATUS_SPP_BIT,
)
from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    cbo_clean,
    cbo_flush,
    cbo_inval,
    cbo_zero,
    csrrs,
    csrrw,
    i_type,
    li_words,
    mailbox_store,
    mret,
    run_core,
    s_type,
    sret,
)

CBO_OP_INVAL = 1
CBO_OP_CLEAN = 2
CBO_OP_FLUSH = 3

OFF, TOR, NA4, NAPOT = 0, 1, 2, 3

M_HANDLER = 0x500
S_HANDLER = 0x580
TEST_CODE = 0x600
TRAP_RING = 0x900


def _pmp_byte(mode: int = OFF, *, r: int = 0, w: int = 0, x: int = 0, lock: int = 0) -> int:
    return ((mode & 3) << 3) | ((x & 1) << 2) | ((w & 1) << 1) | (r & 1) | ((lock & 1) << 7)


def _csr_write(csr: int, val: int, tmp: int = 28) -> list[int]:
    return li_words(tmp, val) + [csrrw(0, csr, tmp)]


def _pmp_allow_all(tmp: int = 28) -> list[int]:
    return (
        _csr_write(CSR_PMPADDR0, 0x3FFFFFFF, tmp)
        + _csr_write(CSR_PMPCFG0, _pmp_byte(TOR, r=1, w=1, x=1), tmp)
    )


def _m_trap_ring_handler(ring_base: int = TRAP_RING) -> list[int]:
    """Log each M-trap as (mcause, mepc, mtval, 0) at ring_base + 32*x29, x29++, mepc+=4, MRET."""
    return (
        li_words(30, ring_base)
        + [
            # x31 = x29 << 5
            i_type(5, 29, 1, 31, 0x13),
            # x30 = ring_base + (x29 << 5)
            (0 << 25) | (31 << 20) | (30 << 15) | (0 << 12) | (30 << 7) | 0x33,
            csrrs(31, CSR_MCAUSE, 0),
            s_type(0, 31, 30, 3),
            csrrs(31, CSR_MEPC, 0),
            s_type(8, 31, 30, 3),
            csrrs(31, CSR_MTVAL, 0),
            s_type(16, 31, 30, 3),
            s_type(24, 0, 30, 3),  # mode tag 0 = M-handler
            addi(1, 29, 29),
            csrrs(31, CSR_MEPC, 0),
            addi(4, 31, 31),
            csrrw(0, CSR_MEPC, 31),
            mret(),
        ]
    )


def _s_trap_ring_handler(ring_base: int = TRAP_RING) -> list[int]:
    """Log each S-trap as (scause, sepc, stval, 1) at ring_base + 32*x29, x29++, sepc+=4, SRET."""
    return (
        li_words(30, ring_base)
        + [
            i_type(5, 29, 1, 31, 0x13),
            (0 << 25) | (31 << 20) | (30 << 15) | (0 << 12) | (30 << 7) | 0x33,
            csrrs(31, CSR_SCAUSE, 0),
            s_type(0, 31, 30, 3),
            csrrs(31, CSR_SEPC, 0),
            s_type(8, 31, 30, 3),
            csrrs(31, CSR_STVAL, 0),
            s_type(16, 31, 30, 3),
            addi(1, 0, 31),
            s_type(24, 31, 30, 3),  # mode tag 1 = S-handler
            addi(1, 29, 29),
            csrrs(31, CSR_SEPC, 0),
            addi(4, 31, 31),
            csrrw(0, CSR_SEPC, 31),
            sret(),
        ]
    )


def _read_ring(memory, count: int, ring_base: int = TRAP_RING) -> list[tuple[int, int, int, int]]:
    return [
        (
            memory.word(ring_base + 32 * i + 0, 8),
            memory.word(ring_base + 32 * i + 8, 8),
            memory.word(ring_base + 32 * i + 16, 8),
            memory.word(ring_base + 32 * i + 24, 8),
        )
        for i in range(count)
    ]


def _place(segments: dict[int, list[int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for base, words in segments.items():
        for i, w in enumerate(words):
            out[base + 4 * i] = w
    return out


async def _run_with_cbo_monitor(
    dut,
    prog: list[int],
    *,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    stall: StallPattern | None = None,
    read_latency: int = 1,
    cbo_stall_cycles: int = 0,
    amo_allowed_fn=None,
    max_cycles: int = 20000,
):
    """Run core while recording every (cbo_op, block_addr) 4-phase CBO handshake."""
    bench = CoreBench(dut, stall=stall, read_latency=read_latency)
    await bench.reset()
    bench.load_program(prog)
    if seed_memory:
        bench.seed_memory(seed_memory)
    if extra_words:
        for addr, word in extra_words.items():
            bench.load_program([word], base=addr)

    dut.cbo_ack.value = 0
    cbo_events: list[tuple[int, int]] = []
    for _ in range(max_cycles):
        if int(dut.cbo_req.value):
            op = int(dut.cbo_op.value)
            raw_amo_addr = int(dut.amo_addr.value)
            assert (raw_amo_addr & 0x1F) == 0, f"amo_addr must be 32-byte aligned in CboExecute: {raw_amo_addr:#x}"
            block_addr = raw_amo_addr
            cbo_events.append((op, block_addr))
            prev_cmds = bench.commands
            for _ in range(cbo_stall_cycles):
                if await bench.step(amo_allowed_fn=amo_allowed_fn):
                    raise AssertionError("completed while stalled on cbo_ack")
                assert int(dut.cbo_req.value) == 1
                assert int(dut.cbo_op.value) == op
                assert bench.commands == prev_cmds, "bus command issued while awaiting cbo_ack"
            dut.cbo_ack.value = 1
            done = await bench.step(amo_allowed_fn=amo_allowed_fn)
            dut.cbo_ack.value = 0
            assert int(dut.cbo_req.value) == 0, "cbo_req must drop after cbo_ack"
            if done:
                break
            continue
        if await bench.step(amo_allowed_fn=amo_allowed_fn):
            break
    else:
        raise AssertionError("core did not complete within max_cycles")

    res = await bench.snapshot_result()
    res.assert_completed()
    return res, cbo_events


@cocotb.test()
async def test_zicbom_m_mode_exec_stall_unaligned_and_minstret(dut):
    """M-mode executes cbo.{inval,clean,flush} with unaligned rs1, rs1=x0, cbo_ack stalls, and exact minstret."""
    prog = [
        # Keep menvcfg = 0, senvcfg = 0: M-mode is always permitted!
        *li_words(1, 0x1017),  # unaligned in block 0x1000
        *li_words(2, 0x103F),  # unaligned in block 0x1020
        *li_words(3, 0x2041),  # unaligned in block 0x2040
        csrrs(10, CSR_MINSTRET, 0),
        cbo_inval(1),          # op=1, block=0x1000
        cbo_clean(2),          # op=2, block=0x1020
        cbo_flush(3),          # op=3, block=0x2040
        cbo_inval(0),          # rs1=x0 -> op=1, block=0x0000
        csrrs(11, CSR_MINSTRET, 0),
        mailbox_store(),
    ]
    res, events = await _run_with_cbo_monitor(
        dut,
        prog,
        stall=StallPattern(period=5, stall=2),
        read_latency=2,
        cbo_stall_cycles=6,
    )
    assert events == [
        (CBO_OP_INVAL, 0x1000),
        (CBO_OP_CLEAN, 0x1020),
        (CBO_OP_FLUSH, 0x2040),
        (CBO_OP_INVAL, 0x0000),
    ], events
    # 1 csrrs + 4 cbo.* = 5 retired instructions between the two minstret reads.
    assert res.reg(11) - res.reg(10) == 5, (res.reg(10), res.reg(11))


@cocotb.test()
async def test_zicbom_illegal_encodings_trap_cause2(dut):
    """Reserved CBO imm12 and rd!=0 (including cbo.zero rd!=0) trap Illegal Instruction (cause 2) with zero cbo_req."""
    bad_insns = [
        i_type(0x004, 5, 2, 1, 0x0F),                          # cbo.zero with rd=x1
        i_type(0x003, 5, 2, 0, 0x0F),                          # reserved imm12=0x003
        i_type(0x005, 5, 2, 0, 0x0F),                          # reserved imm12=0x005
        i_type(0x000, 5, 2, 1, 0x0F),                          # cbo.inval with rd=x1
        i_type(0x001, 5, 2, 7, 0x0F),                          # cbo.clean with rd=x7
        i_type(0x002, 5, 2, 31, 0x0F),                         # cbo.flush with rd=x31
    ]
    prog = (
        _csr_write(CSR_MTVEC, M_HANDLER)
        + _csr_write(CSR_MENVCFG, 0x70)
        + _csr_write(CSR_SENVCFG, 0x70)
        + [addi(0, 0, 29), *li_words(5, 0x1000)]
        + bad_insns
        + [mailbox_store()]
    )
    res, events = await _run_with_cbo_monitor(
        dut, prog, extra_words=_place({M_HANDLER: _m_trap_ring_handler()})
    )
    assert events == [], f"Illegal CBO emitted cbo_req: {events}"
    assert res.reg(29) == len(bad_insns)
    ring = _read_ring(res.memory, len(bad_insns))
    for i, raw in enumerate(bad_insns):
        cause, _epc, tval, mode = ring[i]
        assert cause == CAUSE_ILLEGAL, f"idx {i}: cause={cause}"
        assert tval == raw, f"idx {i}: tval={tval:#x} != {raw:#x}"
        assert mode == 0


@cocotb.test()
async def test_zicbom_menvcfg_senvcfg_smode_and_umode_gating_matrix(dut):
    """Verify complete S-mode and U-mode menvcfg/senvcfg CBIE/CBCFE gating, CBIE=01 flush override, and S-delegation."""
    # --- Part A: S-mode matrix (menvcfg controls S; senvcfg ignored in S) ---
    # Each S-mode case executes: cbo.inval(x5), cbo.clean(x5), cbo.flush(x5),
    # then ecall (not delegated -> returns to M-mode, which advances mepc and
    # configures the next menvcfg/senvcfg pair!).
    s_cases = [
        # (menvcfg_raw, senvcfg_raw, exp_menvcfg, exp_senvcfg, exp_ops_or_None)
        (0x00, 0x70, 0x00, 0x70, (None, None, None)),
        (0x20, 0x70, 0x00, 0x70, (None, None, None)),  # CBIE=10 -> 00!
        (0x80, 0x70, 0x80, 0x70, (None, None, None)),  # CBZE=1 RW (Zicboz), does not enable Zicbom!
        (0x10, 0x00, 0x10, 0x00, (CBO_OP_FLUSH, None, None)),  # CBIE=01 -> flush even with CBCFE=0!
        (0x30, 0x00, 0x30, 0x00, (CBO_OP_INVAL, None, None)),
        (0x40, 0x00, 0x40, 0x00, (None, CBO_OP_CLEAN, CBO_OP_FLUSH)),
        (0x50, 0x00, 0x50, 0x00, (CBO_OP_FLUSH, CBO_OP_CLEAN, CBO_OP_FLUSH)),
        (0x70, 0x00, 0x70, 0x00, (CBO_OP_INVAL, CBO_OP_CLEAN, CBO_OP_FLUSH)),
    ]

    # Build a small M-mode driver that tests S-mode with S-delegation of cause 2!
    # Put S-mode test sequence at TEST_CODE:
    #   cbo.inval (x5)
    #   cbo.clean (x5)
    #   cbo.flush (x5)
    #   ecall  (cause 9 -> NOT delegated because medeleg = 1<<2 only -> M_HANDLER stops case!)
    # Actually even cleaner: run a separate short program for S-mode and U-mode,
    # using a loop-free flat sequence via M-handler returning to next M-mode step on ECALL!
    # Wait: even simpler, test all S cases in ONE run by putting each case as:
    #   M sets menvcfg, senvcfg, mepc=s_block_i, mstatus.MPP=S, MRET
    #   s_block_i: cbo.inval/clean/flush (trapping illegal -> S_HANDLER logs & advances sepc+=4 & SRET!)
    #   s_block_i ends with ECALL -> M_HANDLER sees cause==9 -> jumps to x10 (return PC in M-mode)!
    m_handler_ecall_ret = (
        # Check if mcause == 9 (S-ECALL) or 8 (U-ECALL): if so, mepc = x10, MPP = M, MRET!
        # Otherwise log trap into ring and advance mepc += 4, MRET!
        [
            csrrs(31, CSR_MCAUSE, 0),
            addi(-8, 31, 30),
            # bne x30, x0, +20 (skip to check 9)
            (0 << 31) | (0 << 25) | (0 << 20) | (30 << 15) | (1 << 12) | (12 << 7) | 0x63,
            # U-ECALL -> return to M at x10
            csrrw(0, CSR_MEPC, 10),
            *li_words(30, 0x1800),
            csrrw(0, CSR_MSTATUS, 30),
            mret(),
        ]
    )
    # Let's keep the handler dead simple and bug-free: put each case in its own run_core?
    # No, running 17 tiny runs or 1 clean run with direct jump in handler is super fast in Verilator!
    # Actually, let's check: in Verilator, a 50-cycle run takes ~5ms! Let's run a clean M->S helper
    # and M->U helper in loops over the exact matrices — crystal clear, zero hand-coded branch offsets!

    async def run_priv_case(
        *,
        target_priv: str,
        menv_raw: int,
        senv_raw: int,
        delegate_illegal_to_s: bool = False,
        cbo_addr: int = 0x1005,
    ):
        cbo_seq = [cbo_inval(5), cbo_clean(5), cbo_flush(5), mailbox_store()]
        prog: list[int] = (
            _csr_write(CSR_MTVEC, M_HANDLER)
            + _csr_write(CSR_STVEC, S_HANDLER)
            + _csr_write(CSR_MEDELEG, (1 << CAUSE_ILLEGAL) if delegate_illegal_to_s else 0)
            + _pmp_allow_all()
            + _csr_write(CSR_MENVCFG, menv_raw)
            + _csr_write(CSR_SENVCFG, senv_raw)
            + [
                csrrs(1, CSR_MENVCFG, 0),
                csrrs(2, CSR_SENVCFG, 0),
                addi(0, 0, 29),  # trap count = 0
                *li_words(5, cbo_addr),
            ]
        )
        mpp = MSTATUS_MPP_S if target_priv == "S" else MSTATUS_MPP_U
        prog += (
            _csr_write(CSR_MSTATUS, mpp << 11)
            + _csr_write(CSR_MEPC, TEST_CODE)
            + [mret()]
        )
        res, events = await _run_with_cbo_monitor(
            dut,
            prog,
            extra_words=_place({
                M_HANDLER: _m_trap_ring_handler(),
                S_HANDLER: _s_trap_ring_handler(),
                TEST_CODE: cbo_seq,
            }),
        )
        traps = _read_ring(res.memory, res.reg(29))
        return res, events, traps

    # 1. Verify S-mode matrix (including delegation of cause 2 to S-mode!).
    for idx, (menv_raw, senv_raw, exp_menv, exp_senv, exp_ops) in enumerate(s_cases):
        deleg = (idx % 2 == 1)
        res, events, traps = await run_priv_case(
            target_priv="S",
            menv_raw=menv_raw,
            senv_raw=senv_raw,
            delegate_illegal_to_s=deleg,
        )
        assert res.reg(1) == exp_menv, f"S case {idx}: menvcfg={res.reg(1):#x} != {exp_menv:#x}"
        assert res.reg(2) == exp_senv, f"S case {idx}: senvcfg={res.reg(2):#x} != {exp_senv:#x}"
        want_events = [(op, 0x1000) for op in exp_ops if op is not None]
        want_traps = [
            (CAUSE_ILLEGAL, TEST_CODE + 4 * i, [cbo_inval(5), cbo_clean(5), cbo_flush(5)][i], int(deleg))
            for i, op in enumerate(exp_ops)
            if op is None
        ]
        assert events == want_events, f"S case {idx}: events={events} != {want_events}"
        assert traps == want_traps, f"S case {idx}: traps={traps} != {want_traps}"

    # 2. Verify FULL 9-cell U-mode CBIE matrix + 4-cell CBCFE matrix!
    # CBIE values: 0x00 (00), 0x10 (01), 0x30 (11).
    for m_cbie in (0x00, 0x10, 0x30):
        for s_cbie in (0x00, 0x10, 0x30):
            # Vary CBCFE across the matrix to cover all 4 (m_cbcfe, s_cbcfe) pairs too!
            m_cbcfe = 0x40 if (m_cbie != 0x00) else 0x00
            s_cbcfe = 0x40 if (s_cbie == 0x30) else 0x00
            res, events, traps = await run_priv_case(
                target_priv="U",
                menv_raw=m_cbie | m_cbcfe,
                senv_raw=s_cbie | s_cbcfe,
                delegate_illegal_to_s=(s_cbie == 0x10),
            )
            if m_cbie == 0x00 or s_cbie == 0x00:
                inval_op = None
            elif m_cbie == 0x10 or s_cbie == 0x10:
                inval_op = CBO_OP_FLUSH  # 01 overrides 11!
            else:
                inval_op = CBO_OP_INVAL
            cf_ok = bool(m_cbcfe and s_cbcfe)
            exp_ops = (inval_op, CBO_OP_CLEAN if cf_ok else None, CBO_OP_FLUSH if cf_ok else None)
            want_events = [(op, 0x1000) for op in exp_ops if op is not None]
            want_traps = [
                (CAUSE_ILLEGAL, TEST_CODE + 4 * i, [cbo_inval(5), cbo_clean(5), cbo_flush(5)][i], int(s_cbie == 0x10))
                for i, op in enumerate(exp_ops)
                if op is None
            ]
            assert events == want_events, f"U ({m_cbie:#x},{s_cbie:#x}): events={events} != {want_events}"
            assert traps == want_traps, f"U ({m_cbie:#x},{s_cbie:#x}): traps={traps} != {want_traps}"

    # Explicitly test the remaining (m_cbcfe=0, s_cbcfe=1) combination in U-mode -> MUST trap!
    res, events, traps = await run_priv_case(target_priv="U", menv_raw=0x00, senv_raw=0x40)
    assert events == []
    assert [t[0] for t in traps] == [CAUSE_ILLEGAL, CAUSE_ILLEGAL, CAUSE_ILLEGAL]

    # 3. Trap priority: CBIE=00 illegal instruction (cause 2) takes priority over
    #    high-64b address / MMIO / PMP Store Access Fault (cause 7)!
    res, events, traps = await run_priv_case(
        target_priv="S",
        menv_raw=0x00,
        senv_raw=0x00,
        cbo_addr=0x0000_0001_0002_0107,
    )
    assert events == []
    assert len(traps) == 3
    for i, raw in enumerate((cbo_inval(5), cbo_clean(5), cbo_flush(5))):
        assert traps[i][0] == CAUSE_ILLEGAL and traps[i][2] == raw


@cocotb.test()
async def test_zicbom_pmp_rwx_block_granule_high64_and_mmio_faults(dut):
    """Verify high-64b, MMIO !amo_allowed, PMP R/W/X, locked-M PMP, and sub-32B NA4 granule faults (cause 7, unmasked tval)."""
    # Part 1: High-64b address + MMIO (!amo_allowed) in M-mode -> cause 7, EXACT unmasked mtval!
    hi_addr = 0x0000_0005_0000_101B
    mmio_addr = 0x0002_010B  # unaligned UART address (rejected by amo_allowed_fn)
    prog1 = (
        _csr_write(CSR_MTVEC, M_HANDLER)
        + [addi(0, 0, 29)]
        + li_words(5, hi_addr)
        + [cbo_inval(5), cbo_clean(5), cbo_flush(5)]
        + li_words(6, mmio_addr)
        + [cbo_inval(6), cbo_clean(6), cbo_flush(6)]
        + [mailbox_store()]
    )
    res1, events1 = await _run_with_cbo_monitor(
        dut,
        prog1,
        extra_words=_place({M_HANDLER: _m_trap_ring_handler()}),
        amo_allowed_fn=lambda a: not (0x20000 <= a < 0x20400),
    )
    assert events1 == [], f"Faulting CBO emitted cbo_req: {events1}"
    assert res1.reg(29) == 6
    ring1 = _read_ring(res1.memory, 6)
    for i in range(3):
        assert ring1[i][0] == CAUSE_STORE_ACCESS and ring1[i][2] == hi_addr, ring1[i]
    for i in range(3, 6):
        assert ring1[i][0] == CAUSE_STORE_ACCESS and ring1[i][2] == mmio_addr, ring1[i]
    # Zero bus commands to MMIO range!
    assert all(not (0x20000 <= cmd[2] < 0x20400) for cmd in res1.command_log)

    # Part 2: PMP permission matrix in U-mode (menvcfg=senvcfg=0x70):
    #   Entry 0: TOR [0x0000, 0x1000) RWX (code + mailbox)
    #   Entry 1: NAPOT 32B at 0x1000 -> R=1, W=1, X=0  (RW: all 3 allowed)
    #   Entry 2: NAPOT 32B at 0x1020 -> R=1, W=0, X=0  (R-only: all 3 allowed per CMO v1.0 §2.5.2!)
    #   Entry 3: NAPOT 32B at 0x1040 -> R=0, W=0, X=1  (X-only: all 3 trap cause 7!)
    #   Entry 4: NAPOT 32B at 0x1060 -> R=0, W=0, X=0  (no-access: all 3 trap cause 7!)
    #   Entry 5: NA4   4B  at 0x1098 -> R=0, W=0, X=0  (denies bytes [24..27] of block 0x1080!)
    #   Entry 6: NAPOT 32B at 0x1080 -> R=1, W=1, X=0  (allows rest of block 0x1080; entry 5 wins on [24..27]!)
    #   Unmatched: 0x10A0 -> default-deny in U-mode (all 3 trap cause 7!)
    napot32 = lambda base: ((base >> 2) | 3) & 0x3FFFFFFF
    cfg0 = (
        (_pmp_byte(TOR, r=1, w=1, x=1) << 0)
        | (_pmp_byte(NAPOT, r=1, w=1, x=0) << 8)
        | (_pmp_byte(NAPOT, r=1, w=0, x=0) << 16)
        | (_pmp_byte(NAPOT, r=0, w=0, x=1) << 24)
        | (_pmp_byte(NAPOT, r=0, w=0, x=0) << 32)
        | (_pmp_byte(NA4, r=0, w=0, x=0) << 40)
        | (_pmp_byte(NAPOT, r=1, w=1, x=0) << 48)
    )
    u_prog = (
        li_words(1, 0x1003) + [cbo_inval(1), cbo_clean(1), cbo_flush(1)]   # RW -> OK
        + li_words(2, 0x1029) + [cbo_inval(2), cbo_clean(2), cbo_flush(2)] # R-only -> OK
        + li_words(3, 0x104D) + [cbo_inval(3), cbo_clean(3), cbo_flush(3)] # X-only -> cause 7 (tval=0x104D)
        + li_words(4, 0x1071) + [cbo_inval(4), cbo_clean(4), cbo_flush(4)] # none -> cause 7 (tval=0x1071)
        + li_words(5, 0x1083) + [cbo_inval(5), cbo_clean(5), cbo_flush(5)] # sub-block NA4 deny -> cause 7 (tval=0x1083)
        + li_words(6, 0x10BF) + [cbo_inval(6), cbo_clean(6), cbo_flush(6)] # unmatched -> cause 7 (tval=0x10BF)
        + [mailbox_store()]
    )
    prog2 = (
        _csr_write(CSR_MTVEC, M_HANDLER)
        + _csr_write(CSR_MENVCFG, 0x70)
        + _csr_write(CSR_SENVCFG, 0x70)
        + _csr_write(CSR_PMPADDR0, 0x1000 >> 2)
        + _csr_write(CSR_PMPADDR1, napot32(0x1000))
        + _csr_write(CSR_PMPADDR2, napot32(0x1020))
        + _csr_write(CSR_PMPADDR3, napot32(0x1040))
        + _csr_write(CSR_PMPADDR3 + 1, napot32(0x1060))
        + _csr_write(CSR_PMPADDR3 + 2, 0x1098 >> 2)
        + _csr_write(CSR_PMPADDR3 + 3, napot32(0x1080))
        + _csr_write(CSR_PMPCFG0, cfg0)
        + [addi(0, 0, 29)]
        + _csr_write(CSR_MSTATUS, MSTATUS_MPP_U << 11)
        + _csr_write(CSR_MEPC, TEST_CODE)
        + [mret()]
    )
    res2, events2 = await _run_with_cbo_monitor(
        dut,
        prog2,
        extra_words=_place({
            M_HANDLER: _m_trap_ring_handler(),
            TEST_CODE: u_prog,
        }),
    )
    assert events2 == [
        (CBO_OP_INVAL, 0x1000),
        (CBO_OP_CLEAN, 0x1000),
        (CBO_OP_FLUSH, 0x1000),
        (CBO_OP_INVAL, 0x1020),
        (CBO_OP_CLEAN, 0x1020),
        (CBO_OP_FLUSH, 0x1020),
    ], events2
    assert res2.reg(29) == 12
    ring2 = _read_ring(res2.memory, 12)
    exp_tvals = [0x104D] * 3 + [0x1071] * 3 + [0x1083] * 3 + [0x10BF] * 3
    for i, want_tval in enumerate(exp_tvals):
        assert ring2[i][0] == CAUSE_STORE_ACCESS, f"trap {i}: {ring2[i]}"
        assert ring2[i][2] == want_tval, f"trap {i}: tval={ring2[i][2]:#x} != {want_tval:#x}"

    # Part 3: Locked PMP entry (L=1, X-only) enforces M-mode fault (cause 7, unmasked mtval)!
    prog3 = (
        _csr_write(CSR_MTVEC, M_HANDLER)
        + _csr_write(CSR_PMPADDR0, napot32(0x1100))
        + _csr_write(CSR_PMPCFG0, _pmp_byte(NAPOT, r=0, w=0, x=1, lock=1))
        + [addi(0, 0, 29)]
        + li_words(5, 0x111E)
        + [cbo_inval(5), cbo_clean(5), cbo_flush(5), mailbox_store()]
    )
    res3, events3 = await _run_with_cbo_monitor(
        dut, prog3, extra_words=_place({M_HANDLER: _m_trap_ring_handler()})
    )
    assert events3 == []
    assert res3.reg(29) == 3
    for row in _read_ring(res3.memory, 3):
        assert row[0] == CAUSE_STORE_ACCESS and row[2] == 0x111E


@cocotb.test()
async def test_zicbom_clears_zalrsc_reservation_and_non_interruptible(dut):
    """Every cbo.* clears core-local Zalrsc reservation; pending IRQ waits until cbo.* retires."""
    lr_d = lambda rd, rs1: (0b00010 << 27) | (0 << 20) | (rs1 << 15) | (0b011 << 12) | (rd << 7) | 0x2F
    sc_d = lambda rd, rs2, rs1: (0b00011 << 27) | (rs2 << 20) | (rs1 << 15) | (0b011 << 12) | (rd << 7) | 0x2F

    # Part 1: Each of cbo.inval, cbo.clean, cbo.flush clears reservation on an unrelated slot.
    prog = [
        *li_words(1, 0x1000),  # LR/SC target
        *li_words(2, 0x1080),  # unrelated CBO block
        *li_words(3, 0x55AA),
        lr_d(0, 1),
        cbo_inval(2),
        sc_d(10, 3, 1),  # MUST FAIL (x10 = 1)!
        lr_d(0, 1),
        cbo_clean(2),
        sc_d(11, 3, 1),  # MUST FAIL (x11 = 1)!
        lr_d(0, 1),
        cbo_flush(2),
        sc_d(12, 3, 1),  # MUST FAIL (x12 = 1)!
        # Sanity: back-to-back LR.D + SC.D without CBO succeeds (x13 = 0)!
        lr_d(0, 1),
        sc_d(13, 3, 1),
        mailbox_store(),
    ]
    res, events = await _run_with_cbo_monitor(dut, prog, cbo_stall_cycles=2)
    assert events == [(CBO_OP_INVAL, 0x1080), (CBO_OP_CLEAN, 0x1080), (CBO_OP_FLUSH, 0x1080)]
    assert res.reg(10) == 1 and res.reg(11) == 1 and res.reg(12) == 1
    assert res.reg(13) == 0
    assert res.memory.word(0x1000, 8) == 0x55AA

    # Part 2: Pending MSIP raised mid-cbo.flush does not abort cbo.flush; IRQ enters at cbo_pc + 4!
    irq_handler = [
        csrrs(20, CSR_MCAUSE, 0),
        csrrs(21, CSR_MEPC, 0),
        csrrs(22, CSR_MINSTRET, 0),
        # Disable MSIE so MRET doesn't re-enter immediately.
        csrrw(0, CSR_MIE, 0),
        mret(),
    ]
    prog_irq = (
        _csr_write(CSR_MTVEC, M_HANDLER)
        + _csr_write(CSR_MIE, MIE_MSIE)
        + _csr_write(CSR_MSTATUS, MSTATUS_MIE_BIT)
        + li_words(5, 0x1040)
        + [csrrs(15, CSR_MINSTRET, 0)]
    )
    cbo_pc = len(prog_irq) * 4
    prog_irq += [
        cbo_flush(5),
        addi(42, 0, 16),
        mailbox_store(),
    ]
    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(prog_irq)
    for i, w in enumerate(irq_handler):
        bench.load_program([w], base=M_HANDLER + 4 * i)

    dut.cbo_ack.value = 0
    saw_cbo = False
    for _ in range(5000):
        if int(dut.cbo_req.value):
            saw_cbo = True
            assert int(dut.cbo_op.value) == CBO_OP_FLUSH
            # Assert MSIP WHILE stalled in CboExecute!
            for _ in range(5):
                await bench.step(irq_software=1)
                assert int(dut.cbo_req.value) == 1
            dut.cbo_ack.value = 1
            await bench.step(irq_software=1)
            dut.cbo_ack.value = 0
            continue
        if await bench.step(irq_software=1 if saw_cbo else 0):
            break
    else:
        raise AssertionError("IRQ test did not complete")

    res_irq = await bench.snapshot_result()
    res_irq.assert_completed()
    assert saw_cbo
    assert res_irq.reg(20) == (IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE)
    assert res_irq.reg(21) == cbo_pc + 4, f"IRQ mepc={res_irq.reg(21):#x} != {cbo_pc + 4:#x}"
    assert res_irq.reg(22) - res_irq.reg(15) >= 2  # csrrs + cbo.flush retired before IRQ!
    assert res_irq.reg(16) == 42
