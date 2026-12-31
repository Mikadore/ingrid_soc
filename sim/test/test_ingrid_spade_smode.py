"""Whole-core Single-Hart S-Mode (`satp=Bare`, NO MMU) verification suite.

Exercises ``ingrid_spade_core`` across all S-mode architectural invariants:
  1. `misa = 0x8000_0000_0014_1100` (RV64IMSU), `mstatus` (`SXL=2/UXL=2`, MPP
     WARL `{0,1,3}`, `2->0`), `sstatus` restricted view (`UXL=2`, `{SPP,SPIE,SIE}`),
     `medeleg` (`0x03FF`, bit 11 hardwired 0), `mideleg` (`0x0222`), `satp=Bare`
     (always reads 0, non-Bare MODE writes ignored with no translation), and
     `SFENCE.VMA` (`0x12000073`) trapping Illegal Instruction (cause 2).
  2. M->S handoff via `MRET` (`MPP=S`), `SRET` legal in M/S and illegal in U,
     `MRET` illegal in S/U, `ECALL` causes M=11 / S=9 / U=8, and `SRET`
     out-of-range `sepc` trap (cause 1).
  3. Delegated vs non-delegated exceptions (U-ECALL delegated to S `stvec`,
     S-ECALL non-delegated to M `mtvec`, M-mode traps never delegating).
  4. Privilege enforcement: M-only CSRs illegal from S/U, S-only CSRs illegal
     from U, MRO CSRs (`0xF11..0xF15`) illegal on write in M and read/write in S/U.
  5. Dedicated `ssip_r`/`stip_r`/`seip_r` (NOT relabeling `MSIP`), atomic
     `sip.SSIP` set/clear gated by `mideleg[1]`, M-interrupt preemption of
     S-mode regardless of `MIE`/`SIE`, S-interrupt priority `SEI > SSI > STI`,
     delivery in U / S(`SIE=1`), suppression in M, and S-mode `WFI` wake.
  6. PMP Fetch/Load/Store enforcement for S-mode (`csr.is_m_mode == false`)
     with zero bus activity on denied accesses, plus explicit confirmation that
     PMP applies identically to S and U and does NOT isolate S from U.
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ECALL,
    CAUSE_ECALL_S,
    CAUSE_ECALL_U,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_LOAD_ACCESS,
    CAUSE_STORE_ACCESS,
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MEPC,
    CSR_MHARTID,
    CSR_MIDELEG,
    CSR_MIE,
    CSR_MIMPID,
    CSR_MIP,
    CSR_MISA,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_MVENDORID,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPADDR2,
    CSR_SATP,
    CSR_SCAUSE,
    CSR_SEPC,
    CSR_SIE,
    CSR_SIP,
    CSR_SSCRATCH,
    CSR_SSTATUS,
    CSR_STVAL,
    CSR_STVEC,
    IRQ_CAUSE_BIT,
    IRQ_CODE_EXTERNAL,
    IRQ_CODE_S_EXTERNAL,
    IRQ_CODE_S_SOFTWARE,
    IRQ_CODE_S_TIMER,
    IRQ_CODE_TIMER,
    MACHINE_INFO_CSRS,
    MASK64,
    MIE_MEIE,
    MIE_MTIE,
    MIE_SEIE,
    MIE_SSIE,
    MIE_STIE,
    MISA_VALUE,
    MSTATUS_MIE_BIT,
    MSTATUS_MPIE_BIT,
    MSTATUS_MPP_M,
    MSTATUS_MPP_S,
    MSTATUS_MPP_U,
    MSTATUS_SIE_BIT,
    MSTATUS_SPIE_BIT,
    MSTATUS_SPP_BIT,
    MSTATUS_XL_FIXED,
    SSTATUS_UXL_FIXED,
    SUPERVISOR_CSRS,
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    CoreBench,
    CoreResult,
    addi,
    csrrc,
    csrrci,
    csrrs,
    csrrsi,
    csrrw,
    csrrwi,
    ecall,
    i_type,
    jal,
    jalr,
    li_words,
    mailbox_store,
    mret,
    mtvec_setup_words,
    read_trap_log,
    run_core,
    s_type,
    seed_word,
    slli,
    sret,
    trap_log_handler_words,
    wfi,
)

M_HANDLER = 0x400
S_HANDLER = 0x500
S_CODE = 0x600
U_CODE = 0x680
M_LOG = TRAP_LOG_BASE        # 0x700..0x73F
S_LOG = 0x780                # 0x780..0x7BF
S_DATA = 0x900               # 0x900..0x97F
M_PROT = 0x980               # 0x980..0x9FF

SFENCE_VMA = 0x12000073
SFENCE_VMA_BAD_RD = 0x120000F3

OFF, TOR, NA4, NAPOT = 0, 1, 2, 3
LOAD, STORE = 0x03, 0x23


def pmp_byte(mode: int = OFF, *, r: int = 0, w: int = 0, x: int = 0, lock: int = 0) -> int:
    return ((mode & 3) << 3) | ((x & 1) << 2) | ((w & 1) << 1) | (r & 1) | ((lock & 1) << 7)


def napot_addr(base: int, size: int) -> int:
    assert size >= 8 and (size & (size - 1)) == 0 and (base & (size - 1)) == 0
    return ((base >> 2) | ((size >> 3) - 1)) & 0x3FFFFFFF


def csr_write(csr: int, value: int, tmp: int = 28) -> list[int]:
    return li_words(tmp, value) + [csrrw(0, csr, tmp)]


def pmp_allow_all_for_non_m(tmp: int = 28) -> list[int]:
    # Single TOR entry covering [0, 0xFFFF_FFFC) RWX so non-PMP tests focus cleanly
    # on S-mode CSRs/traps/delegation.
    return (
        csr_write(CSR_PMPADDR0, 0x3FFFFFFF, tmp)
        + csr_write(CSR_PMPCFG0, pmp_byte(TOR, r=1, w=1, x=1), tmp)
    )


def enter_smode_words(entry: int, *, sie: bool = False, tmp: int = 27) -> list[int]:
    mstatus_val = (MSTATUS_MPP_S << 11) | (MSTATUS_SIE_BIT if sie else 0)
    return (
        csr_write(CSR_MSTATUS, mstatus_val, tmp)
        + csr_write(CSR_MEPC, entry, tmp)
        + [mret()]
    )


def s_trap_log_handler(log_base: int = S_LOG, *, return_delta: int | None = None) -> list[int]:
    """Supervisor trap handler logging scause/sepc/stval/sstatus/sip/sscratch."""
    words = li_words(30, log_base) + [
        csrrs(29, CSR_SCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_SEPC, 0),
        s_type(0x08, 29, 30, 3),
        csrrs(29, CSR_STVAL, 0),
        s_type(0x10, 29, 30, 3),
        csrrs(29, CSR_SSTATUS, 0),
        s_type(0x18, 29, 30, 3),
        csrrs(29, CSR_SIP, 0),
        s_type(0x20, 29, 30, 3),
        csrrs(29, CSR_SSCRATCH, 0),
        s_type(0x28, 29, 30, 3),
        addi(1, 0, 29),
        s_type(0x30, 29, 30, 3),  # hit marker = 1
    ]
    if return_delta is None:
        words.append(mailbox_store())
    else:
        if return_delta != 0:
            words += [
                csrrs(29, CSR_SEPC, 0),
                addi(return_delta, 29, 29),
                csrrw(0, CSR_SEPC, 29),
            ]
        words.append(sret())
    return words


def read_s_log(result: CoreResult, log_base: int = S_LOG) -> dict[str, int]:
    return {
        "scause": result.memory.word(log_base + 0x00, 8),
        "sepc": result.memory.word(log_base + 0x08, 8),
        "stval": result.memory.word(log_base + 0x10, 8),
        "sstatus": result.memory.word(log_base + 0x18, 8),
        "sip": result.memory.word(log_base + 0x20, 8),
        "sscratch": result.memory.word(log_base + 0x28, 8),
        "hit": result.memory.word(log_base + 0x30, 8),
    }


def place_segments(segments: dict[int, list[int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for base, insns in segments.items():
        for i, word in enumerate(insns):
            out[base + 4 * i] = word
    return out


def assert_no_bus_at(result: CoreResult, word_addrs: set[int], note: str = "") -> None:
    for cycle, _w, rd, wr, addr, _be, _wd, _rsp, _irq in result.history:
        if (rd or wr) and addr in word_addrs:
            raise AssertionError(
                f"{note}forbidden bus activity at {addr:#x} cycle={cycle} rd={rd} wr={wr}"
            )
    for cycle, kind, addr, _be, _wd in result.command_log:
        if addr in word_addrs:
            raise AssertionError(
                f"{note}forbidden accepted {kind} at {addr:#x} cycle={cycle}"
            )


@cocotb.test()
async def smode_misa_mstatus_sstatus_deleg_and_satp_bare(dut):
    """Verify misa (RV64IMACSU), mstatus/sstatus masking, medeleg/mideleg, satp Sv39/Bare WARL, and SFENCE.VMA."""
    seed: dict[int, int] = {}
    seed_word(seed, 0x200, MASK64)
    seed_word(seed, 0x208, 0x8FFF_F000_0000_1234)  # Sv39 with ASID[59:44]=0xFFFF (RAZ/WI)
    seed_word(seed, 0x210, 0x9000_0000_000F_FFFF)  # Sv48 unsupported -> ignored
    seed_word(seed, 0x218, 0xA000_0000_0000_0001)  # Sv57 unsupported -> ignored
    seed_word(seed, 0x220, 0x1122_3344_5566_7788)

    prog = mtvec_setup_words(M_HANDLER) + pmp_allow_all_for_non_m() + [
        i_type(0x200, 0, 3, 20, LOAD),    # x20 = MASK64
        # 1. misa == 0x8000_0000_0014_1105 and writes are legally ignored.
        csrrs(1, CSR_MISA, 0),
        csrrw(0, CSR_MISA, 0),
        csrrs(2, CSR_MISA, 0),
        # 2. medeleg == 0xB3FF (0..9 + page faults 12/13/15; bit 11 M-ECALL hardwired 0).
        csrrw(0, CSR_MEDELEG, 20),
        csrrs(3, CSR_MEDELEG, 0),
        # 3. mideleg == 0x0222 (SSIP/STIP/SEIP only; M bits 3/7/11 hardwired 0).
        csrrw(0, CSR_MIDELEG, 20),
        csrrs(4, CSR_MIDELEG, 0),
        # 4. mstatus MPP WARL + Sv39/OpenSBI control bits; sstatus restricted view.
        csrrw(0, CSR_MSTATUS, 20),
        csrrs(5, CSR_MSTATUS, 0),         # SXL|UXL | 0x007E_19AA
        csrrw(0, CSR_SSTATUS, 0),         # clear S bits (MXR|SUM|SPP|SPIE|SIE) only
        csrrs(6, CSR_MSTATUS, 0),         # SXL|UXL | 0x0072_1888
        csrrs(7, CSR_SSTATUS, 0),         # UXL only (0x2_0000_0000)
        # 5. satp in M-mode: Sv39 stores 44-bit PPN with ASID=0; restore Bare=0 before S-mode.
        i_type(0x208, 0, 3, 21, LOAD),
        csrrw(0, CSR_SATP, 21),
        csrrs(8, CSR_SATP, 0),            # 0x8000_0000_0000_1234
        csrrw(0, CSR_SATP, 0),            # back to Bare for Bare S-mode checks
        # Verify physical load works verbatim in M-mode.
        i_type(0x220, 0, 3, 9, LOAD),
    ] + enter_smode_words(S_CODE)

    s_prog = [
        # 6. satp in S-mode (Bare): Sv48/Sv57 writes ignored; reads 0.
        i_type(0x210, 0, 3, 22, LOAD),
        csrrw(0, CSR_SATP, 22),
        csrrs(10, CSR_SATP, 0),
        i_type(0x218, 0, 3, 23, LOAD),
        csrrw(0, CSR_SATP, 23),
        csrrs(11, CSR_SATP, 0),
        i_type(0x220, 0, 3, 12, LOAD),    # physical memory untouched / untranslated
        # 7. sstatus write in S-mode sets MXR/SUM/SPP/SPIE/SIE; UXL remains 2.
        csrrw(0, CSR_SSTATUS, 20),
        csrrs(13, CSR_SSTATUS, 0),
        # 8. Legal SFENCE.VMA in S-mode (TVM=0) retires cleanly, then illegal rd!=0 traps cause 2.
        SFENCE_VMA,
        SFENCE_VMA_BAD_RD,
        addi(99, 0, 14),
    ]
    prog = (
        mtvec_setup_words(M_HANDLER)
        + csr_write(CSR_STVEC, S_HANDLER)
        + pmp_allow_all_for_non_m()
        + prog[len(mtvec_setup_words(M_HANDLER)) + len(pmp_allow_all_for_non_m()):]
    )
    result = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE: s_prog,
        }),
        seed_memory=seed,
    )
    result.assert_completed()
    assert result.reg(1) == MISA_VALUE == 0x8000_0000_0014_1105
    assert result.reg(2) == MISA_VALUE
    assert result.reg(3) == 0xB3FF
    assert result.reg(4) == 0x0222
    assert result.reg(5) == (MSTATUS_XL_FIXED | 0x007E_19AA)
    assert result.reg(6) == (MSTATUS_XL_FIXED | 0x0072_1888)
    assert result.reg(7) == SSTATUS_UXL_FIXED
    assert result.reg(8) == 0x8000_0000_0000_1234
    assert result.reg(9) == 0x1122_3344_5566_7788
    assert result.reg(10) == 0
    assert result.reg(11) == 0
    assert result.reg(12) == 0x1122_3344_5566_7788
    assert result.reg(13) == (SSTATUS_UXL_FIXED | 0x000C_0122)
    assert result.reg(14) == 0, "illegal SFENCE.VMA (rd!=0) in S-mode must trap before next instruction"
    slog = read_s_log(result)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_ILLEGAL
    assert slog["stval"] == SFENCE_VMA_BAD_RD
    assert (slog["sstatus"] & MSTATUS_SPP_BIT) != 0, "trap from S-mode sets SPP=1"
    assert read_trap_log(result, M_LOG)["handler_pc"] == 0


@cocotb.test()
async def smode_handoff_mret_sret_and_ecall_causes(dut):
    """Verify M->S MRET, S-ECALL=9, S-mode MRET illegal, S->U SRET, U-SRET illegal, M-SRET, and sepc fault."""
    # Case A: M->S via MRET, S executes ECALL (non-delegated -> M cause 9, MPP=S).
    prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + enter_smode_words(S_CODE)
    )
    res_a = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_CODE: [ecall(), addi(99, 0, 5)],
        }),
    )
    res_a.assert_completed()
    mlog = read_trap_log(res_a, M_LOG)
    assert mlog["mcause"] == CAUSE_ECALL_S
    assert mlog["mepc"] == S_CODE
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S
    assert res_a.reg(5) == 0

    # Case B: MRET in S-mode traps Illegal Instruction (cause 2, mtval=0x30200073).
    res_b = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_CODE: [mret(), addi(99, 0, 5)],
        }),
    )
    res_b.assert_completed()
    mlog = read_trap_log(res_b, M_LOG)
    assert mlog["mcause"] == CAUSE_ILLEGAL
    assert mlog["mtval"] == mret()
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S

    # Case C: S->U via SRET (SPP=0, SPIE=1 -> SIE=1); U executes SRET -> Illegal cause 2 (MPP=U).
    s_to_u = (
        csr_write(CSR_SSTATUS, MSTATUS_SPIE_BIT)  # SPP=0 (U), SPIE=1
        + csr_write(CSR_SEPC, U_CODE)
        + [sret()]
    )
    res_c = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_CODE: s_to_u,
            U_CODE: [sret(), addi(99, 0, 6)],
        }),
    )
    res_c.assert_completed()
    mlog = read_trap_log(res_c, M_LOG)
    assert mlog["mcause"] == CAUSE_ILLEGAL
    assert mlog["mepc"] == U_CODE
    assert mlog["mtval"] == sret()
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_U
    assert (mlog["mstatus"] & MSTATUS_SIE_BIT) != 0, "SRET must have restored SIE from SPIE"
    assert res_c.reg(6) == 0

    # Case D: M-mode executes SRET with SPP=1 -> enters S-mode at sepc cleanly.
    prog_d = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_SSTATUS, MSTATUS_SPP_BIT | MSTATUS_SPIE_BIT)
        + csr_write(CSR_SEPC, S_CODE)
        + [sret()]
    )
    res_d = await run_core(
        dut,
        prog_d,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_CODE: [addi(0x42, 0, 7), ecall()],
        }),
    )
    res_d.assert_completed()
    mlog = read_trap_log(res_d, M_LOG)
    assert res_d.reg(7) == 0x42
    assert mlog["mcause"] == CAUSE_ECALL_S
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S

    # Case E: SRET with out-of-range sepc (0x1_0000_0000) traps Instruction Access Fault (cause 1).
    prog_e = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + enter_smode_words(S_CODE)
    )
    s_bad_sepc = [
        addi(1, 0, 2),
        slli(2, 2, 32),          # 0x1_0000_0000
        csrrw(0, CSR_SEPC, 2),
        sret(),
        addi(99, 0, 8),
    ]
    res_e = await run_core(
        dut,
        prog_e,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_CODE: s_bad_sepc,
        }),
    )
    res_e.assert_completed()
    mlog = read_trap_log(res_e, M_LOG)
    assert mlog["mcause"] == CAUSE_INSN_ACCESS
    assert mlog["mtval"] == 0x1_0000_0000
    assert res_e.reg(8) == 0


@cocotb.test()
async def smode_exception_delegation_and_m_mode_no_delegation(dut):
    """U-ECALL delegates to S stvec (medeleg=0x01FF), S-ECALL stays in M, M-traps never delegate."""
    # 1. Delegated U-ECALL -> S handler logs & returns via SRET -> U continues ->
    #    second U-ECALL or illegal? Let U jump into S? Instead U writes marker &
    #    issues U-ECALL, S handler logs, returns to U, U writes mailbox (allowed
    #    by pmp_allow_all_for_non_m).
    prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_MEDELEG, 0x01FF)  # delegate causes 0..8, NOT S-ECALL (9)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SSCRATCH, 0xCAFE)
        + enter_smode_words(S_CODE, sie=True)
    )
    s_launch_u = (
        csr_write(CSR_SSTATUS, MSTATUS_SPIE_BIT)  # SPP=0 (U), SPIE=1
        + csr_write(CSR_SEPC, U_CODE)
        + [sret()]
    )
    u_prog = [
        addi(0x11, 0, 5),
        ecall(),                  # cause 8 -> delegated to S_HANDLER!
        addi(0x22, 0, 6),         # resumed after SRET
        mailbox_store(),
    ]
    res = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(return_delta=4),
            S_CODE: s_launch_u,
            U_CODE: u_prog,
        }),
    )
    res.assert_completed()
    slog = read_s_log(res)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_ECALL_U
    assert slog["sepc"] == U_CODE + 4
    assert (slog["sstatus"] & MSTATUS_SPP_BIT) == 0, "U-mode trap sets SPP=0"
    assert (slog["sstatus"] & MSTATUS_SPIE_BIT) != 0, "old SIE=1 saved to SPIE"
    assert (slog["sstatus"] & MSTATUS_SIE_BIT) == 0, "trap entry clears SIE"
    assert slog["sscratch"] == 0xCAFE
    assert res.reg(5) == 0x11 and res.reg(6) == 0x22
    assert read_trap_log(res, M_LOG)["handler_pc"] == 0, "M-mode must not see delegated U-ECALL"

    # 2. With the exact same medeleg=0x01FF, S-mode ECALL (cause 9) is NOT delegated -> M-mode!
    res_s = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE: [ecall()],
        }),
    )
    res_s.assert_completed()
    mlog = read_trap_log(res_s, M_LOG)
    assert mlog["mcause"] == CAUSE_ECALL_S
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S
    assert read_s_log(res_s)["hit"] == 0

    # 3. Traps raised in M-mode NEVER delegate even when medeleg == 0xB3FF!
    m_never_deleg = (
        mtvec_setup_words(M_HANDLER)
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_STVEC, S_HANDLER)
        + [SFENCE_VMA_BAD_RD]     # cause 2 in M-mode, medeleg[2]==1 -> MUST stay in M!
    )
    res_m = await run_core(
        dut,
        m_never_deleg,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
        }),
    )
    res_m.assert_completed()
    mlog = read_trap_log(res_m, M_LOG)
    assert mlog["mcause"] == CAUSE_ILLEGAL
    assert mlog["mtval"] == SFENCE_VMA_BAD_RD
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_M
    assert read_s_log(res_m)["hit"] == 0, "M-mode trap must NEVER delegate to S-mode"


@cocotb.test()
async def smode_csr_privilege_and_mro_enforcement(dut):
    """M-CSRs illegal from S (cause 2, rd preserved); S-CSRs illegal from U (delegated to S)."""
    # Part 1: S-mode access to M-only & MRO CSRs traps Illegal Instruction without modifying rd.
    m_only_csrs = (
        CSR_MSTATUS, CSR_MISA, CSR_MEDELEG, CSR_MIDELEG, CSR_MIE,
        CSR_MTVEC, CSR_MSCRATCH, CSR_MEPC, CSR_MCAUSE, CSR_MTVAL,
        CSR_MIP, CSR_PMPCFG0, CSR_PMPADDR0,
    ) + MACHINE_INFO_CSRS
    for csr_addr in m_only_csrs:
        op = csrrs(10, csr_addr, 0)
        prog = (
            mtvec_setup_words(M_HANDLER)
            + pmp_allow_all_for_non_m()
            + li_words(10, 0x7777)
            + enter_smode_words(S_CODE)
        )
        res = await run_core(
            dut,
            prog,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_CODE: [op, addi(99, 0, 11)],
            }),
        )
        res.assert_completed()
        mlog = read_trap_log(res, M_LOG)
        assert mlog["mcause"] == CAUSE_ILLEGAL, f"S-mode read {csr_addr:#x}: {mlog}"
        assert mlog["mtval"] == op
        assert res.reg(10) == 0x7777, f"S-mode illegal CSR {csr_addr:#x} modified rd"
        assert res.reg(11) == 0

    # Part 2: U-mode access to all S-CSRs traps Illegal Instruction (delegated to S_HANDLER).
    for csr_addr in SUPERVISOR_CSRS:
        op = csrrs(10, csr_addr, 0)
        prog = (
            mtvec_setup_words(M_HANDLER)
            + pmp_allow_all_for_non_m()
            + csr_write(CSR_MEDELEG, 1 << CAUSE_ILLEGAL)
            + csr_write(CSR_STVEC, S_HANDLER)
            + li_words(10, 0x8888)
            + enter_smode_words(S_CODE)
        )
        s_drop_u = (
            csr_write(CSR_SSTATUS, 0)
            + csr_write(CSR_SEPC, U_CODE)
            + [sret()]
        )
        res = await run_core(
            dut,
            prog,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_HANDLER: s_trap_log_handler(),
                S_CODE: s_drop_u,
                U_CODE: [op, addi(99, 0, 11)],
            }),
        )
        res.assert_completed()
        slog = read_s_log(res)
        assert slog["hit"] == 1 and slog["scause"] == CAUSE_ILLEGAL, (
            f"U-mode read S-CSR {csr_addr:#x}: {slog}"
        )
        assert slog["stval"] == op
        assert res.reg(10) == 0x8888, f"U-mode illegal S-CSR {csr_addr:#x} modified rd"
        assert res.reg(11) == 0


@cocotb.test()
async def smode_ssip_stip_seip_preemption_priority_and_wfi(dut):
    """Dedicated ssip_r (NOT MSIP), sip.SSIP atomic clear, M-preempt, S-IRQ priority, S-mode WFI."""
    # Part 1: M sets mip.SSIP=1 (irq_software=0!), delegates 0x222, enables sie=0x222,
    # enters S with SIE=1 -> S immediately takes SSI to S_HANDLER, atomically clears
    # sip.SSIP via csrci sip, 2, executes SRET, continues in S, and ECALLs back to M
    # where M verifies mip == 0 (MSIP untouched!).
    s_ssi_handler = li_words(30, S_LOG) + [
        csrrs(29, CSR_SCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_SIP, 0),
        s_type(0x20, 29, 30, 3),
        csrrci(0, CSR_SIP, MIE_SSIE),   # atomic clear of dedicated ssip_r!
        csrrs(29, CSR_SIP, 0),
        s_type(0x28, 29, 30, 3),        # post-clear sip == 0
        sret(),
    ]
    m_check_mip = li_words(30, M_LOG) + [
        csrrs(29, CSR_MCAUSE, 0),
        s_type(0x00, 29, 30, 3),
        csrrs(29, CSR_MIP, 0),
        s_type(0x10, 29, 30, 3),        # verify mip == 0 (SSIP cleared, MSIP untouched)
        mailbox_store(),
    ]
    prog_1 = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_MIDELEG, 0x0222)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_MIE, 0x0222)
        + csr_write(CSR_MIP, MIE_SSIE)  # M sets dedicated ssip_r; MSIP pin stays 0!
        # Verify M-mode does NOT take delegated SSIP even with MIE=1 and SIE=1!
        + csr_write(CSR_MSTATUS, (MSTATUS_MPP_S << 11) | MSTATUS_MIE_BIT | MSTATUS_SIE_BIT)
        + [addi(0x55, 0, 4)]            # must run in M without taking SSI
        + csr_write(CSR_MEPC, S_CODE)
        + [mret()]
    )
    res_1 = await run_core(
        dut,
        prog_1,
        extra_words=place_segments({
            M_HANDLER: m_check_mip,
            S_HANDLER: s_ssi_handler,
            S_CODE: [addi(0xAA, 0, 5), ecall()],
        }),
    )
    res_1.assert_completed()
    assert res_1.reg(4) == 0x55, "M-mode must never take delegated S-interrupt"
    assert res_1.reg(5) == 0xAA, "S-mode must resume after SSI SRET"
    assert res_1.memory.word(S_LOG + 0x00, 8) == (IRQ_CAUSE_BIT | IRQ_CODE_S_SOFTWARE)
    assert res_1.memory.word(S_LOG + 0x20, 8) == MIE_SSIE
    assert res_1.memory.word(S_LOG + 0x28, 8) == 0, "csrci sip, 2 must clear SSIP"
    assert res_1.memory.word(M_LOG + 0x00, 8) == CAUSE_ECALL_S
    assert res_1.memory.word(M_LOG + 0x10, 8) == 0, "mip must be 0 after S cleared SSIP"

    # Part 2: Priority SEI(9) > SSI(1) > STI(5) when all 3 S pending bits set.
    for pending_bits, expected_code in (
        (MIE_SEIE | MIE_SSIE | MIE_STIE, IRQ_CODE_S_EXTERNAL),
        (MIE_SSIE | MIE_STIE, IRQ_CODE_S_SOFTWARE),
        (MIE_STIE, IRQ_CODE_S_TIMER),
    ):
        prog_p = (
            mtvec_setup_words(M_HANDLER)
            + pmp_allow_all_for_non_m()
            + csr_write(CSR_MIDELEG, 0x0222)
            + csr_write(CSR_STVEC, S_HANDLER)
            + csr_write(CSR_MIE, 0x0222)
            + csr_write(CSR_MIP, pending_bits)
            + enter_smode_words(S_CODE, sie=True)
        )
        res_p = await run_core(
            dut,
            prog_p,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_HANDLER: s_trap_log_handler(),
                S_CODE: [addi(1, 0, 5), mailbox_store()],
            }),
        )
        res_p.assert_completed()
        slog = read_s_log(res_p)
        assert slog["scause"] == (IRQ_CAUSE_BIT | expected_code), (
            f"pending={pending_bits:#x}: got {slog['scause']:#x}, expected code {expected_code}"
        )

    # Part 3: Undelegated SSIP (mideleg[1]==0) -> sip reads 0 and sip write is ignored in S.
    prog_u = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_MIDELEG, 0)
        + csr_write(CSR_MIP, MIE_SSIE)
        + enter_smode_words(S_CODE, sie=True)
    )
    res_u = await run_core(
        dut,
        prog_u,
        extra_words=place_segments({
            M_HANDLER: m_check_mip,
            S_CODE: [
                csrrs(6, CSR_SIP, 0),       # must read 0 because mideleg[1]==0
                csrrci(0, CSR_SIP, MIE_SSIE),  # ignored!
                ecall(),
            ],
        }),
    )
    res_u.assert_completed()
    assert res_u.reg(6) == 0, "undelegated SSIP must read 0 in sip"
    assert res_u.memory.word(M_LOG + 0x10, 8) == MIE_SSIE, (
        "undelegated sip write must NOT clear mip.SSIP"
    )

    # Part 4: M-mode MEI/MTI preempts S-mode EVEN WHEN MIE=0 AND SIE=0!
    for mie_bit, irq_kw, exp_code in (
        (MIE_MEIE, {"irq_external": 1}, IRQ_CODE_EXTERNAL),
        (MIE_MTIE, {"irq_timer": 1}, IRQ_CODE_TIMER),
    ):
        prog_preempt = (
            mtvec_setup_words(M_HANDLER)
            + pmp_allow_all_for_non_m()
            + csr_write(CSR_MIDELEG, 0x0222)
            + csr_write(CSR_STVEC, S_HANDLER)
            + csr_write(CSR_MIE, mie_bit | MIE_SSIE)
            + csr_write(CSR_MIP, MIE_SSIE)
            + enter_smode_words(S_CODE, sie=False)  # MIE=0 and SIE=0!
        )
        res_pre = await run_core(
            dut,
            prog_preempt,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_HANDLER: s_trap_log_handler(),
                S_CODE: [addi(99, 0, 5), mailbox_store()],
            }),
            **irq_kw,
        )
        res_pre.assert_completed()
        mlog = read_trap_log(res_pre, M_LOG)
        assert mlog["mcause"] == (IRQ_CAUSE_BIT | exp_code)
        assert mlog["mepc"] == S_CODE
        assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S
        assert res_pre.reg(5) == 0

    # Part 5: S-mode WFI stalls cleanly (no bus traffic), then wakes on MEI -> M-mode at wfi+4.
    prog_wfi = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_MIE, MIE_MEIE)
        + enter_smode_words(S_CODE, sie=False)
    )
    bench = CoreBench(dut)
    await bench.reset()
    bench.load_program(prog_wfi)
    for addr, word in place_segments({
        M_HANDLER: trap_log_handler_words(),
        S_CODE: [wfi(), addi(77, 0, 8), mailbox_store()],
    }).items():
        bench.load_program([word], base=addr)
    # Advance until WFI at S_CODE has been fetched, then wait 20 quiet cycles.
    for _ in range(1000):
        await bench.step()
        if any(c[1] == "read" and c[2] == (S_CODE & ~7) for c in bench.command_log):
            break
    for _ in range(4):
        await bench.step()
    cmd_count_before_wait = len(bench.command_log)
    for _ in range(20):
        await bench.step()
    assert len(bench.command_log) == cmd_count_before_wait, "S-mode WFI must issue zero bus traffic"
    bench.set_irqs(external=1)
    res_wfi = await bench.run_until_completion()
    res_wfi.assert_completed()
    mlog = read_trap_log(res_wfi, M_LOG)
    assert mlog["mcause"] == (IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL)
    assert mlog["mepc"] == S_CODE + 4, "S-mode WFI wake trap must report mepc = wfi_pc + 4"
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S
    assert res_wfi.reg(8) == 0

    # Part 6: Delegated SSIP delivered in U-mode EVEN WHEN sstatus.SIE == 0!
    prog_u_irq = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_MIDELEG, 0x0222)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_MIE, MIE_SSIE)
        + csr_write(CSR_MIP, MIE_SSIE)
        # Drop straight to U-mode via MRET (MPP=U=0, SIE=0!).
        + csr_write(CSR_MSTATUS, 0)
        + csr_write(CSR_MEPC, U_CODE)
        + [mret()]
    )
    res_u_irq = await run_core(
        dut,
        prog_u_irq,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            U_CODE: [addi(99, 0, 9), mailbox_store()],
        }),
    )
    res_u_irq.assert_completed()
    slog = read_s_log(res_u_irq)
    assert slog["hit"] == 1
    assert slog["scause"] == (IRQ_CAUSE_BIT | IRQ_CODE_S_SOFTWARE)
    assert slog["sepc"] == U_CODE
    assert (slog["sstatus"] & MSTATUS_SPP_BIT) == 0, "trap from U sets SPP=0"
    assert res_u_irq.reg(9) == 0

    # Part 7: S-mode WFI with delegated SSIP already pending and SIE=0 wakes and
    # resumes at wfi_pc + 4 WITHOUT trapping (SSIP stays pending in sip).
    prog_wfi_s = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all_for_non_m()
        + csr_write(CSR_MIDELEG, 0x0222)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_MIE, MIE_SSIE)
        + csr_write(CSR_MIP, MIE_SSIE)
        + enter_smode_words(S_CODE, sie=False)
    )
    res_wfi_s = await run_core(
        dut,
        prog_wfi_s,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE: [wfi(), csrrs(12, CSR_SIP, 0), addi(0x33, 0, 13), mailbox_store()],
        }),
    )
    res_wfi_s.assert_completed()
    assert read_s_log(res_wfi_s)["hit"] == 0, "SIE=0 WFI wake must resume without trapping"
    assert res_wfi_s.reg(12) == MIE_SSIE, "SSIP must stay pending after SIE=0 WFI resume"
    assert res_wfi_s.reg(13) == 0x33


@cocotb.test()
async def smode_pmp_enforcement_and_no_s_u_isolation(dut):
    """PMP enforces Fetch/Load/Store identically on S and U; explicitly does NOT isolate S from U."""
    # Unlocked PMP entries (L=0 so M-mode keeps full RWX):
    #   entry 0: NAPOT 256B at S_CODE (0x600..0x6FF) -> RX (covers both S_CODE & U_CODE)
    #   entry 1: NAPOT 128B at S_DATA (0x900..0x97F) -> RW (no-X)
    #   entry 2: NAPOT 16B  at DEFAULT_MAILBOX (0x7F0..0x7FF) -> RW
    #   M_PROT (0x980) is NOT matched -> default-denied for S and U!
    pmp_setup = (
        csr_write(CSR_PMPADDR0, napot_addr(0x600, 0x100))
        + csr_write(CSR_PMPADDR1, napot_addr(S_DATA, 0x80))
        + csr_write(CSR_PMPADDR2, napot_addr(DEFAULT_MAILBOX, 0x10))
        + csr_write(
            CSR_PMPCFG0,
            (pmp_byte(NAPOT, r=1, x=1) << 0)
            | (pmp_byte(NAPOT, r=1, w=1) << 8)
            | (pmp_byte(NAPOT, r=1, w=1) << 16),
        )
    )
    seed: dict[int, int] = {}
    seed_word(seed, S_DATA, 0x1234_5678_9ABC_DEF0)
    seed_word(seed, M_PROT, 0xDEAD_BEEF_CAFE_BABE)

    # 1. S-mode denied Load at M_PROT -> cause 5, zero bus commands at M_PROT.
    prog = mtvec_setup_words(M_HANDLER) + pmp_setup + enter_smode_words(S_CODE)
    s_denied_load = li_words(2, M_PROT) + [addi(0x55, 0, 10), i_type(0, 2, 3, 10, LOAD)]
    res_ld = await run_core(
        dut,
        prog,
        extra_words=place_segments({M_HANDLER: trap_log_handler_words(), S_CODE: s_denied_load}),
        seed_memory=dict(seed),
    )
    res_ld.assert_completed()
    mlog = read_trap_log(res_ld, M_LOG)
    assert mlog["mcause"] == CAUSE_LOAD_ACCESS
    assert mlog["mtval"] == M_PROT
    assert (mlog["mstatus"] >> 11) & 3 == MSTATUS_MPP_S
    assert res_ld.reg(10) == 0x55
    assert_no_bus_at(res_ld, {M_PROT}, "S denied load: ")

    # 2. S-mode denied Store at M_PROT -> cause 7, zero bus commands, M_PROT unchanged.
    s_denied_store = li_words(2, M_PROT) + li_words(3, 0xBAD) + [s_type(0, 3, 2, 3)]
    res_st = await run_core(
        dut,
        prog,
        extra_words=place_segments({M_HANDLER: trap_log_handler_words(), S_CODE: s_denied_store}),
        seed_memory=dict(seed),
    )
    res_st.assert_completed()
    mlog = read_trap_log(res_st, M_LOG)
    assert mlog["mcause"] == CAUSE_STORE_ACCESS
    assert mlog["mtval"] == M_PROT
    assert res_st.memory.word(M_PROT, 8) == 0xDEAD_BEEF_CAFE_BABE
    assert_no_bus_at(res_st, {M_PROT}, "S denied store: ")

    # 3. S-mode denied Fetch at S_DATA (RW no-X) -> cause 1, zero fetch bus command at S_DATA.
    s_denied_fetch = li_words(2, S_DATA) + [jalr(0, 2, 0)]
    res_fe = await run_core(
        dut,
        prog,
        extra_words=place_segments({M_HANDLER: trap_log_handler_words(), S_CODE: s_denied_fetch}),
        seed_memory=dict(seed),
    )
    res_fe.assert_completed()
    mlog = read_trap_log(res_fe, M_LOG)
    assert mlog["mcause"] == CAUSE_INSN_ACCESS
    assert mlog["mtval"] == S_DATA
    assert_no_bus_at(res_fe, {S_DATA}, "S denied fetch: ")

    # 4. Allowed S-mode RW at S_DATA succeeds AND dropping to U-mode via SRET
    #    using the exact same PMP entries ALSO allows RW at S_DATA — proving
    #    PMP confines S and U identically and does NOT isolate S from U.
    s_then_u = (
        li_words(2, S_DATA)
        + [
            i_type(0, 2, 3, 5, LOAD),          # S reads S_DATA
            addi(0x123, 0, 6),
            s_type(8, 6, 2, 3),                # S writes S_DATA+8 = 0x123
        ]
        + csr_write(CSR_SSTATUS, 0)            # SPP=0 -> drop to U
        + csr_write(CSR_SEPC, U_CODE)
        + [sret()]
    )
    u_also_rw = li_words(2, S_DATA) + [
        i_type(8, 2, 3, 7, LOAD),              # U reads S_DATA+8 (0x123) -> ALLOWED!
        addi(0x456, 0, 8),
        s_type(16, 8, 2, 3),                   # U writes S_DATA+16 = 0x456 -> ALLOWED!
        mailbox_store(),
    ]
    res_su = await run_core(
        dut,
        prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_CODE: s_then_u,
            U_CODE: u_also_rw,
        }),
        seed_memory=dict(seed),
    )
    res_su.assert_completed()
    assert res_su.reg(5) == 0x1234_5678_9ABC_DEF0
    assert res_su.reg(7) == 0x123
    assert res_su.memory.word(S_DATA + 8, 8) == 0x123
    assert res_su.memory.word(S_DATA + 16, 8) == 0x456
    assert read_trap_log(res_su, M_LOG)["handler_pc"] == 0
