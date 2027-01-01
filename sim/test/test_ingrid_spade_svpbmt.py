"""End-to-end RISC-V Svpbmt v1.0 integration verification (`ingrid_boot_slice_sim`).

DUT: ``ingrid_boot_slice_sim`` (real ``ingrid_spade_core`` + ``ingrid_spade_mmu``
+ ``ingrid_cache_l1_v0`` + ``ingrid_spade_core_wrapper`` + ``ingrid_cache_ctrl``
+ ``ingrid_bringup`` + ``ingrid_mailbox``/UART/CLINT + 32 KiB BRAM + 64 MiB DDR3).

Verifies full-stack Svpbmt v1.0 hardware behavior:
  1. ``menvcfg.PBMTE == 0`` rejects Sv39 leaf PTEs with ``PBMT != 0`` (PageFault
     causes 13/15 delegated to S-mode) while allowing ``PBMT == 00 (PMA)``.
  2. ``menvcfg.PBMTE == 1`` accepts ``00 (PMA)``, ``01 (NC)``, and ``10 (IO)`` on
     leaf PTEs (both low and high-half canonical VAs) while raising PageFault on
     reserved ``PBMT == 11`` and on non-leaf PTEs with nonzero ``PBMT``.
  3. True hardware L1 bypass: ``PMA`` alias hits L1 (seeing stale cached data
     after external HPS DDR mutation), while ``NC`` and ``IO`` aliases to the
     same physical DDR3 frame bypass L1 and observe the fresh DDR3 mutation
     without clobbering L1; cold ``NC`` reads never allocate into L1; ``NC``
     writes keep cached ``PMA`` aliases coherent; ``NC`` instruction fetch and
     Zicboz ``cbo.zero`` over an ``NC`` page complete cleanly.
  4. True hardware strong ordering for ``PBMT == IO`` across Cyclone V SDRAM
     banks (modeled with inter-bank write reordering):
       - ``PMA`` write (Bank 6) -> ``IO`` write (Bank 5) auto-drains Bank 6 BEFORE
         the ``IO`` write reaches DDR (zero ``FENCE`` in software);
       - ``IO`` write (Bank 6) -> ``IO`` read (Bank 5) auto-drains Bank 6 BEFORE
         the ``IO`` read reaches DDR;
       - ``PMA`` write (Bank 6) -> ``IO`` low-bus read (CLINT ``MTIME``) auto-drains
         Bank 6 BEFORE the low-bus read completes;
       - ``PMA`` write (Bank 6) -> ``NC`` write (Bank 5) does NOT drain Bank 6
         (zero barrier overhead on weakly-ordered ``NC``).
"""

from __future__ import annotations

import struct

import cocotb
from cocotb.triggers import RisingEdge

from sim.ref.reference import (
    CAUSE_LOAD_PAGE_FAULT,
    CAUSE_STORE_PAGE_FAULT,
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MENVCFG,
    CSR_MEPC,
    CSR_MSTATUS,
    CSR_MTVEC,
    CSR_PMPADDR0,
    CSR_PMPCFG0,
    CSR_SATP,
    CSR_SCAUSE,
    CSR_SEPC,
    CSR_STVAL,
    CSR_STVEC,
    MENVCFG_PBMTE_BIT,
    MSTATUS_MPP_S,
    SATP_MODE_SV39,
)
from sim.test.spade_core_harness import (
    add,
    addi,
    b_type,
    cbo_zero,
    csrrs,
    csrrw,
    ecall,
    fence,
    i_type,
    jal,
    jalr,
    li_words,
    mret,
    nop,
    s_type,
    slli,
    sret,
    wfi,
)
from sim.test.test_ingrid_boot_slice import (
    BootSliceBench,
    CACHE_CTRL,
    CACHE_CTRL_REGS,
    CLINT_BASE,
    CLINT_REGS,
    DDR_CORE_BASE,
    DDR_F2SDRAM_WORD_BASE,
    PAYLOAD_BASE,
    RESULT,
    RESULT_ACCEPTED,
)

PBMT_PMA = 0
PBMT_NC = 1
PBMT_IO = 2
PBMT_RESERVED = 3

PTE_V = 1 << 0
PTE_R = 1 << 1
PTE_W = 1 << 2
PTE_X = 1 << 3
PTE_A = 1 << 6
PTE_D = 1 << 7

PTE_RW = PTE_V | PTE_R | PTE_W | PTE_A | PTE_D
PTE_RX = PTE_V | PTE_R | PTE_X | PTE_A
PTE_RWX = PTE_V | PTE_R | PTE_W | PTE_X | PTE_A | PTE_D

