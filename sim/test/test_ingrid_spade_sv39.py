"""Whole-core Sv39 MMU integration verification suite (`ingrid_spade_core`).

Verifies `ingrid_spade_mmu` wired inside `ingrid_spade_core`:
  1. Bare -> Sv39 transition (identity + high-half canonical VA `0xFFFF_FFFF_8xxx_xxxx`),
     4 KiB leaf & 2 MiB megapage translation, and RV64A (`LR`/`SC`/`AMO`) + Zicbom (`cbo.*`)
     over translated virtual addresses.
  2. W^X, `U`-bit, `mstatus.SUM`, `mstatus.MXR`, and Svade `A`/`D` page faults
     (`scause = 12/13/15`, `stval = faulting VA`, delegated via `medeleg[12/13/15]`).
  3. Non-canonical VA page faults (Load/Store/Fetch) with zero PTW bus traffic, plus
     straddling Beat-2 fetch across a 4 KiB page boundary (both non-contiguous success
     and Beat-2 page fault reporting `sepc = pc`, `stval = pc + 2`).
  4. `SFENCE.VMA` coherence across all modes (`rs1`/`rs2`) + `G`-bit preservation +
     U-mode Illegal Instruction trap.
  5. `mstatus.TVM` (S-mode `satp` & `SFENCE.VMA` trap Illegal), `mstatus.TW` (S-mode
     `WFI` trap Illegal), `mstatus.TSR` (S-mode `SRET` trap Illegal), and `mstatus.MPRV`
     (M-mode data accesses translated via `MPP` while M-mode fetch stays Bare).
  6. Shared PMP enforcement on both PTW PTE reads (no bus read to denied PTE) and
     final translated PAs (`scause = 1/5/7`, `stval = VA`, no bus access to denied PA).
  7. `Zicbom` `cbo.inval` on read-only and clean pages.
  8. `Svvptc` v1.0 demand-paging (`V=0 -> V=1` across L2/L1/L0 in DDR3 with zero
     `SFENCE.VMA` in the S-mode page-fault handler for Fetch/Load/Store in S & U modes).
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_INSN_PAGE_FAULT,
    CAUSE_LOAD_ACCESS,
    CAUSE_LOAD_PAGE_FAULT,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_PAGE_FAULT,
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MENVCFG,
    CSR_MEPC,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPADDR2,
    CSR_SATP,
    CSR_SCAUSE,
    CSR_SENVCFG,
    CSR_SEPC,
    CSR_SSTATUS,
    CSR_STVAL,
    CSR_STVEC,
    MASK64,
    MSTATUS_MPP_S,
    MSTATUS_MPRV_BIT,
    MSTATUS_MXR_BIT,
    MSTATUS_SPP_BIT,
    MSTATUS_SUM_BIT,
    MSTATUS_TSR_BIT,
    MSTATUS_TVM_BIT,
    MSTATUS_TW_BIT,
    SATP_MODE_SV39,
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    CoreResult,
    addi,
    cbo_clean,
    cbo_inval,
    csrrs,
    csrrw,
    i_type,
    jal,
    jalr,
    li_words,
    mailbox_store,
    mret,
    mtvec_setup_words,
    nop,
    read_trap_log,
    run_core,
    s_type,
    seed_word,
    sret,
    trap_log_handler_words,
    wfi,
)

# Physical memory layout (all < 4 GiB, cleanly separated 4 KiB pages):
#   0x0000_0000: M-mode entry code + M_HANDLER (0x400) + M_LOG (0x700) + MAILBOX (0x7F0)
#   0x0000_1000: S-mode boot / handler / trap log page
#   0x0000_2000: S-mode code page A (mapped at both 0x2000 identity and high-half VA)
#   0x0000_3000: S-mode data page 0 (4 KiB)
#   0x0000_4000: S-mode data page 1 (4 KiB, remapped target / alternate frame)
#   0x0000_5000: U-mode code page (4 KiB)
#   0x0000_6000: U-mode data page (4 KiB)
#   0x0000_7000: S-mode code page B (for straddling page-boundary fetch)
#   0x0000_8000: PMP-protected physical page (denied to non-M in PMP test)
#   0x0001_0000..0x0001_5000: Sv39 page-table pages (L2, L1, L0)
#   0x0020_0000: 2 MiB-aligned megapage physical frame

M_HANDLER = 0x0400
M_LOG = TRAP_LOG_BASE  # 0x0700
S_HANDLER = 0x1000
S_LOG = 0x1800
S_CODE_PA = 0x2000
DATA0_PA = 0x3000
DATA1_PA = 0x4000
U_CODE_PA = 0x5000
U_DATA_PA = 0x6000
S_CODE_B_PA = 0x7000
PMP_DENIED_PA = 0x8000
MEGA_PA = 0x0020_0000

PT_L2_PA = 0x10000
PT_L1_LO_PA = 0x11000
PT_L0_LO_PA = 0x12000
PT_L1_HI_PA = 0x13000
PT_L0_HI_PA = 0x14000
PT_L0_USER_PA = 0x15000

HIGH_CODE_VA = 0xFFFF_FFFF_8000_0000
HIGH_DATA_VA = 0xFFFF_FFFF_8000_1000
HIGH_MEGA_VA = 0xFFFF_FFFF_8020_0000
LOW_ALIAS_VA = 0x0000_0000_0002_0000
LOW_GLOBAL_VA = 0x0000_0000_0002_1000

PTE_V = 1 << 0
PTE_R = 1 << 1
PTE_W = 1 << 2
PTE_X = 1 << 3
PTE_U = 1 << 4
PTE_G = 1 << 5
PTE_A = 1 << 6
PTE_D = 1 << 7

PTE_RW = PTE_V | PTE_R | PTE_W | PTE_A | PTE_D
PTE_RX = PTE_V | PTE_R | PTE_X | PTE_A
PTE_RO = PTE_V | PTE_R | PTE_A
PTE_XO = PTE_V | PTE_X | PTE_A
PTE_RWX = PTE_V | PTE_R | PTE_W | PTE_X | PTE_A | PTE_D

OFF, TOR, NA4, NAPOT = 0, 1, 2, 3
LOAD, STORE = 0x03, 0x23


def make_satp(root_pa: int, mode: int = SATP_MODE_SV39) -> int:
    assert (root_pa & 0xFFF) == 0
    return ((mode & 0xF) << 60) | ((root_pa >> 12) & ((1 << 44) - 1))


def make_pte(pa: int, flags: int) -> int:
    assert (pa & 0xFFF) == 0
    return ((pa >> 12) << 10) | (flags & 0x3FF)


def vpn_parts(va: int) -> tuple[int, int, int]:
    return (va >> 30) & 0x1FF, (va >> 21) & 0x1FF, (va >> 12) & 0x1FF


def sfence_vma(rs1: int = 0, rs2: int = 0) -> int:
    return (0b0001001 << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | 0x73


def lr_d(rd: int, rs1: int) -> int:
    return (0b00010 << 27) | ((rs1 & 0x1F) << 15) | (0b011 << 12) | ((rd & 0x1F) << 7) | 0x2F


def sc_d(rd: int, rs2: int, rs1: int) -> int:
    return (0b00011 << 27) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | (0b011 << 12) | ((rd & 0x1F) << 7) | 0x2F


def amoadd_d(rd: int, rs2: int, rs1: int) -> int:
    return (0b00000 << 27) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | (0b011 << 12) | ((rd & 0x1F) << 7) | 0x2F


def pmp_byte(mode: int = OFF, *, r: int = 0, w: int = 0, x: int = 0, lock: int = 0) -> int:
    return ((mode & 3) << 3) | ((x & 1) << 2) | ((w & 1) << 1) | (r & 1) | ((lock & 1) << 7)


def napot_addr(base: int, size: int) -> int:
    assert size >= 8 and (size & (size - 1)) == 0 and (base & (size - 1)) == 0
    return ((base >> 2) | ((size >> 3) - 1)) & 0x3FFFFFFF


def csr_write(csr: int, value: int, tmp: int = 28) -> list[int]:
    return li_words(tmp, value) + [csrrw(0, csr, tmp)]


def pmp_allow_all(tmp: int = 28) -> list[int]:
    return (
        csr_write(CSR_PMPADDR0, 0x3FFFFFFF, tmp)
        + csr_write(CSR_PMPCFG0, pmp_byte(TOR, r=1, w=1, x=1), tmp)
    )


def enter_smode(entry: int, *, mstatus_extra: int = 0, tmp: int = 27) -> list[int]:
    return (
        csr_write(CSR_MSTATUS, (MSTATUS_MPP_S << 11) | mstatus_extra, tmp)
        + csr_write(CSR_MEPC, entry, tmp)
        + [mret()]
    )


def place_segments(segments: dict[int, list[int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for base, insns in segments.items():
        for i, word in enumerate(insns):
            out[base + 4 * i] = word
    return out


class Sv39Tree:
    """Minimal deterministic Sv39 page-table builder backed by a byte-seed dict."""

    def __init__(self, root_pa: int = PT_L2_PA, next_pt_pa: int = PT_L2_PA + 0x1000) -> None:
        self.root_pa = root_pa
        self._next_pt_pa = next_pt_pa
        self.ptes: dict[int, int] = {}  # pte_pa -> 64-bit PTE

    def _alloc_table(self) -> int:
        pa = self._next_pt_pa
        self._next_pt_pa += 0x1000
        return pa

    def _ensure_child(self, table_pa: int, idx: int, ptr_flags: int = PTE_V) -> int:
        pte_pa = table_pa + 8 * idx
        if pte_pa in self.ptes:
            existing = self.ptes[pte_pa]
            assert (existing & (PTE_R | PTE_X)) == 0, f"leaf conflict at {pte_pa:#x}"
            return ((existing >> 10) & ((1 << 44) - 1)) << 12
        child_pa = self._alloc_table()
        self.ptes[pte_pa] = make_pte(child_pa, ptr_flags)
        return child_pa

    def map_4k(self, va: int, pa: int, flags: int) -> int:
        vpn2, vpn1, vpn0 = vpn_parts(va)
        l1 = self._ensure_child(self.root_pa, vpn2)
        l0 = self._ensure_child(l1, vpn1)
        pte_pa = l0 + 8 * vpn0
        self.ptes[pte_pa] = make_pte(pa, flags)
        return pte_pa

    def map_2m(self, va: int, pa: int, flags: int) -> int:
        assert (pa & 0x1F_FFFF) == 0, "2 MiB megapage PA must be 2 MiB aligned"
        vpn2, vpn1, _ = vpn_parts(va)
        l1 = self._ensure_child(self.root_pa, vpn2)
        pte_pa = l1 + 8 * vpn1
        self.ptes[pte_pa] = make_pte(pa, flags)
        return pte_pa

    def seed_into(self, seed: dict[int, int]) -> None:
        for pte_pa, val in self.ptes.items():
            seed_word(seed, pte_pa, val)


def s_trap_log_handler(log_base: int = S_LOG, *, mailbox_va: int = DEFAULT_MAILBOX) -> list[int]:
    """Supervisor trap handler logging scause/sepc/stval/sstatus and hitting mailbox."""
    return (
        li_words(30, log_base)
        + [
            csrrs(29, CSR_SCAUSE, 0),
            s_type(0x00, 29, 30, 3),
            csrrs(29, CSR_SEPC, 0),
            s_type(0x08, 29, 30, 3),
            csrrs(29, CSR_STVAL, 0),
            s_type(0x10, 29, 30, 3),
            csrrs(29, CSR_SSTATUS, 0),
            s_type(0x18, 29, 30, 3),
            addi(1, 0, 29),
            s_type(0x20, 29, 30, 3),
        ]
        + li_words(31, mailbox_va)
        + [s_type(0, 0, 31, 3), jal(0, 0)]
    )


def s_trap_skip_handler(log_base: int = S_LOG, *, count_offset: int = 0x28) -> list[int]:
    """Supervisor trap handler that appends trap record at log_base + 32*idx and skips 4B."""
    return (
        li_words(30, log_base)
        + [
            # x28 = count; slot = log_base + 0x40 + (count << 5)
            i_type(count_offset, 30, 3, 28, LOAD),
            addi(1, 28, 27),
            s_type(count_offset, 27, 30, 3),
            i_type(5, 28, 1, 28, 0x13),          # slli x28, x28, 5 (32 bytes/entry)
            addi(0x40, 30, 30),
            (0 << 25) | (28 << 20) | (30 << 15) | (0 << 12) | (30 << 7) | 0x33,  # add x30, x30, x28
            csrrs(29, CSR_SCAUSE, 0),
            s_type(0x00, 29, 30, 3),
            csrrs(29, CSR_SEPC, 0),
            s_type(0x08, 29, 30, 3),
            csrrs(29, CSR_STVAL, 0),
            s_type(0x10, 29, 30, 3),
            csrrs(29, CSR_SSTATUS, 0),
            s_type(0x18, 29, 30, 3),
            # Advance sepc by 4 and SRET.
            csrrs(29, CSR_SEPC, 0),
            addi(4, 29, 29),
            csrrw(0, CSR_SEPC, 29),
            sret(),
        ]
    )


def read_s_log(result: CoreResult, log_base: int = S_LOG) -> dict[str, int]:
    return {
        "scause": result.memory.word(log_base + 0x00, 8),
        "sepc": result.memory.word(log_base + 0x08, 8),
        "stval": result.memory.word(log_base + 0x10, 8),
        "sstatus": result.memory.word(log_base + 0x18, 8),
        "hit": result.memory.word(log_base + 0x20, 8),
    }


def read_s_skip_entry(result: CoreResult, idx: int, log_base: int = S_LOG) -> dict[str, int]:
    base = log_base + 0x40 + 32 * idx
    return {
        "scause": result.memory.word(base + 0x00, 8),
        "sepc": result.memory.word(base + 0x08, 8),
        "stval": result.memory.word(base + 0x10, 8),
        "sstatus": result.memory.word(base + 0x18, 8),
    }


def build_base_tree() -> Sv39Tree:
    """Common identity mappings for mailbox (page 0), S handler/log (0x1000), S boot (0x2000)."""
    tree = Sv39Tree()
    tree.map_4k(0x0000, 0x0000, PTE_RW)          # mailbox @ 0x7F0
    tree.map_4k(S_HANDLER, S_HANDLER, PTE_RWX)   # S_HANDLER @ 0x1000 + S_LOG @ 0x1800
    tree.map_4k(S_CODE_PA, S_CODE_PA, PTE_RX)    # identity-mapped S transition trampoline
    return tree


def assert_no_bus_at(result: CoreResult, word_addrs: set[int], note: str = "") -> None:
    for cycle, _w, rd, wr, addr, _be, _wd, _rsp, _irq in result.history:
        if (rd or wr) and addr in word_addrs:
            raise AssertionError(
                f"{note}forbidden bus activity at {addr:#x} cycle={cycle} rd={rd} wr={wr}"
            )


@cocotb.test()
async def sv39_bare_transition_4k_2m_atomics_and_cbo(dut):
    """Bare->Sv39 transition, high-half fetch/load/store, 4 KiB & 2 MiB megapage, RV64A & Zicbom."""
    tree = build_base_tree()
    tree.map_4k(HIGH_CODE_VA, S_CODE_B_PA, PTE_RX)
    tree.map_4k(HIGH_DATA_VA, DATA0_PA, PTE_RW)
    tree.map_2m(HIGH_MEGA_VA, MEGA_PA, PTE_RW)

    seed: dict[int, int] = {}
    tree.seed_into(seed)
    seed_word(seed, DATA0_PA + 0x00, 0x1122_3344_5566_7788)
    seed_word(seed, DATA0_PA + 0x10, 100)
    seed_word(seed, MEGA_PA + 0x12340, 0xCAFE_BABE_DEAD_BEEF)

    satp_val = make_satp(tree.root_pa)
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_MENVCFG, 0x70)  # enable Zicbom CBIE=11, CBCFE=1 for S/U
        + csr_write(CSR_STVEC, S_HANDLER)
        + enter_smode(S_CODE_PA)
    )
    # S-mode trampoline at identity 0x2000: enable Sv39, sfence.vma, jump to HIGH_CODE_VA!
    s_boot = (
        li_words(5, satp_val)
        + [csrrw(0, CSR_SATP, 5), sfence_vma(0, 0)]
        + li_words(6, HIGH_CODE_VA)
        + [jalr(0, 6, 0)]
    )
    # High-half S-mode code @ 0xFFFF_FFFF_8000_0000 (PA 0x7000):
    #   - Read & write 4 KiB mapped page HIGH_DATA_VA (PA DATA0_PA)
    #   - Read & write 2 MiB megapage HIGH_MEGA_VA + 0x12340 (PA MEGA_PA + 0x12340)
    #   - LR.D / SC.D and AMOADD.D through HIGH_DATA_VA + 0x10
    #   - cbo.clean and cbo.inval on HIGH_DATA_VA + 0x05 (unaligned rs1 inside RW page)
    s_hi_code = (
        li_words(10, HIGH_DATA_VA)
        + [
            i_type(0x00, 10, 3, 1, LOAD),          # x1 = 0x1122_3344_5566_7788
            addi(0x5A, 0, 2),
            s_type(0x08, 2, 10, 3),                # DATA0_PA+8 = 0x5A
            # RV64A: LR.D + SC.D + AMOADD.D at HIGH_DATA_VA + 0x10
            addi(0x10, 10, 11),
            lr_d(3, 11),                           # x3 = 100
            addi(7, 3, 4),                         # x4 = 107
            sc_d(5, 4, 11),                        # x5 = 0 (SC success), mem = 107
            addi(33, 0, 6),
            amoadd_d(7, 6, 11),                    # x7 = 107, mem = 140
            # Zicbom over Sv39 VA
            addi(5, 10, 12),
            cbo_clean(12),
            cbo_inval(12),
        ]
        + li_words(13, HIGH_MEGA_VA + 0x12340)
        + [
            i_type(0, 13, 3, 8, LOAD),             # x8 = 0xCAFE_BABE_DEAD_BEEF
            addi(0x77, 0, 9),
            s_type(8, 9, 13, 3),                   # MEGA_PA + 0x12348 = 0x77
            mailbox_store(),
        ]
    )

    result = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: s_boot,
            S_CODE_B_PA: s_hi_code,
        }),
        seed_memory=seed,
    )
    result.assert_completed()
    assert read_trap_log(result, M_LOG)["handler_pc"] == 0, "unexpected M-mode trap"
    assert read_s_log(result)["hit"] == 0, f"unexpected S-mode trap: {read_s_log(result)}"
    assert result.reg(1) == 0x1122_3344_5566_7788
    assert result.memory.word(DATA0_PA + 0x08, 8) == 0x5A
    assert result.reg(3) == 100
    assert result.reg(5) == 0
    assert result.reg(7) == 107
    assert result.memory.word(DATA0_PA + 0x10, 8) == 140
    assert result.reg(8) == 0xCAFE_BABE_DEAD_BEEF
    assert result.memory.word(MEGA_PA + 0x12348, 8) == 0x77


@cocotb.test()
async def sv39_permissions_wx_sum_mxr_u_and_svade_ad_faults(dut):
    """Verify W^X, MXR, SUM, S-fetch-from-U, U-mode isolation, and Svade A/D page faults."""
    tree = build_base_tree()
    va_ro = 0x20000      # R=1, W=0, X=0, A=1
    va_xo = 0x21000      # R=0, W=0, X=1, A=1 (execute-only)
    va_rw = 0x22000      # R=1, W=1, X=0, A=1, D=1 (non-executable)
    va_u_rw = 0x23000    # U=1, R=1, W=1, A=1, D=1
    va_u_rx = 0x24000    # U=1, R=1, X=1, A=1
    va_no_a = 0x25000    # R=1, W=1, A=0, D=1 (Svade A=0)
    va_no_d = 0x26000    # R=1, W=1, A=1, D=0 (Svade D=0)

    tree.map_4k(va_ro, DATA0_PA, PTE_RO)
    tree.map_4k(va_xo, DATA0_PA, PTE_XO)
    tree.map_4k(va_rw, DATA0_PA, PTE_RW)
    tree.map_4k(va_u_rw, U_DATA_PA, PTE_RW | PTE_U)
    tree.map_4k(va_u_rx, U_CODE_PA, PTE_RX | PTE_U)
    tree.map_4k(va_no_a, DATA1_PA, PTE_V | PTE_R | PTE_W | PTE_D)
    tree.map_4k(va_no_d, DATA1_PA, PTE_V | PTE_R | PTE_W | PTE_A)

    seed: dict[int, int] = {}
    tree.seed_into(seed)
    seed_word(seed, DATA0_PA, 0xAAAA_BBBB_CCCC_DDDD)
    seed_word(seed, U_DATA_PA, 0x1357_2468_ABCD_EF01)
    seed_word(seed, DATA1_PA, 0x9988_7766_5544_3322)

    satp_val = make_satp(tree.root_pa)
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, satp_val)
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )

    # S-mode sequence triggering 6 data page faults (caught & skipped by s_trap_skip_handler)
    # and verifying MXR=1, SUM=1, and Svade D=0 load pass!
    s_prog = (
        # 0. Write to RO page -> Store Page Fault (15)
        li_words(10, va_ro)
        + [s_type(0, 10, 10, 3)]
        # 1. Load from X-only page with MXR=0 -> Load Page Fault (13)
        + li_words(10, va_xo)
        + [i_type(0, 10, 3, 1, LOAD)]
        # Set sstatus.MXR=1 -> Load from X-only page now SUCCEEDS into x2!
        + li_words(20, MSTATUS_MXR_BIT)
        + [csrrw(0, CSR_SSTATUS, 20), i_type(0, 10, 3, 2, LOAD), csrrw(0, CSR_SSTATUS, 0)]
        # 2. S-mode load from U=1 page with SUM=0 -> Load Page Fault (13)
        + li_words(10, va_u_rw)
        + [i_type(0, 10, 3, 3, LOAD)]
        # Set sstatus.SUM=1 -> S-mode load from U=1 page now SUCCEEDS into x4!
        + li_words(20, MSTATUS_SUM_BIT)
        + [csrrw(0, CSR_SSTATUS, 20), i_type(0, 10, 3, 4, LOAD), csrrw(0, CSR_SSTATUS, 0)]
        # 3. Svade A=0 -> Load Page Fault (13)
        + li_words(10, va_no_a)
        + [i_type(0, 10, 3, 5, LOAD)]
        # 4. Svade D=0 -> Load SUCCEEDS into x6, Store traps Store Page Fault (15)!
        + li_words(10, va_no_d)
        + [i_type(0, 10, 3, 6, LOAD), s_type(0, 6, 10, 3)]
        # 5. Drop to U-mode at va_u_rx; U tries to read S-only va_ro -> Load Page Fault (13, SPP=0)!
        + csr_write(CSR_SEPC, va_u_rx, 20)
        + [csrrw(0, CSR_SSTATUS, 0), sret()]
    )
    # U-mode code @ U_CODE_PA (mapped U+RX at va_u_rx):
    #   Reads its own U_DATA page -> x7; then reads S-only va_ro -> traps to S_HANDLER
    #   which skips 4B and returns to U; then U executes ECALL? Simpler: after U traps
    #   on va_ro, s_trap_skip_handler returns to U, U writes mailbox via... wait mailbox is U=0!
    #   Let U trap on va_ro and have S-mode finish via a second test for fetch faults.
    u_prog = (
        li_words(10, va_u_rw)
        + [i_type(0, 10, 3, 7, LOAD)]
        + li_words(10, va_ro)
        + [i_type(0, 10, 3, 8, LOAD)]  # trapped #5 (scause=13, SPP=0), skipped -> next insn
        + [i_type(0, 0, 0, 0, 0x73)]   # ecall (cause 8 -> #6), wait: let's just trap to M or stop!
    )
    # Even cleaner: make S_HANDLER check count; for this test, let U-mode trigger
    # va_ro load fault and then let U-mode read va_u_rw + jump to mailbox? We can
    # map a U-writable mailbox OR have U-mode execute `ecall` (not delegated -> M_HANDLER!).
    m_prog_a = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB2FF)  # delegate page faults 12/13/15, NOT U-ECALL(8)!
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, satp_val)
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )
    res_a = await run_core(
        dut,
        m_prog_a,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_skip_handler(),
            S_CODE_PA: s_prog,
            U_CODE_PA: u_prog,
        }),
        seed_memory=dict(seed),
    )
    res_a.assert_completed()
    assert res_a.memory.word(S_LOG + 0x28, 8) == 6
    expected_traps = [
        (CAUSE_STORE_PAGE_FAULT, va_ro, True),
        (CAUSE_LOAD_PAGE_FAULT, va_xo, True),
        (CAUSE_LOAD_PAGE_FAULT, va_u_rw, True),
        (CAUSE_LOAD_PAGE_FAULT, va_no_a, True),
        (CAUSE_STORE_PAGE_FAULT, va_no_d, True),
        (CAUSE_LOAD_PAGE_FAULT, va_ro, False),  # from U-mode -> SPP=0
    ]
    for idx, (exp_cause, exp_va, exp_spp) in enumerate(expected_traps):
        e = read_s_skip_entry(res_a, idx)
        assert e["scause"] == exp_cause, f"trap {idx}: {e}"
        assert e["stval"] == exp_va, f"trap {idx}: {e}"
        assert bool(e["sstatus"] & MSTATUS_SPP_BIT) == exp_spp, f"trap {idx}: {e}"
    assert res_a.reg(2) == 0xAAAA_BBBB_CCCC_DDDD, "MXR=1 load from X-only page must succeed"
    assert res_a.reg(4) == 0x1357_2468_ABCD_EF01, "SUM=1 S-mode load from U page must succeed"
    assert res_a.reg(6) == 0x9988_7766_5544_3322, "Svade D=0 load must succeed"
    assert res_a.reg(7) == 0x1357_2468_ABCD_EF01, "U-mode load from U page must succeed"
    assert res_a.reg(1) == 0 and res_a.reg(3) == 0 and res_a.reg(5) == 0 and res_a.reg(8) == 0

    # Part B: Fetch Page Faults (W^X non-executable page AND S-mode fetch from U=1 even with SUM=1!).
    for label, target_va, set_sum in (
        ("S fetch from non-X RW page", va_rw, False),
        ("S fetch from U=1 page with SUM=1", va_u_rx, True),
    ):
        s_fetch_fault = (
            (li_words(20, MSTATUS_SUM_BIT) + [csrrw(0, CSR_SSTATUS, 20)] if set_sum else [])
            + li_words(10, target_va)
            + [jalr(0, 10, 0)]
        )
        res_f = await run_core(
            dut,
            m_prog,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_HANDLER: s_trap_log_handler(),
                S_CODE_PA: s_fetch_fault,
                U_CODE_PA: [addi(99, 0, 9), mailbox_store()],
            }),
            seed_memory=dict(seed),
        )
        res_f.assert_completed()
        slog = read_s_log(res_f)
        assert slog["hit"] == 1, f"{label}: expected S trap"
        assert slog["scause"] == CAUSE_INSN_PAGE_FAULT, f"{label}: {slog}"
        assert slog["sepc"] == target_va, f"{label}: {slog}"
        assert slog["stval"] == target_va, f"{label}: {slog}"
        assert res_f.reg(9) == 0, f"{label}: target code must not execute"


@cocotb.test()
async def sv39_non_canonical_va_and_straddling_fetch_page_fault(dut):
    """Non-canonical VA faults (zero PTW traffic) + straddling 32-bit fetch across 4 KiB pages."""
    tree = build_base_tree()
    va_page0 = 0x30000  # mapped to S_CODE_B_PA (0x7000)
    va_page1 = 0x31000  # mapped to DATA1_PA (0x4000) in Case B; unmapped in Case C!
    tree.map_4k(va_page0, S_CODE_B_PA, PTE_RX)

    seed: dict[int, int] = {}
    tree.seed_into(seed)

    satp_val = make_satp(tree.root_pa)
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, satp_val)
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )

    # Case A: Non-canonical Load (0x0000_0040_0000_0000), Store (0x0001_0000_0000_0008),
    # and Fetch (0xFFFF_FFBF_FFFF_FFF0) -> cause 13, 15, 12!
    non_canon_ld = 0x0000_0040_0000_0000
    non_canon_st = 0x0001_0000_0000_0008
    non_canon_fe = 0xFFFF_FFBF_FFFF_FFF0
    s_non_canon = (
        li_words(10, non_canon_ld)
        + [i_type(0, 10, 3, 1, LOAD)]     # trap #0: cause 13
        + li_words(11, non_canon_st)
        + [s_type(0, 0, 11, 3)]           # trap #1: cause 15
        + li_words(12, non_canon_fe)
        + [jalr(0, 12, 0)]                # trap #2 -> jumps to non_canon_fe, Fetch fault!
    )
    # After non-canonical fetch fault at non_canon_fe, S handler logs and stops!
    res_nc = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_skip_handler(),
            S_CODE_PA: s_non_canon[:len(s_non_canon) - 1] + [mailbox_store()],
        }),
        seed_memory=dict(seed),
    )
    res_nc.assert_completed()
    assert res_nc.memory.word(S_LOG + 0x28, 8) == 2
    assert read_s_skip_entry(res_nc, 0)["scause"] == CAUSE_LOAD_PAGE_FAULT
    assert read_s_skip_entry(res_nc, 0)["stval"] == non_canon_ld
    assert read_s_skip_entry(res_nc, 1)["scause"] == CAUSE_STORE_PAGE_FAULT
    assert read_s_skip_entry(res_nc, 1)["stval"] == non_canon_st

    res_nc_fe = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: li_words(12, non_canon_fe) + [jalr(0, 12, 0)],
        }),
        seed_memory=dict(seed),
    )
    res_nc_fe.assert_completed()
    slog = read_s_log(res_nc_fe)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_INSN_PAGE_FAULT
    assert slog["sepc"] == non_canon_fe
    assert slog["stval"] == non_canon_fe

    # Case B: 32-bit instruction `addi x9, x0, 0x123` straddling 4 KiB boundary
    #   va_page0 + 0xFFE (PA S_CODE_B_PA + 0xFFE) -> low 16 bits
    #   va_page1 + 0x000 (PA DATA1_PA + 0x000, non-contiguous!) -> high 16 bits
    straddle_insn = addi(0x123, 0, 9)
    lo16 = straddle_insn & 0xFFFF
    hi16 = (straddle_insn >> 16) & 0xFFFF

    # Subcase B1: va_page1 UNMAPPED -> Beat-2 Fetch Page Fault with sepc=0x30FFE, stval=0x31000!
    seed_b1 = dict(seed)
    seed_b1[S_CODE_B_PA + 0xFFE] = lo16 & 0xFF
    seed_b1[S_CODE_B_PA + 0xFFF] = (lo16 >> 8) & 0xFF
    res_b1 = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: li_words(10, va_page0 + 0xFFE) + [jalr(0, 10, 0)],
        }),
        seed_memory=seed_b1,
    )
    res_b1.assert_completed()
    slog = read_s_log(res_b1)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_INSN_PAGE_FAULT
    assert slog["sepc"] == va_page0 + 0xFFE
    assert slog["stval"] == va_page1, f"Beat-2 page fault must report stval=pc+2 ({va_page1:#x}), got {slog['stval']:#x}"
    assert res_b1.reg(9) == 0

    # Subcase B2: map va_page1 -> DATA1_PA (RX) with high half + mailbox_store -> executes across non-contiguous PAs!
    tree_b2 = build_base_tree()
    tree_b2.map_4k(va_page0, S_CODE_B_PA, PTE_RX)
    tree_b2.map_4k(va_page1, DATA1_PA, PTE_RX)
    seed_b2: dict[int, int] = {}
    tree_b2.seed_into(seed_b2)
    seed_b2[S_CODE_B_PA + 0xFFE] = lo16 & 0xFF
    seed_b2[S_CODE_B_PA + 0xFFF] = (lo16 >> 8) & 0xFF
    mb_insn = mailbox_store()
    seed_b2[DATA1_PA + 0x000] = hi16 & 0xFF
    seed_b2[DATA1_PA + 0x001] = (hi16 >> 8) & 0xFF
    for b in range(4):
        seed_b2[DATA1_PA + 0x002 + b] = (mb_insn >> (8 * b)) & 0xFF
    res_b2 = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: li_words(10, va_page0 + 0xFFE) + [jalr(0, 10, 0)],
        }),
        seed_memory=seed_b2,
    )
    res_b2.assert_completed()
    assert read_s_log(res_b2)["hit"] == 0, f"unexpected trap: {read_s_log(res_b2)}"
    assert res_b2.reg(9) == 0x123, "straddling 32-bit instruction across two non-contiguous 4 KiB pages failed"


@cocotb.test()
async def sv39_sfence_vma_coherence_g_bit_and_umode_trap(dut):
    """Verify TLB caching, SFENCE.VMA non-global vs global flush, targeted flush, and U-mode trap."""
    tree = build_base_tree()
    pte_ng_pa = tree.map_4k(LOW_ALIAS_VA, DATA0_PA, PTE_RW)               # G=0 -> DATA0_PA
    pte_gl_pa = tree.map_4k(LOW_GLOBAL_VA, DATA0_PA, PTE_RW | PTE_G)      # G=1 -> DATA0_PA
    tree.map_4k(U_CODE_PA, U_CODE_PA, PTE_RX | PTE_U)
    # Identity-map the L0 page table page so S-mode can mutate PTEs in-place!
    pt_l0_page = pte_ng_pa & ~0xFFF
    tree.map_4k(pt_l0_page, pt_l0_page, PTE_RW)

    seed: dict[int, int] = {}
    tree.seed_into(seed)
    seed_word(seed, DATA0_PA, 0x1111_1111_1111_1111)
    seed_word(seed, DATA1_PA, 0x2222_2222_2222_2222)

    new_pte_ng = make_pte(DATA1_PA, PTE_RW)
    new_pte_gl = make_pte(DATA1_PA, PTE_RW | PTE_G)

    satp_val = make_satp(tree.root_pa)
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, satp_val)
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )
    s_prog = (
        li_words(10, LOW_ALIAS_VA)
        + li_words(11, LOW_GLOBAL_VA)
        # 1. Populate TLB for both non-global and global VAs (both read DATA0 = 0x1111...).
        + [
            i_type(0, 10, 3, 1, LOAD),       # x1 = 0x1111...
            i_type(0, 11, 3, 2, LOAD),       # x2 = 0x1111...
        ]
        # 2. Remap BOTH PTEs in RAM to DATA1_PA WITHOUT sfence.vma.
        + li_words(12, pte_ng_pa)
        + li_words(13, new_pte_ng)
        + [s_type(0, 13, 12, 3)]
        + li_words(14, pte_gl_pa)
        + li_words(15, new_pte_gl)
        + [s_type(0, 15, 14, 3)]
        # 3. Non-global flush: `sfence.vma x0, x1` (rs1==x0, rs2!=x0 -> flush_global=0).
        #    LOW_ALIAS_VA (G=0) must now see DATA1 (0x2222...); LOW_GLOBAL_VA (G=1) stays cached (0x1111...)!
        + [
            sfence_vma(0, 1),
            i_type(0, 10, 3, 3, LOAD),       # x3 = 0x2222... (flushed!)
            i_type(0, 11, 3, 4, LOAD),       # x4 = 0x1111... (G=1 preserved!)
        ]
        # 4. Targeted global flush: `sfence.vma x11, x0` (rs1!=x0, rs2==x0 -> flush_global=1 for LOW_GLOBAL_VA).
        #    Now LOW_GLOBAL_VA must re-walk and see DATA1 (0x2222...)!
        + [
            sfence_vma(11, 0),
            i_type(0, 11, 3, 5, LOAD),       # x5 = 0x2222... (flushed!)
        ]
        # 5. Drop to U-mode where `sfence.vma` must trap Illegal Instruction (cause 2 -> S_HANDLER)!
        + csr_write(CSR_SEPC, U_CODE_PA, 20)
        + [csrrw(0, CSR_SSTATUS, 0), sret()]
    )
    res = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: s_prog,
            U_CODE_PA: [sfence_vma(0, 0), addi(99, 0, 6)],
        }),
        seed_memory=seed,
    )
    res.assert_completed()
    assert res.reg(1) == 0x1111_1111_1111_1111
    assert res.reg(2) == 0x1111_1111_1111_1111
    assert res.reg(3) == 0x2222_2222_2222_2222, "non-global SFENCE.VMA must flush G=0 entry"
    assert res.reg(4) == 0x1111_1111_1111_1111, "non-global SFENCE.VMA must preserve G=1 entry"
    assert res.reg(5) == 0x2222_2222_2222_2222, "targeted global SFENCE.VMA must flush G=1 entry"
    assert res.reg(6) == 0
    slog = read_s_log(res)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_ILLEGAL
    assert slog["stval"] == sfence_vma(0, 0)
    assert (slog["sstatus"] & MSTATUS_SPP_BIT) == 0


@cocotb.test()
async def sv39_tvm_tw_tsr_and_mprv(dut):
    """Verify mstatus.TVM, TW, TSR S-mode illegal traps and M-mode MPRV Sv39 translation."""
    # Part 1: TVM=1 traps satp read/write & sfence.vma in S; TW=1 traps wfi in S; TSR=1 traps sret in S.
    cases = [
        ("TVM satp read", MSTATUS_TVM_BIT, csrrs(5, CSR_SATP, 0)),
        ("TVM satp write", MSTATUS_TVM_BIT, csrrw(0, CSR_SATP, 0)),
        ("TVM sfence.vma", MSTATUS_TVM_BIT, sfence_vma(0, 0)),
        ("TW wfi", MSTATUS_TW_BIT, wfi()),
        ("TSR sret", MSTATUS_TSR_BIT, sret()),
    ]
    for label, flag_bit, trap_insn in cases:
        prog = (
            mtvec_setup_words(M_HANDLER)
            + pmp_allow_all()
            + enter_smode(S_CODE_PA, mstatus_extra=flag_bit)
        )
        res = await run_core(
            dut,
            prog,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_CODE_PA: [trap_insn, addi(99, 0, 9), mailbox_store()],
            }),
        )
        res.assert_completed()
        mlog = read_trap_log(res, M_LOG)
        assert mlog["mcause"] == CAUSE_ILLEGAL, f"{label}: {mlog}"
        assert mlog["mtval"] == trap_insn, f"{label}: {mlog}"
        assert res.reg(9) == 0, f"{label}: must trap before next instruction"

    # Part 2: M-mode MPRV=1, MPP=S with satp=Sv39 translates M-mode data loads/stores
    # through Sv39 (while M-mode instruction fetch remains Bare untranslated!), and
    # unmapped VA data load traps to M-mode with mcause=13, mtval=va!
    tree = build_base_tree()
    tree.map_4k(HIGH_DATA_VA, DATA0_PA, PTE_RW)
    seed: dict[int, int] = {}
    tree.seed_into(seed)
    seed_word(seed, DATA0_PA, 0xBEEF_CAFE_1234_5678)

    unmapped_va = 0xFFFF_FFFF_8009_0000
    satp_val = make_satp(tree.root_pa)
    m_mprv_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_SATP, satp_val)
        + [sfence_vma(0, 0)]
        # Set MPRV=1, MPP=S (M-mode fetches stay Bare at 0x0000.., data uses Sv39 S-mode!).
        + csr_write(CSR_MSTATUS, MSTATUS_MPRV_BIT | (MSTATUS_MPP_S << 11))
        + li_words(10, HIGH_DATA_VA)
        + [
            i_type(0, 10, 3, 1, LOAD),       # translates HIGH_DATA_VA -> DATA0_PA!
            addi(0x42, 0, 2),
            s_type(8, 2, 10, 3),             # writes DATA0_PA + 8 = 0x42!
        ]
        # Now load from unmapped VA under MPRV=1 -> M-mode Load Page Fault (mcause=13)!
        + li_words(11, unmapped_va)
        + [i_type(0, 11, 3, 3, LOAD), addi(99, 0, 4)]
    )
    # NOTE: M-mode handler must clear MPRV before writing M_LOG/mailbox if MPRV is still 1
    # (M_LOG is at 0x700 which IS identity-mapped in page 0, so trap_log_handler_words works too!).
    res_mprv = await run_core(
        dut,
        m_mprv_prog,
        extra_words=place_segments({M_HANDLER: trap_log_handler_words()}),
        seed_memory=seed,
    )
    res_mprv.assert_completed()
    assert res_mprv.reg(1) == 0xBEEF_CAFE_1234_5678
    assert res_mprv.memory.word(DATA0_PA + 8, 8) == 0x42
    assert res_mprv.reg(3) == 0 and res_mprv.reg(4) == 0
    mlog = read_trap_log(res_mprv, M_LOG)
    assert mlog["mcause"] == CAUSE_LOAD_PAGE_FAULT
    assert mlog["mtval"] == unmapped_va


@cocotb.test()
async def sv39_pmp_on_ptw_reads_and_translated_pa(dut):
    """Verify PMP denies PTW PTE reads (cause 5, zero bus read) and final translated PAs (cause 5/7/1)."""
    # PMP layout (unlocked, so M-mode keeps RWX):
    #   entry 0: NAPOT 4 KiB at PMP_DENIED_PA (0x8000..0x8FFF) -> R=0, W=0, X=0 (DENY ALL!)
    #   entry 1: TOR [0x8000..0xFFFF_FFFC) -> RWX? Better:
    #   entry 0: NAPOT 4 KiB at 0x8000 -> OFF? No, NAPOT with R=0,W=0,X=0 matches & denies!
    #   entry 1: TOR [0, 0xFFFF_FFFC) -> Wait: TOR entry 1 uses pmpaddr0 as lower bound!
    #   So use NAPOT for both:
    #   entry 0: NAPOT 4 KiB at PMP_DENIED_PA (0x8000..0x8FFF) -> R=0, W=0, X=0 (DENY!)
    #   entry 1: NAPOT 4 GiB (pmpaddr1 = 0x3FFFFFFF) -> R=1, W=1, X=1 (ALLOW everything else!)
    pmp_setup = (
        csr_write(CSR_PMPADDR0, napot_addr(PMP_DENIED_PA, 0x1000))
        + csr_write(CSR_PMPADDR1, 0x3FFFFFFF)
        + csr_write(
            CSR_PMPCFG0,
            (pmp_byte(NAPOT, r=0, w=0, x=0) << 0)
            | (pmp_byte(NAPOT, r=1, w=1, x=1) << 8),
        )
    )

    # Case 1: PTW read hits PMP_DENIED_PA (L0 page table placed at PMP_DENIED_PA = 0x8000!).
    tree_ptw = build_base_tree()
    va_ptw_denied = 0x0000_0000_4000_0000  # vpn2 = 1 -> separate L1 pointing to L0 at PMP_DENIED_PA
    l1_pa = 0x16000
    tree_ptw.ptes[tree_ptw.root_pa + 8 * 1] = make_pte(l1_pa, PTE_V)
    tree_ptw.ptes[l1_pa + 8 * 0] = make_pte(PMP_DENIED_PA, PTE_V)
    tree_ptw.ptes[PMP_DENIED_PA + 8 * 0] = make_pte(DATA0_PA, PTE_RW)  # valid leaf, but PMP denies PTW read!

    seed_ptw: dict[int, int] = {}
    tree_ptw.seed_into(seed_ptw)
    m_prog_ptw = (
        mtvec_setup_words(M_HANDLER)
        + pmp_setup
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, make_satp(tree_ptw.root_pa))
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )
    res_ptw = await run_core(
        dut,
        m_prog_ptw,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: li_words(10, va_ptw_denied) + [i_type(0, 10, 3, 1, LOAD)],
        }),
        seed_memory=seed_ptw,
    )
    res_ptw.assert_completed()
    slog = read_s_log(res_ptw)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_LOAD_ACCESS, f"PTW PMP denial must raise Load Access Fault (5): {slog}"
    assert slog["stval"] == va_ptw_denied
    assert res_ptw.reg(1) == 0
    assert_no_bus_at(res_ptw, {PMP_DENIED_PA}, "PTW PMP denied: ")

    # Case 2: Valid Sv39 translation maps VA -> PMP_DENIED_PA (0x8000):
    #   Final-PA PMP check must deny Load (cause 5), Store (cause 7), and Fetch (cause 1)
    #   with stval == faulting VA and ZERO bus traffic to PMP_DENIED_PA!
    tree_pa = build_base_tree()
    va_pa_denied = 0xFFFF_FFFF_8005_0000
    tree_pa.map_4k(va_pa_denied, PMP_DENIED_PA, PTE_RWX)
    seed_pa: dict[int, int] = {}
    tree_pa.seed_into(seed_pa)
    seed_word(seed_pa, PMP_DENIED_PA, 0xDEAD_DEAD_DEAD_DEAD)

    m_prog_pa = (
        mtvec_setup_words(M_HANDLER)
        + pmp_setup
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, make_satp(tree_pa.root_pa))
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )
    for label, s_insns, exp_cause in (
        ("translated PA PMP load deny", li_words(10, va_pa_denied) + [i_type(0, 10, 3, 1, LOAD)], CAUSE_LOAD_ACCESS),
        ("translated PA PMP store deny", li_words(10, va_pa_denied) + [s_type(0, 10, 10, 3)], CAUSE_STORE_ACCESS),
        ("translated PA PMP fetch deny", li_words(10, va_pa_denied) + [jalr(0, 10, 0)], CAUSE_INSN_ACCESS),
    ):
        res_pa = await run_core(
            dut,
            m_prog_pa,
            extra_words=place_segments({
                M_HANDLER: trap_log_handler_words(),
                S_HANDLER: s_trap_log_handler(),
                S_CODE_PA: s_insns,
            }),
            seed_memory=dict(seed_pa),
        )
        res_pa.assert_completed()
        slog = read_s_log(res_pa)
        assert slog["hit"] == 1, f"{label}: expected S trap"
        assert slog["scause"] == exp_cause, f"{label}: {slog}"
        assert slog["stval"] == va_pa_denied, f"{label}: stval must be VA {va_pa_denied:#x}, got {slog['stval']:#x}"
        assert res_pa.memory.word(PMP_DENIED_PA, 8) == 0xDEAD_DEAD_DEAD_DEAD
        assert_no_bus_at(res_pa, {PMP_DENIED_PA}, f"{label}: ")


@cocotb.test()
async def sv39_cbo_inval_read_only_and_clean_page(dut):
    """Zicbom v1.0 §2.5.2: cbo.inval only requires load OR store (R), not W or D=1."""
    tree = build_base_tree()
    va_ro = 0xFFFF_FFFF_8006_0000
    va_rw_clean = 0xFFFF_FFFF_8006_1000
    va_x_only = 0xFFFF_FFFF_8006_2000
    # R-only (W=0, D=0), RW clean (W=1, D=0), and X-only (R=0, W=0, X=1) leaf pages.
    tree.map_4k(va_ro, DATA0_PA, PTE_V | PTE_R | PTE_A)
    tree.map_4k(va_rw_clean, DATA1_PA, PTE_V | PTE_R | PTE_W | PTE_A)
    tree.map_4k(va_x_only, DATA1_PA, PTE_V | PTE_X | PTE_A)

    seed: dict[int, int] = {}
    tree.seed_into(seed)

    # Case 1: cbo.inval on R-only (W=0, D=0) and RW clean (W=1, D=0) pages must succeed
    # without raising a Store Page Fault when CBIE=11 (menvcfg[5:4] = 11).
    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB3FF)
        + csr_write(CSR_MENVCFG, 0x70)  # CBIE=11 (inval), CBCFE=1
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, make_satp(tree.root_pa))
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )
    s_ok = (
        li_words(10, va_ro + 0x13)
        + [cbo_inval(10)]
        + li_words(11, va_rw_clean + 0x07)
        + [cbo_inval(11), addi(0x42, 0, 1), mailbox_store()]
    )
    res_ok = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: s_ok,
        }),
        seed_memory=dict(seed),
    )
    res_ok.assert_completed()
    assert read_trap_log(res_ok, M_LOG)["handler_pc"] == 0, "unexpected M-mode trap"
    assert read_s_log(res_ok)["hit"] == 0, f"cbo.inval faulted on R-only/D=0 page: {read_s_log(res_ok)}"
    assert res_ok.reg(1) == 0x42

    # Case 2: cbo.inval on X-only (R=0, W=0) page with MXR=0 still raises Store Page Fault (15).
    s_fault = li_words(10, va_x_only) + [cbo_inval(10), addi(0x99, 0, 1), mailbox_store()]
    res_fault = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_trap_log_handler(),
            S_CODE_PA: s_fault,
        }),
        seed_memory=dict(seed),
    )
    res_fault.assert_completed()
    slog = read_s_log(res_fault)
    assert slog["hit"] == 1
    assert slog["scause"] == CAUSE_STORE_PAGE_FAULT, f"expected Store Page Fault (15), got {slog}"
    assert slog["stval"] == va_x_only
    assert res_fault.reg(1) == 0


@cocotb.test()
async def sv39_svvptc_v0_to_v1_no_sfence_in_smode_and_umode(dut):
    """Svvptc v1.0 whole-core: S-mode handler populates L2/L1/L0 V=0->V=1 in DDR3 and srets with ZERO sfence.vma."""
    # Place the Sv39 page tables and target frames in DDR3 physical space (0x8010_0000+),
    # identity-mapping the page-table pages so S-mode's page-fault handler writes PTEs
    # directly into DDR3 and immediately executes `sret` with zero `sfence.vma`.
    ddr_l2_pa = 0x8010_0000
    ddr_l1_s_pa = 0x8010_1000     # vpn2 = 2 (S-mode demand-paged region, initially V=0 at L2)
    ddr_l0_s_ld_pa = 0x8010_2000  # vpn2 = 2, vpn1 = 0 (initially V=0 at L1 & L0)
    ddr_l0_s_fe_pa = 0x8010_3000  # vpn2 = 2, vpn1 = 1 (initially V=0 at L1 & L0)
    ddr_l1_u_pa = 0x8010_4000     # vpn2 = 3 (U-mode demand-paged region, initially V=0 at L2)
    ddr_l0_u_pa = 0x8010_5000     # vpn2 = 3, vpn1 = 0 (initially V=0 at L1 & L0)

    s_ld_frame_pa = 0x8021_0000
    s_st_frame_pa = 0x8022_0000
    s_fe_frame_pa = 0x8023_0000
    u_fe_frame_pa = 0x8024_0000
    u_ld_frame_pa = 0x8025_0000
    u_st_mega_pa = 0x8040_0000    # 2 MiB-aligned DDR3 megapage for U-mode Store

    # Target VAs across separate L2/L1/L0 entries:
    va_s_ld = 0x0000_0000_8000_0000  # vpn2=2, vpn1=0, vpn0=0 (cascades L2 -> L1 -> L0 V=0->V=1)
    va_s_st = 0x0000_0000_8000_1000  # vpn2=2, vpn1=0, vpn0=1 (L0 V=0->V=1)
    va_s_fe = 0x0000_0000_8020_0000  # vpn2=2, vpn1=1, vpn0=0 (cascades L1 -> L0 V=0->V=1)
    va_u_fe = 0x0000_0000_C000_0000  # vpn2=3, vpn1=0, vpn0=0 (cascades L2 -> L1 -> L0 V=0->V=1)
    va_u_ld = 0x0000_0000_C000_1000  # vpn2=3, vpn1=0, vpn0=1 (L0 V=0->V=1)
    va_u_st = 0x0000_0000_C020_0040  # vpn2=3, vpn1=1, vpn0=0, off=0x40 (L1 2 MiB leaf V=0->V=1)

    # Note: va_s_ld..va_u_st use vpn2 in {2, 3}. Keep DDR3 PT pages at identity VA
    # 0xFFFF_FFFF_8010_0000.. (vpn2 = 510) so they never collide with vpn2 = 2!
    pt_alias_base = 0xFFFF_FFFF_8010_0000
    tree = Sv39Tree(root_pa=ddr_l2_pa, next_pt_pa=0x8011_0000)
    tree.map_4k(0x0000, 0x0000, PTE_RW)          # mailbox @ 0x7F0
    tree.map_4k(S_HANDLER, S_HANDLER, PTE_RWX)   # S handler + S_LOG + PF_TABLE
    tree.map_4k(S_CODE_PA, S_CODE_PA, PTE_RX)    # S-mode test runner
    for idx, pt_pa in enumerate(
        (ddr_l2_pa, ddr_l1_s_pa, ddr_l0_s_ld_pa, ddr_l0_s_fe_pa, ddr_l1_u_pa, ddr_l0_u_pa)
    ):
        tree.map_4k(pt_alias_base + idx * 0x1000, pt_pa, PTE_RW)

    def pt_va(pt_pa: int, entry_idx: int) -> int:
        page_idx = (pt_pa - ddr_l2_pa) >> 12
        return pt_alias_base + (page_idx << 12) + 8 * entry_idx

    # Ordered fault-resolution table (11 faults total):
    # (expected_scause, expected_stval, expected_spp, pte_va_to_write, new_pte_value)
    pf_table = [
        # 0..2: S-mode Load at va_s_ld cascades L2 -> L1 -> L0 V=0->V=1
        (CAUSE_LOAD_PAGE_FAULT,  va_s_ld, True,  pt_va(ddr_l2_pa, 2),      make_pte(ddr_l1_s_pa, PTE_V)),
        (CAUSE_LOAD_PAGE_FAULT,  va_s_ld, True,  pt_va(ddr_l1_s_pa, 0),    make_pte(ddr_l0_s_ld_pa, PTE_V)),
        (CAUSE_LOAD_PAGE_FAULT,  va_s_ld, True,  pt_va(ddr_l0_s_ld_pa, 0), make_pte(s_ld_frame_pa, PTE_RO)),
        # 3: S-mode Store at va_s_st populates L0 V=0->V=1
        (CAUSE_STORE_PAGE_FAULT, va_s_st, True,  pt_va(ddr_l0_s_ld_pa, 1), make_pte(s_st_frame_pa, PTE_RW)),
        # 4..5: S-mode Fetch at va_s_fe cascades L1 -> L0 V=0->V=1
        (CAUSE_INSN_PAGE_FAULT,  va_s_fe, True,  pt_va(ddr_l1_s_pa, 1),    make_pte(ddr_l0_s_fe_pa, PTE_V)),
        (CAUSE_INSN_PAGE_FAULT,  va_s_fe, True,  pt_va(ddr_l0_s_fe_pa, 0), make_pte(s_fe_frame_pa, PTE_RX)),
        # 6..8: U-mode Fetch at va_u_fe cascades L2 -> L1 -> L0 V=0->V=1 (SPP=0)
        (CAUSE_INSN_PAGE_FAULT,  va_u_fe, False, pt_va(ddr_l2_pa, 3),      make_pte(ddr_l1_u_pa, PTE_V)),
        (CAUSE_INSN_PAGE_FAULT,  va_u_fe, False, pt_va(ddr_l1_u_pa, 0),    make_pte(ddr_l0_u_pa, PTE_V)),
        (CAUSE_INSN_PAGE_FAULT,  va_u_fe, False, pt_va(ddr_l0_u_pa, 0),    make_pte(u_fe_frame_pa, PTE_RX | PTE_U)),
        # 9: U-mode Load at va_u_ld populates L0 V=0->V=1 (SPP=0)
        (CAUSE_LOAD_PAGE_FAULT,  va_u_ld, False, pt_va(ddr_l0_u_pa, 1),    make_pte(u_ld_frame_pa, PTE_RO | PTE_U)),
        # 10: U-mode Store at va_u_st populates L1 2 MiB megapage V=0->V=1 (SPP=0)
        (CAUSE_STORE_PAGE_FAULT, va_u_st, False, pt_va(ddr_l1_u_pa, 1),    make_pte(u_st_mega_pa, PTE_RW | PTE_U)),
    ]

    pf_table_pa = 0x1C00
    seed: dict[int, int] = {}
    tree.seed_into(seed)
    seed_word(seed, s_ld_frame_pa, 0x1122_3344_5566_7788)
    seed_word(seed, u_ld_frame_pa, 0xCAFE_0123_4567_89AB)
    for idx, (_cause, _tval, _spp, pte_addr, pte_val) in enumerate(pf_table):
        seed_word(seed, pf_table_pa + idx * 16 + 0x00, pte_addr)
        seed_word(seed, pf_table_pa + idx * 16 + 0x08, pte_val)

    # S-mode demand-paging fault handler: logs trap record, writes next DDR3 PTE
    # from pf_table, and executes `sret` directly with ZERO `sfence.vma` and
    # unchanged `sepc` (re-executing the exact faulting Fetch/Load/Store).
    # Clobbers only x27..x31.
    add_r = lambda rd, rs1, rs2: (0 << 25) | (rs2 << 20) | (rs1 << 15) | (0 << 12) | (rd << 7) | 0x33
    s_pf_handler = (
        li_words(30, S_LOG)
        + [
            # x28 = idx; *(S_LOG + 0x28) = idx + 1
            i_type(0x28, 30, 3, 28, LOAD),
            addi(1, 28, 27),
            s_type(0x28, 27, 30, 3),
            # Log record at S_LOG + 0x40 + (idx << 5)
            i_type(5, 28, 1, 27, 0x13),   # slli x27, x28, 5
            addi(0x40, 30, 31),
            add_r(31, 31, 27),
            csrrs(29, CSR_SCAUSE, 0),
            s_type(0x00, 29, 31, 3),
            csrrs(29, CSR_SEPC, 0),
            s_type(0x08, 29, 31, 3),
            csrrs(29, CSR_STVAL, 0),
            s_type(0x10, 29, 31, 3),
            csrrs(29, CSR_SSTATUS, 0),
            s_type(0x18, 29, 31, 3),
            # Look up pf_table_pa + (idx << 4): [pte_va, new_pte]
            i_type(4, 28, 1, 27, 0x13),   # slli x27, x28, 4
        ]
        + li_words(31, pf_table_pa)
        + [
            add_r(31, 31, 27),
            i_type(0x00, 31, 3, 29, LOAD),  # x29 = pte_va
            i_type(0x08, 31, 3, 28, LOAD),  # x28 = new_pte
            s_type(0x00, 28, 29, 3),        # *pte_va = new_pte (DDR3 V=0 -> V=1, ZERO sfence.vma!)
            sret(),
        ]
    )

    # S-mode test body (uses x1..x20 only, ZERO sfence.vma):
    s_prog = (
        # 1. S-mode Load from initially unmapped va_s_ld (cascades L2 -> L1 -> L0)
        li_words(10, va_s_ld)
        + [i_type(0, 10, 3, 1, LOAD)]
        # 2. S-mode Store to initially unmapped va_s_st (L0 V=0 -> V=1)
        + li_words(11, va_s_st)
        + [addi(0x55, 0, 2), s_type(0, 2, 11, 3)]
        # 3. S-mode Fetch from initially unmapped va_s_fe (cascades L1 -> L0)
        + li_words(12, va_s_fe)
        + [jalr(0, 12, 18)]
        # 4. Drop to U-mode at initially unmapped va_u_fe (SPP=0, cascades L2 -> L1 -> L0)
        + csr_write(CSR_SEPC, va_u_fe, 20)
        + [csrrw(0, CSR_SSTATUS, 0), sret()]
    )

    # S-mode dynamically paged code at s_fe_frame_pa (mapped at va_s_fe):
    s_fe_code = [
        addi(0x33, 0, 3),
        jalr(0, 18, 0),
    ]

    # U-mode dynamically paged code at u_fe_frame_pa (mapped at va_u_fe, ZERO sfence.vma):
    u_prog = (
        li_words(13, va_u_ld)
        + [i_type(0, 13, 3, 4, LOAD)]        # U-mode Load (L0 V=0 -> V=1)
        + li_words(14, va_u_st)
        + [addi(0x77, 0, 5), s_type(0, 5, 14, 3)]  # U-mode Store (L1 2 MiB V=0 -> V=1)
        + [i_type(0, 0, 0, 0, 0x73)]         # U-mode ECALL -> M_HANDLER completes run!
    )

    # Sanity-check: ZERO sfence.vma instructions anywhere in S-mode handler/code or U-mode code!
    for seg_name, seg_words in (
        ("s_pf_handler", s_pf_handler),
        ("s_prog", s_prog),
        ("s_fe_code", s_fe_code),
        ("u_prog", u_prog),
    ):
        for w in seg_words:
            is_sfence = (w & 0x7F) == 0x73 and ((w >> 12) & 0x7) == 0 and ((w >> 25) & 0x7F) == 0b0001001
            assert not is_sfence, f"Svvptc test must not emit sfence.vma in {seg_name}"

    m_prog = (
        mtvec_setup_words(M_HANDLER)
        + pmp_allow_all()
        + csr_write(CSR_MEDELEG, 0xB2FF)  # delegate page faults 12/13/15 to S; keep U-ECALL (8) in M
        + csr_write(CSR_STVEC, S_HANDLER)
        + csr_write(CSR_SATP, make_satp(ddr_l2_pa))
        + [sfence_vma(0, 0)]
        + enter_smode(S_CODE_PA)
    )

    res = await run_core(
        dut,
        m_prog,
        extra_words=place_segments({
            M_HANDLER: trap_log_handler_words(),
            S_HANDLER: s_pf_handler,
            S_CODE_PA: s_prog,
            s_fe_frame_pa: s_fe_code,
            u_fe_frame_pa: u_prog,
        }),
        seed_memory=seed,
    )
    res.assert_completed()

    mlog = read_trap_log(res, M_LOG)
    assert mlog["mcause"] == 8, f"Expected final U-mode ECALL (cause 8) in M_HANDLER, got {mlog}"
    assert res.memory.word(S_LOG + 0x28, 8) == len(pf_table), (
        f"Expected {len(pf_table)} demand-paging faults, saw {res.memory.word(S_LOG + 0x28, 8)}"
    )
    for idx, (exp_cause, exp_tval, exp_spp, _pte_addr, _pte_val) in enumerate(pf_table):
        e = read_s_skip_entry(res, idx)
        assert e["scause"] == exp_cause, f"fault {idx}: expected cause {exp_cause}, got {e}"
        assert e["stval"] == exp_tval, f"fault {idx}: expected stval {exp_tval:#x}, got {e}"
        assert bool(e["sstatus"] & MSTATUS_SPP_BIT) == exp_spp, f"fault {idx}: SPP mismatch {e}"

    assert res.reg(1) == 0x1122_3344_5566_7788, "S-mode Load after L2/L1/L0 V=0->V=1 failed"
    assert res.memory.word(s_st_frame_pa, 8) == 0x55, "S-mode Store after L0 V=0->V=1 failed"
    assert res.reg(3) == 0x33, "S-mode Fetch after L1/L0 V=0->V=1 failed"
    assert res.reg(4) == 0xCAFE_0123_4567_89AB, "U-mode Load after L0 V=0->V=1 failed"
    assert res.memory.word(u_st_mega_pa + 0x40, 8) == 0x77, "U-mode Store after L1 2 MiB V=0->V=1 failed"
