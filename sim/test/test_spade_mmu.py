"""Standalone Cocotb contract bench for the Spade Sv39 MMU (`ingrid_spade_mmu_dut`).

Verifies the Sv39 + Bare + Svade MMU (`src/mmu.spade`) against an independent
Python Sv39 reference model (`sv39_reference_translate`).

Tests are organized into two clear milestones behind the same locked interface:
  * Milestone 1 (Bare + Sv39 PTW + Svade + PMP + 32-bit PA):
      - test_reset_and_idle_defaults
      - test_bare_mode_and_mprv
      - test_non_canonical_vaddr_page_faults
      - test_sv39_4k_2m_1g_walks
      - test_sv39_pte_validity_and_superpage_alignment
      - test_sv39_permission_matrix_and_svade
      - test_sv39_access_faults_and_priority
      - test_ptw_handshake_stalls_latencies_and_backpressure
      - test_sv39_randomized_reference_scoreboard
  * Milestone 2 (Unified FF TLB + SFENCE.VMA):
      - test_tlb_hit_avoids_ptw_and_rechecks_permissions
      - test_tlb_sfence_vma_modes_and_global_bit
      - test_tlb_capacity_replacement_and_satp_switch
  * Milestone 3 (Svpbmt v1.0 & Svvptc v1.0):
      - test_svpbmt_leaf_nonleaf_tlb_and_priority
      - test_svvptc_invalid_to_valid_without_sfence
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Callable

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1

PRIV_U = 0
PRIV_S = 1
PRIV_M = 3

ACCESS_FETCH = 0
ACCESS_LOAD = 1
ACCESS_STORE = 2

FAULT_NONE = 0
FAULT_PAGE = 1
FAULT_ACCESS = 2

SATP_MODE_BARE = 0
SATP_MODE_SV39 = 8

PBMT_PMA = 0
PBMT_NC = 1
PBMT_IO = 2
PBMT_RESERVED = 3

PTE_V = 1 << 0
PTE_R = 1 << 1
PTE_W = 1 << 2
PTE_X = 1 << 3
PTE_U = 1 << 4
PTE_G = 1 << 5
PTE_A = 1 << 6
PTE_D = 1 << 7

MAX_WAIT_CYCLES = 200


def make_satp(mode: int, ppn: int, asid: int = 0) -> int:
    return (
        ((mode & 0xF) << 60)
        | ((asid & 0xFFFF) << 44)
        | (ppn & ((1 << 44) - 1))
    )


def make_pte(
    ppn: int,
    *,
    v: int = 1,
    r: int = 0,
    w: int = 0,
    x: int = 0,
    u: int = 0,
    g: int = 0,
    a: int = 0,
    d: int = 0,
    rsw: int = 0,
    pbmt: int = 0,
    reserved_hi: int = 0,
) -> int:
    return (
        ((reserved_hi & 0x3FF) << 54)
        | ((pbmt & 0x3) << 61)
        | ((ppn & ((1 << 44) - 1)) << 10)
        | ((rsw & 0x3) << 8)
        | ((d & 1) << 7)
        | ((a & 1) << 6)
        | ((g & 1) << 5)
        | ((u & 1) << 4)
        | ((x & 1) << 3)
        | ((w & 1) << 2)
        | ((r & 1) << 1)
        | (v & 1)
    )


def canonical_sv39(va39: int) -> int:
    va39 &= (1 << 39) - 1
    if (va39 >> 38) & 1:
        return va39 | (((1 << 25) - 1) << 39)
    return va39


def make_sv39_va(vpn2: int, vpn1: int, vpn0: int, offset: int = 0) -> int:
    va39 = (
        ((vpn2 & 0x1FF) << 30)
        | ((vpn1 & 0x1FF) << 21)
        | ((vpn0 & 0x1FF) << 12)
        | (offset & 0xFFF)
    )
    return canonical_sv39(va39)


def sv39_reference_translate(
    *,
    vaddr: int,
    access: int,
    satp: int,
    priv: int,
    mprv: bool,
    mpp: int,
    mxr: bool,
    sum_bit: bool,
    pbmte: bool = False,
    mem: dict[int, int],
    pmp_allow_fn: Callable[[int], bool] | None = None,
    bus_fault_addrs: set[int] | None = None,
) -> tuple[int, int, bool, int]:
    """Independent Sv39 + Bare + Svade + Svpbmt + PMP + 32-bit PA reference model.

    Returns ``(paddr32, fault, eff_is_m_mode, pbmt)``.
    """
    vaddr &= MASK64
    satp &= MASK64
    eff_priv = mpp if (priv == PRIV_M and mprv and access != ACCESS_FETCH) else priv
    eff_is_m = eff_priv == PRIV_M
    satp_mode = (satp >> 60) & 0xF

    # Bare mode or effective M-mode bypasses translation.
    if eff_is_m or satp_mode != SATP_MODE_SV39:
        if (vaddr >> 32) != 0:
            return (0, FAULT_ACCESS, eff_is_m, PBMT_PMA)
        return (vaddr & MASK32, FAULT_NONE, eff_is_m, PBMT_PMA)

    # Canonical 39-bit virtual address check.
    bit38 = (vaddr >> 38) & 1
    upper25 = (vaddr >> 39) & ((1 << 25) - 1)
    expected_upper = ((1 << 25) - 1) if bit38 else 0
    if upper25 != expected_upper:
        return (0, FAULT_PAGE, False, PBMT_PMA)

    ppn = satp & ((1 << 44) - 1)
    vpns = (
        (vaddr >> 12) & 0x1FF,
        (vaddr >> 21) & 0x1FF,
        (vaddr >> 30) & 0x1FF,
    )

    for level in (2, 1, 0):
        # 32-bit physical bus limit on PTE fetch address.
        if (ppn >> 20) != 0:
            return (0, FAULT_ACCESS, False, PBMT_PMA)
        pte_addr = ((ppn & 0xFFFFF) << 12) | (vpns[level] << 3)
        if pmp_allow_fn is not None and not pmp_allow_fn(pte_addr):
            return (0, FAULT_ACCESS, False, PBMT_PMA)
        if bus_fault_addrs is not None and pte_addr in bus_fault_addrs:
            return (0, FAULT_ACCESS, False, PBMT_PMA)

        pte = mem.get(pte_addr, 0) & MASK64
        v = (pte >> 0) & 1
        r = (pte >> 1) & 1
        w = (pte >> 2) & 1
        x = (pte >> 3) & 1
        u = (pte >> 4) & 1
        a = (pte >> 6) & 1
        d = (pte >> 7) & 1
        pte_pbmt = (pte >> 61) & 0x3
        res_other = ((pte >> 54) & 0x27F) != 0  # pte[63] or pte[60:54]
        pte_ppn = (pte >> 10) & ((1 << 44) - 1)

        if v == 0 or (r == 0 and w == 1) or res_other:
            return (0, FAULT_PAGE, False, PBMT_PMA)

        if r == 0 and x == 0:
            # Non-leaf pointer PTE: D/A/U and PBMT[62:61] reserved (must be 0); level 0 cannot descend.
            if level == 0 or d != 0 or a != 0 or u != 0 or pte_pbmt != 0:
                return (0, FAULT_PAGE, False, PBMT_PMA)
            ppn = pte_ppn
            continue

        # Leaf PTE: check Svpbmt, superpage alignment, permissions, privilege, and Svade A/D
        # BEFORE the 32-bit physical-address upper-bit check.
        if pbmte:
            if pte_pbmt == PBMT_RESERVED:
                return (0, FAULT_PAGE, False, PBMT_PMA)
        else:
            if pte_pbmt != 0:
                return (0, FAULT_PAGE, False, PBMT_PMA)

        if level == 2 and (pte_ppn & 0x3FFFF) != 0:
            return (0, FAULT_PAGE, False, PBMT_PMA)
        if level == 1 and (pte_ppn & 0x1FF) != 0:
            return (0, FAULT_PAGE, False, PBMT_PMA)

        if access == ACCESS_FETCH and not x:
            return (0, FAULT_PAGE, False, PBMT_PMA)
        if access == ACCESS_LOAD and not (r or (mxr and x)):
            return (0, FAULT_PAGE, False, PBMT_PMA)
        if access == ACCESS_STORE and not w:
            return (0, FAULT_PAGE, False, PBMT_PMA)

        if eff_priv == PRIV_U:
            if not u:
                return (0, FAULT_PAGE, False, PBMT_PMA)
        else:  # eff_priv == PRIV_S
            if access == ACCESS_FETCH and u:
                return (0, FAULT_PAGE, False, PBMT_PMA)
            if access != ACCESS_FETCH and u and not sum_bit:
                return (0, FAULT_PAGE, False, PBMT_PMA)

        if not a:
            return (0, FAULT_PAGE, False, PBMT_PMA)
        if access == ACCESS_STORE and not d:
            return (0, FAULT_PAGE, False, PBMT_PMA)

        # Final PA > 4 GiB check raises AccessFault.
        if (pte_ppn >> 20) != 0:
            return (0, FAULT_ACCESS, False, PBMT_PMA)

        ppn20 = pte_ppn & 0xFFFFF
        if level == 0:
            paddr = (ppn20 << 12) | (vaddr & 0xFFF)
        elif level == 1:
            paddr = ((ppn20 & ~0x1FF) << 12) | (vaddr & 0x1FFFFF)
        else:
            paddr = ((ppn20 & ~0x3FFFF) << 12) | (vaddr & 0x3FFFFFFF)
        return (paddr & MASK32, FAULT_NONE, False, pte_pbmt)

    return (0, FAULT_PAGE, False, PBMT_PMA)


def start_clock(dut) -> None:
    """Start a 40 MHz clock accepted by both Verilator and Questa."""
    cocotb.start_soon(Clock(dut.clk, 25, unit="ns", period_high=13).start())


async def settle() -> None:
    await Timer(1, unit="ns")


async def step(dut, cycles: int = 1) -> None:
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await settle()


def drive_idle_inputs(dut) -> None:
    dut.satp.value = 0
    dut.priv.value = PRIV_M
    dut.mstatus_mprv.value = 0
    dut.mstatus_mpp.value = PRIV_M
    dut.mstatus_mxr.value = 0
    dut.mstatus_sum.value = 0
    dut.menvcfg_pbmte.value = 0
    dut.req_valid.value = 0
    dut.req_vaddr.value = 0
    dut.req_access.value = ACCESS_LOAD
    dut.rsp_ready.value = 1
    dut.sfence_valid.value = 0
    dut.sfence_vaddr_valid.value = 0
    dut.sfence_flush_global.value = 1
    dut.sfence_vaddr.value = 0
    dut.ptw_pmp_ok.value = 1
    dut.ptw_req_ready.value = 0
    dut.ptw_rsp_valid.value = 0
    dut.ptw_rsp_rdata.value = 0
    dut.ptw_rsp_fault.value = 0


async def reset_dut(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    drive_idle_inputs(dut)
    start_clock(dut)
    await step(dut, 2)
    dut.rst.value = 0
    await settle()


@dataclass
class PtwReadRecord:
    addr: int
    rdata: int
    fault: bool


class PtwResponderBfm:
    """PTW 64-bit physical memory + combinational PMP responder with protocol checks."""

    def __init__(
        self,
        dut,
        *,
        mem: dict[int, int] | None = None,
        pmp_allow_fn: Callable[[int], bool] | None = None,
        bus_fault_addrs: set[int] | None = None,
        stall_fn: Callable[[int], int] | None = None,
        latency_fn: Callable[[int], int] | None = None,
    ) -> None:
        self.dut = dut
        self.mem: dict[int, int] = dict(mem) if mem is not None else {}
        self.pmp_allow_fn: Callable[[int], bool] = pmp_allow_fn or (lambda _addr: True)
        self.bus_fault_addrs: set[int] = set(bus_fault_addrs) if bus_fault_addrs else set()
        self.stall_fn: Callable[[int], int] = stall_fn or (lambda _addr: 0)
        self.latency_fn: Callable[[int], int] = latency_fn or (lambda _addr: 1)
        self.read_count = 0
        self.pmp_query_count = 0
        self.trace: list[PtwReadRecord] = []
        self.pmp_trace: list[int] = []
        self._running = False
        self._task = None

    def clear_counters(self) -> None:
        self.read_count = 0
        self.pmp_query_count = 0
        self.trace.clear()
        self.pmp_trace.clear()

    def start(self) -> None:
        assert not self._running
        self._running = True
        self._task = cocotb.start_soon(self._run())

    def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        dut = self.dut
        stalled_addr: int | None = None
        stall_remaining: int | None = None
        pending_rsp: list[int] | None = None  # [cycles_left, rdata, fault_int]
        active_rsp: tuple[int, int] | None = None  # (rdata, fault_int)

        while self._running:
            await settle()
            rst = int(dut.rst.value)
            if rst:
                stalled_addr = None
                stall_remaining = None
                pending_rsp = None
                active_rsp = None
                dut.ptw_pmp_ok.value = 1
                dut.ptw_req_ready.value = 0
                dut.ptw_rsp_valid.value = 0
                dut.ptw_rsp_rdata.value = 0
                dut.ptw_rsp_fault.value = 0
                await RisingEdge(dut.clk)
                continue

            # Combinational PMP check port.
            pmp_valid = int(dut.ptw_pmp_valid.value)
            pmp_addr = int(dut.ptw_pmp_addr.value) & MASK32
            if pmp_valid:
                assert (pmp_addr & 0x7) == 0, (
                    f"ptw_pmp_addr {pmp_addr:#x} is not 8-byte aligned"
                )
                allowed = bool(self.pmp_allow_fn(pmp_addr))
                dut.ptw_pmp_ok.value = int(allowed)
                self.pmp_query_count += 1
                self.pmp_trace.append(pmp_addr)
            else:
                dut.ptw_pmp_ok.value = 1

            # Advance delayed PTW response if none is currently presented.
            if active_rsp is None and pending_rsp is not None:
                pending_rsp[0] -= 1
                if pending_rsp[0] == 0:
                    active_rsp = (pending_rsp[1], pending_rsp[2])
                    pending_rsp = None

            # PTW physical read request port.
            req_valid = int(dut.ptw_req_valid.value)
            req_addr = int(dut.ptw_req_addr.value) & MASK32
            if req_valid:
                assert (req_addr & 0x7) == 0, (
                    f"ptw_req_addr {req_addr:#x} is not 8-byte aligned"
                )
                assert self.pmp_allow_fn(req_addr), (
                    f"MMU issued PTW bus read to PMP-denied address {req_addr:#x}"
                )
                if stalled_addr is not None:
                    assert req_addr == stalled_addr, (
                        f"ptw_req_addr changed while stalled: "
                        f"prev={stalled_addr:#x} now={req_addr:#x}"
                    )
                else:
                    stall_remaining = max(0, int(self.stall_fn(req_addr)))

                can_accept = (
                    active_rsp is None
                    and pending_rsp is None
                    and stall_remaining == 0
                )
                if can_accept:
                    dut.ptw_req_ready.value = 1
                    stalled_addr = None
                    stall_remaining = None
                    fault_flag = req_addr in self.bus_fault_addrs
                    rdata = 0 if fault_flag else (self.mem.get(req_addr, 0) & MASK64)
                    self.read_count += 1
                    self.trace.append(PtwReadRecord(req_addr, rdata, fault_flag))
                    lat = max(0, int(self.latency_fn(req_addr)))
                    if lat == 0:
                        active_rsp = (rdata, int(fault_flag))
                    else:
                        pending_rsp = [lat, rdata, int(fault_flag)]
                else:
                    dut.ptw_req_ready.value = 0
                    stalled_addr = req_addr
                    if stall_remaining is not None and stall_remaining > 0:
                        stall_remaining -= 1
            else:
                assert stalled_addr is None, (
                    f"ptw_req_valid dropped before ptw_req_ready for {stalled_addr:#x}"
                )
                dut.ptw_req_ready.value = 0

            # Drive PTW response channel.
            if active_rsp is not None:
                dut.ptw_rsp_valid.value = 1
                dut.ptw_rsp_rdata.value = active_rsp[0]
                dut.ptw_rsp_fault.value = active_rsp[1]
            else:
                dut.ptw_rsp_valid.value = 0
                dut.ptw_rsp_rdata.value = 0
                dut.ptw_rsp_fault.value = 0

            # Allow combinational ptw_rsp_ready to settle before the clock edge.
            await settle()
            consumed = (
                active_rsp is not None
                and bool(int(dut.ptw_rsp_ready.value))
                and not bool(int(dut.rst.value))
            )

            await RisingEdge(dut.clk)
            if consumed:
                active_rsp = None


class MmuClient:
    """Protocol-checking driver for `ingrid_spade_mmu_dut`."""

    def __init__(self, dut) -> None:
        self.dut = dut

    def set_csr(
        self,
        *,
        satp: int = 0,
        priv: int = PRIV_S,
        mprv: bool = False,
        mpp: int = PRIV_M,
        mxr: bool = False,
        sum_bit: bool = False,
        pbmte: bool = False,
    ) -> None:
        self.dut.satp.value = satp & MASK64
        self.dut.priv.value = priv & 0x3
        self.dut.mstatus_mprv.value = int(bool(mprv))
        self.dut.mstatus_mpp.value = mpp & 0x3
        self.dut.mstatus_mxr.value = int(bool(mxr))
        self.dut.mstatus_sum.value = int(bool(sum_bit))
        self.dut.menvcfg_pbmte.value = int(bool(pbmte))

    async def translate_pbmt(
        self,
        vaddr: int,
        access: int,
        *,
        rsp_hold_cycles: int = 0,
    ) -> tuple[int, int, bool, int]:
        """Issue one translation and return ``(paddr32, fault, eff_is_m_mode, pbmt)``."""
        dut = self.dut
        dut.req_vaddr.value = vaddr & MASK64
        dut.req_access.value = access & 0x3
        dut.req_valid.value = 1
        dut.rsp_ready.value = 0 if rsp_hold_cycles > 0 else 1
        await settle()

        # Wait for request acceptance (`req_valid && req_ready`).
        for _ in range(MAX_WAIT_CYCLES):
            if int(dut.req_ready.value) == 1:
                await step(dut, 1)
                break
            await step(dut, 1)
        else:
            raise AssertionError("Timed out waiting for req_ready")

        dut.req_valid.value = 0
        await settle()

        # Wait for `rsp_valid`.
        for _ in range(MAX_WAIT_CYCLES):
            if int(dut.rsp_valid.value) == 1:
                break
            await step(dut, 1)
        else:
            raise AssertionError(
                f"Timed out waiting for rsp_valid on vaddr={vaddr:#x} access={access}"
            )

        paddr = int(dut.rsp_paddr.value) & MASK32
        fault = int(dut.rsp_fault.value) & 0x3
        eff_m = bool(int(dut.rsp_eff_is_m_mode.value))
        pbmt = int(dut.rsp_pbmt.value) & 0x3

        # Optionally hold rsp_ready=0 and verify stability across backpressure.
        for _ in range(rsp_hold_cycles):
            assert int(dut.rsp_valid.value) == 1, "rsp_valid dropped before rsp_ready"
            assert int(dut.busy.value) == 1, "busy must stay high while holding response"
            assert (int(dut.rsp_paddr.value) & MASK32) == paddr, "rsp_paddr changed under backpressure"
            assert (int(dut.rsp_fault.value) & 0x3) == fault, "rsp_fault changed under backpressure"
            assert bool(int(dut.rsp_eff_is_m_mode.value)) == eff_m, (
                "rsp_eff_is_m_mode changed under backpressure"
            )
            assert (int(dut.rsp_pbmt.value) & 0x3) == pbmt, "rsp_pbmt changed under backpressure"
            await step(dut, 1)

        dut.rsp_ready.value = 1
        await settle()
        assert int(dut.rsp_valid.value) == 1
        await step(dut, 1)
        dut.rsp_ready.value = 1
        return (paddr, fault, eff_m, pbmt)

    async def translate(
        self,
        vaddr: int,
        access: int,
        *,
        rsp_hold_cycles: int = 0,
    ) -> tuple[int, int, bool]:
        """Issue one translation and return ``(paddr32, fault, eff_is_m_mode)``."""
        paddr, fault, eff_m, _pbmt = await self.translate_pbmt(
            vaddr, access, rsp_hold_cycles=rsp_hold_cycles
        )
        return (paddr, fault, eff_m)

    async def sfence(
        self,
        *,
        vaddr_valid: bool = False,
        flush_global: bool = True,
        vaddr: int = 0,
    ) -> None:
        """Issue one SFENCE.VMA handshake and wait for completion."""
        dut = self.dut
        dut.sfence_vaddr_valid.value = int(bool(vaddr_valid))
        dut.sfence_flush_global.value = int(bool(flush_global))
        dut.sfence_vaddr.value = vaddr & MASK64
        dut.sfence_valid.value = 1
        await settle()

        for _ in range(MAX_WAIT_CYCLES):
            if int(dut.sfence_ready.value) == 1:
                # sfence has priority over req_valid in Idle.
                assert int(dut.req_ready.value) == 0, (
                    "req_ready must be 0 while sfence_valid is asserted"
                )
                await step(dut, 1)
                break
            await step(dut, 1)
        else:
            raise AssertionError("Timed out waiting for sfence_ready")

        dut.sfence_valid.value = 0
        await settle()


def assert_matches_ref(
    got: tuple[int, int, bool] | tuple[int, int, bool, int],
    *,
    vaddr: int,
    access: int,
    satp: int,
    priv: int,
    mprv: bool = False,
    mpp: int = PRIV_M,
    mxr: bool = False,
    sum_bit: bool = False,
    pbmte: bool = False,
    mem: dict[int, int],
    pmp_allow_fn: Callable[[int], bool] | None = None,
    bus_fault_addrs: set[int] | None = None,
    context: str = "",
) -> None:
    exp = sv39_reference_translate(
        vaddr=vaddr,
        access=access,
        satp=satp,
        priv=priv,
        mprv=mprv,
        mpp=mpp,
        mxr=mxr,
        sum_bit=sum_bit,
        pbmte=pbmte,
        mem=mem,
        pmp_allow_fn=pmp_allow_fn,
        bus_fault_addrs=bus_fault_addrs,
    )
    exp_pa, exp_fault, exp_m, exp_pbmt = exp
    if len(got) == 4:
        got_pa, got_fault, got_m, got_pbmt = got
        pbmt_ok = (exp_fault != FAULT_NONE) or (got_pbmt == exp_pbmt)
    else:
        got_pa, got_fault, got_m = got
        got_pbmt = None
        pbmt_ok = True
    assert got_fault == exp_fault and got_m == exp_m and pbmt_ok and (
        exp_fault != FAULT_NONE or got_pa == exp_pa
    ), (
        f"MMU mismatch {context}: va={vaddr:#x} access={access} priv={priv} "
        f"mprv={mprv} mpp={mpp} mxr={mxr} sum={sum_bit} pbmte={pbmte} satp={satp:#x} "
        f"got=(pa={got_pa:#x}, fault={got_fault}, eff_m={got_m}, pbmt={got_pbmt}) "
        f"exp=(pa={exp_pa:#x}, fault={exp_fault}, eff_m={exp_m}, pbmt={exp_pbmt})"
    )


def build_standard_sv39_tree() -> tuple[int, dict[int, int]]:
    """Build a small valid Sv39 page table in 32-bit DDR space (`0x8000_0000+`).

    Mappings:
      * 4 KiB page:  VA 0x0000_0000_0000_1000 -> PA 0x8001_0000 (S RWX, A=1, D=1)
      * 4 KiB page:  VA 0xFFFF_FFFF_8000_2000 -> PA 0x8002_0000 (S RWX, A=1, D=1, G=1)
      * 2 MiB mega:  VA 0x0000_0000_0040_0000 -> PA 0x8020_0000 (S RWX, A=1, D=1)
      * 1 GiB giga:  VA 0x0000_0000_4000_0000 -> PA 0x8000_0000 (S RWX, A=1, D=1)
    """
    l2_pa = 0x8000_1000
    l1_lo_pa = 0x8000_2000
    l0_lo_pa = 0x8000_3000
    l1_hi_pa = 0x8000_4000
    l0_hi_pa = 0x8000_5000

    mem: dict[int, int] = {}
    # Root L2 entries:
    #   VPN2 = 0 -> L1 low
    mem[l2_pa + (0 << 3)] = make_pte(l1_lo_pa >> 12, v=1)
    #   VPN2 = 1 -> 1 GiB gigapage at PA 0x8000_0000 (PPN = 0x80000, aligned to 0x40000)
    mem[l2_pa + (1 << 3)] = make_pte(0x80000, v=1, r=1, w=1, x=1, a=1, d=1, rsw=2)
    #   VPN2 = 510 (0xFFFF_FFFF_8000_2000 -> va[38:30] = 0x1FE = 510) -> L1 high
    mem[l2_pa + (510 << 3)] = make_pte(l1_hi_pa >> 12, v=1)

    # L1 low entries:
    #   VPN1 = 0 -> L0 low
    mem[l1_lo_pa + (0 << 3)] = make_pte(l0_lo_pa >> 12, v=1)
    #   VPN1 = 2 (VA 0x40_0000) -> 2 MiB megapage at PA 0x8020_0000 (PPN = 0x80200)
    mem[l1_lo_pa + (2 << 3)] = make_pte(0x80200, v=1, r=1, w=1, x=1, a=1, d=1, rsw=1)

    # L0 low entries:
    #   VPN0 = 1 (VA 0x1000) -> 4 KiB page at PA 0x8001_0000
    mem[l0_lo_pa + (1 << 3)] = make_pte(0x80010, v=1, r=1, w=1, x=1, a=1, d=1, rsw=3)

    # L1/L0 high entries for VA 0xFFFF_FFFF_8000_2000 (VPN2=510, VPN1=0, VPN0=2):
    mem[l1_hi_pa + (0 << 3)] = make_pte(l0_hi_pa >> 12, v=1)
    mem[l0_hi_pa + (2 << 3)] = make_pte(0x80020, v=1, r=1, w=1, x=1, g=1, a=1, d=1)

    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12, asid=0x1234)
    return satp, mem


# ============================================================================
# Milestone 1: Bare + Sv39 PTW + Svade + PMP + 32-bit PA
# ============================================================================


@cocotb.test()
async def test_reset_and_idle_defaults(dut):
    """Reset clears all active outputs; mid-walk reset recovers cleanly."""
    await reset_dut(dut)
    assert int(dut.rsp_valid.value) == 0
    assert int(dut.busy.value) == 0
    assert int(dut.ptw_req_valid.value) == 0
    assert int(dut.ptw_pmp_valid.value) == 0
    assert int(dut.req_ready.value) == 1
    assert int(dut.sfence_ready.value) == 1

    # Start a walk with a slow PTW stall, then assert synchronous reset mid-walk.
    satp, mem = build_standard_sv39_tree()
    bfm = PtwResponderBfm(dut, mem=mem, stall_fn=lambda _a: 10, latency_fn=lambda _a: 5)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)
        dut.req_vaddr.value = 0x1000
        dut.req_access.value = ACCESS_LOAD
        dut.req_valid.value = 1
        await step(dut, 1)
        dut.req_valid.value = 0
        await step(dut, 2)
        assert int(dut.busy.value) == 1

        # Assert synchronous reset mid-walk.
        dut.rst.value = 1
        await step(dut, 2)
        assert int(dut.rsp_valid.value) == 0
        assert int(dut.busy.value) == 0
        assert int(dut.ptw_req_valid.value) == 0
        assert int(dut.ptw_pmp_valid.value) == 0

        dut.rst.value = 0
        await settle()
        assert int(dut.req_ready.value) == 1

        # Post-reset walk completes normally.
        bfm.stall_fn = lambda _a: 0
        bfm.latency_fn = lambda _a: 1
        got = await client.translate(0x1123, ACCESS_LOAD)
        assert got == (0x8001_0123, FAULT_NONE, False)
    finally:
        bfm.stop()


@cocotb.test()
async def test_bare_mode_and_mprv(dut):
    """Bare mode, M-mode bypass, MPRV for data-only, >4 GiB AccessFault, unsupported MODE."""
    await reset_dut(dut)
    satp_sv39, mem = build_standard_sv39_tree()
    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        # 1. satp.MODE == Bare across M/S/U: identity PA, zero PTW traffic.
        for priv in (PRIV_M, PRIV_S, PRIV_U):
            for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                client.set_csr(satp=make_satp(SATP_MODE_BARE, 0x80001), priv=priv)
                got = await client.translate(0x8000_0458, access)
                assert got == (0x8000_0458, FAULT_NONE, priv == PRIV_M)

                # Upper 32 bits non-zero in Bare -> AccessFault.
                got_hi = await client.translate(0x0000_0001_0000_0000, access)
                assert got_hi[1] == FAULT_ACCESS and got_hi[2] == (priv == PRIV_M)

        assert bfm.read_count == 0 and bfm.pmp_query_count == 0

        # 2. M-mode with Sv39 enabled and MPRV=0 bypasses translation for all accesses.
        client.set_csr(satp=satp_sv39, priv=PRIV_M, mprv=False, mpp=PRIV_S)
        for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
            got = await client.translate(0x0000_1234, access)
            assert got == (0x0000_1234, FAULT_NONE, True)
        assert bfm.read_count == 0

        # 3. M-mode with MPRV=1, MPP=S: Fetch stays M-mode (Bare), Load/Store translate as S!
        client.set_csr(satp=satp_sv39, priv=PRIV_M, mprv=True, mpp=PRIV_S)
        got_fetch = await client.translate(0x0000_1004, ACCESS_FETCH)
        assert got_fetch == (0x0000_1004, FAULT_NONE, True)
        assert bfm.read_count == 0

        got_load = await client.translate(0x0000_1008, ACCESS_LOAD)
        assert got_load == (0x8001_0008, FAULT_NONE, False)
        assert bfm.read_count > 0

        # 4. M-mode with MPRV=1, MPP=M: still M-mode Bare for Load/Store.
        bfm.clear_counters()
        client.set_csr(satp=satp_sv39, priv=PRIV_M, mprv=True, mpp=PRIV_M)
        got_m_load = await client.translate(0x0000_1008, ACCESS_LOAD)
        assert got_m_load == (0x0000_1008, FAULT_NONE, True)
        assert bfm.read_count == 0

        # 5. Defensive Bare fallback if an unsupported satp.MODE (e.g. Sv48=9) is driven.
        client.set_csr(satp=make_satp(9, 0x80001), priv=PRIV_S)
        got_unsup = await client.translate(0x8000_0040, ACCESS_LOAD)
        assert got_unsup == (0x8000_0040, FAULT_NONE, False)
        assert bfm.read_count == 0
    finally:
        bfm.stop()


@cocotb.test()
async def test_non_canonical_vaddr_page_faults(dut):
    """Non-canonical Sv39 VAs raise PageFault immediately with zero PMP/PTW activity."""
    await reset_dut(dut)
    satp, mem = build_standard_sv39_tree()
    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)
        non_canonical = [
            0x0000_0040_0000_0000,  # bit 38=0, bit 39=1
            0xFFFF_FFBF_FFFF_FFFF,  # bit 38=1, bit 39=0
            0x0000_0080_0000_1000,
            0x8000_0000_0000_1000,
            0x0000_007F_FFFF_FFFF,
            0xFFFF_FF80_0000_0000,
        ]
        for va in non_canonical:
            for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                got = await client.translate(va, access)
                assert got[1] == FAULT_PAGE and got[2] is False, (
                    f"Expected PageFault for non-canonical va={va:#x}, got={got}"
                )
        assert bfm.read_count == 0, "Non-canonical VA must not issue PTW reads"
        assert bfm.pmp_query_count == 0, "Non-canonical VA must not query PMP"

        # Canonical boundaries (`bit38=0` max and `bit38=1` min) DO initiate a PTW walk.
        for va in (0x0000_003F_FFFF_F000, 0xFFFF_FFC0_0000_0000):
            bfm.clear_counters()
            got = await client.translate(va, ACCESS_LOAD)
            assert got[1] == FAULT_PAGE  # unmapped in mem (PTE=0)
            assert bfm.read_count == 1, f"Canonical boundary va={va:#x} must walk L2"
    finally:
        bfm.stop()


@cocotb.test()
async def test_sv39_4k_2m_1g_walks(dut):
    """3-level 4 KiB, 2-level 2 MiB, and 1-level 1 GiB walks (low and high canonical)."""
    await reset_dut(dut)
    satp, mem = build_standard_sv39_tree()
    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)

        # 4 KiB low canonical page (3 reads).
        bfm.clear_counters()
        got = await client.translate(0x0000_0000_0000_1ABC, ACCESS_LOAD)
        assert got == (0x8001_0ABC, FAULT_NONE, False)
        assert bfm.read_count == 3

        # 4 KiB high canonical page (bit 38 = 1, 3 reads).
        bfm.clear_counters()
        got = await client.translate(0xFFFF_FFFF_8000_2DEF, ACCESS_FETCH)
        assert got == (0x8002_0DEF, FAULT_NONE, False)
        assert bfm.read_count == 3

        # 2 MiB megapage (2 reads; preserves va[20:0]).
        bfm.clear_counters()
        got = await client.translate(0x0000_0000_0055_A789, ACCESS_STORE)
        assert got == (0x8035_A789, FAULT_NONE, False)
        assert bfm.read_count == 2

        # 1 GiB gigapage (1 read; preserves va[29:0]).
        bfm.clear_counters()
        got = await client.translate(0x0000_0000_7ABC_DEF0, ACCESS_LOAD)
        assert got == (0xBABC_DEF0, FAULT_NONE, False)
        assert bfm.read_count == 1
    finally:
        bfm.stop()


@cocotb.test()
async def test_sv39_pte_validity_and_superpage_alignment(dut):
    """Invalid PTE encodings, reserved bits, non-leaf D/A/U/G, and misaligned superpages."""
    await reset_dut(dut)
    l2_pa = 0x8010_0000
    l1_pa = 0x8010_1000
    l0_pa = 0x8010_2000
    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12)
    mem: dict[int, int] = {}
    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)

        cases: list[tuple[str, dict[int, int], int, int]] = [
            # V=0 at L2
            ("v0_l2", {l2_pa: make_pte(0x80000, v=0, r=1, a=1)}, 0x0, FAULT_PAGE),
            # W=1, R=0 (reserved combination) at L2
            ("w1r0_l2", {l2_pa: make_pte(0x80000, v=1, r=0, w=1, x=0, a=1, d=1)}, 0x0, FAULT_PAGE),
            ("w1r0x1_l2", {l2_pa: make_pte(0x80000, v=1, r=0, w=1, x=1, a=1, d=1)}, 0x0, FAULT_PAGE),
            # Reserved upper bits pte[63:54] != 0 on leaf and non-leaf
            ("res_hi_leaf", {l2_pa: make_pte(0x80000, v=1, r=1, a=1, reserved_hi=1)}, 0x0, FAULT_PAGE),
            ("res_hi_leaf_msb", {l2_pa: make_pte(0x80000, v=1, r=1, a=1, reserved_hi=0x200)}, 0x0, FAULT_PAGE),
            (
                "res_hi_nonleaf",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1, reserved_hi=1),
                    l1_pa: make_pte(0x80200, v=1, r=1, a=1),
                },
                0x0,
                FAULT_PAGE,
            ),
            # Non-leaf at level 0 (walk falls off bottom)
            (
                "nonleaf_at_l0",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1),
                    l1_pa: make_pte(l0_pa >> 12, v=1),
                    l0_pa: make_pte(0x80050, v=1, r=0, w=0, x=0),
                },
                0x0,
                FAULT_PAGE,
            ),
            # Non-leaf with D=1, A=1, or U=1 (reserved in Sv39 -> PageFault)
            (
                "nonleaf_d1",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1, d=1),
                    l1_pa: make_pte(0x80200, v=1, r=1, a=1),
                },
                0x0,
                FAULT_PAGE,
            ),
            (
                "nonleaf_a1",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1, a=1),
                    l1_pa: make_pte(0x80200, v=1, r=1, a=1),
                },
                0x0,
                FAULT_PAGE,
            ),
            (
                "nonleaf_u1",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1, u=1),
                    l1_pa: make_pte(0x80200, v=1, r=1, a=1),
                },
                0x0,
                FAULT_PAGE,
            ),
            # Non-leaf with G=1 is LEGAL in Sv39!
            (
                "nonleaf_g1_legal",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1, g=1),
                    l1_pa: make_pte(0x80200, v=1, r=1, a=1),
                },
                0x0000_0050,
                FAULT_NONE,
            ),
            # Misaligned 1 GiB superpage (PPN[1:0] != 0)
            ("misaligned_1g_ppn0", {l2_pa: make_pte(0x80001, v=1, r=1, a=1)}, 0x0, FAULT_PAGE),
            ("misaligned_1g_ppn1", {l2_pa: make_pte(0x80200, v=1, r=1, a=1)}, 0x0, FAULT_PAGE),
            # Misaligned 2 MiB superpage (PPN[0] != 0)
            (
                "misaligned_2m_ppn0",
                {
                    l2_pa: make_pte(l1_pa >> 12, v=1),
                    l1_pa: make_pte(0x80201, v=1, r=1, a=1),
                },
                0x0,
                FAULT_PAGE,
            ),
        ]

        for name, table, va, expected_fault in cases:
            bfm.mem.clear()
            bfm.mem.update(table)
            await client.sfence(vaddr_valid=False, flush_global=True)
            got = await client.translate(va, ACCESS_LOAD)
            assert got[1] == expected_fault, f"Case {name}: got={got} exp_fault={expected_fault}"
            assert_matches_ref(
                got,
                vaddr=va,
                access=ACCESS_LOAD,
                satp=satp,
                priv=PRIV_S,
                mem=bfm.mem,
                context=name,
            )
    finally:
        bfm.stop()


@cocotb.test()
async def test_sv39_permission_matrix_and_svade(dut):
    """Exhaustive U/S x Fetch/Load/Store x (U,R,W,X) x (SUM,MXR) x (A,D) matrix."""
    await reset_dut(dut)
    l2_pa = 0x8020_0000
    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12)
    bfm = PtwResponderBfm(dut, mem={})
    bfm.start()
    client = MmuClient(dut)
    try:
        # Use 1 GiB leaf at VPN2=0 so every combination takes just 1 PTE read.
        rwx_combos = [
            (1, 0, 0),  # R
            (1, 1, 0),  # RW
            (0, 0, 1),  # X-only
            (1, 0, 1),  # RX
            (1, 1, 1),  # RWX
        ]
        va = 0x0000_0128

        # Full privilege/permission/MXR/SUM matrix with A=1, D=1.
        for r, w, x in rwx_combos:
            for u in (0, 1):
                bfm.mem[l2_pa] = make_pte(0x80000, v=1, r=r, w=w, x=x, u=u, a=1, d=1)
                await client.sfence(vaddr_valid=False, flush_global=True)
                for priv in (PRIV_U, PRIV_S):
                    for sum_bit in (False, True):
                        for mxr in (False, True):
                            client.set_csr(
                                satp=satp, priv=priv, sum_bit=sum_bit, mxr=mxr
                            )
                            for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                                got = await client.translate(va, access)
                                assert_matches_ref(
                                    got,
                                    vaddr=va,
                                    access=access,
                                    satp=satp,
                                    priv=priv,
                                    mxr=mxr,
                                    sum_bit=sum_bit,
                                    mem=bfm.mem,
                                    context=f"rwx=({r},{w},{x}) u={u}",
                                )

        # Explicit check: S-mode Fetch on U=1 with SUM=1 MUST PageFault!
        bfm.mem[l2_pa] = make_pte(0x80000, v=1, r=1, w=1, x=1, u=1, a=1, d=1)
        await client.sfence(vaddr_valid=False, flush_global=True)
        client.set_csr(satp=satp, priv=PRIV_S, sum_bit=True, mxr=True)
        got = await client.translate(va, ACCESS_FETCH)
        assert got[1] == FAULT_PAGE, "S-mode Fetch on U=1 page must fault even when SUM=1"

        # Explicit Svade A/D matrix: (A, D) in {(0,0), (0,1), (1,0), (1,1)}.
        for a in (0, 1):
            for d in (0, 1):
                bfm.mem[l2_pa] = make_pte(0x80000, v=1, r=1, w=1, x=1, u=0, a=a, d=d)
                await client.sfence(vaddr_valid=False, flush_global=True)
                client.set_csr(satp=satp, priv=PRIV_S)
                for access in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                    got = await client.translate(va, access)
                    assert_matches_ref(
                        got,
                        vaddr=va,
                        access=access,
                        satp=satp,
                        priv=PRIV_S,
                        mem=bfm.mem,
                        context=f"svade a={a} d={d}",
                    )
    finally:
        bfm.stop()


@cocotb.test()
async def test_sv39_access_faults_and_priority(dut):
    """PA > 4 GiB, PMP-denied PTW reads (no bus read!), bus faults, and fault priority."""
    await reset_dut(dut)
    l2_pa = 0x8030_0000
    l1_pa = 0x8030_1000
    l0_pa = 0x8030_2000
    va = make_sv39_va(vpn2=3, vpn1=4, vpn0=5, offset=0x678)
    pte2_addr = l2_pa + (3 << 3)
    pte1_addr = l1_pa + (4 << 3)
    pte0_addr = l0_pa + (5 << 3)

    base_mem = {
        pte2_addr: make_pte(l1_pa >> 12, v=1),
        pte1_addr: make_pte(l0_pa >> 12, v=1),
        pte0_addr: make_pte(0x80050, v=1, r=1, w=1, x=1, a=1, d=1),
    }
    bfm = PtwResponderBfm(dut, mem=base_mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        satp_ok = make_satp(SATP_MODE_SV39, l2_pa >> 12)

        # 1. satp.PPN[43:20] != 0 -> AccessFault with 0 bus reads and 0 PMP queries.
        satp_hi = make_satp(SATP_MODE_SV39, (1 << 20) | (l2_pa >> 12))
        client.set_csr(satp=satp_hi, priv=PRIV_S)
        bfm.clear_counters()
        got = await client.translate(va, ACCESS_LOAD)
        assert got[1] == FAULT_ACCESS
        assert bfm.read_count == 0 and bfm.pmp_query_count == 0

        # 2. Non-leaf PPN[43:20] != 0 at L2 -> AccessFault before reading L1.
        client.set_csr(satp=satp_ok, priv=PRIV_S)
        bfm.mem[pte2_addr] = make_pte((1 << 22) | (l1_pa >> 12), v=1)
        await client.sfence(vaddr_valid=False, flush_global=True)
        bfm.clear_counters()
        got = await client.translate(va, ACCESS_LOAD)
        assert got[1] == FAULT_ACCESS
        assert bfm.read_count == 1

        # 3. Leaf PPN[43:20] != 0:
        #    (a) Permitted Load -> AccessFault.
        #    (b) Denied Store (W=0) or A=0 -> PageFault takes priority over AccessFault!
        bfm.mem[pte2_addr] = make_pte(l1_pa >> 12, v=1)
        bfm.mem[pte0_addr] = make_pte((1 << 20) | 0x80050, v=1, r=1, w=0, a=1, d=0)
        await client.sfence(vaddr_valid=False, flush_global=True)
        got_load = await client.translate(va, ACCESS_LOAD)
        assert got_load[1] == FAULT_ACCESS, "Permitted leaf with PA >= 4 GiB must AccessFault"
        got_store = await client.translate(va, ACCESS_STORE)
        assert got_store[1] == FAULT_PAGE, "Permission failure must take priority over PA >= 4 GiB"

        bfm.mem[pte0_addr] = make_pte((1 << 20) | 0x80050, v=1, r=1, w=1, a=0, d=1)
        await client.sfence(vaddr_valid=False, flush_global=True)
        got_a0 = await client.translate(va, ACCESS_LOAD)
        assert got_a0[1] == FAULT_PAGE, "Svade A=0 must take priority over PA >= 4 GiB"

        # 4. PMP denial at L2, L1, and L0: BFM asserts NO bus read reaches the denied address!
        bfm.mem.clear()
        bfm.mem.update(base_mem)
        for level_name, deny_addr, expected_reads in (
            ("L2", pte2_addr, 0),
            ("L1", pte1_addr, 1),
            ("L0", pte0_addr, 2),
        ):
            bfm.pmp_allow_fn = lambda a, d=deny_addr: a != d
            await client.sfence(vaddr_valid=False, flush_global=True)
            bfm.clear_counters()
            got = await client.translate(va, ACCESS_LOAD)
            assert got[1] == FAULT_ACCESS, f"PMP deny at {level_name} must AccessFault"
            assert bfm.read_count == expected_reads, (
                f"PMP deny at {level_name}: expected {expected_reads} reads, got {bfm.read_count}"
            )
        bfm.pmp_allow_fn = lambda _a: True

        # 5. Bus fault (`ptw_rsp_fault=1`) at L2, L1, and L0 -> AccessFault.
        for level_name, fault_addr, expected_reads in (
            ("L2", pte2_addr, 1),
            ("L1", pte1_addr, 2),
            ("L0", pte0_addr, 3),
        ):
            bfm.bus_fault_addrs = {fault_addr}
            await client.sfence(vaddr_valid=False, flush_global=True)
            bfm.clear_counters()
            got = await client.translate(va, ACCESS_LOAD)
            assert got[1] == FAULT_ACCESS, f"Bus fault at {level_name} must AccessFault"
            assert bfm.read_count == expected_reads
        bfm.bus_fault_addrs.clear()
    finally:
        bfm.stop()


@cocotb.test()
async def test_ptw_handshake_stalls_latencies_and_backpressure(dut):
    """Same-cycle (latency 0) and delayed PTW responses, req stalls, and rsp backpressure."""
    await reset_dut(dut)
    satp, mem = build_standard_sv39_tree()
    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)
        for stall, latency, hold in (
            (0, 0, 0),
            (0, 0, 4),
            (3, 0, 2),
            (0, 1, 0),
            (4, 5, 3),
            (1, 7, 5),
        ):
            bfm.stall_fn = lambda _a, s=stall: s
            bfm.latency_fn = lambda _a, l=latency: l
            await client.sfence(vaddr_valid=False, flush_global=True)
            got = await client.translate(
                0x0000_0000_0000_1357, ACCESS_LOAD, rsp_hold_cycles=hold
            )
            assert got == (0x8001_0357, FAULT_NONE, False), (
                f"Failed with stall={stall} latency={latency} hold={hold}: got={got}"
            )
    finally:
        bfm.stop()


@cocotb.test()
async def test_sv39_randomized_reference_scoreboard(dut):
    """250-op deterministic seeded randomized stress test against Python Sv39 model."""
    await reset_dut(dut)
    rng = random.Random(0x5F39_0001)

    # Build two separate Sv39 address spaces (root_a, root_b) with mixed 4K/2M/1G,
    # valid, invalid, misaligned, reserved-hi, >4 GiB, PMP-denied, and bus-faulted PTEs.
    mem: dict[int, int] = {}
    pmp_denied: set[int] = set()
    bus_faulted: set[int] = set()

    def build_random_space(base_pa: int) -> tuple[int, list[int]]:
        next_page = base_pa
        interesting_vas: list[int] = []

        def alloc_table() -> int:
            nonlocal next_page
            pa = next_page
            next_page += 0x1000
            return pa

        l2 = alloc_table()
        # Populate 6 VPN2 slots (mix of low and high canonical).
        vpn2_list = [0, 1, 2, 3, 510, 511]
        for vpn2 in vpn2_list:
            kind = rng.choice(["l1", "l1", "1g", "bad_1g", "invalid"])
            addr2 = l2 + (vpn2 << 3)
            if kind == "invalid":
                mem[addr2] = make_pte(0x80000, v=0, r=1, a=1)
                interesting_vas.append(make_sv39_va(vpn2, 0, 0, rng.randrange(4096)))
                continue
            if kind == "1g":
                ppn_hi = (1 << 20) if rng.random() < 0.12 else 0
                mem[addr2] = make_pte(
                    ppn_hi | (rng.choice([0, 1, 2, 3]) << 18),
                    v=1,
                    r=rng.randint(0, 1),
                    w=rng.randint(0, 1),
                    x=rng.randint(0, 1),
                    u=rng.randint(0, 1),
                    g=rng.randint(0, 1),
                    a=rng.randint(0, 1),
                    d=rng.randint(0, 1),
                    pbmt=rng.choice([0, 0, 1, 2, 3]),
                )
                interesting_vas.append(
                    make_sv39_va(vpn2, rng.randrange(512), rng.randrange(512), rng.randrange(4096))
                )
                continue
            if kind == "bad_1g":
                mem[addr2] = make_pte(0x80001, v=1, r=1, a=1)
                interesting_vas.append(make_sv39_va(vpn2, 1, 2, 0x10))
                continue

            l1 = alloc_table()
            mem[addr2] = make_pte(
                l1 >> 12,
                v=1,
                g=rng.randint(0, 1),
                pbmt=rng.choice([0, 0, 0, 0, 0, 0, 1, 2]),
            )
            if rng.random() < 0.08:
                pmp_denied.add(addr2)
            for vpn1 in (0, 1, 7, 15):
                addr1 = l1 + (vpn1 << 3)
                sub = rng.choice(["l0", "l0", "2m", "bad_2m"])
                if sub == "2m":
                    ppn_hi = (1 << 20) if rng.random() < 0.12 else 0
                    mem[addr1] = make_pte(
                        ppn_hi | (0x80000 | (rng.randrange(1, 32) << 9)),
                        v=1,
                        r=rng.randint(0, 1),
                        w=rng.randint(0, 1),
                        x=rng.randint(0, 1),
                        u=rng.randint(0, 1),
                        g=rng.randint(0, 1),
                        a=rng.randint(0, 1),
                        d=rng.randint(0, 1),
                        pbmt=rng.choice([0, 0, 1, 2, 3]),
                    )
                    interesting_vas.append(
                        make_sv39_va(vpn2, vpn1, rng.randrange(512), rng.randrange(4096))
                    )
                elif sub == "bad_2m":
                    mem[addr1] = make_pte(0x80203, v=1, r=1, w=1, a=1, d=1)
                    interesting_vas.append(make_sv39_va(vpn2, vpn1, 3, 0x20))
                else:
                    l0 = alloc_table()
                    bad_nonleaf = rng.random() < 0.08
                    mem[addr1] = make_pte(
                        l0 >> 12,
                        v=1,
                        a=1 if bad_nonleaf else 0,
                        g=rng.randint(0, 1),
                        pbmt=rng.choice([0, 0, 0, 0, 0, 0, 0, 1]),
                    )
                    if rng.random() < 0.06:
                        bus_faulted.add(addr1)
                    for vpn0 in (0, 1, 2, 3):
                        addr0 = l0 + (vpn0 << 3)
                        if rng.random() < 0.06:
                            pmp_denied.add(addr0)
                        elif rng.random() < 0.06:
                            bus_faulted.add(addr0)
                        ppn_hi = (1 << 20) if rng.random() < 0.1 else 0
                        res_hi = 1 if rng.random() < 0.06 else 0
                        mem[addr0] = make_pte(
                            ppn_hi | (0x81000 + rng.randrange(0, 256)),
                            v=1 if rng.random() < 0.88 else 0,
                            r=rng.randint(0, 1),
                            w=rng.randint(0, 1),
                            x=rng.randint(0, 1),
                            u=rng.randint(0, 1),
                            g=rng.randint(0, 1),
                            a=1 if rng.random() < 0.8 else 0,
                            d=1 if rng.random() < 0.7 else 0,
                            rsw=rng.randrange(4),
                            pbmt=rng.choice([0, 0, 1, 2, 3]),
                            reserved_hi=res_hi,
                        )
                        interesting_vas.append(make_sv39_va(vpn2, vpn1, vpn0, rng.randrange(4096)))

        return make_satp(SATP_MODE_SV39, l2 >> 12), interesting_vas

    satp_a, vas_a = build_random_space(0x8040_0000)
    satp_b, vas_b = build_random_space(0x8050_0000)
    satp_bare = make_satp(SATP_MODE_BARE, 0)

    pmp_fn = lambda addr: addr not in pmp_denied
    bfm = PtwResponderBfm(
        dut,
        mem=mem,
        pmp_allow_fn=pmp_fn,
        bus_fault_addrs=bus_faulted,
        stall_fn=lambda _a: rng.choice([0, 0, 1, 2]),
        latency_fn=lambda _a: rng.choice([0, 1, 1, 2, 3]),
    )
    bfm.start()
    client = MmuClient(dut)
    try:
        current_satp = satp_a
        current_vas = vas_a
        current_pbmte = False
        for op in range(250):
            # Periodically switch satp / menvcfg.PBMTE with a proper full SFENCE.VMA.
            if op % 40 == 0:
                choice = rng.choice(["a", "b", "bare"])
                if choice == "a":
                    current_satp, current_vas = satp_a, vas_a
                elif choice == "b":
                    current_satp, current_vas = satp_b, vas_b
                else:
                    current_satp, current_vas = satp_bare, vas_a
                current_pbmte = rng.choice([False, True])
                await client.sfence(vaddr_valid=False, flush_global=True)

            priv = rng.choice([PRIV_U, PRIV_S, PRIV_S, PRIV_M])
            mprv = rng.choice([False, False, True])
            mpp = rng.choice([PRIV_U, PRIV_S, PRIV_M])
            mxr = rng.choice([False, True])
            sum_bit = rng.choice([False, True])
            access = rng.choice([ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE])

            if rng.random() < 0.08:
                # Non-canonical or >4 GiB address.
                va = rng.choice([
                    0x0000_0040_0000_1000,
                    0xFFFF_FFBF_0000_2000,
                    0x0000_0002_8000_0000,
                ])
            else:
                va = rng.choice(current_vas)

            client.set_csr(
                satp=current_satp,
                priv=priv,
                mprv=mprv,
                mpp=mpp,
                mxr=mxr,
                sum_bit=sum_bit,
                pbmte=current_pbmte,
            )
            hold = rng.choice([0, 0, 1, 2])
            got = await client.translate_pbmt(va, access, rsp_hold_cycles=hold)
            assert_matches_ref(
                got,
                vaddr=va,
                access=access,
                satp=current_satp,
                priv=priv,
                mprv=mprv,
                mpp=mpp,
                mxr=mxr,
                sum_bit=sum_bit,
                pbmte=current_pbmte,
                mem=mem,
                pmp_allow_fn=pmp_fn,
                bus_fault_addrs=bus_faulted,
                context=f"rand op={op}",
            )
    finally:
        bfm.stop()


# ============================================================================
# Milestone 2: Unified FF TLB + SFENCE.VMA
# ============================================================================


@cocotb.test()
async def test_tlb_hit_avoids_ptw_and_rechecks_permissions(dut):
    """TLB hits issue 0 PTW reads for 4K/2M/1G pages and dynamically recheck CSR/perms."""
    await reset_dut(dut)
    satp, mem = build_standard_sv39_tree()
    # Add an execute-only U=1 page (A=1, D=0) at VA 0x3000 to verify dynamic MXR/SUM/D checks.
    l0_lo_pa = 0x8000_3000
    mem[l0_lo_pa + (3 << 3)] = make_pte(0x80030, v=1, r=0, w=0, x=1, u=1, a=1, d=0)
    # Add a writable U=0 page with A=1, D=0 at VA 0x4000.
    mem[l0_lo_pa + (4 << 3)] = make_pte(0x80040, v=1, r=1, w=1, x=0, u=0, a=1, d=0)

    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)

        # Warm 4 KiB, 2 MiB, and 1 GiB entries (each walks once on miss).
        assert (await client.translate(0x0000_1000, ACCESS_LOAD)) == (0x8001_0000, FAULT_NONE, False)
        assert (await client.translate(0x0040_0000, ACCESS_LOAD)) == (0x8020_0000, FAULT_NONE, False)
        assert (await client.translate(0x4000_0000, ACCESS_LOAD)) == (0x8000_0000, FAULT_NONE, False)

        # Repeat hits at different offsets inside the SAME 4K / 2M / 1G pages -> 0 PTW reads!
        bfm.clear_counters()
        assert (await client.translate(0x0000_1FF8, ACCESS_STORE)) == (0x8001_0FF8, FAULT_NONE, False)
        assert (await client.translate(0x005F_E124, ACCESS_FETCH)) == (0x803F_E124, FAULT_NONE, False)
        assert (await client.translate(0x7FFF_FABC, ACCESS_LOAD)) == (0xBFFF_FABC, FAULT_NONE, False)
        assert bfm.read_count == 0, f"Expected 0 PTW reads on TLB hits, saw {bfm.read_count}"

        # Dynamic SUM / MXR / priv recheck on a cached U=1, X-only page (VA 0x3000):
        # Warm via U-mode Fetch (legal).
        client.set_csr(satp=satp, priv=PRIV_U, mxr=False, sum_bit=False)
        assert (await client.translate(0x3004, ACCESS_FETCH)) == (0x8003_0004, FAULT_NONE, False)

        bfm.clear_counters()
        # U-mode Load with MXR=0 -> PageFault; with MXR=1 -> Hit & Succeed (0 PTW reads)!
        assert (await client.translate(0x3008, ACCESS_LOAD))[1] == FAULT_PAGE
        client.set_csr(satp=satp, priv=PRIV_U, mxr=True, sum_bit=False)
        assert (await client.translate(0x3008, ACCESS_LOAD)) == (0x8003_0008, FAULT_NONE, False)
        # S-mode Load with MXR=1, SUM=0 -> PageFault; with SUM=1 -> Hit & Succeed!
        client.set_csr(satp=satp, priv=PRIV_S, mxr=True, sum_bit=False)
        assert (await client.translate(0x300C, ACCESS_LOAD))[1] == FAULT_PAGE
        client.set_csr(satp=satp, priv=PRIV_S, mxr=True, sum_bit=True)
        assert (await client.translate(0x300C, ACCESS_LOAD)) == (0x8003_000C, FAULT_NONE, False)
        # S-mode Fetch on U=1 with SUM=1 -> PageFault!
        assert (await client.translate(0x300C, ACCESS_FETCH))[1] == FAULT_PAGE
        assert bfm.read_count == 0, "Dynamic permission checks on cached entry should hit TLB"

        # Cached RW, A=1, D=0 page (VA 0x4000): Load succeeds and caches, Store must PageFault!
        client.set_csr(satp=satp, priv=PRIV_S)
        assert (await client.translate(0x4000, ACCESS_LOAD)) == (0x8004_0000, FAULT_NONE, False)
        assert (await client.translate(0x4000, ACCESS_STORE))[1] == FAULT_PAGE
    finally:
        bfm.stop()


@cocotb.test()
async def test_tlb_sfence_vma_modes_and_global_bit(dut):
    """All 4 SFENCE.VMA modes (global/non-global x all/vaddr), superpage flush, and priority."""
    await reset_dut(dut)
    l2_pa = 0x8060_0000
    l1_pa = 0x8060_1000
    l0_pa = 0x8060_2000
    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12)

    va_ng_a = make_sv39_va(0, 0, 1, 0x10)  # 4K non-global
    va_ng_b = make_sv39_va(0, 0, 2, 0x20)  # 4K non-global
    va_gl_c = make_sv39_va(0, 0, 3, 0x30)  # 4K global (leaf G=1)
    va_gl_d = make_sv39_va(2, 0, 0, 0x40)  # 4K global via non-leaf G=1
    va_2m = make_sv39_va(0, 2, 5, 0x50)    # 2M non-global superpage

    l1_gl_pa = 0x8060_3000
    l0_gl_pa = 0x8060_4000

    mem = {
        l2_pa + (0 << 3): make_pte(l1_pa >> 12, v=1),
        l1_pa + (0 << 3): make_pte(l0_pa >> 12, v=1),
        l0_pa + (1 << 3): make_pte(0x80010, v=1, r=1, w=1, a=1, d=1, g=0),
        l0_pa + (2 << 3): make_pte(0x80020, v=1, r=1, w=1, a=1, d=1, g=0),
        l0_pa + (3 << 3): make_pte(0x80030, v=1, r=1, w=1, a=1, d=1, g=1),
        l1_pa + (2 << 3): make_pte(0x80200, v=1, r=1, w=1, a=1, d=1, g=0),
        # Non-leaf G=1 propagates global attribute to leaf at va_gl_d.
        l2_pa + (2 << 3): make_pte(l1_gl_pa >> 12, v=1, g=1),
        l1_gl_pa + (0 << 3): make_pte(l0_gl_pa >> 12, v=1, g=0),
        l0_gl_pa + (0 << 3): make_pte(0x80040, v=1, r=1, w=1, a=1, d=1, g=0),
    }

    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)

        # Warm all 5 entries into the TLB.
        assert (await client.translate(va_ng_a, ACCESS_LOAD)) == (0x8001_0010, FAULT_NONE, False)
        assert (await client.translate(va_ng_b, ACCESS_LOAD)) == (0x8002_0020, FAULT_NONE, False)
        assert (await client.translate(va_gl_c, ACCESS_LOAD)) == (0x8003_0030, FAULT_NONE, False)
        assert (await client.translate(va_gl_d, ACCESS_LOAD)) == (0x8004_0040, FAULT_NONE, False)
        assert (await client.translate(va_2m, ACCESS_LOAD)) == (0x8020_5050, FAULT_NONE, False)

        # Mutate ALL underlying PTEs in memory to point to new PAs.
        bfm.mem[l0_pa + (1 << 3)] = make_pte(0x80110, v=1, r=1, w=1, a=1, d=1, g=0)
        bfm.mem[l0_pa + (2 << 3)] = make_pte(0x80120, v=1, r=1, w=1, a=1, d=1, g=0)
        bfm.mem[l0_pa + (3 << 3)] = make_pte(0x80130, v=1, r=1, w=1, a=1, d=1, g=1)
        bfm.mem[l0_gl_pa + (0 << 3)] = make_pte(0x80140, v=1, r=1, w=1, a=1, d=1, g=0)
        bfm.mem[l1_pa + (2 << 3)] = make_pte(0x80400, v=1, r=1, w=1, a=1, d=1, g=0)

        # Mode 1: vaddr_valid=True, flush_global=False (rs1!=0, rs2!=0)
        #   - On va_ng_a (G=0): MUST flush va_ng_a only; va_ng_b stays cached.
        #   - On va_gl_c (G=1): MUST preserve va_gl_c (still old PA 0x8003_0030)!
        await client.sfence(vaddr_valid=True, flush_global=False, vaddr=va_ng_a)
        await client.sfence(vaddr_valid=True, flush_global=False, vaddr=va_gl_c)
        assert (await client.translate(va_ng_a, ACCESS_LOAD)) == (0x8011_0010, FAULT_NONE, False)
        bfm.clear_counters()
        assert (await client.translate(va_ng_b, ACCESS_LOAD)) == (0x8002_0020, FAULT_NONE, False)
        assert (await client.translate(va_gl_c, ACCESS_LOAD)) == (0x8003_0030, FAULT_NONE, False)
        assert bfm.read_count == 0

        # Mode 2: vaddr_valid=True, flush_global=True (rs1!=0, rs2==0)
        #   - Flush va_gl_c (G=1) -> must now re-walk to 0x8013_0030.
        #   - Flush 2M superpage using a DIFFERENT offset inside the same 2M region!
        await client.sfence(vaddr_valid=True, flush_global=True, vaddr=va_gl_c)
        await client.sfence(
            vaddr_valid=True, flush_global=True, vaddr=make_sv39_va(0, 2, 0x1AB, 0x999)
        )
        assert (await client.translate(va_gl_c, ACCESS_LOAD)) == (0x8013_0030, FAULT_NONE, False)
        assert (await client.translate(va_2m, ACCESS_LOAD)) == (0x8040_5050, FAULT_NONE, False)

        # Mode 3: vaddr_valid=False, flush_global=False (rs1==0, rs2!=0)
        #   - Flushes all G=0 (va_ng_b -> 0x8012_0020), preserves G=1 (va_gl_d -> still 0x8004_0040)!
        await client.sfence(vaddr_valid=False, flush_global=False)
        bfm.clear_counters()
        assert (await client.translate(va_gl_d, ACCESS_LOAD)) == (0x8004_0040, FAULT_NONE, False)
        assert bfm.read_count == 0
        assert (await client.translate(va_ng_b, ACCESS_LOAD)) == (0x8012_0020, FAULT_NONE, False)
        assert bfm.read_count == 3

        # Mode 4: vaddr_valid=False, flush_global=True (rs1==0, rs2==0)
        #   - Flushes EVERYTHING including G=1 (va_gl_d -> 0x8014_0040)!
        await client.sfence(vaddr_valid=False, flush_global=True)
        assert (await client.translate(va_gl_d, ACCESS_LOAD)) == (0x8014_0040, FAULT_NONE, False)

        # Verify simultaneous sfence_valid + req_valid in Idle gives priority to sfence_valid.
        dut.req_valid.value = 1
        dut.req_vaddr.value = va_ng_a
        dut.req_access.value = ACCESS_LOAD
        dut.sfence_valid.value = 1
        dut.sfence_vaddr_valid.value = 0
        dut.sfence_flush_global.value = 1
        await settle()
        assert int(dut.sfence_ready.value) == 1
        assert int(dut.req_ready.value) == 0
        await step(dut, 1)
        dut.sfence_valid.value = 0
        dut.req_valid.value = 0
        await settle()
    finally:
        bfm.stop()


@cocotb.test()
async def test_tlb_capacity_replacement_and_satp_switch(dut):
    """Overflowing TLB capacity evicts cleanly; faulting PTEs are never cached."""
    await reset_dut(dut)
    l2_pa = 0x8070_0000
    l1_pa = 0x8070_1000
    l0_pa = 0x8070_2000
    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12)

    mem: dict[int, int] = {
        l2_pa: make_pte(l1_pa >> 12, v=1),
        l1_pa: make_pte(l0_pa >> 12, v=1),
    }
    # Map 24 distinct 4 KiB pages (> 16-entry TLB).
    for i in range(24):
        mem[l0_pa + (i << 3)] = make_pte(0x80100 + i, v=1, r=1, w=1, a=1, d=1)
    # Page 30 starts invalid (V=0) to prove faulting translations are NEVER cached.
    mem[l0_pa + (30 << 3)] = make_pte(0x80200, v=0, r=1, a=1)

    bfm = PtwResponderBfm(dut, mem=mem)
    bfm.start()
    client = MmuClient(dut)
    try:
        client.set_csr(satp=satp, priv=PRIV_S)

        # Faulting translation on page 30 -> PageFault; then upgrade PTE to V=1
        # WITHOUT SFENCE.VMA: must re-walk and succeed (negative caching forbidden).
        va30 = make_sv39_va(0, 0, 30, 0x44)
        assert (await client.translate(va30, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l0_pa + (30 << 3)] = make_pte(0x80200, v=1, r=1, a=1)
        assert (await client.translate(va30, ACCESS_LOAD)) == (0x8020_0044, FAULT_NONE, False)

        # Translate all 24 pages twice; every single translation must return exact PA.
        for _round in range(2):
            for i in range(24):
                va = make_sv39_va(0, 0, i, i * 8)
                got = await client.translate(va, ACCESS_LOAD)
                assert got == (((0x80100 + i) << 12) | (i * 8), FAULT_NONE, False)

        # Immediately re-translating the most recent 8 pages should hit TLB (0 PTW reads).
        bfm.clear_counters()
        for i in range(16, 24):
            va = make_sv39_va(0, 0, i, 0x100)
            got = await client.translate(va, ACCESS_LOAD)
            assert got == (((0x80100 + i) << 12) | 0x100, FAULT_NONE, False)
        assert bfm.read_count == 0, (
            f"Expected 0 PTW reads for 8 recently translated pages, saw {bfm.read_count}"
        )
    finally:
        bfm.stop()


# ============================================================================
# Svpbmt v1.0 (Page-Based Memory Types for Sv39)
# ============================================================================


@cocotb.test()
async def test_svpbmt_leaf_nonleaf_tlb_and_priority(dut):
    """Svpbmt v1.0: PBMTE=0/1 gating, 4K/2M/1G PBMT, reserved 11 & non-leaf faults, TLB & walk isolation."""
    await reset_dut(dut)
    l2_pa = 0x8080_0000
    l1_pa = 0x8080_1000
    l0_pa = 0x8080_2000
    l1_bad_pa = 0x8080_3000
    l0_bad_pa = 0x8080_4000
    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12)

    va_4k_pma = make_sv39_va(0, 0, 1, 0x110)
    va_4k_nc = make_sv39_va(0, 0, 2, 0x220)
    va_4k_io = make_sv39_va(0, 0, 3, 0x330)
    va_4k_rsvd = make_sv39_va(0, 0, 4, 0x440)
    va_4k_rsvd_hi_pa = make_sv39_va(0, 0, 5, 0x550)
    va_4k_bit63 = make_sv39_va(0, 0, 6, 0x660)
    va_4k_res54 = make_sv39_va(0, 0, 7, 0x770)
    va_2m_nc = make_sv39_va(0, 2, 11, 0x128)
    va_2m_io = make_sv39_va(0, 3, 19, 0x238)
    va_2m_rsvd = make_sv39_va(0, 4, 0, 0x000)
    va_1g_io = make_sv39_va(1, 5, 9, 0xABC)
    va_1g_rsvd = make_sv39_va(2, 0, 0, 0x000)
    va_nonleaf_l2_pbmt = make_sv39_va(3, 0, 0, 0x010)
    va_nonleaf_l1_pbmt = make_sv39_va(0, 5, 0, 0x020)

    mem: dict[int, int] = {
        l2_pa + (0 << 3): make_pte(l1_pa >> 12, v=1),
        l1_pa + (0 << 3): make_pte(l0_pa >> 12, v=1),
        # 4 KiB leaves: PMA, NC, IO, reserved 11, reserved 11 + >4GiB PA, bit63/bit54 + NC.
        l0_pa + (1 << 3): make_pte(0x80010, v=1, r=1, w=1, x=1, a=1, d=1, pbmt=PBMT_PMA),
        l0_pa + (2 << 3): make_pte(0x80020, v=1, r=1, w=1, x=1, a=1, d=1, pbmt=PBMT_NC),
        l0_pa + (3 << 3): make_pte(0x80030, v=1, r=1, w=1, x=1, a=1, d=1, pbmt=PBMT_IO),
        l0_pa + (4 << 3): make_pte(0x80040, v=1, r=1, w=1, x=1, a=1, d=1, pbmt=PBMT_RESERVED),
        l0_pa + (5 << 3): make_pte((1 << 20) | 0x80050, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_RESERVED),
        l0_pa + (6 << 3): make_pte(0x80060, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_NC, reserved_hi=0x200),
        l0_pa + (7 << 3): make_pte(0x80070, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_IO, reserved_hi=0x001),
        # 2 MiB megapages: NC, IO, reserved 11.
        l1_pa + (2 << 3): make_pte(0x80200, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_NC),
        l1_pa + (3 << 3): make_pte(0x80400, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_IO),
        l1_pa + (4 << 3): make_pte(0x80600, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_RESERVED),
        # 1 GiB gigapages: IO, reserved 11.
        l2_pa + (1 << 3): make_pte(0x80000, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_IO),
        l2_pa + (2 << 3): make_pte(0x40000, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_RESERVED),
        # Non-leaf PTEs with nonzero PBMT (must ALWAYS PageFault, even with PBMTE=1).
        l2_pa + (3 << 3): make_pte((1 << 20) | (l1_bad_pa >> 12), v=1, pbmt=PBMT_NC),
        l1_pa + (5 << 3): make_pte(l0_bad_pa >> 12, v=1, pbmt=PBMT_IO),
        l0_bad_pa + (0 << 3): make_pte(0x80090, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_PMA),
    }

    bfm = PtwResponderBfm(dut, mem=mem, latency_fn=lambda _a: 2)
    bfm.start()
    client = MmuClient(dut)
    try:
        # 1. menvcfg.PBMTE == 0: PMA succeeds with rsp_pbmt=0; NC/IO/11 & non-leaf PBMT all PageFault!
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=False)
        got = await client.translate_pbmt(va_4k_pma, ACCESS_LOAD, rsp_hold_cycles=2)
        assert got == (0x8001_0110, FAULT_NONE, False, PBMT_PMA)
        for bad_va in (
            va_4k_nc, va_4k_io, va_4k_rsvd, va_2m_nc, va_2m_io, va_1g_io,
            va_nonleaf_l2_pbmt, va_nonleaf_l1_pbmt,
        ):
            got = await client.translate_pbmt(bad_va, ACCESS_LOAD)
            assert got[1] == FAULT_PAGE, f"PBMTE=0 must PageFault on {bad_va:#x}, got={got}"

        # 2. menvcfg.PBMTE == 1: PMA/NC/IO succeed on 4K/2M/1G with exact rsp_pbmt;
        #    reserved 11, non-leaf PBMT, bit 63, and bits [60:54] all PageFault (priority over AccessFault)!
        await client.sfence(vaddr_valid=False, flush_global=True)
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=True)

        assert (await client.translate_pbmt(va_4k_pma, ACCESS_LOAD, rsp_hold_cycles=2)) == (
            0x8001_0110, FAULT_NONE, False, PBMT_PMA
        )
        assert (await client.translate_pbmt(va_4k_nc, ACCESS_LOAD, rsp_hold_cycles=2)) == (
            0x8002_0220, FAULT_NONE, False, PBMT_NC
        )
        assert (await client.translate_pbmt(va_4k_io, ACCESS_STORE, rsp_hold_cycles=2)) == (
            0x8003_0330, FAULT_NONE, False, PBMT_IO
        )
        assert (await client.translate_pbmt(va_2m_nc, ACCESS_LOAD)) == (
            0x8020_B128, FAULT_NONE, False, PBMT_NC
        )
        assert (await client.translate_pbmt(va_2m_io, ACCESS_STORE)) == (
            0x8041_3238, FAULT_NONE, False, PBMT_IO
        )
        assert (await client.translate_pbmt(va_1g_io, ACCESS_LOAD)) == (
            0x80A0_9ABC, FAULT_NONE, False, PBMT_IO
        )

        # Reserved PBMT=11 (including with PA >= 4 GiB), bit63/bits[60:54], and non-leaf PBMT -> PageFault!
        for bad_va in (
            va_4k_rsvd, va_4k_rsvd_hi_pa, va_4k_bit63, va_4k_res54,
            va_2m_rsvd, va_1g_rsvd, va_nonleaf_l2_pbmt, va_nonleaf_l1_pbmt,
        ):
            got = await client.translate_pbmt(bad_va, ACCESS_LOAD)
            assert got[1] == FAULT_PAGE, f"PBMTE=1 must PageFault on {bad_va:#x}, got={got}"

        # Individual reserved bits pte[60:54] & pte[63] with valid PBMT=NC must all PageFault.
        for bit_off in (0, 1, 2, 3, 4, 5, 6, 9):  # bits 54..60 and 63
            bfm.mem[l0_pa + (7 << 3)] = make_pte(
                0x80070, v=1, r=1, a=1, pbmt=PBMT_NC, reserved_hi=(1 << bit_off)
            )
            got = await client.translate_pbmt(va_4k_res54, ACCESS_LOAD)
            assert got[1] == FAULT_PAGE, f"reserved bit {54 + bit_off} must PageFault"

        # 3. TLB hit returns cached PBMT with 0 PTW reads across 4K, 2M, 1G!
        bfm.clear_counters()
        assert (await client.translate_pbmt(make_sv39_va(0, 0, 1, 0xFF8), ACCESS_FETCH)) == (
            0x8001_0FF8, FAULT_NONE, False, PBMT_PMA
        )
        assert (await client.translate_pbmt(make_sv39_va(0, 0, 2, 0xEE0), ACCESS_STORE)) == (
            0x8002_0EE0, FAULT_NONE, False, PBMT_NC
        )
        assert (await client.translate_pbmt(make_sv39_va(0, 0, 3, 0xDD0), ACCESS_LOAD)) == (
            0x8003_0DD0, FAULT_NONE, False, PBMT_IO
        )
        assert (await client.translate_pbmt(make_sv39_va(0, 2, 0x100, 0x004), ACCESS_LOAD)) == (
            0x8030_0004, FAULT_NONE, False, PBMT_NC
        )
        assert (await client.translate_pbmt(make_sv39_va(1, 0x1F, 0x22, 0x008), ACCESS_STORE)) == (
            0x83E2_2008, FAULT_NONE, False, PBMT_IO
        )
        assert bfm.read_count == 0, f"Expected 0 PTW reads on PBMT TLB hits, got {bfm.read_count}"

        # 4. Bare / M-mode always returns PBMT=0; M-mode MPRV=1 MPP=S returns 0 for Fetch and cached IO for Load!
        client.set_csr(satp=make_satp(SATP_MODE_BARE, 0), priv=PRIV_S, pbmte=True)
        assert (await client.translate_pbmt(0x8003_0000, ACCESS_LOAD)) == (
            0x8003_0000, FAULT_NONE, False, PBMT_PMA
        )
        client.set_csr(satp=satp, priv=PRIV_M, mprv=False, mpp=PRIV_S, pbmte=True)
        assert (await client.translate_pbmt(va_4k_io & MASK32, ACCESS_LOAD)) == (
            va_4k_io & MASK32, FAULT_NONE, True, PBMT_PMA
        )
        client.set_csr(satp=satp, priv=PRIV_M, mprv=True, mpp=PRIV_S, pbmte=True)
        assert (await client.translate_pbmt(0x0000_3330, ACCESS_FETCH)) == (
            0x0000_3330, FAULT_NONE, True, PBMT_PMA
        )
        bfm.clear_counters()
        assert (await client.translate_pbmt(va_4k_io, ACCESS_LOAD)) == (
            0x8003_0330, FAULT_NONE, False, PBMT_IO
        )
        assert bfm.read_count == 0

        # 5. Disable PBMTE + SFENCE.VMA -> previously valid NC/IO pages now PageFault!
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=False)
        await client.sfence(vaddr_valid=False, flush_global=True)
        assert (await client.translate_pbmt(va_4k_nc, ACCESS_LOAD))[1] == FAULT_PAGE
        assert (await client.translate_pbmt(va_4k_io, ACCESS_LOAD))[1] == FAULT_PAGE

        # 6. Walk context isolation: menvcfg_pbmte is latched on req_accept; toggling it mid-walk has no effect.
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=True)
        dut.req_vaddr.value = va_4k_io
        dut.req_access.value = ACCESS_LOAD
        dut.req_valid.value = 1
        dut.rsp_ready.value = 1
        await settle()
        assert int(dut.req_ready.value) == 1
        await step(dut, 1)  # req_accept latches req_pbmte_r = 1
        dut.req_valid.value = 0
        dut.menvcfg_pbmte.value = 0  # drop live input mid-walk!
        for _ in range(MAX_WAIT_CYCLES):
            if int(dut.rsp_valid.value) == 1:
                break
            await step(dut, 1)
        else:
            raise AssertionError("Timed out waiting for mid-walk isolated Svpbmt response")
        assert int(dut.rsp_fault.value) == FAULT_NONE
        assert (int(dut.rsp_paddr.value) & MASK32) == 0x8003_0330
        assert (int(dut.rsp_pbmt.value) & 0x3) == PBMT_IO
        await step(dut, 1)
    finally:
        bfm.stop()


# ============================================================================
# Svvptc v1.0 (Obviating Memory-Management Instructions after Marking PTEs Valid)
# ============================================================================


@cocotb.test()
async def test_svvptc_invalid_to_valid_without_sfence(dut):
    """Svvptc v1.0: zero-SFENCE.VMA invalid->valid at L2/L1/L0 (4K/2M/1G), S & U modes, plus D=0->D=1 boundary."""
    await reset_dut(dut)

    # Physical page-table layout in DDR3 space:
    l2_pa = 0x8090_0000
    l1_0_pa = 0x8090_1000  # vpn2 = 0
    l1_1_pa = 0x8090_2000  # vpn2 = 1 (initially V=0 at L2)
    l0_0_pa = 0x8090_3000  # vpn2 = 0, vpn1 = 0
    l0_1_pa = 0x8090_4000  # vpn2 = 0, vpn1 = 1 (initially V=0 at L1)
    l0_2_pa = 0x8090_5000  # vpn2 = 1, vpn1 = 0 (behind L2 V=0)
    l0_bad_nonleaf_pa = 0x8090_6000  # vpn2 = 0, vpn1 = 2 (initially non-leaf A=1)
    satp = make_satp(SATP_MODE_SV39, l2_pa >> 12)

    mem: dict[int, int] = {
        # Active L2[0] -> L1_0, L1_0[0] -> L0_0
        l2_pa + (0 << 3): make_pte(l1_0_pa >> 12, v=1),
        l1_0_pa + (0 << 3): make_pte(l0_0_pa >> 12, v=1),
        # Pre-populated children behind initially-invalid L1_0[1] (V=0)
        l1_0_pa + (1 << 3): make_pte(l0_1_pa >> 12, v=0),
        l0_1_pa + (0 << 3): make_pte(0x80310, v=1, r=1, w=1, x=1, a=1, d=1),        # S 4K
        l0_1_pa + (1 << 3): make_pte(0x80311, v=1, r=1, w=1, x=1, u=1, a=1, d=1),   # U 4K
        # Initially-invalid L1 2 MiB superpages (S & U)
        l1_0_pa + (4 << 3): make_pte(0x80400, v=0, r=1, w=1, x=1, a=1, d=1),
        l1_0_pa + (5 << 3): make_pte(0x80600, v=0, r=1, w=1, x=1, u=1, a=1, d=1),
        # Initially-invalid L2[1] non-leaf -> L1_1 -> L0_2 (children already valid)
        l2_pa + (1 << 3): make_pte(l1_1_pa >> 12, v=0),
        l1_1_pa + (0 << 3): make_pte(l0_2_pa >> 12, v=1),
        l0_2_pa + (0 << 3): make_pte(0x80320, v=1, r=1, w=1, x=1, a=1, d=1),        # S 4K
        l0_2_pa + (1 << 3): make_pte(0x80321, v=1, r=1, w=1, x=1, u=1, a=1, d=1),   # U 4K
        # Initially-invalid L2 1 GiB gigapages (S & U)
        l2_pa + (2 << 3): make_pte(0x80000, v=0, r=1, w=1, x=1, a=1, d=1),
        l2_pa + (3 << 3): make_pte(0x80000, v=0, r=1, w=1, x=1, u=1, a=1, d=1),
        # Malformed non-leaf (A=1) at L1_0[2] -> L0_bad_nonleaf
        l1_0_pa + (2 << 3): make_pte(l0_bad_nonleaf_pa >> 12, v=1, a=1),
        l0_bad_nonleaf_pa + (0 << 3): make_pte(0x80330, v=1, r=1, w=1, a=1, d=1),
        # Misaligned 2 MiB leaf at L1_0[6] (ppn[8:0] = 3 != 0)
        l1_0_pa + (6 << 3): make_pte(0x80803, v=1, r=1, w=1, a=1, d=1),
    }

    # Phase 1 L0 V=0 entries (6 distinct pages: S Fetch/Load/Store + U Fetch/Load/Store)
    l0_phase1_specs = [
        (1, PRIV_S, ACCESS_FETCH, 0x80101, dict(r=0, w=0, x=1, u=0, a=1, d=0)),
        (2, PRIV_S, ACCESS_LOAD,  0x80102, dict(r=1, w=0, x=0, u=0, a=1, d=0)),
        (3, PRIV_S, ACCESS_STORE, 0x80103, dict(r=1, w=1, x=0, u=0, a=1, d=1)),
        (4, PRIV_U, ACCESS_FETCH, 0x80104, dict(r=0, w=0, x=1, u=1, a=1, d=0)),
        (5, PRIV_U, ACCESS_LOAD,  0x80105, dict(r=1, w=0, x=0, u=1, a=1, d=0)),
        (6, PRIV_U, ACCESS_STORE, 0x80106, dict(r=1, w=1, x=0, u=1, a=1, d=1)),
    ]
    for vpn0, _priv, _acc, ppn, flags in l0_phase1_specs:
        mem[l0_0_pa + (vpn0 << 3)] = make_pte(ppn, v=0, **flags)

    # Phase 4 malformed / PBMT-invalid / Svade A=0 L0 entries
    mem[l0_0_pa + (10 << 3)] = make_pte(0x80110, v=1, r=0, w=1, a=1, d=1)  # reserved W=1,R=0
    mem[l0_0_pa + (11 << 3)] = make_pte(0x80111, v=1, r=1, w=1, a=1, d=1, reserved_hi=0x200)  # pte[63]=1
    mem[l0_0_pa + (12 << 3)] = make_pte(0x80112, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_RESERVED)
    mem[l0_0_pa + (13 << 3)] = make_pte(0x80113, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_IO)  # invalid when PBMTE=0
    mem[l0_0_pa + (14 << 3)] = make_pte(0x80114, v=1, r=1, w=1, x=1, a=0, d=0)  # Svade A=0

    # Phase 5 architectural boundary entries (valid leaves cached on Load)
    mem[l0_0_pa + (20 << 3)] = make_pte(0x80120, v=1, r=1, w=1, a=1, d=0)  # V=1, A=1, D=0
    mem[l0_0_pa + (21 << 3)] = make_pte(0x80121, v=1, r=1, w=0, a=1, d=0)  # V=1, RO (W=0)

    bfm = PtwResponderBfm(dut, mem=mem, latency_fn=lambda _a: 1)
    bfm.start()
    client = MmuClient(dut)
    try:
        # ------------------------------------------------------------------
        # Phase 1: L0 V=0 -> V=1 (4 KiB leaf), Fetch/Load/Store in S & U, ZERO SFENCE.VMA
        # ------------------------------------------------------------------
        for vpn0, priv, acc, ppn, flags in l0_phase1_specs:
            va = make_sv39_va(0, 0, vpn0, 0x108)
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            bfm.clear_counters()
            got_fault = await client.translate(va, acc)
            assert got_fault[1] == FAULT_PAGE, f"L0 V=0 must PageFault (vpn0={vpn0}, priv={priv}, acc={acc})"
            assert bfm.read_count == 3

            # Mark valid with ZERO SFENCE.VMA -> must re-walk immediately and succeed!
            bfm.mem[l0_0_pa + (vpn0 << 3)] = make_pte(ppn, v=1, **flags)
            bfm.clear_counters()
            got_ok = await client.translate(va, acc)
            assert got_ok == ((ppn << 12) | 0x108, FAULT_NONE, False), (
                f"Svvptc L0 V=0->V=1 failed without SFENCE.VMA: {got_ok}"
            )
            assert bfm.read_count == 3

            # Now cached in TLB: second translation at different offset issues 0 PTW reads.
            bfm.clear_counters()
            got_hit = await client.translate(make_sv39_va(0, 0, vpn0, 0x240), acc)
            assert got_hit == ((ppn << 12) | 0x240, FAULT_NONE, False)
            assert bfm.read_count == 0

        # ------------------------------------------------------------------
        # Phase 2: L1 V=0 -> V=1 (non-leaf pointer AND 2 MiB megapage), S & U, ZERO SFENCE.VMA
        # ------------------------------------------------------------------
        # 2a. L1 non-leaf V=0 -> V=1 (proves zero page-walk / non-leaf cache)
        va_l1ptr_s = make_sv39_va(0, 1, 0, 0x040)
        va_l1ptr_u = make_sv39_va(0, 1, 1, 0x080)
        for priv, va in ((PRIV_S, va_l1ptr_s), (PRIV_U, va_l1ptr_u)):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            for acc in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                bfm.clear_counters()
                assert (await client.translate(va, acc))[1] == FAULT_PAGE
                assert bfm.read_count == 2, "L1 V=0 walk must stop after L2 + L1"

        bfm.mem[l1_0_pa + (1 << 3)] = make_pte(l0_1_pa >> 12, v=1)
        for priv, va, exp_pa in (
            (PRIV_S, va_l1ptr_s, 0x8031_0040),
            (PRIV_U, va_l1ptr_u, 0x8031_1080),
        ):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_FETCH)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 3, "First access after L1 non-leaf V=0->V=1 must walk L2->L1->L0"
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_LOAD)) == (exp_pa, FAULT_NONE, False)
            assert (await client.translate(va, ACCESS_STORE)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 0

        # 2b. L1 2 MiB megapage V=0 -> V=1 in S & U modes
        va_2m_s = make_sv39_va(0, 4, 0x15, 0x320)
        va_2m_u = make_sv39_va(0, 5, 0x2A, 0x640)
        for priv, va in ((PRIV_S, va_2m_s), (PRIV_U, va_2m_u)):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            for acc in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                bfm.clear_counters()
                assert (await client.translate(va, acc))[1] == FAULT_PAGE
                assert bfm.read_count == 2

        bfm.mem[l1_0_pa + (4 << 3)] = make_pte(0x80400, v=1, r=1, w=1, x=1, a=1, d=1)
        bfm.mem[l1_0_pa + (5 << 3)] = make_pte(0x80600, v=1, r=1, w=1, x=1, u=1, a=1, d=1)
        for priv, va, exp_pa in (
            (PRIV_S, va_2m_s, 0x8041_5320),
            (PRIV_U, va_2m_u, 0x8062_A640),
        ):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_LOAD)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 2
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_FETCH)) == (exp_pa, FAULT_NONE, False)
            assert (await client.translate(va, ACCESS_STORE)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 0

        # ------------------------------------------------------------------
        # Phase 3: L2 V=0 -> V=1 (non-leaf pointer AND 1 GiB gigapage), S & U, ZERO SFENCE.VMA
        # ------------------------------------------------------------------
        # 3a. L2 non-leaf V=0 -> V=1
        va_l2ptr_s = make_sv39_va(1, 0, 0, 0x050)
        va_l2ptr_u = make_sv39_va(1, 0, 1, 0x090)
        for priv, va in ((PRIV_S, va_l2ptr_s), (PRIV_U, va_l2ptr_u)):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            for acc in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                bfm.clear_counters()
                assert (await client.translate(va, acc))[1] == FAULT_PAGE
                assert bfm.read_count == 1, "L2 V=0 walk must stop after L2"

        bfm.mem[l2_pa + (1 << 3)] = make_pte(l1_1_pa >> 12, v=1)
        for priv, va, exp_pa in (
            (PRIV_S, va_l2ptr_s, 0x8032_0050),
            (PRIV_U, va_l2ptr_u, 0x8032_1090),
        ):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_STORE)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 3
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_FETCH)) == (exp_pa, FAULT_NONE, False)
            assert (await client.translate(va, ACCESS_LOAD)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 0

        # 3b. L2 1 GiB gigapage V=0 -> V=1 in S & U modes
        va_1g_s = make_sv39_va(2, 0x03, 0x07, 0x120)
        va_1g_u = make_sv39_va(3, 0x05, 0x09, 0x240)
        for priv, va in ((PRIV_S, va_1g_s), (PRIV_U, va_1g_u)):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            for acc in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
                bfm.clear_counters()
                assert (await client.translate(va, acc))[1] == FAULT_PAGE
                assert bfm.read_count == 1

        bfm.mem[l2_pa + (2 << 3)] = make_pte(0x80000, v=1, r=1, w=1, x=1, a=1, d=1)
        bfm.mem[l2_pa + (3 << 3)] = make_pte(0x80000, v=1, r=1, w=1, x=1, u=1, a=1, d=1)
        for priv, va, exp_pa in (
            (PRIV_S, va_1g_s, 0x8060_7120),
            (PRIV_U, va_1g_u, 0x80A0_9240),
        ):
            client.set_csr(satp=satp, priv=priv, pbmte=True)
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_FETCH)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 1
            bfm.clear_counters()
            assert (await client.translate(va, ACCESS_LOAD)) == (exp_pa, FAULT_NONE, False)
            assert (await client.translate(va, ACCESS_STORE)) == (exp_pa, FAULT_NONE, False)
            assert bfm.read_count == 0

        # ------------------------------------------------------------------
        # Phase 4: Malformed / PBMT-invalid / Svade A=0 -> valid WITHOUT SFENCE.VMA
        # ------------------------------------------------------------------
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=True)

        # 4a. Reserved W=1, R=0 -> valid
        va_rw_bad = make_sv39_va(0, 0, 10, 0x010)
        assert (await client.translate(va_rw_bad, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l0_0_pa + (10 << 3)] = make_pte(0x80110, v=1, r=1, w=1, a=1, d=1)
        assert (await client.translate(va_rw_bad, ACCESS_STORE)) == (0x8011_0010, FAULT_NONE, False)

        # 4b. Reserved pte[63]=1 -> valid
        va_hi_bad = make_sv39_va(0, 0, 11, 0x020)
        assert (await client.translate(va_hi_bad, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l0_0_pa + (11 << 3)] = make_pte(0x80111, v=1, r=1, w=1, a=1, d=1)
        assert (await client.translate(va_hi_bad, ACCESS_LOAD)) == (0x8011_1020, FAULT_NONE, False)

        # 4c. PBMT=RESERVED(11) with PBMTE=1 -> valid PBMT=NC
        va_pbmt_rsvd = make_sv39_va(0, 0, 12, 0x030)
        assert (await client.translate_pbmt(va_pbmt_rsvd, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l0_0_pa + (12 << 3)] = make_pte(0x80112, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_NC)
        assert (await client.translate_pbmt(va_pbmt_rsvd, ACCESS_LOAD)) == (
            0x8011_2030, FAULT_NONE, False, PBMT_NC
        )

        # 4d. PBMT=IO with PBMTE=0 -> valid PBMT=PMA
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=False)
        va_pbmt_dis = make_sv39_va(0, 0, 13, 0x040)
        assert (await client.translate_pbmt(va_pbmt_dis, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l0_0_pa + (13 << 3)] = make_pte(0x80113, v=1, r=1, w=1, a=1, d=1, pbmt=PBMT_PMA)
        assert (await client.translate_pbmt(va_pbmt_dis, ACCESS_LOAD)) == (
            0x8011_3040, FAULT_NONE, False, PBMT_PMA
        )
        client.set_csr(satp=satp, priv=PRIV_S, pbmte=True)

        # 4e. Misaligned 2 MiB superpage -> aligned 2 MiB superpage
        va_2m_mis = make_sv39_va(0, 6, 0x02, 0x050)
        assert (await client.translate(va_2m_mis, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l1_0_pa + (6 << 3)] = make_pte(0x80800, v=1, r=1, w=1, a=1, d=1)
        assert (await client.translate(va_2m_mis, ACCESS_LOAD)) == (0x8080_2050, FAULT_NONE, False)

        # 4f. Malformed non-leaf (A=1) -> clean non-leaf
        va_nl_bad = make_sv39_va(0, 2, 0, 0x060)
        assert (await client.translate(va_nl_bad, ACCESS_LOAD))[1] == FAULT_PAGE
        bfm.mem[l1_0_pa + (2 << 3)] = make_pte(l0_bad_nonleaf_pa >> 12, v=1)
        assert (await client.translate(va_nl_bad, ACCESS_LOAD)) == (0x8033_0060, FAULT_NONE, False)

        # 4g. Svade A=0 leaf -> A=1, D=1 without SFENCE.VMA (never installed while A=0)
        va_a0 = make_sv39_va(0, 0, 14, 0x070)
        for acc in (ACCESS_FETCH, ACCESS_LOAD, ACCESS_STORE):
            assert (await client.translate(va_a0, acc))[1] == FAULT_PAGE
        bfm.mem[l0_0_pa + (14 << 3)] = make_pte(0x80114, v=1, r=1, w=1, x=1, a=1, d=1)
        bfm.clear_counters()
        assert (await client.translate(va_a0, ACCESS_STORE)) == (0x8011_4070, FAULT_NONE, False)
        assert bfm.read_count == 3
        assert (await client.translate(va_a0, ACCESS_FETCH)) == (0x8011_4070, FAULT_NONE, False)
        assert (await client.translate(va_a0, ACCESS_LOAD)) == (0x8011_4070, FAULT_NONE, False)

        # ------------------------------------------------------------------
        # Phase 5: Negative architectural boundary — cached valid leaf STILL needs SFENCE.VMA
        # ------------------------------------------------------------------
        # 5a. Cached V=1, A=1, D=0 leaf upgraded to D=1 without SFENCE.VMA:
        #     Load installs entry with d=0; Store hits TLB (0 PTW reads) and MUST still PageFault!
        va_d0 = make_sv39_va(0, 0, 20, 0x080)
        bfm.clear_counters()
        assert (await client.translate(va_d0, ACCESS_LOAD)) == (0x8012_0080, FAULT_NONE, False)
        assert bfm.read_count == 3

        bfm.mem[l0_0_pa + (20 << 3)] = make_pte(0x80120, v=1, r=1, w=1, a=1, d=1)
        bfm.clear_counters()
        assert (await client.translate(va_d0, ACCESS_STORE))[1] == FAULT_PAGE, (
            "Cached V=1,A=1,D=0 leaf upgraded to D=1 without SFENCE.VMA must still fault on Store"
        )
        assert bfm.read_count == 0, "Cached D=0 entry must hit TLB without walking memory"

        await client.sfence(vaddr_valid=True, flush_global=False, vaddr=va_d0)
        bfm.clear_counters()
        assert (await client.translate(va_d0, ACCESS_STORE)) == (0x8012_0080, FAULT_NONE, False)
        assert bfm.read_count == 3

        # 5b. Cached V=1, RO (W=0) leaf upgraded to RW (W=1, D=1) without SFENCE.VMA:
        #     Store hits TLB (0 PTW reads) and MUST still PageFault until SFENCE.VMA!
        va_ro = make_sv39_va(0, 0, 21, 0x090)
        bfm.clear_counters()
        assert (await client.translate(va_ro, ACCESS_LOAD)) == (0x8012_1090, FAULT_NONE, False)
        assert bfm.read_count == 3

        bfm.mem[l0_0_pa + (21 << 3)] = make_pte(0x80121, v=1, r=1, w=1, a=1, d=1)
        bfm.clear_counters()
        assert (await client.translate(va_ro, ACCESS_STORE))[1] == FAULT_PAGE, (
            "Cached RO leaf upgraded to RW without SFENCE.VMA must still fault on Store"
        )
        assert bfm.read_count == 0

        await client.sfence(vaddr_valid=True, flush_global=False, vaddr=va_ro)
        bfm.clear_counters()
        assert (await client.translate(va_ro, ACCESS_STORE)) == (0x8012_1090, FAULT_NONE, False)
        assert bfm.read_count == 3
    finally:
        bfm.stop()