ST_ERR_UNMAPPED = 1 << CACHE_CTRL["bitfields"]["STATUS"]["ERR_UNMAPPED"]
ST_ERR_PROTOCOL = 1 << CACHE_CTRL["bitfields"]["STATUS"]["ERR_PROTOCOL"]

LOAD_OP = 0x03


def _ld(offset: int, rs1: int, rd: int) -> int:
    return i_type(offset, rs1, 3, rd, LOAD_OP)


def _sd(offset: int, rs2: int, rs1: int) -> int:
    return s_type(offset, rs2, rs1, 3)


def _sfence_vma(rs1: int = 0, rs2: int = 0) -> int:
    return (0b0001001 << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | 0x73


def _csr_write(csr: int, value: int, tmp: int = 28) -> list[int]:
    return li_words(tmp, value) + [csrrw(0, csr, tmp)]


def _pack(words: list[int]) -> bytes:
    return b"".join(struct.pack("<I", w & 0xFFFF_FFFF) for w in words)


def _make_satp(root_pa: int) -> int:
    assert (root_pa & 0xFFF) == 0
    return (SATP_MODE_SV39 << 60) | ((root_pa >> 12) & ((1 << 44) - 1))


def _make_pte(pa: int, flags: int, *, pbmt: int = PBMT_PMA) -> int:
    assert (pa & 0xFFF) == 0
    return ((pbmt & 0x3) << 61) | ((pa >> 12) << 10) | (flags & 0x3FF)


def _vpn_parts(va: int) -> tuple[int, int, int]:
    return (va >> 30) & 0x1FF, (va >> 21) & 0x1FF, (va >> 12) & 0x1FF


class DdrSv39Tree:
    """Sv39 page-table builder seeded directly into DDR3 (`bench.ddr`)."""

    def __init__(self, root_pa: int) -> None:
        self.root_pa = root_pa
        self._next_pt_pa = root_pa + 0x1000
        self.ptes: dict[int, int] = {}

    def _alloc_table(self) -> int:
        pa = self._next_pt_pa
        self._next_pt_pa += 0x1000
        return pa

    def _ensure_child(self, table_pa: int, idx: int, *, pbmt: int = PBMT_PMA) -> int:
        pte_pa = table_pa + 8 * idx
        if pte_pa in self.ptes:
            existing = self.ptes[pte_pa]
            return ((existing >> 10) & ((1 << 44) - 1)) << 12
        child_pa = self._alloc_table()
        self.ptes[pte_pa] = _make_pte(child_pa, PTE_V, pbmt=pbmt)
        return child_pa

    def map_4k(
        self,
        va: int,
        pa: int,
        flags: int,
        *,
        pbmt: int = PBMT_PMA,
        l1_pbmt: int = PBMT_PMA,
    ) -> None:
        vpn2, vpn1, vpn0 = _vpn_parts(va)
        l1 = self._ensure_child(self.root_pa, vpn2)
        l0 = self._ensure_child(l1, vpn1, pbmt=l1_pbmt)
        self.ptes[l0 + 8 * vpn0] = _make_pte(pa, flags, pbmt=pbmt)

    def write_into_ddr(self, ddr) -> None:
        for pte_pa, pte_val in self.ptes.items():
            ddr.write_word(pte_pa, pte_val)


async def _wait_bram_u64(bench: BootSliceBench, addr: int, expected: int, *, max_cycles: int = 80_000) -> None:
    for _ in range(max_cycles):
        if bench.responder.mem.read_word64(addr) == expected:
            return
        await RisingEdge(bench.dut.clk50)
    got = bench.responder.mem.read_word64(addr)
    raise AssertionError(f"Timed out waiting for BRAM[{addr:#x}] == {expected:#x}, got {got:#x}")


@cocotb.test()
async def test_svpbmt_pma_nc_io_l1_bypass_and_reserved_faults(dut):
    """End-to-end Sv39 S-mode PMA vs NC vs IO L1 bypass, write coherence, NC fetch, cbo.zero, and faults."""
    bench = BootSliceBench(dut, clk40_offset_ns=3)

    # Physical frames in 64 MiB DDR3.
    # Place data_pa at 0x8002_2000 and access offset +0x400 (L1 set 288) so the
    # tested cache line never aliases with PAYLOAD_BASE code (sets 0..127) or
    # Sv39 PTE offsets (+0x000..+0x100, +0xFF0..+0xFF8) in the 16 KiB direct-mapped L1.
    pt_root_pa = DDR_CORE_BASE + 0x10000
    data_pa = DDR_CORE_BASE + 0x22000       # aliased as PMA, NC, IO, and reserved 11
    data_off = 0x400                        # L1 set 288 (disjoint from code & PTEs)
    cold_nc_pa = DDR_CORE_BASE + 0x23000    # never touched via PMA until after NC reads
    nc_code_pa = DDR_CORE_BASE + 0x24000    # executable NC code page
    cboz_nc_pa = DDR_CORE_BASE + 0x25000    # NC page cleared via Zicboz cbo.zero

    # Virtual addresses (canonical Sv39).
    va_pma = 0x0000_0000_4000_0000
    va_nc = 0x0000_0000_4000_1000
    va_io = 0x0000_0000_4000_2000
    va_cold_nc = 0x0000_0000_4000_3000
    va_cold_pma = 0x0000_0000_4000_4000
    va_rsvd11 = 0x0000_0000_4000_5000
    va_nc_code = 0x0000_0000_4000_6000
    va_cboz_nc = 0x0000_0000_4000_7000
    va_nonleaf_pbmt = 0x0000_0000_4020_0000  # L1 pointer has PBMT=01 -> MUST PageFault!
    va_hi_nc = 0xFFFF_FFFF_8000_0000         # high-half canonical NC alias to data_pa

    # BRAM telemetry & sync addresses (inside 0x4000..0x4FFF page).
    sync_core_ready = 0x0000_4300
    sync_hps_go = 0x0000_4308
    telem_base = 0x0000_4100
    s_trap_count_addr = 0x0000_4400
    s_trap_log_base = 0x0000_4440  # 16 bytes/entry: (scause, stval)

    # Code layout inside PAYLOAD_BASE page (4 KiB):
    m_handler_pc = PAYLOAD_BASE + 0xA00
    s_handler_pc = PAYLOAD_BASE + 0xB00
    s_entry_pc = PAYLOAD_BASE + 0x200

    tree = DdrSv39Tree(pt_root_pa)
    tree.map_4k(0x0000_4000, 0x0000_4000, PTE_RW, pbmt=PBMT_PMA)
    tree.map_4k(PAYLOAD_BASE, PAYLOAD_BASE, PTE_RWX, pbmt=PBMT_PMA)
    tree.map_4k(va_pma, data_pa, PTE_RW, pbmt=PBMT_PMA)
    tree.map_4k(va_nc, data_pa, PTE_RW, pbmt=PBMT_NC)
    tree.map_4k(va_io, data_pa, PTE_RW, pbmt=PBMT_IO)
    tree.map_4k(va_cold_nc, cold_nc_pa, PTE_RW, pbmt=PBMT_NC)
    tree.map_4k(va_cold_pma, cold_nc_pa, PTE_RW, pbmt=PBMT_PMA)
    tree.map_4k(va_rsvd11, data_pa, PTE_RW, pbmt=PBMT_RESERVED)
    tree.map_4k(va_nc_code, nc_code_pa, PTE_RX, pbmt=PBMT_NC)
    tree.map_4k(va_cboz_nc, cboz_nc_pa, PTE_RW, pbmt=PBMT_NC)
    tree.map_4k(va_nonleaf_pbmt, data_pa, PTE_RW, pbmt=PBMT_PMA, l1_pbmt=PBMT_NC)
    tree.map_4k(va_hi_nc, data_pa, PTE_RW, pbmt=PBMT_NC)

    def _sync_with_hps(phase: int) -> list[int]:
        out: list[int] = []
        out.extend(li_words(28, sync_core_ready))
        out.append(addi(phase, 0, 27))
        out.append(_sd(0, 27, 28))
        out.extend(li_words(28, sync_hps_go))
        out.append(_ld(0, 28, 26))
        out.append(b_type(-4, 27, 26, 1))  # bne x26, x27, -4
        return out

    # M-mode entry at PAYLOAD_BASE:
    #   - Configure PMP allow-all, mtvec, stvec, medeleg=0xB3FF (delegates 12/13/15, NOT 9 S-ECALL!)
    #   - menvcfg = 0x80 (CBZE=1, PBMTE=0!)
    #   - satp = Sv39(pt_root_pa) + sfence.vma
    #   - MRET to S-mode at s_entry_pc
    insns: list[int] = []
    insns.extend(_csr_write(CSR_PMPADDR0, 0x3FFF_FFFF))
    insns.extend(_csr_write(CSR_PMPCFG0, 0x0F))  # TOR RWX
    insns.extend(_csr_write(CSR_MTVEC, m_handler_pc))
    insns.extend(_csr_write(CSR_STVEC, s_handler_pc))
    insns.extend(_csr_write(CSR_MEDELEG, 0xB3FF ^ (1 << 9)))  # S-ECALL (9) stays in M-mode!
    insns.extend(_csr_write(CSR_MENVCFG, 0x80))  # CBZE=1, PBMTE=0
    insns.extend(_csr_write(CSR_SATP, _make_satp(pt_root_pa)))
    insns.append(_sfence_vma())
    insns.extend(_csr_write(CSR_MSTATUS, MSTATUS_MPP_S << 11))
    insns.extend(_csr_write(CSR_MEPC, s_entry_pc))
    insns.append(mret())
    assert len(insns) * 4 <= 0x200

    # Pad to s_entry_pc (0x200)
    while len(insns) * 4 < 0x200:
        insns.append(nop())

    # S-mode test sequence:
    # Phase 1 (menvcfg.PBMTE == 0):
    #   - LD va_pma+data_off -> succeeds, warms data_pa+data_off in L1 (0x1111_2222_3333_4444) -> telem+0x00
    #   - LD va_nc -> PageFault (13, va_nc)
    #   - LD va_io -> PageFault (13, va_io)
    #   - SD va_rsvd11 -> PageFault (15, va_rsvd11)
    insns.extend(li_words(10, telem_base))
    insns.extend(li_words(5, va_pma + data_off))
    insns.append(_ld(0, 5, 11))
    insns.append(_sd(0x00, 11, 10))
    insns.extend(li_words(6, va_nc))
    insns.append(_ld(0, 6, 12))          # Trap 0: Load PageFault (13), stval=va_nc
    insns.extend(li_words(7, va_io))
    insns.append(_ld(0, 7, 13))          # Trap 1: Load PageFault (13), stval=va_io
    insns.extend(li_words(8, va_rsvd11))
    insns.append(_sd(0, 11, 8))          # Trap 2: Store PageFault (15), stval=va_rsvd11

    # Phase 2: Request M-mode to enable menvcfg.PBMTE = 1 via S-ECALL, then SFENCE.VMA!
    insns.extend(li_words(17, MENVCFG_PBMTE_BIT | 0x80))
    insns.append(ecall())
    insns.append(_sfence_vma())

    # Sync 1: HPS mutates backing DDR data_pa+data_off from 0x1111_2222_3333_4444 -> 0xAAAA_BBBB_CCCC_DDDD behind L1!
    insns.extend(_sync_with_hps(1))

    # Reload VA_PMA (hits L1 -> OLD 0x1111...), VA_NC (bypasses L1 -> NEW 0xAAAA...),
    # VA_IO (bypasses L1 -> NEW 0xAAAA...), VA_HI_NC (high-half bypass -> NEW 0xAAAA...),
    # VA_PMA again (STILL hits L1 -> OLD 0x1111...).
    insns.extend(li_words(10, telem_base))
    insns.extend(li_words(5, va_pma + data_off))
    insns.extend(li_words(6, va_nc + data_off))
    insns.extend(li_words(7, va_io + data_off))
    insns.extend(li_words(9, va_hi_nc + data_off))
    insns.append(_ld(0, 5, 11))          # telem+0x08: PMA hit (OLD 0x1111...)
    insns.append(_sd(0x08, 11, 10))
    insns.append(_ld(0, 6, 12))          # telem+0x10: NC bypass (NEW 0xAAAA...)
    insns.append(_sd(0x10, 12, 10))
    insns.append(_ld(0, 7, 13))          # telem+0x18: IO bypass (NEW 0xAAAA...)
    insns.append(_sd(0x18, 13, 10))
    insns.append(_ld(0, 9, 14))          # telem+0x20: High-half NC bypass (NEW 0xAAAA...)
    insns.append(_sd(0x20, 14, 10))
    insns.append(_ld(0, 5, 15))          # telem+0x28: PMA still hits L1 (OLD 0x1111...)
    insns.append(_sd(0x28, 15, 10))

    # Write-through coherence via VA_NC -> both VA_PMA (L1 hit) and VA_NC (DDR) see 0x5555_6666_7777_8888!
    insns.extend(li_words(16, 0x5555_6666_7777_8888))
    insns.append(_sd(0, 16, 6))
    insns.append(_ld(0, 5, 11))          # telem+0x30: PMA sees coherent NC write!
    insns.append(_sd(0x30, 11, 10))
    insns.append(_ld(0, 6, 12))          # telem+0x38: NC reads back from DDR!
    insns.append(_sd(0x38, 12, 10))

    # Cold NC non-allocation check:
    #   - Read va_cold_nc -> 0x1010_2020_3030_4040 (telem+0x40), must NOT allocate into L1!
    #   - Sync 2: HPS mutates cold_nc_pa to 0x9090_A0A0_B0B0_C0C0!
    #   - Read va_cold_nc -> 0x9090_A0A0_B0B0_C0C0 (telem+0x48)
    #   - Read va_cold_pma -> MISSES (was not allocated by NC!) -> 0x9090_A0A0_B0B0_C0C0 (telem+0x50)
    insns.extend(li_words(18, va_cold_nc + data_off))
    insns.append(_ld(0, 18, 11))
    insns.append(_sd(0x40, 11, 10))
    insns.extend(_sync_with_hps(2))
    insns.extend(li_words(10, telem_base))
    insns.extend(li_words(18, va_cold_nc + data_off))
    insns.extend(li_words(19, va_cold_pma + data_off))
    insns.append(_ld(0, 18, 11))
    insns.append(_sd(0x48, 11, 10))
    insns.append(_ld(0, 19, 12))
    insns.append(_sd(0x50, 12, 10))

    # Fault checks with PBMTE == 1:
    #   - LD va_rsvd11 -> Trap 3: Load PageFault (13, va_rsvd11)
    #   - SD va_rsvd11 -> Trap 4: Store PageFault (15, va_rsvd11)
    #   - LD va_nonleaf_pbmt -> Trap 5: Load PageFault (13, va_nonleaf_pbmt)
    insns.extend(li_words(8, va_rsvd11))
    insns.append(_ld(0, 8, 11))          # Trap 3
    insns.append(_sd(0, 11, 8))          # Trap 4
    insns.extend(li_words(8, va_nonleaf_pbmt))
    insns.append(_ld(0, 8, 11))          # Trap 5

    # Executable NC code page call -> returns 0x42 in x11 (telem+0x58).
    insns.extend(li_words(20, va_nc_code))
    insns.append(jalr(0, 20, 1))         # call va_nc_code
    insns.append(_sd(0x58, 11, 10))

    # Zicboz cbo.zero on NC page (va_cboz_nc) -> zeroes all 32 bytes in DDR!
    insns.extend(li_words(21, va_cboz_nc + 5))
    insns.append(cbo_zero(21))

    # Publish completion magic at RESULT.base!
    insns.extend(li_words(28, RESULT["base"]))
    insns.extend(li_words(27, RESULT["magic"]))
    insns.append(_sd(0x00, 27, 28))
    insns.append(jal(0, 0))
    assert len(insns) * 4 <= 0xA00, f"S-mode payload overflowed m_handler_pc: {len(insns) * 4:#x}"

    # Pad to m_handler_pc (0xA00): handles S-ECALL by writing menvcfg = x17, mepc += 4, MRET!
    while len(insns) * 4 < 0xA00:
        insns.append(nop())
    insns.extend([
        csrrw(0, CSR_MENVCFG, 17),
        csrrs(29, CSR_MEPC, 0),
        addi(4, 29, 29),
        csrrw(0, CSR_MEPC, 29),
        mret(),
    ])
    assert len(insns) * 4 <= 0xB00

    # Pad to s_handler_pc (0xB00): logs (scause, stval) to s_trap_log_base + 16*idx, sepc += 4, SRET!
    while len(insns) * 4 < 0xB00:
        insns.append(nop())
    insns.extend(li_words(30, s_trap_count_addr))
    insns.extend([
        _ld(0, 30, 29),                  # x29 = count
        addi(1, 29, 31),
        _sd(0, 31, 30),                  # count++
        slli(29, 29, 4),                 # offset = count * 16
        addi(0x40, 30, 30),              # s_trap_log_base = s_trap_count_addr + 0x40
        add(30, 30, 29),
        csrrs(31, CSR_SCAUSE, 0),
        _sd(0x00, 31, 30),
        csrrs(31, CSR_STVAL, 0),
        _sd(0x08, 31, 30),
        csrrs(31, CSR_SEPC, 0),
        addi(4, 31, 31),
        csrrw(0, CSR_SEPC, 31),
        sret(),
    ])

    payload = _pack(insns)
    bench.load_images(payload_bytes=payload)
    tree.write_into_ddr(bench.ddr)

    # Seed DDR frames before boot.
    bench.ddr.write_word(data_pa + data_off, 0x1111_2222_3333_4444)
    bench.ddr.write_word(cold_nc_pa + data_off, 0x1010_2020_3030_4040)
    # Seed NC executable subroutine: addi x11, x0, 0x42; jalr x0, x1, 0
    bench.ddr.load(nc_code_pa, _pack([addi(0x42, 0, 11), jalr(0, 1, 0)]))
    for lane in range(4):
        bench.ddr.write_word(cboz_nc_pa + lane * 8, 0xDEAD_BEEF_CAFE_0000 | lane)

    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED

    # Sync 1: mutate backing DDR at data_pa+data_off behind L1!
    await _wait_bram_u64(bench, sync_core_ready, 1)
    bench.ddr.write_word(data_pa + data_off, 0xAAAA_BBBB_CCCC_DDDD)
    bench.responder.mem.write_word(sync_hps_go, 1)

    # Sync 2: mutate backing DDR at cold_nc_pa+data_off behind L1!
    await _wait_bram_u64(bench, sync_core_ready, 2)
    bench.ddr.write_word(cold_nc_pa + data_off, 0x9090_A0A0_B0B0_C0C0)
    bench.responder.mem.write_word(sync_hps_go, 2)

    await bench.wait_result_magic(RESULT["magic"], max_clk50_cycles=120_000)

    mem = bench.responder.mem
    # Verify all L1 hit vs bypass telemetry!
    assert mem.read_word64(telem_base + 0x00) == 0x1111_2222_3333_4444  # Phase 1 PMA warm
    assert mem.read_word64(telem_base + 0x08) == 0x1111_2222_3333_4444  # PMA hits stale L1!
    assert mem.read_word64(telem_base + 0x10) == 0xAAAA_BBBB_CCCC_DDDD  # NC bypasses L1 -> fresh DDR!
    assert mem.read_word64(telem_base + 0x18) == 0xAAAA_BBBB_CCCC_DDDD  # IO bypasses L1 -> fresh DDR!
    assert mem.read_word64(telem_base + 0x20) == 0xAAAA_BBBB_CCCC_DDDD  # High-half NC bypass -> fresh DDR!
    assert mem.read_word64(telem_base + 0x28) == 0x1111_2222_3333_4444  # PMA STILL hits L1!
    assert mem.read_word64(telem_base + 0x30) == 0x5555_6666_7777_8888  # PMA sees coherent NC write!
    assert mem.read_word64(telem_base + 0x38) == 0x5555_6666_7777_8888  # NC reads back coherent write!
    assert mem.read_word64(telem_base + 0x40) == 0x1010_2020_3030_4040  # Cold NC initial
    assert mem.read_word64(telem_base + 0x48) == 0x9090_A0A0_B0B0_C0C0  # Cold NC observes DDR mutation
    assert mem.read_word64(telem_base + 0x50) == 0x9090_A0A0_B0B0_C0C0  # Cold PMA misses & sees mutation!
    assert mem.read_word64(telem_base + 0x58) == 0x42                   # NC instruction fetch succeeded!

    # Verify cbo.zero on NC page zeroed all 32 bytes in backing DDR!
    for lane in range(4):
        assert bench.ddr.read_word64(cboz_nc_pa + lane * 8) == 0

    # Verify all 6 PageFault traps (3 with PBMTE=0, 3 with PBMTE=1)!
    assert mem.read_word64(s_trap_count_addr) == 6
    expected_traps = [
        (CAUSE_LOAD_PAGE_FAULT, va_nc),
        (CAUSE_LOAD_PAGE_FAULT, va_io),
        (CAUSE_STORE_PAGE_FAULT, va_rsvd11),
        (CAUSE_LOAD_PAGE_FAULT, va_rsvd11),
        (CAUSE_STORE_PAGE_FAULT, va_rsvd11),
        (CAUSE_LOAD_PAGE_FAULT, va_nonleaf_pbmt),
    ]
    for idx, (exp_cause, exp_tval) in enumerate(expected_traps):
        got_cause = mem.read_word64(s_trap_log_base + idx * 16 + 0)
        got_tval = mem.read_word64(s_trap_log_base + idx * 16 + 8)
        assert (got_cause, got_tval) == (exp_cause, exp_tval), (
            f"Trap {idx} mismatch: got=({got_cause}, {got_tval:#x}) "
            f"exp=({exp_cause}, {exp_tval:#x})"
        )

    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & (ST_ERR_PROTOCOL | ST_ERR_UNMAPPED)) == 0, f"Unexpected cache_ctrl error: {st:#x}"


