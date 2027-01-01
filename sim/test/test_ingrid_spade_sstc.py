"""Whole-core ratified RISC-V Sstc v1.0 (Supervisor-Mode Timer Interrupts) suite.

Exercises ``ingrid_spade_core`` end-to-end across all Sstc v1.0 architectural
and Cyclone V 80 MHz registered-comparator invariants:
  1. Direct S-mode ``csrw stimecmp`` -> ``wfi`` -> delegated S-mode STIP
     (``scause = 0x8000_0000_0000_0005``) -> handler verifies ``sip.STIP`` is
     read-only, clears via ``csrw stimecmp, future`` -> ``sret`` with ZERO
     M-mode traps, followed by a second running-loop timer preemption.
  2. Immediate clear / arm timing with ``sstatus.SIE == 1``: clearing STIP via
     ``csrw stimecmp, future`` immediately before enabling ``SIE`` (and while
     ``SIE == 1``) produces ZERO phantom stale STIP interrupt on the very next
     instruction; arming ``stimecmp <= mtime`` with ``SIE == 1`` traps cleanly
     at the next instruction boundary.
  3. Vectored ``stvec`` (``MODE = 1``, vector offset ``base + 4 * 5 = base + 0x14``)
     and U-mode preemption by delegated Sstc STIP (even when ``sstatus.SIE == 0``).
  4. Exact Sstc v1.0 access gating for ``stimecmp`` (``0x14D``) and RV32-only
     ``stimecmph`` (``0x15D``):
       - M-mode: ``0x14D`` always legal regardless of ``STCE``/``mcounteren.TM``;
         ``0x15D`` always Illegal (cause 2).
       - S-mode: ``0x14D`` legal iff ``menvcfg.STCE == 1 && mcounteren.TM == 1``;
         otherwise Illegal (cause 2) on both read and write (tested both
         M-trapped and S-delegated via ``medeleg[2]``); ``0x15D`` always Illegal.
       - U-mode: ``0x14D`` and ``0x15D`` always Illegal even with
         ``STCE == 1 && mcounteren.TM == 1 && scounteren.TM == 1``.
  5. ``menvcfg.STCE == 0`` legacy M-mode ``mip.STIP`` software injection
     regression and ``STCE`` ``0 -> 1 -> 0`` transition isolation (verifying
     legacy ``stip_r`` never leaks when ``STCE == 1``, writes to ``mip[5]`` are
     ignored while ``STCE == 1``, and ``stip_r`` is preserved across transitions).
  6. S-mode ``wfi`` wake with ``sstatus.SIE == 0`` (resumes at ``wfi + 4``
     without trapping), non-delegated Sstc STIP (traps to M-mode ``mtvec``),
     unsigned 64-bit sign-bit crossing (``0x7FFF... -> 0x8000...``), and
     Avalon-MM waitrequest stalls + non-zero read latency.
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ECALL_S,
    CAUSE_ILLEGAL,
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MENVCFG,
    CSR_MEPC,
    CSR_MCOUNTEREN,
    CSR_MIDELEG,
    CSR_MIE,
    CSR_MIP,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    CSR_SCAUSE,
    CSR_SCOUNTEREN,
    CSR_SEPC,
    CSR_SIE,
    CSR_SIP,
    CSR_SSTATUS,
    CSR_STIMECMP,
    CSR_STVAL,
    CSR_STVEC,
    CSR_TIME,
    IRQ_CAUSE_BIT,
    IRQ_CODE_S_TIMER,
    MASK64,
    MENVCFG_PBMTE_BIT,
    MENVCFG_STCE_BIT,
    MIE_SEIE,
    MIE_SSIE,
    MIE_STIE,
    MSTATUS_MIE_BIT,
    MSTATUS_MPP_S,
    MSTATUS_SIE_BIT,
    MSTATUS_SPIE_BIT,
    MSTATUS_SPP_BIT,
    MSTATUS_TVM_BIT,
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    CoreBench,
    StallPattern,
    add,
    addi,
    b_type,
    csrrc,
    csrrs,
    csrrsi,
    csrrw,
    ecall,
    i_type,
    jal,
    li_words,
    mailbox_store,
    mret,
    mtvec_setup_words,
    nop,
    read_trap_log,
    run_core,
    s_type,
    sret,
    trap_log_handler_words,
    wfi,
)

M_HANDLER = 0x400
S_HANDLER = 0x500
S_CODE = 0x600
U_CODE = 0x6C0
M_LOG = TRAP_LOG_BASE  # 0x700..0x73F
S_LOG = 0x780          # 0x780..0x7DF
DATA_BASE = 0x800      # 0x800..0x8FF

CSR_STIMECMPH = 0x15D
STIP_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_S_TIMER

TOR = 1


def _pmp_byte(mode: int, *, r: int = 1, w: int = 1, x: int = 1) -> int:
    return ((mode & 3) << 3) | ((x & 1) << 2) | ((w & 1) << 1) | (r & 1)


def _csr_write(csr: int, value: int, tmp: int = 28) -> list[int]:
    return li_words(tmp, value) + [csrrw(0, csr, tmp)]


def _pmp_allow_all(tmp: int = 28) -> list[int]:
    return (
        _csr_write(CSR_PMPADDR0, 0x3FFFFFFF, tmp)
        + _csr_write(CSR_PMPCFG0, _pmp_byte(TOR), tmp)
    )


def _enter_smode(entry: int, *, sie: bool = False, tvm: bool = False, tmp: int = 27) -> list[int]:
    mstatus_val = (
        (MSTATUS_MPP_S << 11)
        | (MSTATUS_SIE_BIT if sie else 0)
        | (MSTATUS_TVM_BIT if tvm else 0)
    )
    return (
        _csr_write(CSR_MSTATUS, mstatus_val, tmp)
        + _csr_write(CSR_MEPC, entry, tmp)
        + [mret()]
    )


def _place(segments: dict[int, list[int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for base, words in segments.items():
        for i, word in enumerate(words):
            addr = base + 4 * i
            assert addr not in out, f"segment overlap at {addr:#x}"
            out[addr] = word
    return out


async def _run_with_mtime(
    dut,
    prog: list[int],
    *,
    extra_words: dict[int, int] | None = None,
    mtime_fn=None,
    stall: StallPattern | None = None,
    read_latency: int = 1,
    max_cycles: int = 20000,
):
    bench = CoreBench(dut, stall=stall, read_latency=read_latency)
    bench.load_program(prog)
    for addr, word in (extra_words or {}).items():
        bench.load_program([word], base=addr)
    await bench.reset()
    return await bench.run_until_completion(
        max_cycles=max_cycles,
        mtime_fn=(lambda c: c) if mtime_fn is None else mtime_fn,
    )


@cocotb.test()
async def sstc_smode_direct_timer_interrupt_wfi_clear_and_sret(dut):
    """End-to-end S-mode Sstc: csrw stimecmp -> wfi -> direct S-mode STIP -> clear -> sret, plus running loop preemption, zero M-mode traps."""
    for label, stall, latency in (
        ("ideal", None, 1),
        ("stalled-lat3", StallPattern(period=5, stall=2, offset=1), 3),
    ):
        # M-mode setup:
        #   - Check stimecmp reset == MASK64 into x1
        #   - Enable menvcfg = STCE | PBMTE (verifies both bits coexist cleanly)
        #   - Enable mcounteren = TM (0x2)
        #   - Delegate STIP/SSIP/SEIP via mideleg; enable sie.STIE via mie
        #   - Check mip right after enabling STCE -> x2 (must be 0, no spurious STIP!)
        #   - Drop to S-mode at S_CODE with sstatus.SIE = 1
        prog = (
            mtvec_setup_words(M_HANDLER)
            + _pmp_allow_all()
            + [csrrs(1, CSR_STIMECMP, 0)]  # x1 = reset stimecmp (must be MASK64)
            + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT | MENVCFG_PBMTE_BIT)
            + _csr_write(CSR_MCOUNTEREN, 0x2)  # TM = 1
            + _csr_write(CSR_MIDELEG, MIE_STIE | MIE_SSIE | MIE_SEIE)
            + _csr_write(CSR_MIE, MIE_STIE)
            + _csr_write(CSR_STVEC, S_HANDLER)
            + [
                csrrs(2, CSR_MIP, 0),       # x2 = mip right after STCE=1 (must be 0)
                addi(0, 0, 20),             # x20 = S-handler invocation counter
            ]
            + _enter_smode(S_CODE, sie=True)
        )

        # S-mode payload at S_CODE:
        #   1) Arm stimecmp = rdtime + 120; verify sip == 0 into x3; execute WFI.
        #      WFI wakes and traps directly to S_HANDLER (invocation #1), which
        #      verifies sip.STIP==1, verifies csrc sip cannot clear STIP, clears
        #      stimecmp = MASK64, verifies sip.STIP==0, and returns via SRET to wfi+4!
        #   2) Verify we resumed cleanly after WFI (x4 = 0x111).
        #   3) Arm stimecmp = rdtime + 80; spin in a running loop until x20 == 2
        #      (invocation #2 preempts normal S-mode execution at FetchRequest!).
        #   4) Write final results and completion mailbox directly from S-mode!
        s_code: list[int] = [
            csrrs(5, CSR_TIME, 0),
            addi(120, 5, 5),
            csrrw(0, CSR_STIMECMP, 5),
            csrrs(3, CSR_SIP, 0),          # x3 = sip right after arming future (must be 0)
        ]
        wfi_pc = S_CODE + 4 * len(s_code)
        s_code += [
            wfi(),                         # trapped -> sepc == wfi_pc + 4
            addi(0x111, 0, 4),             # x4 = resumed after WFI
            csrrs(6, CSR_TIME, 0),
            addi(80, 6, 6),
            csrrw(0, CSR_STIMECMP, 6),
            addi(2, 0, 7),                 # x7 = target count 2
            # Spin loop waiting for timer #2 preemption:
            addi(1, 8, 8),                 # x8 = loop iterations before/around IRQ #2
            b_type(-4, 7, 20, 1),          # bne x20, x7, -4
            csrrs(9, CSR_SIP, 0),          # x9 = sip after 2nd handler cleared stimecmp (must be 0)
            mailbox_store(),
        ]

        # S-mode timer handler at S_HANDLER:
        #   - Increments x20
        #   - On first entry (x20 == 1): logs scause, sepc, stval, sstatus,
        #     sip_before, sip_after_csrc, sip_after_clear to S_LOG[0..0x30]
        #   - On second entry (x20 == 2): logs scause, sepc to S_LOG[0x38..0x40]
        #   - Clears STIP by writing stimecmp = MASK64 (-1), then SRET!
        s_handler: list[int] = (
            [
                addi(1, 20, 20),
                csrrs(21, CSR_SIP, 0),      # sip on entry (STIP must be 1)
                *li_words(22, MIE_STIE),
                csrrc(0, CSR_SIP, 22),      # attempt to clear RO sip.STIP (must be ignored!)
                csrrs(23, CSR_SIP, 0),      # sip after attempted csrc (STIP must STILL be 1!)
                addi(-1, 0, 24),            # x24 = 0xFFFF_FFFF_FFFF_FFFF
                csrrw(0, CSR_STIMECMP, 24), # clear hardware STIP!
                csrrs(25, CSR_SIP, 0),      # sip immediately after clearing stimecmp (must be 0!)
                *li_words(30, S_LOG),
                addi(1, 0, 26),
                b_type(4 * 15, 26, 20, 1),  # bne x20, 1 -> skip 14 insns to entry #2 log
                # Entry #1 log (14 insns):
                csrrs(29, CSR_SCAUSE, 0),
                s_type(0x00, 29, 30, 3),
                csrrs(29, CSR_SEPC, 0),
                s_type(0x08, 29, 30, 3),
                csrrs(29, CSR_STVAL, 0),
                s_type(0x10, 29, 30, 3),
                csrrs(29, CSR_SSTATUS, 0),
                s_type(0x18, 29, 30, 3),
                s_type(0x20, 21, 30, 3),    # sip on entry
                s_type(0x28, 23, 30, 3),    # sip after RO csrc
                s_type(0x30, 25, 30, 3),    # sip after stimecmp=MASK64
                nop(),
                nop(),
                sret(),
                # Entry #2 log:
                csrrs(29, CSR_SCAUSE, 0),
                s_type(0x38, 29, 30, 3),
                csrrs(29, CSR_SEPC, 0),
                s_type(0x40, 29, 30, 3),
                s_type(0x48, 25, 30, 3),    # sip after clear on entry #2
                sret(),
            ]
        )

        # M-mode canary handler: if M-mode is EVER entered, write mcause to M_LOG and halt via mailbox.
        res = await _run_with_mtime(
            dut,
            prog,
            extra_words=_place({
                M_HANDLER: trap_log_handler_words(log_base=M_LOG),
                S_HANDLER: s_handler,
                S_CODE: s_code,
            }),
            stall=stall,
            read_latency=latency,
        )
        res.assert_completed(f"{label}: ")
        mlog = read_trap_log(res, M_LOG)
        assert mlog["handler_pc"] == 0 and mlog["mcause"] == 0, (
            f"{label}: M-mode trap handler should NEVER run during Sstc S-mode timer: {mlog}"
        )
        assert res.reg(1) == MASK64, f"{label}: stimecmp reset {res.reg(1):#x} != MASK64"
        assert res.reg(2) == 0, f"{label}: spurious mip after STCE=1: {res.reg(2):#x}"
        assert res.reg(3) == 0, f"{label}: spurious sip after future stimecmp: {res.reg(3):#x}"
        assert res.reg(4) == 0x111, f"{label}: did not resume after WFI"
        assert res.reg(20) == 2, f"{label}: expected 2 S-mode timer IRQs, got {res.reg(20)}"
        assert res.reg(9) == 0, f"{label}: sip remained nonzero after clear: {res.reg(9):#x}"

        # Entry #1 (WFI wake trap) assertions:
        assert res.memory.word(S_LOG + 0x00, 8) == STIP_CAUSE
        assert res.memory.word(S_LOG + 0x08, 8) == wfi_pc + 4
        assert res.memory.word(S_LOG + 0x10, 8) == 0
        sstatus1 = res.memory.word(S_LOG + 0x18, 8)
        assert (sstatus1 & MSTATUS_SPP_BIT) != 0, "SPP must be 1 (came from S-mode)"
        assert (sstatus1 & MSTATUS_SPIE_BIT) != 0, "SPIE must save old SIE=1"
        assert (sstatus1 & MSTATUS_SIE_BIT) == 0, "SIE must be cleared on trap entry"
        assert res.memory.word(S_LOG + 0x20, 8) == MIE_STIE, "sip.STIP must be 1 on entry"
        assert res.memory.word(S_LOG + 0x28, 8) == MIE_STIE, "sip.STIP must be RO against csrc"
        assert res.memory.word(S_LOG + 0x30, 8) == 0, "sip.STIP must clear immediately after stimecmp=MASK64"

        # Entry #2 (running-loop FetchRequest preemption) assertions:
        assert res.memory.word(S_LOG + 0x38, 8) == STIP_CAUSE
        sepc2 = res.memory.word(S_LOG + 0x40, 8)
        assert sepc2 >= wfi_pc + 4, f"{label}: unexpected sepc2={sepc2:#x}"
        assert res.memory.word(S_LOG + 0x48, 8) == 0


@cocotb.test()
async def sstc_immediate_clear_and_arm_zero_phantom_interrupt(dut):
    """Verify 80 MHz registered sstc_stip_r: csrw stimecmp, future -> immediate SIE=1 has ZERO phantom STIP, and csrw stimecmp, 0 with SIE=1 traps on next insn."""
    prog = (
        mtvec_setup_words(M_HANDLER)
        + _pmp_allow_all()
        + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT)
        + _csr_write(CSR_MCOUNTEREN, 0x2)
        + _csr_write(CSR_MIDELEG, MIE_STIE)
        + _csr_write(CSR_MIE, MIE_STIE)
        + _csr_write(CSR_STVEC, S_HANDLER)
        + [addi(0, 0, 20)]  # x20 = S-handler trap count
        + _enter_smode(S_CODE, sie=False)
    )

    # S-mode test sequence:
    #   Phase A (SIE=0): arm stimecmp = 0 (already <= mtime) -> sip.STIP becomes 1 (x1).
    #   Then write stimecmp = MASK64 AND IMMEDIATELY enable sstatus.SIE = 1 on the
    #   very next instruction! If sstc_stip_r lagged by 1 cycle, a phantom STIP
    #   would fire right here -> x20 must STAY 0!
    #   Phase B (SIE=1): write stimecmp = 0 (already <= mtime) -> MUST trap on
    #   the very next instruction (`after_arm_pc`) -> S_HANDLER clears stimecmp = MASK64,
    #   AND re-enables SIE = 1 INSIDE the handler immediately after `csrw stimecmp, MASK64`
    #   (proving ZERO phantom re-entry even when SIE is raised right after clear!).
    s_code: list[int] = [
        csrrw(0, CSR_STIMECMP, 0),          # stimecmp = 0 <= mtime -> STIP asserts
        csrrs(1, CSR_SIP, 0),               # x1 must be MIE_STIE
        addi(-1, 0, 5),                     # x5 = MASK64
        csrrw(0, CSR_STIMECMP, 5),          # clear STIP on commit edge!
        csrrsi(0, CSR_SSTATUS, MSTATUS_SIE_BIT),  # enable SIE IMMEDIATELY!
        nop(),
        nop(),
        addi(0, 20, 2),                     # x2 = handler count after Phase A (must be 0!)
        csrrs(3, CSR_SIP, 0),               # x3 = sip (must be 0)
        # Phase B: arm past stimecmp with SIE == 1!
        csrrw(0, CSR_STIMECMP, 0),
    ]
    after_arm_pc = S_CODE + 4 * len(s_code)
    s_code += [
        addi(0x55, 0, 4),                   # runs after handler SRET
        mailbox_store(),
    ]

    s_handler: list[int] = [
        addi(1, 20, 20),
        *li_words(30, S_LOG),
        csrrs(29, CSR_SCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_SEPC, 0),
        s_type(0x08, 29, 30, 3),
        addi(-1, 0, 24),
        csrrw(0, CSR_STIMECMP, 24),         # clear STIP
        # Re-enable SIE IMMEDIATELY after clearing stimecmp (stress test for phantom STIP!):
        csrrsi(0, CSR_SSTATUS, MSTATUS_SIE_BIT),
        nop(),
        nop(),
        sret(),
    ]

    res = await _run_with_mtime(
        dut,
        prog,
        extra_words=_place({
            M_HANDLER: trap_log_handler_words(log_base=M_LOG),
            S_HANDLER: s_handler,
            S_CODE: s_code,
        }),
        mtime_fn=lambda c: c + 100,
    )
    res.assert_completed()
    assert read_trap_log(res, M_LOG)["handler_pc"] == 0
    assert res.reg(1) == MIE_STIE, f"Phase A: expected STIP=1, got {res.reg(1):#x}"
    assert res.reg(2) == 0, f"Phase A: PHANTOM STIP fired after clear! count={res.reg(2)}"
    assert res.reg(3) == 0
    assert res.reg(4) == 0x55
    assert res.reg(20) == 1, f"Phase B: expected exactly 1 trap (no phantom re-entry), got {res.reg(20)}"
    assert res.memory.word(S_LOG + 0x00, 8) == STIP_CAUSE
    assert res.memory.word(S_LOG + 0x08, 8) == after_arm_pc


@cocotb.test()
async def sstc_vectored_stvec_and_umode_preemption(dut):
    """Verify vectored stvec (base + 4*5) and U-mode preemption by Sstc STIP even when sstatus.SIE == 0."""
    stvec_base = 0x500
    stip_vector = stvec_base + 4 * IRQ_CODE_S_TIMER  # 0x514
    s_real_handler = 0x580

    # Vector table at stvec_base: slot 0 traps to failure; slot 5 jumps to s_real_handler.
    vec_table = [
        jal(0, 0),  # 0x500 (sync exception -> unused)
        jal(0, 0),  # 0x504 (cause 1)
        jal(0, 0),  # 0x508
        jal(0, 0),  # 0x50C
        jal(0, 0),  # 0x510
        jal(s_real_handler - stip_vector, 0),  # 0x514 (cause 5 = STIP!)
    ]

    prog = (
        mtvec_setup_words(M_HANDLER)
        + _pmp_allow_all()
        + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT)
        + _csr_write(CSR_MCOUNTEREN, 0x2)
        + _csr_write(CSR_MIDELEG, MIE_STIE)
        + _csr_write(CSR_MIE, MIE_STIE)
        + _csr_write(CSR_STVEC, stvec_base | 1)  # MODE = 1 (vectored!)
        + _enter_smode(S_CODE, sie=False)
    )

    # S-mode arms stimecmp = rdtime + 80, then drops to U-mode with SIE=0, SPIE=0, SPP=0!
    s_code = [
        csrrs(5, CSR_TIME, 0),
        addi(80, 5, 5),
        csrrw(0, CSR_STIMECMP, 5),
        *_csr_write(CSR_SSTATUS, 0),      # SPP=0 (U), SPIE=0, SIE=0!
        *_csr_write(CSR_SEPC, U_CODE),
        sret(),
    ]

    # U-mode increments x10 until preempted by S-mode timer interrupt (then handler writes mailbox).
    u_code = [
        addi(1, 10, 10),
        jal(-4, 0),
    ]

    s_handler = [
        *li_words(30, S_LOG),
        csrrs(29, CSR_SCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_SEPC, 0),
        s_type(0x08, 29, 30, 3),
        csrrs(29, CSR_SSTATUS, 0),
        s_type(0x10, 29, 30, 3),
        addi(-1, 0, 24),
        csrrw(0, CSR_STIMECMP, 24),
        csrrs(29, CSR_SIP, 0),
        s_type(0x18, 29, 30, 3),
        mailbox_store(),
    ]

    res = await _run_with_mtime(
        dut,
        prog,
        extra_words=_place({
            M_HANDLER: trap_log_handler_words(log_base=M_LOG),
            stvec_base: vec_table,
            s_real_handler: s_handler,
            S_CODE: s_code,
            U_CODE: u_code,
        }),
    )
    res.assert_completed()
    assert read_trap_log(res, M_LOG)["handler_pc"] == 0
    assert res.memory.word(S_LOG + 0x00, 8) == STIP_CAUSE
    sepc = res.memory.word(S_LOG + 0x08, 8)
    assert U_CODE <= sepc <= U_CODE + 4, f"expected U-mode sepc near {U_CODE:#x}, got {sepc:#x}"
    sstatus = res.memory.word(S_LOG + 0x10, 8)
    assert (sstatus & MSTATUS_SPP_BIT) == 0, "SPP must be 0 (preempted U-mode)"
    assert (sstatus & MSTATUS_SPIE_BIT) == 0, "SPIE must preserve old SIE=0"
    assert res.memory.word(S_LOG + 0x18, 8) == 0, "sip.STIP must be 0 after clear"
    assert res.reg(10) >= 1, "U-mode loop must have executed before timer fired"


@cocotb.test()
async def sstc_access_gating_illegal_traps_and_stimecmph(dut):
    """Verify Sstc access gating traps (cause 2) across M/S/U, (STCE, TM) combos, and RV32 stimecmph 0x15D."""
    # 1. M-mode with STCE=0, mcounteren.TM=0: stimecmp (0x14D) succeeds; stimecmph (0x15D) traps cause 2!
    op_15d = csrrs(10, CSR_STIMECMPH, 0)
    prog_m = (
        mtvec_setup_words(M_HANDLER)
        + _csr_write(CSR_MENVCFG, 0)
        + _csr_write(CSR_MCOUNTEREN, 0)
        + li_words(5, 0x1234_5678_9ABC_DEF0)
        + [
            csrrw(0, CSR_STIMECMP, 5),
            csrrs(6, CSR_STIMECMP, 0),
            *li_words(10, 0x7777),
            op_15d,
            addi(99, 0, 11),
            mailbox_store(),
        ]
    )
    res_m = await run_core(
        dut,
        prog_m,
        extra_words=_place({M_HANDLER: trap_log_handler_words(log_base=M_LOG)}),
    )
    res_m.assert_completed()
    mlog = read_trap_log(res_m, M_LOG)
    assert res_m.reg(6) == 0x1234_5678_9ABC_DEF0, "M-mode stimecmp RW must work with STCE=0, TM=0"
    assert mlog["mcause"] == CAUSE_ILLEGAL
    assert mlog["mtval"] == op_15d
    assert res_m.reg(10) == 0x7777, "stimecmph must not mutate rd"
    assert res_m.reg(11) == 0, "stimecmph must trap before next instruction"

    # 2. S-mode matrix over (STCE, TM, delegate_illegal, op_kind):
    #    Only (STCE=1, TM=1) is legal for 0x14D; (0,0), (0,1), (1,0) MUST trap cause 2
    #    for BOTH pure read (csrrs rd, stimecmp, x0) and write (csrrw rd, stimecmp, x5)!
    #    And 0x15D MUST trap cause 2 even when (STCE=1, TM=1)!
    s_illegal_cases = [
        (0, 0, False, csrrs(10, CSR_STIMECMP, 0)),
        (0, 0, True,  csrrw(10, CSR_STIMECMP, 5)),
        (0, 1, False, csrrs(10, CSR_STIMECMP, 0)),
        (0, 1, True,  csrrw(10, CSR_STIMECMP, 5)),
        (1, 0, False, csrrs(10, CSR_STIMECMP, 0)),
        (1, 0, True,  csrrw(10, CSR_STIMECMP, 5)),
        (1, 1, True,  csrrs(10, CSR_STIMECMPH, 0)),
    ]
    s_log_handler = [
        *li_words(30, S_LOG),
        csrrs(29, CSR_SCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_SEPC, 0),
        s_type(0x08, 29, 30, 3),
        csrrs(29, CSR_STVAL, 0),
        s_type(0x10, 29, 30, 3),
        mailbox_store(),
    ]
    for stce, tm, deleg, insn in s_illegal_cases:
        prog_s = (
            mtvec_setup_words(M_HANDLER)
            + _pmp_allow_all()
            + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT if stce else 0)
            + _csr_write(CSR_MCOUNTEREN, 0x2 if tm else 0)
            + _csr_write(CSR_SCOUNTEREN, 0x7)  # scounteren.TM=1 cannot bypass!
            + _csr_write(CSR_STIMECMP, 0x5555)
            + _csr_write(CSR_MEDELEG, (1 << CAUSE_ILLEGAL) if deleg else 0)
            + _csr_write(CSR_STVEC, S_HANDLER)
            + li_words(5, 0xDEAD)
            + li_words(10, 0x8888)
            + [addi(0, 0, 11)]
            + _enter_smode(S_CODE, sie=False)
        )
        res_s = await run_core(
            dut,
            prog_s,
            extra_words=_place({
                M_HANDLER: trap_log_handler_words(log_base=M_LOG),
                S_HANDLER: s_log_handler,
                S_CODE: [insn, addi(99, 0, 11), mailbox_store()],
            }),
        )
        res_s.assert_completed()
        assert res_s.reg(10) == 0x8888, f"illegal insn {insn:#x} mutated rd"
        assert res_s.reg(11) == 0, f"illegal insn {insn:#x} did not trap"
        if deleg:
            assert res_s.memory.word(S_LOG + 0x00, 8) == CAUSE_ILLEGAL
            assert res_s.memory.word(S_LOG + 0x08, 8) == S_CODE
            assert res_s.memory.word(S_LOG + 0x10, 8) == insn
            assert read_trap_log(res_s, M_LOG)["handler_pc"] == 0
        else:
            mlog = read_trap_log(res_s, M_LOG)
            assert mlog["mcause"] == CAUSE_ILLEGAL
            assert mlog["mepc"] == S_CODE
            assert mlog["mtval"] == insn

    # 3. S-mode with (STCE=1, TM=1, scounteren=0, mstatus.TVM=1): stimecmp RW succeeds!
    prog_s_ok = (
        mtvec_setup_words(M_HANDLER)
        + _pmp_allow_all()
        + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT)
        + _csr_write(CSR_MCOUNTEREN, 0x2)
        + _csr_write(CSR_SCOUNTEREN, 0)
        + _enter_smode(S_CODE, sie=False, tvm=True)
    )
    res_s_ok = await run_core(
        dut,
        prog_s_ok,
        extra_words=_place({
            M_HANDLER: trap_log_handler_words(log_base=M_LOG),
            S_CODE: [
                *li_words(5, 0xCAFE_BABE_1234_5678),
                csrrw(6, CSR_STIMECMP, 5),
                csrrs(7, CSR_STIMECMP, 0),
                mailbox_store(),
            ],
        }),
    )
    res_s_ok.assert_completed()
    assert read_trap_log(res_s_ok, M_LOG)["handler_pc"] == 0
    assert res_s_ok.reg(6) == MASK64
    assert res_s_ok.reg(7) == 0xCAFE_BABE_1234_5678

    # 4. U-mode with (STCE=1, mcounteren=0x7, scounteren=0x7): stimecmp ALWAYS traps cause 2!
    op_u = csrrs(10, CSR_STIMECMP, 0)
    prog_u = (
        mtvec_setup_words(M_HANDLER)
        + _pmp_allow_all()
        + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT)
        + _csr_write(CSR_MCOUNTEREN, 0x7)
        + _csr_write(CSR_SCOUNTEREN, 0x7)
        + _csr_write(CSR_MEDELEG, 1 << CAUSE_ILLEGAL)
        + _csr_write(CSR_STVEC, S_HANDLER)
        + li_words(10, 0x9999)
        + [addi(0, 0, 11)]
        + _enter_smode(S_CODE, sie=False)
    )
    res_u = await run_core(
        dut,
        prog_u,
        extra_words=_place({
            M_HANDLER: trap_log_handler_words(log_base=M_LOG),
            S_HANDLER: s_log_handler,
            S_CODE: [
                *_csr_write(CSR_SSTATUS, 0),
                *_csr_write(CSR_SEPC, U_CODE),
                sret(),
            ],
            U_CODE: [op_u, addi(99, 0, 11), mailbox_store()],
        }),
    )
    res_u.assert_completed()
    assert res_u.memory.word(S_LOG + 0x00, 8) == CAUSE_ILLEGAL
    assert res_u.memory.word(S_LOG + 0x08, 8) == U_CODE
    assert res_u.memory.word(S_LOG + 0x10, 8) == op_u
    assert res_u.reg(10) == 0x9999 and res_u.reg(11) == 0


@cocotb.test()
async def sstc_stce_zero_legacy_mip_stip_regression_and_transitions(dut):
    """Verify STCE=0 legacy M-mode mip.STIP injection + STCE 0->1->0 isolation in the core."""
    # Part 1: M-mode tests STCE=0 vs STCE=1 transitions on mip.STIP, then
    # injects legacy STIP with STCE=0 and delegates to S-mode, which uses ECALL
    # to ask M-mode to clear mip.STIP (exact OpenSBI pre-Sstc flow!).
    prog = (
        mtvec_setup_words(M_HANDLER)
        + _pmp_allow_all()
        + _csr_write(CSR_MIDELEG, MIE_STIE)
        + _csr_write(CSR_MIE, MIE_STIE)
        + _csr_write(CSR_STVEC, S_HANDLER)
        + [
            # With STCE=0, stimecmp=0 (<= mtime) must NOT assert mip.STIP!
            csrrw(0, CSR_STIMECMP, 0),
            csrrs(1, CSR_MIP, 0),            # x1 must be 0
            # Legacy software STIP injection works when STCE=0:
            *li_words(28, MIE_STIE),
            csrrs(0, CSR_MIP, 28),
            csrrs(2, CSR_MIP, 0),            # x2 must be MIE_STIE
            # Now arm stimecmp=MASK64 and switch STCE=1: legacy stip_r must NOT leak!
            addi(-1, 0, 29),
            csrrw(0, CSR_STIMECMP, 29),
            *_csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT),
            csrrs(3, CSR_MIP, 0),            # x3 must be 0!
            # Attempting csrs mip, MIE_STIE while STCE=1 must be ignored:
            csrrs(0, CSR_MIP, 28),
            csrrs(4, CSR_MIP, 0),            # x4 must STILL be 0!
            # Trigger hardware STIP via stimecmp=0; csrc mip, MIE_STIE must be ignored:
            csrrw(0, CSR_STIMECMP, 0),
            csrrs(5, CSR_MIP, 0),            # x5 must be MIE_STIE
            csrrc(0, CSR_MIP, 28),
            csrrs(6, CSR_MIP, 0),            # x6 must STILL be MIE_STIE!
            # Switch STCE back to 0: reverts to preserved legacy stip_r (1)!
            *_csr_write(CSR_MENVCFG, 0),
            csrrs(7, CSR_MIP, 0),            # x7 must be MIE_STIE (preserved stip_r!)
            addi(0, 0, 20),                  # S-handler hit count = 0
        ]
        # Drop to S-mode with STCE=0 and legacy mip.STIP=1 already pending!
        + _enter_smode(S_CODE, sie=True)
    )

    # S-mode code: immediately preempted by legacy STIP at S_CODE!
    # After S_HANDLER clears via ECALL -> M_HANDLER -> SRET, resumes here and completes!
    s_code = [
        addi(0x77, 0, 8),
        csrrs(9, CSR_SIP, 0),  # must be 0 after M-mode cleared legacy mip.STIP
        mailbox_store(),
    ]

    # S-mode handler: logs scause, issues S-ECALL (cause 9 -> M_HANDLER clears mip.STIP), SRET!
    s_handler = [
        addi(1, 20, 20),
        *li_words(30, S_LOG),
        csrrs(29, CSR_SCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_SEPC, 0),
        s_type(0x08, 29, 30, 3),
        ecall(),
        sret(),
    ]

    # M-mode handler: on S-ECALL (cause 9), clears mip.STIP and returns to mepc+4!
    m_handler = [
        *li_words(30, M_LOG),
        csrrs(29, CSR_MCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        *li_words(28, MIE_STIE),
        csrrc(0, CSR_MIP, 28),
        csrrs(29, CSR_MEPC, 0),
        addi(4, 29, 29),
        csrrw(0, CSR_MEPC, 29),
        mret(),
    ]

    res = await _run_with_mtime(
        dut,
        prog,
        extra_words=_place({
            M_HANDLER: m_handler,
            S_HANDLER: s_handler,
            S_CODE: s_code,
        }),
        mtime_fn=lambda c: c + 50,
    )
    res.assert_completed()
    assert res.reg(1) == 0, "STCE=0 must ignore stimecmp=0"
    assert res.reg(2) == MIE_STIE, "STCE=0 must allow mip.STIP software set"
    assert res.reg(3) == 0, "STCE=1 must not leak legacy stip_r"
    assert res.reg(4) == 0, "STCE=1 must ignore mip.STIP software set"
    assert res.reg(5) == MIE_STIE, "STCE=1 must assert STIP when mtime>=stimecmp"
    assert res.reg(6) == MIE_STIE, "STCE=1 must ignore mip.STIP software clear"
    assert res.reg(7) == MIE_STIE, "STCE 1->0 must restore preserved legacy stip_r"
    assert res.reg(20) == 1
    assert res.reg(8) == 0x77
    assert res.reg(9) == 0
    assert res.memory.word(S_LOG + 0x00, 8) == STIP_CAUSE
    assert res.memory.word(S_LOG + 0x08, 8) == S_CODE
    assert res.memory.word(M_LOG + 0x00, 8) == CAUSE_ECALL_S


@cocotb.test()
async def sstc_wfi_sie_zero_resume_nondelegated_and_unsigned_highbit(dut):
    """Verify (a) S-mode WFI with SIE=0 resumes without trap on Sstc STIP + unsigned 64b sign-bit crossing, and (b) non-delegated Sstc traps to M-mode."""
    # (a) S-mode WFI with SIE=0, mtime starting at 0x7FFF_FFFF_FFFF_FD00 and crossing 0x8000_0000_0000_0000!
    base_mtime = 0x7FFF_FFFF_FFFF_FD00
    target_cmp = 0x8000_0000_0000_0040

    prog_a = (
        mtvec_setup_words(M_HANDLER)
        + _pmp_allow_all()
        + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT)
        + _csr_write(CSR_MCOUNTEREN, 0x2)
        + _csr_write(CSR_MIDELEG, MIE_STIE)
        + _csr_write(CSR_MIE, MIE_STIE)
        + _csr_write(CSR_STVEC, S_HANDLER)
        + _enter_smode(S_CODE, sie=False)
    )
    s_code_a = [
        *li_words(5, target_cmp),
        csrrw(0, CSR_STIMECMP, 5),
        csrrs(7, CSR_TIME, 0),           # x7 = mtime before WFI (must still be < 0x8000...)
        csrrs(1, CSR_SIP, 0),            # x1 = 0 before crossing 0x8000...
        wfi(),                           # wakes when mtime >= 0x8000_0000_0000_0040 without trapping (SIE=0)!
        csrrs(2, CSR_SIP, 0),            # x2 = MIE_STIE right after WFI wake!
        csrrs(3, CSR_TIME, 0),           # x3 = mtime after wake (must be >= target_cmp!)
        addi(-1, 0, 6),
        csrrw(0, CSR_STIMECMP, 6),
        csrrs(4, CSR_SIP, 0),            # x4 = 0 after clear
        mailbox_store(),
    ]
    res_a = await _run_with_mtime(
        dut,
        prog_a,
        extra_words=_place({
            M_HANDLER: trap_log_handler_words(log_base=M_LOG),
            S_HANDLER: trap_log_handler_words(log_base=S_LOG),
            S_CODE: s_code_a,
        }),
        mtime_fn=lambda c: (base_mtime + c) & MASK64,
    )
    res_a.assert_completed()
    assert read_trap_log(res_a, M_LOG)["handler_pc"] == 0
    assert read_trap_log(res_a, S_LOG)["handler_pc"] == 0, "WFI with SIE=0 must resume without trapping"
    assert res_a.reg(7) < 0x8000_0000_0000_0000, f"setup exceeded sign-bit boundary: {res_a.reg(7):#x}"
    assert res_a.reg(1) == 0, "0x7FFF... must compare < 0x8000... (unsigned!)"
    assert res_a.reg(2) == MIE_STIE, "WFI must wake on Sstc STIP with SIE=0"
    assert res_a.reg(3) >= target_cmp, f"woke early: mtime={res_a.reg(3):#x} < {target_cmp:#x}"
    assert res_a.reg(4) == 0

    # (b) Non-delegated Sstc (mideleg[5] == 0, mie.STIE == 1, STCE == 1, MIE == 1):
    #     traps directly to M-mode mtvec with mcause == STIP_CAUSE!
    prog_b = (
        mtvec_setup_words(M_HANDLER)
        + _csr_write(CSR_MENVCFG, MENVCFG_STCE_BIT)
        + _csr_write(CSR_MIDELEG, 0)
        + _csr_write(CSR_MIE, MIE_STIE)
        + [
            csrrw(0, CSR_STIMECMP, 0),      # 0 <= mtime -> STIP pending
            *li_words(28, MSTATUS_MIE_BIT),
            csrrs(0, CSR_MSTATUS, 28),      # enable MIE -> traps on next FetchRequest!
        ]
    )
    trap_pc_b = len(prog_b) * 4
    prog_b += [
        addi(99, 0, 5),                     # must not execute before trap
        mailbox_store(),
    ]
    res_b = await _run_with_mtime(
        dut,
        prog_b,
        extra_words=_place({M_HANDLER: trap_log_handler_words(log_base=M_LOG)}),
        mtime_fn=lambda c: c + 50,
    )
    res_b.assert_completed()
    mlog_b = read_trap_log(res_b, M_LOG)
    assert mlog_b["mcause"] == STIP_CAUSE
    assert mlog_b["mepc"] == trap_pc_b
    assert mlog_b["mtval"] == 0
    assert res_b.reg(5) == 0