@cocotb.test()
async def test_svpbmt_io_strong_ordering_drains_dirty_ddr_banks(dut):
    """PBMT=IO auto-drains dirty Cyclone V DDR banks before IO DDR/low-bus ops; NC adds zero drain."""
    bench = BootSliceBench(dut, clk40_offset_ns=3)

    pt_root_pa = DDR_CORE_BASE + 0x10000
    bank6_pa = DDR_CORE_BASE + 0x36000  # Cyclone V SDRAM bank 6 (offset[14:12] == 6)
    bank5_pa = DDR_CORE_BASE + 0x35000  # Cyclone V SDRAM bank 5 (offset[14:12] == 5)
    clint_page_pa = CLINT_BASE & ~0xFFF
    clint_mtime_off = (CLINT_BASE + CLINT_REGS["MTIME"]) & 0xFFF

    bank6_word = DDR_F2SDRAM_WORD_BASE + ((bank6_pa - DDR_CORE_BASE) >> 5)
    bank5_word = DDR_F2SDRAM_WORD_BASE + ((bank5_pa - DDR_CORE_BASE) >> 5)
    bank6_barrier = DDR_F2SDRAM_WORD_BASE + (6 << 7)

    va_b6_pma = 0x0000_0000_4000_0000
    va_b6_io = 0x0000_0000_4000_1000
    va_b5_io = 0x0000_0000_4000_2000
    va_b5_nc = 0x0000_0000_4000_3000
    va_clint_io = 0x0000_0000_4000_4000
    va_cctrl_pma = 0x0000_0000_4000_5000
    cctrl_status_off = (CACHE_CTRL["core_base"] + CACHE_CTRL_REGS["STATUS"]) & 0xFFF

    s_entry_pc = PAYLOAD_BASE + 0x100
    telem_base = 0x0000_4100

    tree = DdrSv39Tree(pt_root_pa)
    tree.map_4k(0x0000_4000, 0x0000_4000, PTE_RW, pbmt=PBMT_PMA)
    tree.map_4k(PAYLOAD_BASE, PAYLOAD_BASE, PTE_RWX, pbmt=PBMT_PMA)
    tree.map_4k(va_b6_pma, bank6_pa, PTE_RW, pbmt=PBMT_PMA)
    tree.map_4k(va_b6_io, bank6_pa, PTE_RW, pbmt=PBMT_IO)
    tree.map_4k(va_b5_io, bank5_pa, PTE_RW, pbmt=PBMT_IO)
    tree.map_4k(va_b5_nc, bank5_pa, PTE_RW, pbmt=PBMT_NC)
    tree.map_4k(va_clint_io, clint_page_pa, PTE_RW, pbmt=PBMT_IO)
    tree.map_4k(va_cctrl_pma, CACHE_CTRL["core_base"] & ~0xFFF, PTE_RW, pbmt=PBMT_PMA)

    insns: list[int] = []
    insns.extend(_csr_write(CSR_PMPADDR0, 0x3FFF_FFFF))
    insns.extend(_csr_write(CSR_PMPCFG0, 0x0F))
    insns.extend(_csr_write(CSR_MENVCFG, MENVCFG_PBMTE_BIT))
    insns.extend(_csr_write(CSR_SATP, _make_satp(pt_root_pa)))
    insns.append(_sfence_vma())
    insns.extend(_csr_write(CSR_MSTATUS, MSTATUS_MPP_S << 11))
    insns.extend(_csr_write(CSR_MEPC, s_entry_pc))
    insns.append(mret())
    assert len(insns) * 4 <= 0x100
    while len(insns) * 4 < 0x100:
        insns.append(nop())

    # S-mode ordering sequence (ZERO FENCEs between scenarios 1..4!):
    # Preload VA registers & constants before dirtying bank 6.
    insns.extend(li_words(5, va_b6_pma))
    insns.extend(li_words(6, va_b6_io))
    insns.extend(li_words(7, va_b5_io))
    insns.extend(li_words(8, va_b5_nc))
    insns.extend(li_words(9, va_clint_io + clint_mtime_off))
    insns.extend(li_words(10, va_cctrl_pma + cctrl_status_off))

    # Scenario 1: PMA write (bank 6) -> IO write (bank 5) [MUST auto-drain bank 6 BEFORE bank 5 write!]
    insns.extend(li_words(11, 0x1111_AAAA))
    insns.extend(li_words(12, 0x2222_BBBB))
    insns.append(_sd(0, 11, 5))
    insns.append(_sd(0, 12, 7))

    # Scenario 2: IO write (bank 6) -> IO read (bank 5) [MUST auto-drain bank 6 BEFORE bank 5 read!]
    insns.extend(li_words(13, 0x3333_CCCC))
    insns.append(_sd(0, 13, 6))
    insns.append(_ld(0, 7, 14))  # returns 0x2222_BBBB from bank 5

    # Scenario 3: PMA write (bank 6) -> IO low-bus read (CLINT MTIME) [MUST auto-drain bank 6!]
    insns.extend(li_words(15, 0x4444_DDDD))
    insns.append(_sd(0, 15, 5))
    insns.append(_ld(0, 9, 16))          # IO low-bus read drains bank 6!
    insns.append(_ld(0, 10, 17))         # CACHE_CTRL.STATUS -> dirty_bank_mask MUST be 0!

    # Scenario 4 (control): PMA write (bank 6) -> NC write (bank 5) [MUST NOT auto-drain bank 6!]
    insns.extend(li_words(18, 0x5555_EEEE))
    insns.extend(li_words(19, 0x6666_FFFF))
    insns.append(_sd(0, 18, 5))
    insns.append(_sd(0, 19, 8))
    insns.append(_ld(0, 10, 20))         # CACHE_CTRL.STATUS -> bank 6 & 5 MUST BOTH still be dirty!

    # Final FENCE drains remaining banks cleanly before writing telemetry & RESULT.MAGIC.
    insns.append(fence())
    insns.extend(li_words(28, telem_base))
    insns.append(_sd(0x00, 14, 28))      # Scenario 2 bank-5 IO readback (0x2222_BBBB)
    insns.append(_sd(0x08, 17, 28))      # Scenario 3 STATUS after IO low-bus read
    insns.append(_sd(0x10, 20, 28))      # Scenario 4 STATUS after NC write (banks 5 & 6 dirty!)
    insns.extend(li_words(28, RESULT["base"]))
    insns.extend(li_words(27, RESULT["magic"]))
    insns.append(_sd(0x00, 27, 28))
    insns.append(jal(0, 0))

    payload = _pack(insns)
    bench.load_images(payload_bytes=payload)
    tree.write_into_ddr(bench.ddr)

    # Inter-bank SDRAM reordering model: writes to bank6_word are buffered until
    # bank6_barrier readback arrives. Accesses to bank5_word sample live bank6 DDR!
    original_write = bench.ddr.write_line_by_word_addr
    original_read = bench.ddr.read_line_by_word_addr
    pending_b6: list[tuple[int, int, int]] = []
    b5_write_obs: list[tuple[int, int]] = []  # (bank5_val, observed_bank6_val)
    b5_read_obs: list[int] = []               # observed_bank6_val on bank5 read

    def write_with_reordering(word_addr: int, data: int, be: int) -> None:
        if word_addr == bank6_word:
            pending_b6.append((word_addr, data, be))
            return
        if word_addr == bank5_word:
            b5_write_obs.append((data & 0xFFFF_FFFF_FFFF_FFFF, bench.ddr.read_word64(bank6_pa)))
        original_write(word_addr, data, be)

    def read_with_bank_barrier(word_addr: int) -> int:
        if word_addr == bank6_barrier:
            while pending_b6:
                original_write(*pending_b6.pop(0))
        elif word_addr == bank5_word:
            b5_read_obs.append(bench.ddr.read_word64(bank6_pa))
        return original_read(word_addr)

    bench.ddr.write_line_by_word_addr = write_with_reordering
    bench.ddr.read_line_by_word_addr = read_with_bank_barrier

    await bench.reset()
    await bench.release_core()
    await bench.submit(PAYLOAD_BASE, PAYLOAD_BASE, len(payload), seq=1)
    assert (await bench.wait_result(1))["result"] == RESULT_ACCEPTED
    await bench.wait_result_magic(RESULT["magic"], max_clk50_cycles=120_000)

    assert not pending_b6, "pending bank-6 writes were not flushed by final fence"

    # Scenario 1: bank-5 IO write (0x2222_BBBB) MUST have observed bank-6 PMA write (0x1111_AAAA)!
    # Scenario 4: bank-5 NC write (0x6666_FFFF) MUST NOT have drained bank-6 PMA write (0x5555_EEEE),
    #             so bank-6 still held Scenario 3's committed value (0x4444_DDDD)!
    assert b5_write_obs == [
        (0x2222_BBBB, 0x1111_AAAA),
        (0x6666_FFFF, 0x4444_DDDD),
    ], f"Unexpected bank-5 write observations: {b5_write_obs}"

    # Scenario 2: bank-5 IO read MUST have observed bank-6 IO write (0x3333_CCCC)!
    assert b5_read_obs == [0x3333_CCCC], f"Unexpected bank-5 read observations: {b5_read_obs}"

    mem = bench.responder.mem
    assert mem.read_word64(telem_base + 0x00) == 0x2222_BBBB
    # Scenario 3: STATUS after IO low-bus read -> dirty_bank_mask[15:8] == 0!
    status_after_io_low = mem.read_word64(telem_base + 0x08)
    assert ((status_after_io_low >> 8) & 0xFF) == 0, (
        f"Expected dirty_bank_mask == 0 after IO low-bus read, got {status_after_io_low:#x}"
    )
    # Scenario 4: STATUS after NC write -> banks 5 & 6 MUST BOTH still be dirty (0x60)!
    status_after_nc = mem.read_word64(telem_base + 0x10)
    assert ((status_after_nc >> 8) & 0xFF) == ((1 << 6) | (1 << 5)), (
        f"Expected dirty_bank_mask == 0x60 after PMA+NC writes, got {status_after_nc:#x}"
    )

    st = await bench.cache_ctrl.read64(CACHE_CTRL_REGS["STATUS"])
    assert (st & (ST_ERR_PROTOCOL | ST_ERR_UNMAPPED)) == 0, f"Unexpected cache_ctrl error: {st:#x}"
