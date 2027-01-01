"""Standalone Cocotb bench for the Spade M-mode CSR entity (`ingrid_spade_csr_dut`).

Covers docs/18 §3.1/§3.2/§5/§6/§7: reset values, WARL masks, all eight CSRs,
all six Zicsr operations with zero-source/rd=x0 rules, illegal addresses/ops,
live read-only mip, pending/enable/priority rules, direct/vectored trap
targets, trap-entry/MRET updates, deterministic request priority, and a
contract-derived model cross-check from ``sim/ref/reference.py``.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

from sim.ref.reference import (
    CAUSE_BREAKPOINT,
    CAUSE_ECALL,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_INSN_MISALIGNED,
    CAUSE_LOAD_ACCESS,
    CAUSE_LOAD_MISALIGNED,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_MISALIGNED,
    CAUSE_ECALL_S,
    CAUSE_ECALL_U,
    CSR_ADDRESSES,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPADDR2,
    CSR_PMPADDR3,
    CSR_PMPADDR4,
    CSR_PMPADDR5,
    CSR_PMPADDR6,
    CSR_PMPADDR7,
    CSR_PMPCFG0,
    PMP_CSR_ADDRESSES,
    PMP_CSRS,
    CSR_MARCHID,
    CSR_MCAUSE,
    CSR_MCONFIGPTR,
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
    CSR_CYCLE,
    CSR_INSTRET,
    CSR_MCOUNTEREN,
    CSR_MCOUNTINHIBIT,
    CSR_MCYCLE,
    CSR_MENVCFG,
    CSR_MINSTRET,
    CSR_MTVEC,
    CSR_MVENDORID,
    CSR_SATP,
    CSR_SCAUSE,
    CSR_SCOUNTEREN,
    CSR_SENVCFG,
    CSR_SEPC,
    CSR_SIE,
    CSR_SIP,
    CSR_STIMECMP,
    CSR_SSCRATCH,
    CSR_SSTATUS,
    CSR_STVAL,
    CSR_STVEC,
    CSR_TIME,
    CSR_NAMES,
    CSR_RESETS,
    DELEG_CSRS,
    ENVCFG_CSRS,
    HPMCOUNTER_CSRS,
    MACHINE_INFO_CSRS,
    MHPMCOUNTER_CSRS,
    MHPMEVENT_CSRS,
    ZICNTR_CSRS,
    ZIHPM_CSRS,
    MARCHID_VALUE,
    MCONFIGPTR_VALUE,
    MHARTID_VALUE,
    MIMPID_VALUE,
    MISA_VALUE,
    MVENDORID_VALUE,
    SUPERVISOR_CSRS,
    CSRRCI,
    CSRRWI,
    CSRRC,
    CSRRS,
    CSRRSI,
    CSRRW,
    IRQ_CAUSE_BIT,
    IRQ_CODE_EXTERNAL,
    IRQ_CODE_S_EXTERNAL,
    IRQ_CODE_S_SOFTWARE,
    IRQ_CODE_S_TIMER,
    IRQ_CODE_SOFTWARE,
    IRQ_CODE_TIMER,
    MASK64,
    MIE_MEIE,
    MIE_MSIE,
    MIE_MTIE,
    MIE_SEIE,
    MIE_SSIE,
    MIE_STIE,
    MENVCFG_PBMTE_BIT,
    MENVCFG_STCE_BIT,
    MSTATUS_MIE_BIT,
    MSTATUS_MPIE_BIT,
    MSTATUS_MPRV_BIT,
    MSTATUS_MPP_FIXED,
    MSTATUS_MPP_S,
    MSTATUS_MPP_U,
    MSTATUS_MXR_BIT,
    MSTATUS_SIE_BIT,
    MSTATUS_SPIE_BIT,
    MSTATUS_SPP_BIT,
    MSTATUS_SUM_BIT,
    MSTATUS_TSR_BIT,
    MSTATUS_TVM_BIT,
    MSTATUS_TW_BIT,
    MSTATUS_XL_FIXED,
    SSTATUS_UXL_FIXED,
    csr_mstatus_mpp_warl,
    MachineCsrModel,
    csr_interrupt_cause,
    csr_interrupt_pending,
    csr_mepc_warl,
    csr_menvcfg_warl,
    csr_mie_warl,
    csr_mip_read,
    csr_mstatus_read,
    csr_mtvec_warl,
    csr_trap_target,
)

ALL_CSRS = (
    CSR_MSTATUS,
    CSR_MIE,
    CSR_MTVEC,
    CSR_MSCRATCH,
    CSR_MEPC,
    CSR_MCAUSE,
    CSR_MTVAL,
    CSR_MIP,
)
ALL_OPS = (CSRRW, CSRRS, CSRRC, CSRRWI, CSRRSI, CSRRCI)
ILLEGAL_OPS = (0, 1, 2, 3, 10, 11, 12, 13, 14, 15)
UNSUPPORTED_ADDRS = (
    0x000, 0x15D, 0x181, 0x321, 0x322, 0x345,
    0x3A1, 0x3A2, 0x3A3, 0x3B8, 0x3BF, 0x7C0,
    0xB01, 0xB20, 0xB80, 0xB82, 0xB83, 0xC20, 0xC80, 0xC81, 0xC82, 0xC83,
    0xF10, 0xF16, 0xFFF,
)

STATE_OUTPUTS = (
    "mstatus",
    "mtvec",
    "mepc",
    "mcause",
    "mtval",
    "mie",
    "mip",
    "mscratch",
)


async def _settle() -> None:
    await Timer(1, unit="ns")


def _u64(value: int) -> int:
    return value & MASK64


class CsrBench:
    def __init__(self, dut):
        self.dut = dut

    def drive(self, **kwargs) -> None:
        for name, value in kwargs.items():
            getattr(self.dut, name).value = int(value)

    def drive_defaults(self, *, rst: int = 0) -> None:
        self.drive(
            clk=0,
            rst=rst,
            csr_check=0,
            csr_commit=0,
            csr_op=0,
            csr_address=0,
            csr_source=0,
            csr_source_field=0,
            csr_rd=0,
            trap_valid=0,
            trap_cause=0,
            trap_pc=0,
            trap_tval=0,
            mret_valid=0,
            sret_valid=0,
            irq_software=0,
            irq_timer=0,
            irq_m_external=0,
            irq_s_external=0,
            mtime_value=0,
            instret_retire=0,
        )

    async def tick(self) -> None:
        await _settle()
        self.dut.clk.value = 1
        await _settle()
        self.dut.clk.value = 0
        await _settle()

    async def reset(self, edges: int = 2) -> None:
        self.drive_defaults(rst=1)
        for _ in range(edges):
            await self.tick()
        self.dut.rst.value = 0
        await _settle()

    async def query(
        self,
        op: int,
        address: int,
        *,
        rd: int = 0,
        source: int = 0,
        source_field: int = 0,
        expect_legal: bool | None = None,
    ) -> tuple[int, bool]:
        self.drive(
            csr_check=1,
            csr_commit=0,
            csr_op=op,
            csr_address=address,
            csr_source=source & MASK64,
            csr_source_field=source_field & 0x1F,
            csr_rd=rd & 0x1F,
            trap_valid=0,
            mret_valid=0,
            sret_valid=0,
        )
        await _settle()
        value = int(self.dut.csr_read_value.value)
        illegal = bool(int(self.dut.csr_illegal.value))
        if expect_legal is not None:
            assert illegal == (not expect_legal), (
                f"op={op} csr={address:#x}: illegal={illegal}, "
                f"expected legal={expect_legal}"
            )
        self.drive(csr_check=0, csr_commit=0)
        return value, illegal

    async def commit(
        self,
        op: int,
        address: int,
        *,
        rd: int = 0,
        source: int = 0,
        source_field: int = 0,
    ) -> int:
        """Query + commit a legal CSR instruction on one rising edge."""
        old, illegal = await self.query(
            op,
            address,
            rd=rd,
            source=source,
            source_field=source_field,
            expect_legal=True,
        )
        self.drive(
            csr_check=1,
            csr_commit=1,
            csr_op=op,
            csr_address=address,
            csr_source=source & MASK64,
            csr_source_field=source_field & 0x1F,
            csr_rd=rd & 0x1F,
        )
        await self.tick()
        self.drive(csr_check=0, csr_commit=0)
        await _settle()
        return old

    async def trap(self, cause: int, pc: int, tval: int) -> None:
        self.drive(
            csr_check=0,
            csr_commit=0,
            trap_valid=1,
            trap_cause=cause & MASK64,
            trap_pc=pc & MASK64,
            trap_tval=tval & MASK64,
            mret_valid=0,
            sret_valid=0,
        )
        await self.tick()
        self.drive(trap_valid=0, trap_cause=0, trap_pc=0, trap_tval=0)
        await _settle()

    async def mret(self) -> None:
        self.drive(
            csr_check=0,
            csr_commit=0,
            trap_valid=0,
            mret_valid=1,
            sret_valid=0,
        )
        await self.tick()
        self.drive(mret_valid=0)
        await _settle()

    async def sret(self) -> None:
        self.drive(
            csr_check=0,
            csr_commit=0,
            trap_valid=0,
            mret_valid=0,
            sret_valid=1,
        )
        await self.tick()
        self.drive(sret_valid=0)
        await _settle()

    async def set_irqs(
        self,
        software: int = 0,
        timer: int = 0,
        external: int = 0,
        s_external: int = 0,
    ) -> None:
        self.drive(
            irq_software=software,
            irq_timer=timer,
            irq_m_external=external,
            irq_s_external=s_external,
        )
        await _settle()

    async def snapshot(self) -> dict[str, int]:
        await _settle()
        out = {name: int(getattr(self.dut, name).value) for name in STATE_OUTPUTS}
        out["trap_target"] = int(self.dut.trap_target.value)
        out["mret_target"] = int(self.dut.mret_target.value)
        out["interrupt_pending"] = int(self.dut.interrupt_pending.value)
        out["interrupt_cause"] = int(self.dut.interrupt_cause.value)
        return out


def assert_dut_matches_model(dut, model: MachineCsrModel, *, trap_cause: int = 0) -> None:
    assert int(dut.mstatus.value) == model.mstatus
    assert int(dut.mtvec.value) == model.mtvec
    assert int(dut.mepc.value) == model.mepc
    assert int(dut.mcause.value) == model.mcause
    assert int(dut.mtval.value) == model.mtval
    assert int(dut.mie.value) == model.mie
    assert int(dut.mip.value) == model.mip
    assert int(dut.mscratch.value) == model.mscratch
    assert int(dut.medeleg.value) == model.medeleg
    assert int(dut.mideleg.value) == model.mideleg
    assert int(dut.mcounteren.value) == model.mcounteren
    assert int(dut.scounteren.value) == model.scounteren
    assert int(dut.menvcfg.value) == model.menvcfg
    assert int(dut.senvcfg.value) == model.senvcfg
    assert int(dut.mcountinhibit.value) == model.mcountinhibit
    assert int(dut.mcycle.value) == model.mcycle
    assert int(dut.minstret.value) == model.minstret
    assert int(dut.sstatus.value) == model.sstatus
    assert int(dut.sie.value) == model.sie
    assert int(dut.stvec.value) == model.stvec
    assert int(dut.sscratch.value) == model.sscratch
    assert int(dut.sepc.value) == model.sepc
    assert int(dut.scause.value) == model.scause
    assert int(dut.stval.value) == model.stval
    assert int(dut.sip.value) == model.sip
    assert int(dut.stimecmp.value) == model.stimecmp
    assert int(dut.satp.value) == model.satp
    assert int(dut.interrupt_pending.value) == int(model.interrupt_pending)
    assert int(dut.interrupt_cause.value) == model.interrupt_cause
    assert int(dut.mret_target.value) == model.mret_target
    assert int(dut.sret_target.value) == model.sret_target
    assert int(dut.trap_target.value) == model.trap_target(trap_cause)
    assert int(dut.privilege.value) == model.privilege
    assert bool(int(dut.is_m_mode.value)) == model.is_m_mode
    assert bool(int(dut.is_s_mode.value)) == model.is_s_mode
    assert bool(int(dut.is_user_mode.value)) == model.is_user_mode


@cocotb.test()
async def reset_values_and_comb_lockstep(dut):
    bench = CsrBench(dut)
    await bench.reset()
    snap = await bench.snapshot()
    for address in ALL_CSRS:
        assert snap[CSR_NAMES[address]] == CSR_RESETS[address], (
            f"{CSR_NAMES[address]} reset {snap[CSR_NAMES[address]]:#x}"
        )
    assert snap["interrupt_pending"] == 0
    assert snap["interrupt_cause"] == 0
    assert snap["trap_target"] == 0
    assert snap["mret_target"] == 0
    value, illegal = await bench.query(CSRRW, CSR_MSTATUS, rd=1, source=0)
    assert (value, illegal) == (CSR_RESETS[CSR_MSTATUS], False)
    # csr_check low: illegal false, read exactly zero regardless of inputs.
    bench.drive(csr_check=0, csr_op=0, csr_address=0xFFF)
    await _settle()
    assert int(dut.csr_illegal.value) == 0
    assert int(dut.csr_read_value.value) == 0
    # Reset hold does not suppress combinational query responsiveness.
    bench.drive(rst=1)
    value, illegal = await bench.query(CSRRW, CSR_MSCRATCH, rd=1)
    assert (value, illegal) == (0, False)
    value, illegal = await bench.query(CSRRW, 0x123, rd=1)
    assert (value, illegal) == (0, True)
    bench.drive(rst=0)
    await bench.tick()
    # A clocked pulse during reset has no effect (state resets).
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0xDEADBEEF)
    assert int(dut.mscratch.value) == 0xDEADBEEF
    bench.drive(
        rst=1,
        csr_check=1,
        csr_commit=1,
        csr_op=CSRRW,
        csr_address=CSR_MSCRATCH,
        csr_source=0,
        trap_valid=1,
        trap_cause=CAUSE_ECALL,
        trap_pc=0x40,
        trap_tval=0x40,
        mret_valid=1,
    )
    await bench.tick()
    bench.drive_defaults(rst=0)
    await _settle()
    snap = await bench.snapshot()
    assert snap["mscratch"] == 0
    assert snap["mcause"] == 0
    assert snap["mepc"] == 0
    assert snap["mstatus"] == MSTATUS_MPP_FIXED


@cocotb.test()
async def every_supported_address_readable(dut):
    bench = CsrBench(dut)
    await bench.reset()
    # Seed each writable CSR with a distinct value, then query it.
    values = {
        CSR_MSCRATCH: 0x0123456789ABCDEF,
        CSR_MCAUSE: 0xFFFFFFFFFFFFFFF0,
        CSR_MTVAL: 0x8000000000000001,
        CSR_MEPC: 0xFFFFFFFFFFFFFFF4,
    }
    for address, value in values.items():
        await bench.commit(CSRRW, address, source=value)
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x1800 | MSTATUS_MIE_BIT | MSTATUS_MPIE_BIT)
    await bench.commit(CSRRW, CSR_MIE, source=0x888)
    await bench.commit(CSRRW, CSR_MTVEC, source=0x123456789ABCDEF1)
    for address in ALL_CSRS:
        # Use explicit expected values from the contract tables.
        expected = {
            CSR_MSTATUS: csr_mstatus_read(True, True),
            CSR_MIE: 0x888,
            CSR_MTVEC: 0x123456789ABCDEF1,
            CSR_MSCRATCH: values[CSR_MSCRATCH],
            CSR_MEPC: csr_mepc_warl(values[CSR_MEPC]),
            CSR_MCAUSE: values[CSR_MCAUSE],
            CSR_MTVAL: values[CSR_MTVAL],
            CSR_MIP: 0,
        }[address]
        for op in ALL_OPS:
            value, illegal = await bench.query(
                op, address, rd=3, source=0x55, source_field=7, expect_legal=True
            )
            assert not illegal
            assert value == expected, (
                f"{CSR_NAMES[address]} op={op} read {value:#x} != {expected:#x}"
            )


@cocotb.test()
async def csr_masks_warl_and_full_transfers(dut):
    bench = CsrBench(dut)
    await bench.reset()
    # mstatus: SXL=2/UXL=2 fixed; MPP is WARL over M(3), S(1), U(0) with
    # reserved 2 normalizing to U(0); writable status bits are TSR/TW/TVM/MXR/
    # SUM/MPRV/SPP/MPIE/SPIE/MIE/SIE (0x007E_01AA + MPP 0x1800 = 0x007E_19AA).
    cases = [
        (0, MSTATUS_XL_FIXED | 0x0000),
        (MASK64, MSTATUS_XL_FIXED | 0x007E_19AA),
        (MSTATUS_MIE_BIT, MSTATUS_XL_FIXED | 0x0008),
        (MSTATUS_MPIE_BIT, MSTATUS_XL_FIXED | 0x0080),
        (0x0000000000001800, MSTATUS_XL_FIXED | 0x1800),
        (0x0000000000000800, MSTATUS_XL_FIXED | 0x0800),  # MPP=01 -> S
        (0x0000000000001000, MSTATUS_XL_FIXED | 0x0000),  # MPP=10 illegal -> U
        (0x0000000000001008, MSTATUS_XL_FIXED | 0x0008),  # MPP=10 illegal -> U, MIE kept
        (0x00000000FF81E655, MSTATUS_XL_FIXED | 0x0000),
    ]
    for source, expected in cases:
        await bench.commit(CSRRW, CSR_MSTATUS, source=source)
        assert int(dut.mstatus.value) == expected
    # mie mask (bits 11,9,7,5,3,1 = 0xAAA).
    for source, expected in (
        (0, 0),
        (MASK64, 0xAAA),
        (0x0000000000000888, 0x888),
        (0x0000000000000222, 0x222),
        (0x0000000000000100, 0),
        (MIE_MSIE | MIE_MTIE, 0x88),
        (MIE_MEIE, 0x800),
    ):
        await bench.commit(CSRRW, CSR_MIE, source=source)
        assert int(dut.mie.value) == expected
    # mtvec base/mode WARL.
    for source, expected in (
        (0x123456789ABCDEF0, 0x123456789ABCDEF0),
        (0x123456789ABCDEF1, 0x123456789ABCDEF1),
        (0x123456789ABCDEF2, 0x123456789ABCDEF0),
        (0x123456789ABCDEF3, 0x123456789ABCDEF0),
        (0xFFFFFFFFFFFFFFFC, 0xFFFFFFFFFFFFFFFC),
        (0xFFFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFC),
    ):
        await bench.commit(CSRRW, CSR_MTVEC, source=source)
        assert int(dut.mtvec.value) == expected
    # Full 64-bit transfers and mepc alignment mask.
    patterns = (
        0x0000000000000000,
        0x0123456789ABCDEF,
        0xA5A5A5A5A5A5A5A5,
        0xFFFFFFFFFFFFFFFF,
        0x8000000000000001,
    )
    for address in (CSR_MSCRATCH, CSR_MCAUSE, CSR_MTVAL):
        for pattern in patterns:
            await bench.commit(CSRRW, address, source=pattern)
            assert int(getattr(dut, CSR_NAMES[address]).value) == pattern
    for pattern in patterns:
        await bench.commit(CSRRW, CSR_MEPC, source=pattern)
        assert int(dut.mepc.value) == csr_mepc_warl(pattern)
        value, illegal = await bench.query(CSRRS, CSR_MEPC, rd=1, source=0)
        assert (value, illegal) == (csr_mepc_warl(pattern), False)
    # mip: M-mode bits (3/7/11) are live read-only pins; S-mode bits (1/5/9)
    # are M-writable dedicated FFs (never relabeling MSIP).
    old = await bench.commit(CSRRW, CSR_MIP, source=MASK64)
    assert old == 0
    assert int(dut.mip.value) == 0x222
    await bench.commit(CSRRW, CSR_MIP, source=0)
    assert int(dut.mip.value) == 0
    value, illegal = await bench.query(CSRRS, CSR_MIP, rd=2, source=0)
    assert (value, illegal) == (0, False)


@cocotb.test()
async def all_six_csr_ops_and_zero_rules(dut):
    bench = CsrBench(dut)
    await bench.reset()
    # CSRRW: read old unless rd==x0; always writes source.
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0x1111222233334444)
    assert int(dut.mscratch.value) == 0x1111222233334444
    old, illegal = await bench.query(
        CSRRW, CSR_MSCRATCH, rd=5, source=0xAAAA, source_field=0x1F
    )
    assert (old, illegal) == (0x1111222233334444, False)
    await bench.commit(CSRRW, CSR_MSCRATCH, rd=0, source=0x5555)
    value, _ = await bench.query(CSRRW, CSR_MSCRATCH, rd=0, source=0)
    assert value == 0  # rd=x0 suppresses read
    assert int(dut.mscratch.value) == 0x5555
    # CSRRW with zero source/field still clears (rd=x0).
    await bench.commit(CSRRW, CSR_MSCRATCH, rd=0, source=0)
    assert int(dut.mscratch.value) == 0

    # CSRRWI: uses zext(source_field), ignores csr_source, writes even zimm=0.
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0xFFFFFFFFFFFFFFFF)
    old = await bench.commit(
        CSRRWI, CSR_MSCRATCH, rd=4, source=0xDEADBEEF, source_field=0x15
    )
    assert old == MASK64
    assert int(dut.mscratch.value) == 0x15
    old, illegal = await bench.query(
        CSRRWI, CSR_MSCRATCH, rd=0, source=0xFFFFFFFF, source_field=0x1F
    )
    assert (old, illegal) == (0, False)
    await bench.commit(
        CSRRWI, CSR_MSCRATCH, rd=0, source=0xDEADBEEF, source_field=0
    )
    assert int(dut.mscratch.value) == 0

    # CSRRS: always returns old (even rd=x0); write only if encoded field != 0.
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0xF0F0F0F0F0F0F0F0)
    old, _ = await bench.query(
        CSRRS, CSR_MSCRATCH, rd=6, source=0x0F00000000000000, source_field=5
    )
    assert old == 0xF0F0F0F0F0F0F0F0
    await bench.commit(
        CSRRS, CSR_MSCRATCH, rd=6, source=0x0F0F0F0F0F0F0F0F, source_field=5
    )
    assert int(dut.mscratch.value) == 0xFFFFFFFFFFFFFFFF
    # encoded rs1=x0 suppresses write even if csr_source has garbage.
    await bench.commit(
        CSRRS, CSR_MSCRATCH, rd=0, source=0xDEADBEEF00000000, source_field=0
    )
    assert int(dut.mscratch.value) == 0xFFFFFFFFFFFFFFFF
    value, _ = await bench.query(
        CSRRS, CSR_MSCRATCH, rd=0, source=0xDEADBEEF, source_field=0
    )
    assert value == 0xFFFFFFFFFFFFFFFF  # rd=x0 does not suppress CSRRS read

    # CSRRC.
    old, _ = await bench.query(
        CSRRC, CSR_MSCRATCH, rd=7, source=0x00000000FFFFFFFF, source_field=3
    )
    assert old == 0xFFFFFFFFFFFFFFFF
    await bench.commit(
        CSRRC, CSR_MSCRATCH, rd=7, source=0x00000000FFFFFFFF, source_field=3
    )
    assert int(dut.mscratch.value) == 0xFFFFFFFF00000000
    await bench.commit(
        CSRRC, CSR_MSCRATCH, rd=0, source=0xDEADBEEFFFFFFFFF, source_field=0
    )
    assert int(dut.mscratch.value) == 0xFFFFFFFF00000000

    # CSRRSI / CSRRCI: zimm zero suppresses write; nonzero writes zext(zimm).
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0x0000000000000000)
    old, _ = await bench.query(
        CSRRSI, CSR_MSCRATCH, rd=8, source=0xFFFFFFFF, source_field=0
    )
    assert old == 0
    await bench.commit(
        CSRRSI, CSR_MSCRATCH, rd=8, source=0xFFFFFFFF, source_field=0
    )
    assert int(dut.mscratch.value) == 0
    await bench.commit(
        CSRRSI, CSR_MSCRATCH, rd=8, source=0xFFFFFFFF, source_field=0x15
    )
    assert int(dut.mscratch.value) == 0x15
    old, _ = await bench.query(
        CSRRCI, CSR_MSCRATCH, rd=0, source=0xFFFFFFFF, source_field=0
    )
    assert old == 0x15
    await bench.commit(
        CSRRCI, CSR_MSCRATCH, rd=0, source=0xFFFFFFFF, source_field=0
    )
    assert int(dut.mscratch.value) == 0x15
    await bench.commit(
        CSRRCI, CSR_MSCRATCH, rd=9, source=0xFFFFFFFF, source_field=0x05
    )
    assert int(dut.mscratch.value) == 0x10
    value, _ = await bench.query(
        CSRRCI, CSR_MSCRATCH, rd=0, source=0xFFFFFFFF, source_field=0x1F
    )
    assert value == 0x10  # rd=x0 does not suppress read for CSRRC[I]


@cocotb.test()
async def illegal_ops_and_addresses(dut):
    bench = CsrBench(dut)
    await bench.reset()
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0xAB)
    await bench.commit(CSRRW, CSR_MCAUSE, source=0xCD)
    await bench.commit(CSRRW, CSR_MTVAL, source=0xEF)
    before = await bench.snapshot()
    # Unsupported CSR addresses are illegal for every op, including the
    # zero-source / rd=x0 forms; read value is exactly zero.
    for address in UNSUPPORTED_ADDRS:
        for op, rd, source, field in (
            (CSRRW, 5, 0, 0),
            (CSRRW, 0, 0, 0),
            (CSRRS, 0, 0, 0),
            (CSRRC, 0, 0xFFFFFFFFFFFFFFFF, 0),
            (CSRRWI, 0, 0, 0),
            (CSRRSI, 0, 0, 0),
            (CSRRCI, 5, 0, 0),
        ):
            value, illegal = await bench.query(
                op, address, rd=rd, source=source, source_field=field
            )
            assert illegal, f"address {address:#x} op {op} should be illegal"
            assert value == 0
    # Valid address with an unsupported op index is illegal.
    for op in ILLEGAL_OPS:
        for address in (CSR_MSTATUS, CSR_MSCRATCH, CSR_MIP):
            value, illegal = await bench.query(
                op, address, rd=5, source=0x1234, source_field=3
            )
            assert illegal and value == 0
    after = await bench.snapshot()
    assert after == before, "illegal queries must not change any CSR state"


@cocotb.test()
async def mip_live_readonly_and_interrupt_tables(dut):
    bench = CsrBench(dut)
    await bench.reset()
    # mip reflects the input pins combinationally and ignores every write.
    for sw, timer, ext in (
        (0, 0, 0),
        (1, 0, 0),
        (0, 1, 0),
        (0, 0, 1),
        (1, 1, 1),
        (0, 1, 1),
        (1, 0, 1),
    ):
        await bench.set_irqs(sw, timer, ext)
        expected_mip = csr_mip_read(bool(sw), bool(timer), bool(ext))
        assert int(dut.mip.value) == expected_mip
        value, illegal = await bench.query(CSRRS, CSR_MIP, rd=1, source=0)
        assert (value, illegal) == (expected_mip, False)
        for op in ALL_OPS:
            old, illegal = await bench.query(
                op, CSR_MIP, rd=3, source=0x888, source_field=0x1F
            )
            assert not illegal
            assert old == expected_mip
            bench.drive(
                csr_check=1,
                csr_commit=1,
                csr_op=op,
                csr_address=CSR_MIP,
                csr_source=0x888,
                csr_source_field=0x1F,
                csr_rd=3,
            )
            await bench.tick()
            bench.drive(csr_check=0, csr_commit=0)
            await _settle()
            # Writing M-mode hardware bits (3/7/11) is ignored; clear S bits
            # if CSRRWI/CSRRSI set bit 1 via zimm=0x1F.
            if int(dut.mip.value) != expected_mip:
                assert (int(dut.mip.value) & 0x888) == expected_mip
                await bench.commit(CSRRW, CSR_MIP, source=0)
            assert int(dut.mip.value) == expected_mip, "mip M-pin write must be ignored"
        # Outputs do not depend on csr_check/trap_valid.
        bench.drive(csr_check=0, trap_cause=0)
        await _settle()
        assert int(dut.mip.value) == expected_mip

    # Pending/enable matrix: interrupt_cause is independent of global MIE.
    for mstatus_mie in (0, 1):
        for mie_value in (0, MIE_MSIE, MIE_MTIE, MIE_MEIE, 0x888, 0x88, 0x808):
            await bench.commit(CSRRW, CSR_MIE, source=mie_value)
            await bench.commit(
                CSRRW,
                CSR_MSTATUS,
                source=(MSTATUS_MIE_BIT if mstatus_mie else 0)
                | MSTATUS_MPIE_BIT,
            )
            for sw, timer, ext in (
                (0, 0, 0),
                (1, 0, 0),
                (0, 1, 0),
                (0, 0, 1),
                (1, 1, 1),
                (1, 1, 0),
                (1, 0, 1),
                (0, 1, 1),
            ):
                await bench.set_irqs(sw, timer, ext)
                mip = csr_mip_read(bool(sw), bool(timer), bool(ext))
                expected_pending = csr_interrupt_pending(
                    int(dut.mstatus.value), int(dut.mie.value), mip
                )
                expected_cause = csr_interrupt_cause(int(dut.mie.value), mip)
                assert int(dut.interrupt_pending.value) == int(expected_pending)
                assert int(dut.interrupt_cause.value) == expected_cause, (
                    f"mie={mie_value:#x} mstatus_mie={mstatus_mie} "
                    f"irqs={(sw, timer, ext)} cause={int(dut.interrupt_cause.value):#x} "
                    f"expected={expected_cause:#x}"
                )

    # Explicit priority: external > software > timer.
    await bench.commit(CSRRW, CSR_MIE, source=0x888)
    await bench.commit(CSRRW, CSR_MSTATUS, source=MSTATUS_MIE_BIT)
    for sw, timer, ext, code in (
        (1, 1, 1, IRQ_CODE_EXTERNAL),
        (1, 1, 0, IRQ_CODE_SOFTWARE),
        (1, 0, 1, IRQ_CODE_EXTERNAL),
        (0, 1, 1, IRQ_CODE_EXTERNAL),
        (1, 0, 0, IRQ_CODE_SOFTWARE),
        (0, 1, 0, IRQ_CODE_TIMER),
        (0, 0, 1, IRQ_CODE_EXTERNAL),
    ):
        await bench.set_irqs(sw, timer, ext)
        assert int(dut.interrupt_pending.value) == 1
        assert int(dut.interrupt_cause.value) == IRQ_CAUSE_BIT | code


@cocotb.test()
async def trap_targets_direct_vectored_and_wrap(dut):
    bench = CsrBench(dut)
    await bench.reset()
    sync_causes = (
        CAUSE_INSN_MISALIGNED,
        CAUSE_INSN_ACCESS,
        CAUSE_ILLEGAL,
        CAUSE_BREAKPOINT,
        CAUSE_LOAD_MISALIGNED,
        CAUSE_LOAD_ACCESS,
        CAUSE_STORE_MISALIGNED,
        CAUSE_STORE_ACCESS,
        CAUSE_ECALL,
    )
    # Direct mode: every cause targets base.
    await bench.commit(CSRRW, CSR_MTVEC, source=0x0000000000000400)
    for cause in sync_causes + (
        IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE,
        IRQ_CAUSE_BIT | IRQ_CODE_TIMER,
        IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL,
    ):
        bench.drive(trap_cause=cause)
        await _settle()
        assert int(dut.trap_target.value) == 0x400
        assert int(dut.trap_target.value) == csr_trap_target(0x400, cause)
    # Vectored mode: synchronous exceptions stay at base; interrupts use
    # base + 4*code. The output is combinational in trap_cause.
    await bench.commit(CSRRW, CSR_MTVEC, source=0x0000000000000401)
    for cause in sync_causes:
        bench.drive(trap_cause=cause)
        await _settle()
        assert int(dut.trap_target.value) == 0x400
    for code in (IRQ_CODE_SOFTWARE, IRQ_CODE_TIMER, IRQ_CODE_EXTERNAL):
        cause = IRQ_CAUSE_BIT | code
        bench.drive(trap_cause=cause)
        await _settle()
        assert int(dut.trap_target.value) == 0x400 + 4 * code
    # 64-bit wrapping addition (trunc64) pinned at the top of the address space.
    await bench.commit(CSRRW, CSR_MTVEC, source=0xFFFFFFFFFFFFFFF1)
    bench.drive(trap_cause=IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL)
    await _settle()
    assert int(dut.trap_target.value) == (0xFFFFFFFFFFFFFFF0 + 4 * 11) & MASK64
    assert int(dut.trap_target.value) == 0x1C
    bench.drive(trap_cause=CAUSE_ECALL)
    await _settle()
    assert int(dut.trap_target.value) == 0xFFFFFFFFFFFFFFF0
    # Pre-trap mtvec is used: mtvec output still reflects current stored value.
    assert int(dut.mtvec.value) == 0xFFFFFFFFFFFFFFF1


@cocotb.test()
async def trap_entry_and_mret_updates(dut):
    bench = CsrBench(dut)
    await bench.reset()
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0x1122334455667788)
    await bench.commit(CSRRW, CSR_MTVEC, source=0x0000000000000501)
    await bench.commit(CSRRW, CSR_MIE, source=0x808)
    await bench.commit(CSRRW, CSR_MCAUSE, source=0xAAAAAAAAAAAAAAAA)
    await bench.commit(CSRRW, CSR_MTVAL, source=0xBBBBBBBBBBBBBBBB)
    await bench.commit(CSRRW, CSR_MEPC, source=0x123456789ABCDEF0)

    # Trap with old MIE=1: MIE<=0, MPIE<=1, MPP=3; SXL/UXL kept; mepc masked;
    # mcause/mtval full; mtvec/mie/mscratch unchanged.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x1800 | MSTATUS_MIE_BIT)
    assert int(dut.mstatus.value) == (MSTATUS_XL_FIXED | 0x1808)
    cause = IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
    await bench.trap(cause, 0x100000003, 0xFFFFFFFFFFFFFFFF)
    snap = await bench.snapshot()
    assert snap["mstatus"] == csr_mstatus_read(False, True) == (MSTATUS_XL_FIXED | 0x1880)
    assert snap["mepc"] == 0x100000002
    assert snap["mcause"] == cause
    assert snap["mtval"] == MASK64
    assert snap["mtvec"] == 0x501
    assert snap["mie"] == 0x808
    assert snap["mscratch"] == 0x1122334455667788
    assert snap["mret_target"] == 0x100000002
    # trap_target is combinational in trap_cause and current (post-trap,
    # unchanged) mtvec; drive the cause again to inspect the vectored target.
    bench.drive(trap_cause=cause)
    await _settle()
    assert int(dut.trap_target.value) == 0x500 + 44
    bench.drive(trap_cause=0)
    await _settle()

    # Trap with old MIE=0: MPIE gets old MIE=0.
    await bench.commit(CSRRW, CSR_MSTATUS, source=MSTATUS_MPIE_BIT)
    await bench.trap(CAUSE_BREAKPOINT, 0x1234, 0)
    snap = await bench.snapshot()
    assert snap["mstatus"] == (MSTATUS_XL_FIXED | 0x1800)
    assert snap["mepc"] == 0x1234
    assert snap["mcause"] == CAUSE_BREAKPOINT
    assert snap["mtval"] == 0

    # MRET: privilege <= old MPP, MPP <= U (0), MIE <= old MPIE,
    # MPIE <= 1; only mstatus (and privilege) changes.
    # Case old MPP=M, old MPIE=1, old MIE=0 -> returns to M with MIE=1,
    # MPIE=1, MPP=U (0).
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x1800 | MSTATUS_MPIE_BIT)
    await bench.commit(CSRRW, CSR_MEPC, source=0x0000000012345678)
    before = await bench.snapshot()
    await bench.mret()
    snap = await bench.snapshot()
    assert snap["mstatus"] == (MSTATUS_XL_FIXED | 0x0088)
    assert int(dut.privilege.value) == 3
    assert snap["mepc"] == before["mepc"] == 0x12345678
    assert snap["mret_target"] == 0x12345678
    assert snap["mcause"] == before["mcause"]
    assert snap["mtval"] == before["mtval"]
    assert snap["mtvec"] == before["mtvec"]
    assert snap["mie"] == before["mie"]
    assert snap["mscratch"] == before["mscratch"]
    # Case old MPP=M, old MPIE=0, old MIE=1 -> returns to M with MIE=0,
    # MPIE=1, MPP=U.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x1800 | MSTATUS_MIE_BIT)
    await bench.mret()
    assert int(dut.mstatus.value) == (MSTATUS_XL_FIXED | 0x0080)
    assert int(dut.privilege.value) == 3
    # Case old MPP=U -> MRET drops to U; M-mode CSRs become privilege-illegal
    # until a trap returns to M.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0)
    await bench.mret()
    assert int(dut.privilege.value) == 0
    assert int(dut.mstatus.value) == (MSTATUS_XL_FIXED | 0x0080)
    value, illegal = await bench.query(CSRRW, CSR_MSCRATCH, rd=1, source=0x55)
    assert illegal and value == 0
    value, illegal = await bench.query(CSRRS, CSR_MSTATUS, rd=1, source=0)
    assert illegal and value == 0
    value, illegal = await bench.query(CSRRW, CSR_PMPCFG0, rd=1, source=MASK64)
    assert illegal and value == 0
    bench.drive(
        csr_check=1,
        csr_commit=1,
        csr_op=CSRRW,
        csr_address=CSR_MSCRATCH,
        csr_source=0xDEAD,
        csr_rd=1,
    )
    await bench.tick()
    bench.drive(csr_check=0, csr_commit=0)
    await _settle()
    assert int(dut.mscratch.value) == 0x1122334455667788, (
        "U-mode CSR write must not update the M-mode CSR"
    )
    await bench.trap(CAUSE_ECALL_U, 0x2000, 0)
    snap = await bench.snapshot()
    assert int(dut.privilege.value) == 3
    assert snap["mstatus"] & 0x1800 == 0, "trap from U saves MPP=U"


@cocotb.test()
async def request_priority_and_reset_override(dut):
    bench = CsrBench(dut)
    await bench.reset()
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0x1234)
    await bench.commit(CSRRW, CSR_MSTATUS, source=MSTATUS_MPIE_BIT)
    await bench.commit(CSRRW, CSR_MEPC, source=0x400)

    # trap_valid > mret_valid > csr_commit.
    bench.drive(
        csr_check=1,
        csr_commit=1,
        csr_op=CSRRW,
        csr_address=CSR_MSCRATCH,
        csr_source=0x9999,
        trap_valid=1,
        trap_cause=CAUSE_ECALL,
        trap_pc=0x80,
        trap_tval=0,
        mret_valid=1,
    )
    await bench.tick()
    bench.drive_defaults(rst=0)
    await _settle()
    snap = await bench.snapshot()
    assert snap["mscratch"] == 0x1234, "CSR commit must lose to trap"
    assert snap["mcause"] == CAUSE_ECALL
    assert snap["mepc"] == 0x80
    assert snap["mstatus"] == (MSTATUS_XL_FIXED | 0x1800), "MRET update must lose to trap"
    assert snap["mstatus"] == csr_mstatus_read(False, False)

    # mret_valid > csr_commit (trap_valid=0). MPP=M so MRET stays in M-mode.
    await bench.commit(CSRRW, CSR_MSCRATCH, source=0x2222)
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x1800 | MSTATUS_MPIE_BIT)
    await bench.commit(CSRRW, CSR_MEPC, source=0x600)
    bench.drive(
        csr_check=1,
        csr_commit=1,
        csr_op=CSRRW,
        csr_address=CSR_MSCRATCH,
        csr_source=0x7777,
        trap_valid=0,
        mret_valid=1,
    )
    await bench.tick()
    bench.drive_defaults(rst=0)
    await _settle()
    snap = await bench.snapshot()
    assert snap["mscratch"] == 0x2222, "CSR commit must lose to mret"
    assert snap["mstatus"] == csr_mstatus_read(True, True, mpp=MSTATUS_MPP_U) == (MSTATUS_XL_FIXED | 0x0088)
    assert snap["mepc"] == 0x600

    # Reset has priority over all requests and only resets clocked state;
    # combinational query remains responsive while rst=1.
    bench.drive(
        rst=1,
        csr_check=1,
        csr_op=CSRRW,
        csr_address=CSR_MSCRATCH,
        csr_rd=1,
        csr_commit=1,
        csr_source=0xAAAA,
        trap_valid=1,
        trap_cause=CAUSE_ECALL,
        trap_pc=0x40,
        trap_tval=0x40,
        mret_valid=1,
    )
    await _settle()
    assert int(dut.csr_illegal.value) == 0
    assert int(dut.csr_read_value.value) == 0x2222
    await bench.tick()
    bench.drive_defaults(rst=0)
    await _settle()
    snap = await bench.snapshot()
    for address in ALL_CSRS:
        assert snap[CSR_NAMES[address]] == CSR_RESETS[address]
    assert snap["mepc"] == 0 and snap["mcause"] == 0 and snap["mtval"] == 0


@cocotb.test()
async def pmp_csr_reset_warl_lock_and_unlock(dut):
    bench = CsrBench(dut)
    await bench.reset()
    # Reset values for the nine PMP CSRs.
    for address in PMP_CSR_ADDRESSES:
        value, illegal = await bench.query(CSRRS, address, rd=1, source=0)
        assert (value, illegal) == (0, False), f"{CSR_NAMES[address]} reset"

    # pmpaddr WARL: only physical address bits [31:2] (30 bits) are stored;
    # upper bits are zero and read back as zero.
    for index, address in enumerate(PMP_CSRS):
        pattern = (0xFFFFFFFFFFFFFFFF ^ (index << 4)) & MASK64
        await bench.commit(CSRRW, address, source=pattern)
        value, illegal = await bench.query(CSRRS, address, rd=1, source=0)
        assert (value, illegal) == (pattern & 0x3FFFFFFF, False)

    # pmpcfg0 byte WARL: reserved bits [6:5] are zero; reserved R=0,W=1 is
    # forced to R=0,W=0; otherwise L/A/X/W/R are kept.
    raw_cfg = 0
    raw_cfg |= 0x62 << 0    # reserved bits + R=0,W=1 -> 0x00
    raw_cfg |= 0x17 << 8    # NA4 RXW -> 0x17
    raw_cfg |= 0x9D << 16   # L=1 NAPOT RX -> 0x9D (locked)
    raw_cfg |= 0x0B << 24   # TOR R+W (R=1) -> 0x0B
    raw_cfg |= 0x1A << 32   # NAPOT W+X, R=0 -> W forced 0 -> 0x18
    raw_cfg |= 0xFF << 40   # all ones -> L=1, reserved cleared, RXW -> 0x9F
    raw_cfg |= 0x81 << 48   # L=1 OFF R=1 -> 0x81
    raw_cfg |= 0x38 << 56   # reserved bits only -> 0x18 (A=3,X? actually 0x38 -> A=3 + reserved 0x20/0x30? let's compute) -> 0x18
    await bench.commit(CSRRW, CSR_PMPCFG0, source=raw_cfg)
    expected_cfg = (
        0x00
        | (0x17 << 8)
        | (0x9D << 16)
        | (0x0B << 24)
        | (0x18 << 32)
        | (0x9F << 40)
        | (0x81 << 48)
        | (0x18 << 56)
    )
    value, illegal = await bench.query(CSRRS, CSR_PMPCFG0, rd=1, source=0)
    assert (value, illegal) == (expected_cfg, False), (
        f"pmpcfg0 WARL read {value:#x} != {expected_cfg:#x}"
    )

    # Locked cfg bytes (entry 2 L=1, entry 5 L=1, entry 6 L=1) ignore writes;
    # unlocked bytes are updated and normalized. New write tries to clear all
    # lock bits and change every byte.
    new_cfg = 0xFFFFFFFFFFFFFFFF
    await bench.commit(CSRRW, CSR_PMPCFG0, source=new_cfg)
    value, _ = await bench.query(CSRRS, CSR_PMPCFG0, rd=1, source=0)
    assert (value >> 16) & 0xFF == 0x9D, "locked entry 2 cfg byte changed"
    assert (value >> 40) & 0xFF == 0x9F, "locked entry 5 cfg byte changed"
    assert (value >> 48) & 0xFF == 0x81, "locked entry 6 cfg byte changed"
    # Unlocked bytes accept 0xFF with reserved bits cleared and RXW kept = 0x9F.
    assert (value & 0xFF) == 0x9F
    assert (value >> 8) & 0xFF == 0x9F
    assert (value >> 24) & 0xFF == 0x9F
    assert (value >> 32) & 0xFF == 0x9F
    assert (value >> 56) & 0xFF == 0x9F

    # Reset clears PMP configuration and all locks until reset/warm restart.
    await bench.reset()
    for address in PMP_CSR_ADDRESSES:
        value, illegal = await bench.query(CSRRS, address, rd=1, source=0)
        assert (value, illegal) == (0, False)

    # pmpaddr lock by own L bit and by next entry's locked TOR mode.
    await bench.commit(CSRRW, CSR_PMPADDR0, source=0x111)
    await bench.commit(CSRRW, CSR_PMPADDR1, source=0x222)
    await bench.commit(CSRRW, CSR_PMPADDR2, source=0x333)
    # Entry 0 locked: pmpaddr0 frozen. Entry 1 TOR+L: pmpaddr0 also frozen
    # (already) and pmpaddr1 frozen by its own L. Entry 2 TOR+L locks
    # pmpaddr1 and pmpaddr2.
    cfg = (
        (0x80 | 0x0B) << 0       # entry 0 L=1 TOR R+W
        | (0x80 | 0x08 | 0x08) << 8  # entry 1 L=1 TOR (bits A=1 -> 0x08)
        | (0x80 | 0x18) << 16     # entry 2 L=1 NAPOT (not TOR)
    )
    await bench.commit(CSRRW, CSR_PMPCFG0, source=cfg)
    for address, value in (
        (CSR_PMPADDR0, 0xAAA),
        (CSR_PMPADDR1, 0xBBB),
        (CSR_PMPADDR2, 0xCCC),
    ):
        await bench.commit(CSRRW, address, source=value)
        read, _ = await bench.query(CSRRS, address, rd=1, source=0)
        expected = {
            CSR_PMPADDR0: 0x111,
            CSR_PMPADDR1: 0x222,
            CSR_PMPADDR2: 0x333,
        }[address]
        assert read == expected, f"{CSR_NAMES[address]} lock failed: {read:#x}"

    # Separate reset: entry 1 locked TOR must lock pmpaddr0 even when entry 0
    # itself is unlocked; entry 1 locked NA4 must not lock pmpaddr0.
    await bench.reset()
    await bench.commit(CSRRW, CSR_PMPADDR0, source=0x123)
    await bench.commit(CSRRW, CSR_PMPADDR1, source=0x456)
    cfg_tor = ((0x00) << 0) | ((0x80 | 0x08) << 8)  # cfg0 OFF unlocked, cfg1 L=1 TOR
    await bench.commit(CSRRW, CSR_PMPCFG0, source=cfg_tor)
    await bench.commit(CSRRW, CSR_PMPADDR0, source=0x777)
    read0, _ = await bench.query(CSRRS, CSR_PMPADDR0, rd=1, source=0)
    assert read0 == 0x123, "entry 1 locked TOR must lock pmpaddr0 (i-1)"
    await bench.commit(CSRRW, CSR_PMPADDR1, source=0x888)
    read1, _ = await bench.query(CSRRS, CSR_PMPADDR1, rd=1, source=0)
    assert read1 == 0x456, "locked entry 1 must lock pmpaddr1"

    await bench.reset()
    await bench.commit(CSRRW, CSR_PMPADDR0, source=0x123)
    await bench.commit(CSRRW, CSR_PMPADDR1, source=0x456)
    cfg_na4 = ((0x00) << 0) | ((0x80 | 0x10) << 8)  # entry 1 L=1 NA4
    await bench.commit(CSRRW, CSR_PMPCFG0, source=cfg_na4)
    await bench.commit(CSRRW, CSR_PMPADDR0, source=0x777)
    read0, _ = await bench.query(CSRRS, CSR_PMPADDR0, rd=1, source=0)
    assert read0 == 0x777, "locked NA4 entry 1 must not lock pmpaddr0"
    await bench.commit(CSRRW, CSR_PMPADDR1, source=0x888)
    read1, _ = await bench.query(CSRRS, CSR_PMPADDR1, rd=1, source=0)
    assert read1 == 0x456, "locked entry 1 must still lock pmpaddr1"


@cocotb.test()
async def machine_info_csrs_and_misa_reads_and_readonly_rules(dut):
    """Verify 0xF11..0xF15 (MRO), 0x301 misa (MRW), csr[11:10]==2'b11 RO traps, and U-mode traps."""
    bench = CsrBench(dut)
    await bench.reset()

    expected_info = {
        CSR_MVENDORID: MVENDORID_VALUE,
        CSR_MARCHID: MARCHID_VALUE,
        CSR_MIMPID: MIMPID_VALUE,
        CSR_MHARTID: MHARTID_VALUE,
        CSR_MCONFIGPTR: MCONFIGPTR_VALUE,
    }
    assert MISA_VALUE == 0x8000_0000_0014_1105
    assert MIMPID_VALUE == 0x0000_0000_0001_0000

    # M-mode read-only forms (CSRRS/CSRRC/CSRRSI/CSRRCI with source_field == 0)
    # succeed for all five Machine Information CSRs, even if runtime csr_source
    # carries nonzero garbage and for both rd=0 and rd!=0.
    for address, expected in expected_info.items():
        for op in (CSRRS, CSRRC, CSRRSI, CSRRCI):
            for rd in (0, 5):
                value, illegal = await bench.query(
                    op,
                    address,
                    rd=rd,
                    source=0xDEADBEEFCAFEBABE,
                    source_field=0,
                    expect_legal=True,
                )
                assert not illegal
                assert value == expected, (
                    f"{CSR_NAMES[address]} op={op} rd={rd}: {value:#x} != {expected:#x}"
                )

    # Every Zicsr write attempt to a read-only CSR (csr[11:10] == 2'b11) must
    # report csr_illegal=1 and csr_read_value=0, including CSRRS/CSRRC with
    # rs1 != x0 even when runtime source == 0, and CSRRW[I] with rd=0/rs1=0.
    ro_write_cases = (
        (CSRRW, 0, 0, 0),
        (CSRRW, 5, 0, 0),
        (CSRRW, 5, MASK64, 7),
        (CSRRWI, 0, 0, 0),
        (CSRRWI, 5, 0, 0),
        (CSRRWI, 5, MASK64, 1),
        (CSRRS, 5, 0, 5),       # rs1=t0 with runtime t0==0 -> still writes -> illegal
        (CSRRS, 0, 0, 1),
        (CSRRC, 5, 0, 5),       # rs1=t0 with runtime t0==0 -> still writes -> illegal
        (CSRRC, 0, MASK64, 3),
        (CSRRSI, 5, 0, 1),
        (CSRRCI, 5, 0, 1),
    )
    for address in MACHINE_INFO_CSRS:
        for op, rd, source, field in ro_write_cases:
            value, illegal = await bench.query(
                op, address, rd=rd, source=source, source_field=field
            )
            assert illegal, (
                f"RO CSR {CSR_NAMES[address]} ({address:#x}) write op={op} "
                f"rd={rd} field={field} source={source:#x} must be illegal"
            )
            assert value == 0

    # misa (0x301) is MRW: reads return MISA_VALUE (0x8000_0000_0010_1100),
    # CSRRW[I] with rd=x0 suppresses read to 0, and all writes are legal and
    # ignored (value stays MISA_VALUE).
    for op in ALL_OPS:
        for rd in (0, 6):
            old, illegal = await bench.query(
                op,
                CSR_MISA,
                rd=rd,
                source=MASK64,
                source_field=0x1F,
                expect_legal=True,
            )
            assert not illegal
            expected_old = 0 if (op in (CSRRW, CSRRWI) and rd == 0) else MISA_VALUE
            assert old == expected_old
        await bench.commit(
            op, CSR_MISA, rd=6, source=0, source_field=0x1F
        )
        after, illegal = await bench.query(
            CSRRS, CSR_MISA, rd=6, source=0, source_field=0, expect_legal=True
        )
        assert not illegal and after == MISA_VALUE

    # Drop to U-mode (MPP=U then MRET): even pure reads of 0xF11..0xF15 and
    # 0x301 must trap as privilege-illegal with csr_read_value=0.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0)
    await bench.mret()
    assert int(dut.privilege.value) == 0
    for address in MACHINE_INFO_CSRS + (CSR_MISA,):
        for op, field in ((CSRRS, 0), (CSRRC, 0), (CSRRSI, 0), (CSRRW, 0)):
            value, illegal = await bench.query(
                op, address, rd=5, source=0, source_field=field
            )
            assert illegal and value == 0, (
                f"U-mode access to {CSR_NAMES[address]} op={op} must be illegal"
            )


@cocotb.test()
async def supervisor_csrs_delegation_sret_and_ssip_rules(dut):
    """Verify M/S/U privilege checks, medeleg/mideleg, satp Sv39/Bare WARL, sstatus/TVM/MPRV, SRET, and IRQ priority."""
    bench = CsrBench(dut)
    await bench.reset()

    # medeleg mask 0xB3FF (causes 0..9 + page faults 12/13/15; bit 11 M-ECALL hardwired 0).
    await bench.commit(CSRRW, CSR_MEDELEG, source=MASK64)
    assert int(dut.medeleg.value) == 0xB3FF
    # mideleg mask 0x0222 (SSIP/STIP/SEIP only; M-interrupts 3/7/11 hardwired 0).
    await bench.commit(CSRRW, CSR_MIDELEG, source=MASK64)
    assert int(dut.mideleg.value) == 0x0222
    # satp Sv39/Bare WARL: MODE=0 (Bare) & MODE=8 (Sv39) accepted, ASID[59:44] RAZ/WI,
    # 44-bit PPN stored cleanly, unsupported modes ignored (preserve prior satp).
    sv39_val = (8 << 60) | (0xFFFF << 44) | 0x0000_0ABC_DEF1_2345
    sv39_exp = (8 << 60) | 0x0000_0ABC_DEF1_2345
    await bench.commit(CSRRW, CSR_SATP, source=sv39_val)
    got, illegal = await bench.query(CSRRS, CSR_SATP, rd=1, source=0)
    assert (got, illegal) == (sv39_exp, False)
    assert int(dut.satp.value) == sv39_exp
    for bad_mode_val in (
        (9 << 60) | 0x1234,    # Sv48 unsupported -> keep previous satp
        (10 << 60) | 0x5678,   # Sv57 unsupported -> keep previous satp
        (1 << 60) | 0x9999,    # reserved -> keep previous satp
        MASK64,                # mode 15 unsupported -> keep previous satp
    ):
        await bench.commit(CSRRW, CSR_SATP, source=bad_mode_val)
        assert int(dut.satp.value) == sv39_exp
    await bench.commit(CSRRW, CSR_SATP, source=0)
    assert int(dut.satp.value) == 0

    # sstatus is a restricted view of mstatus (UXL=2, MXR/SUM/SPP/SPIE/SIE only).
    await bench.commit(
        CSRRW,
        CSR_MSTATUS,
        source=0x1888 | MSTATUS_MPRV_BIT | MSTATUS_TVM_BIT | MSTATUS_TW_BIT | MSTATUS_TSR_BIT,
    )
    assert int(dut.sstatus.value) == SSTATUS_UXL_FIXED
    await bench.commit(CSRRW, CSR_SSTATUS, source=MASK64)
    assert int(dut.sstatus.value) == (SSTATUS_UXL_FIXED | 0x000C_0122)
    assert int(dut.mstatus.value) == (MSTATUS_XL_FIXED | 0x007E_19AA)
    await bench.commit(CSRRW, CSR_SSTATUS, source=0)
    assert int(dut.mstatus.value) == (MSTATUS_XL_FIXED | 0x0072_1888)  # M bits intact

    # Dedicated ssip_r / stip_r / seip_r vs hardware MSIP/MTIP/MEIP:
    # M sets all S pending bits via mip; sip shows only delegated bits and
    # only allows writing SSIP (bit 1) when mideleg[1] == 1.
    await bench.commit(CSRRW, CSR_MIDELEG, source=MIE_SSIE | MIE_STIE)  # 0x022
    await bench.commit(CSRRW, CSR_MIP, source=0x222)
    assert int(dut.mip.value) == 0x222
    assert int(dut.sip.value) == 0x022  # SEIP masked because mideleg[9]==0
    # Drop to S-mode via MRET (MPP=S = 0x0800) with MPRV=1 and TVM=1:
    # MRET to < M MUST clear MPRV while preserving TVM!
    await bench.commit(
        CSRRW,
        CSR_MSTATUS,
        source=0x0800 | MSTATUS_SIE_BIT | MSTATUS_MPRV_BIT | MSTATUS_TVM_BIT,
    )
    await bench.mret()
    assert int(dut.privilege.value) == 1
    assert int(dut.is_s_mode.value) == 1 and int(dut.is_m_mode.value) == 0
    assert (int(dut.mstatus.value) & MSTATUS_MPRV_BIT) == 0, "MRET to S must clear MPRV"
    assert (int(dut.mstatus.value) & MSTATUS_TVM_BIT) != 0, "MRET must preserve TVM"
    # With TVM=1 in S-mode, satp reads and writes trap Illegal!
    assert await bench.query(CSRRS, CSR_SATP, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRW, CSR_SATP, rd=0, source=0) == (0, True)

    # In S-mode: M-CSRs trap illegal; S-CSRs (other than TVM-gated satp) are legal.
    for mcsr in (CSR_MSTATUS, CSR_MIE, CSR_MIP, CSR_MEDELEG, CSR_MIDELEG, CSR_MISA, CSR_MHARTID):
        v, ill = await bench.query(CSRRS, mcsr, rd=1, source=0)
        assert (v, ill) == (0, True), f"S-mode access to {mcsr:#x} must trap"
    # S clears SSIP via sip (legal, mideleg[1]==1), but cannot clear STIP via sip!
    await bench.commit(CSRRC, CSR_SIP, source=MIE_SSIE | MIE_STIE, source_field=1)
    assert int(dut.sip.value) == MIE_STIE
    assert int(dut.mip.value) == (MIE_STIE | MIE_SEIE)

    # S-mode SRET with SPP=0 drops to U-mode; U-mode cannot read S-CSRs!
    await bench.commit(CSRRW, CSR_SSTATUS, source=MSTATUS_SPIE_BIT)  # SPP=0, SPIE=1
    await bench.sret()
    assert int(dut.privilege.value) == 0
    assert int(dut.is_user_mode.value) == 1
    assert (int(dut.sstatus.value) & (MSTATUS_SIE_BIT | MSTATUS_SPIE_BIT)) == (
        MSTATUS_SIE_BIT | MSTATUS_SPIE_BIT
    )
    for scsr in SUPERVISOR_CSRS:
        v, ill = await bench.query(CSRRS, scsr, rd=1, source=0)
        assert (v, ill) == (0, True), f"U-mode access to {scsr:#x} must trap"

    # Delegated page fault (cause 13) from U-mode traps to S-mode!
    await bench.trap(13, 0x1800, 0xDEAD)
    assert int(dut.privilege.value) == 1
    assert int(dut.scause.value) == 13
    assert int(dut.stval.value) == 0xDEAD
    assert (int(dut.sstatus.value) & MSTATUS_SPP_BIT) == 0

    # Drop back to U-mode and test delegated U-ECALL (cause 8).
    await bench.commit(CSRRW, CSR_SSTATUS, source=0)
    await bench.sret()
    await bench.trap(CAUSE_ECALL_U, 0x2000, 0)
    assert int(dut.privilege.value) == 1
    assert int(dut.scause.value) == CAUSE_ECALL_U
    assert int(dut.sepc.value) == 0x2000
    assert (int(dut.sstatus.value) & MSTATUS_SPP_BIT) == 0

    # Non-delegated M-mode interrupt preempts S-mode even when SIE=0, MIE=0.
    await bench.trap(CAUSE_ECALL_S, 0x3000, 0)  # medeleg[9]==1 -> traps to S
    assert int(dut.privilege.value) == 1 and int(dut.scause.value) == CAUSE_ECALL_S
    assert (int(dut.sstatus.value) & MSTATUS_SPP_BIT) != 0


@cocotb.test()
async def zicntr_counters_gating_inhibit_and_write_priority(dut):
    """Verify Zicntr CSRs: mcycle, minstret, mcounteren, scounteren, mcountinhibit, URO cycle/time/instret."""
    bench = CsrBench(dut)
    await bench.reset()
    # After reset: counters are 0, mcounteren/scounteren/mcountinhibit are 0.
    assert int(dut.mcycle.value) == 0
    assert int(dut.minstret.value) == 0
    assert int(dut.mcounteren.value) == 0
    assert int(dut.scounteren.value) == 0
    assert int(dut.mcountinhibit.value) == 0

    # Live mtime_value reflects directly on `time` (0xC01) in M-mode.
    bench.drive(mtime_value=0x1122_3344_5566_7788)
    assert await bench.query(CSRRS, CSR_TIME, rd=1, source=0) == (0x1122_3344_5566_7788, False)

    # URO write attempts to cycle/time/instret trap Illegal in M-mode.
    for uro in (CSR_CYCLE, CSR_TIME, CSR_INSTRET):
        assert await bench.query(CSRRW, uro, rd=0, source=1) == (0, True)
        assert await bench.query(CSRRS, uro, rd=1, source=1, source_field=1) == (0, True)
        assert await bench.query(CSRRC, uro, rd=1, source=1, source_field=1) == (0, True)

    # mcycle counts every clock; minstret counts only on instret_retire=1.
    bench.drive(instret_retire=0)
    await bench.tick()
    assert int(dut.mcycle.value) == 1 and int(dut.minstret.value) == 0
    bench.drive(instret_retire=1)
    await bench.tick()
    assert int(dut.mcycle.value) == 2 and int(dut.minstret.value) == 1

    # M-mode CSR write to mcycle and minstret wins over automatic +1!
    bench.drive(
        csr_check=1, csr_commit=1, csr_op=CSRRW, csr_address=CSR_MCYCLE,
        csr_rd=0, csr_source=0x1000, csr_source_field=1, instret_retire=1,
    )
    await bench.tick()
    assert int(dut.mcycle.value) == 0x1000 and int(dut.minstret.value) == 2
    bench.drive(
        csr_check=1, csr_commit=1, csr_op=CSRRW, csr_address=CSR_MINSTRET,
        csr_rd=0, csr_source=0x2000, csr_source_field=1, instret_retire=1,
    )
    await bench.tick()
    bench.drive(csr_check=0, csr_commit=0, instret_retire=0)
    assert int(dut.mcycle.value) == 0x1001 and int(dut.minstret.value) == 0x2000

    # mcountinhibit WARL mask 0x5 (CY=bit0, IR=bit2; TM=bit1 & HPM hardwired 0).
    await bench.commit(CSRRW, CSR_MCOUNTINHIBIT, source=MASK64)
    assert int(dut.mcountinhibit.value) == 0x5
    cy_frozen = int(dut.mcycle.value)
    ir_frozen = int(dut.minstret.value)
    bench.drive(instret_retire=1)
    await bench.tick()
    await bench.tick()
    bench.drive(instret_retire=0)
    assert int(dut.mcycle.value) == cy_frozen
    assert int(dut.minstret.value) == ir_frozen
    # time is NEVER inhibited by mcountinhibit.
    bench.drive(mtime_value=0xABCD)
    assert await bench.query(CSRRS, CSR_TIME, rd=1, source=0) == (0xABCD, False)

    # mcounteren/scounteren WARL masks (0x7) and S/U gating.
    await bench.commit(CSRRW, CSR_MCOUNTEREN, source=MASK64)
    assert int(dut.mcounteren.value) == 0x7
    await bench.commit(CSRRW, CSR_MCOUNTEREN, source=0x2)  # TM only
    await bench.commit(CSRRW, CSR_SCOUNTEREN, source=MASK64)
    assert int(dut.scounteren.value) == 0x7
    await bench.commit(CSRRW, CSR_SCOUNTEREN, source=0x3)  # CY | TM
    # Drop to S-mode: TM allowed, CY & IR trapped; M-only counter CSRs trapped.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x0800)
    await bench.mret()
    assert int(dut.privilege.value) == 1
    assert await bench.query(CSRRS, CSR_TIME, rd=1, source=0) == (0xABCD, False)
    assert await bench.query(CSRRS, CSR_CYCLE, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRS, CSR_INSTRET, rd=1, source=0) == (0, True)
    for m_only in (CSR_MCYCLE, CSR_MINSTRET, CSR_MCOUNTEREN, CSR_MCOUNTINHIBIT):
        assert await bench.query(CSRRS, m_only, rd=1, source=0) == (0, True)
    # Drop to U-mode: mcounteren=0x2, scounteren=0x3 -> only TM (0x2) allowed.
    await bench.commit(CSRRW, CSR_SSTATUS, source=0)
    await bench.sret()
    assert int(dut.privilege.value) == 0
    assert await bench.query(CSRRS, CSR_TIME, rd=1, source=0) == (0xABCD, False)
    assert await bench.query(CSRRS, CSR_CYCLE, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRS, CSR_INSTRET, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRS, CSR_SCOUNTEREN, rd=1, source=0) == (0, True)


@cocotb.test()
async def menvcfg_and_senvcfg_warl_reset_and_privilege_gating(dut):
    """Verify menvcfg (0x30A, MRW) and senvcfg (0x10A, SRW) reset, WARL (CBIE/CBCFE/CBZE/PBMTE/STCE), and M/S/U access."""
    bench = CsrBench(dut)
    await bench.reset()

    assert int(dut.menvcfg.value) == 0
    assert int(dut.senvcfg.value) == 0
    assert await bench.query(CSRRS, CSR_MENVCFG, rd=1, source=0) == (0, False)
    assert await bench.query(CSRRS, CSR_SENVCFG, rd=1, source=0) == (0, False)

    # senvcfg WARL: CBIE[5:4] in {00, 01, 11} (10 -> 00), CBCFE[6] RW, CBZE[7] RW;
    # PBMTE[62] and STCE[63] do NOT exist in senvcfg and stay hardwired 0.
    senvcfg_warl_cases = [
        (0x00, 0x00),
        (0x10, 0x10),  # CBIE=01 (flush), CBCFE=0, CBZE=0
        (0x20, 0x00),  # CBIE=10 (reserved) -> 00!
        (0x30, 0x30),  # CBIE=11 (inval), CBCFE=0, CBZE=0
        (0x40, 0x40),  # CBIE=00, CBCFE=1, CBZE=0
        (0x50, 0x50),  # CBIE=01, CBCFE=1, CBZE=0
        (0x60, 0x40),  # CBIE=10 (reserved -> 00), CBCFE=1!
        (0x70, 0x70),  # CBIE=11, CBCFE=1, CBZE=0
        (0x80, 0x80),  # CBZE=1 (Zicboz) RW!
        (0xA0, 0x80),  # CBIE=10 (reserved -> 00), CBZE=1!
        (0xC0, 0xC0),  # CBCFE=1, CBZE=1
        (0xF0, 0xF0),  # CBIE=11, CBCFE=1, CBZE=1
        (0xFF, 0xF0),  # FIOM/WPRI masked 0, CBIE=11 & CBCFE=1 & CBZE=1 kept
        (MENVCFG_PBMTE_BIT, 0x00),
        (MENVCFG_STCE_BIT, 0x00),
        (MENVCFG_PBMTE_BIT | MENVCFG_STCE_BIT | 0xF0, 0xF0),
        (MASK64, 0xF0),
        (MASK64 ^ 0x10, 0xC0),  # bits[5:4]=10 -> 00, bits[7:6]=11 -> 0xC0
    ]
    for raw_val, expected in senvcfg_warl_cases:
        await bench.commit(CSRRW, CSR_SENVCFG, source=raw_val)
        assert int(dut.senvcfg.value) == expected, (
            f"senvcfg write {raw_val:#x} -> {int(dut.senvcfg.value):#x} != {expected:#x}"
        )
        got, illegal = await bench.query(CSRRS, CSR_SENVCFG, rd=2, source=0)
        assert (got, illegal) == (expected, False)

    # menvcfg WARL: CBIE[5:4] in {00, 01, 11} (10 -> 00), CBCFE[6], CBZE[7],
    # PBMTE[62] (Svpbmt), STCE[63] (Sstc); all other bits hardwired 0.
    menvcfg_warl_cases = [
        (0x00, 0x00),
        (0x10, 0x10),
        (0x20, 0x00),
        (0x30, 0x30),
        (0x40, 0x40),
        (0x60, 0x40),
        (0x80, 0x80),
        (0xA0, 0x80),
        (0xF0, 0xF0),
        (MENVCFG_PBMTE_BIT, MENVCFG_PBMTE_BIT),
        (MENVCFG_STCE_BIT, MENVCFG_STCE_BIT),
        (MENVCFG_PBMTE_BIT | MENVCFG_STCE_BIT, 0xC000_0000_0000_0000),
        (MENVCFG_PBMTE_BIT | (1 << 61) | 0x20, MENVCFG_PBMTE_BIT),  # bit 61 RAZ/WI, CBIE=10 -> 00
        (MENVCFG_STCE_BIT | 0x20, MENVCFG_STCE_BIT),
        (MENVCFG_PBMTE_BIT | 0xF0, 0x4000_0000_0000_00F0),
        (MASK64, 0xC000_0000_0000_00F0),
        (MASK64 ^ 0x10, 0xC000_0000_0000_00C0),
        (0x3FFF_FFFF_FFFF_FF0F, 0x0000_0000_0000_0000),
    ]
    for raw_val, expected in menvcfg_warl_cases:
        assert expected == csr_menvcfg_warl(raw_val)
        await bench.commit(CSRRW, CSR_MENVCFG, source=raw_val)
        assert int(dut.menvcfg.value) == expected, (
            f"menvcfg write {raw_val:#x} -> {int(dut.menvcfg.value):#x} != {expected:#x}"
        )
        got, illegal = await bench.query(CSRRS, CSR_MENVCFG, rd=2, source=0)
        assert (got, illegal) == (expected, False)

    # S-mode: menvcfg (0x30A) traps Illegal; senvcfg (0x10A) is RW with senvcfg WARL.
    await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT | MENVCFG_PBMTE_BIT | 0xD0)
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x0800)  # MPP=S
    await bench.mret()
    assert int(dut.privilege.value) == 1
    assert await bench.query(CSRRS, CSR_MENVCFG, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRW, CSR_MENVCFG, rd=0, source=0xF0) == (0, True)
    await bench.commit(CSRRW, CSR_SENVCFG, source=MASK64 ^ 0x10)  # CBIE=10->00, CBCFE/CBZE=1, [63:62]=0
    assert int(dut.senvcfg.value) == 0xC0
    await bench.commit(CSRRW, CSR_SENVCFG, source=MASK64)
    assert int(dut.senvcfg.value) == 0xF0
    assert int(dut.menvcfg.value) == (MENVCFG_STCE_BIT | MENVCFG_PBMTE_BIT | 0xD0)  # untouched

    # U-mode: BOTH menvcfg and senvcfg trap Illegal!
    await bench.commit(CSRRW, CSR_SSTATUS, source=0)  # SPP=0 (U)
    await bench.sret()
    assert int(dut.privilege.value) == 0
    assert await bench.query(CSRRS, CSR_MENVCFG, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRS, CSR_SENVCFG, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRW, CSR_SENVCFG, rd=0, source=0) == (0, True)

    # Reset zeroes both menvcfg and senvcfg.
    await bench.reset()
    assert int(dut.menvcfg.value) == 0
    assert int(dut.senvcfg.value) == 0


@cocotb.test()
async def sstc_stimecmp_access_gating_and_mip_stip_semantics(dut):
    """Verify ratified Sstc v1.0: stimecmp reset/RW/access gating, 0x15D illegal, registered mtime>=stimecmp, and mip.STIP RO/RW."""
    bench = CsrBench(dut)
    await bench.reset()

    # 1. Reset state: stimecmp == MASK64 prevents spurious STIP when STCE=1.
    assert int(dut.stimecmp.value) == MASK64
    assert int(dut.menvcfg.value) == 0
    assert int(dut.mip.value) == 0
    assert int(dut.sip.value) == 0
    assert await bench.query(CSRRS, CSR_STIMECMP, rd=1, source=0) == (MASK64, False)

    # 2. Enabling menvcfg.STCE = 1 with stimecmp at reset and mtime=0 does NOT assert STIP.
    await bench.commit(CSRRW, CSR_MIDELEG, source=MIE_STIE | MIE_SSIE | MIE_SEIE)
    await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT)
    assert int(dut.mip.value) == 0 and int(dut.sip.value) == 0

    # Unsigned 64-bit boundary: mtime == MASK64 - 1 -> 0; mtime == MASK64 -> 1 (after 1 tick).
    bench.drive(mtime_value=MASK64 - 1)
    await bench.tick()
    assert int(dut.mip.value) == 0
    bench.drive(mtime_value=MASK64)
    # 1-cycle registered comparator: before clock edge, sstc_stip_r still holds 0.
    await _settle()
    assert int(dut.mip.value) == 0
    await bench.tick()
    assert int(dut.mip.value) == MIE_STIE
    assert int(dut.sip.value) == MIE_STIE

    # Unsigned sign-bit crossing: 0x8000... >= 0x7FFF... is True; reverse is False.
    bench.drive(mtime_value=0x7FFF_FFFF_FFFF_FFFF)
    await bench.commit(CSRRW, CSR_STIMECMP, source=0x8000_0000_0000_0000)
    # Commit edge updates BOTH stimecmp_r and sstc_stip_r immediately (zero stale STIP!).
    assert int(dut.stimecmp.value) == 0x8000_0000_0000_0000
    assert int(dut.mip.value) == 0 and int(dut.sip.value) == 0

    bench.drive(mtime_value=0x8000_0000_0000_0000)
    await bench.tick()
    assert int(dut.mip.value) == MIE_STIE
    await bench.commit(CSRRW, CSR_STIMECMP, source=0x7FFF_FFFF_FFFF_FFFF)
    assert int(dut.mip.value) == MIE_STIE
    # Clearing via future stimecmp takes effect on the commit edge itself!
    await bench.commit(CSRRW, CSR_STIMECMP, source=0x8000_0000_0000_0001)
    assert int(dut.mip.value) == 0 and int(dut.sip.value) == 0
    # Immediate assertion via past stimecmp takes effect on the commit edge itself!
    await bench.commit(CSRRW, CSR_STIMECMP, source=0x8000_0000_0000_0000)
    assert int(dut.mip.value) == MIE_STIE and int(dut.sip.value) == MIE_STIE

    # Zero == Zero boundary.
    bench.drive(mtime_value=0)
    await bench.commit(CSRRW, CSR_STIMECMP, source=0)
    assert int(dut.mip.value) == MIE_STIE
    await bench.commit(CSRRW, CSR_STIMECMP, source=1)
    assert int(dut.mip.value) == 0

    # 3. All 6 Zicsr operations on stimecmp (0x14D) including rd=0 and rs1/zimm=0 rules.
    await bench.commit(CSRRW, CSR_STIMECMP, source=0x1122_3344_5566_7700)
    assert await bench.query(CSRRW, CSR_STIMECMP, rd=0, source=0) == (0, False)
    assert await bench.commit(CSRRS, CSR_STIMECMP, rd=5, source=0xFF, source_field=0) == 0x1122_3344_5566_7700
    assert int(dut.stimecmp.value) == 0x1122_3344_5566_7700  # rs1=0 suppresses write
    await bench.commit(CSRRS, CSR_STIMECMP, rd=5, source=0xAA, source_field=3)
    assert int(dut.stimecmp.value) == 0x1122_3344_5566_77AA
    await bench.commit(CSRRC, CSR_STIMECMP, rd=5, source=0x22, source_field=3)
    assert int(dut.stimecmp.value) == 0x1122_3344_5566_7788
    await bench.commit(CSRRWI, CSR_STIMECMP, rd=5, source=MASK64, source_field=0x15)
    assert int(dut.stimecmp.value) == 0x15
    await bench.commit(CSRRSI, CSR_STIMECMP, rd=5, source=MASK64, source_field=0x0A)
    assert int(dut.stimecmp.value) == 0x1F
    await bench.commit(CSRRCI, CSR_STIMECMP, rd=5, source=MASK64, source_field=0x05)
    assert int(dut.stimecmp.value) == 0x1A

    # 4. mip.STIP RO vs RW across STCE transitions (stip_r preserved cleanly, never leaks).
    await bench.reset()
    await bench.commit(CSRRW, CSR_MIDELEG, source=MIE_STIE | MIE_SSIE | MIE_SEIE)
    bench.drive(mtime_value=100)
    await bench.commit(CSRRW, CSR_STIMECMP, source=500)  # sstc_stip_r = 0
    # STCE == 0: legacy M-mode write to mip.STIP works.
    await bench.commit(CSRRW, CSR_MIP, source=MIE_STIE)
    assert int(dut.mip.value) == MIE_STIE and int(dut.sip.value) == MIE_STIE
    # STCE 0 -> 1: legacy stip_r must NOT leak into hardware STIP!
    await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT)
    assert int(dut.mip.value) == 0 and int(dut.sip.value) == 0
    # While STCE == 1 and sstc_stip_r == 0: writes to mip[5] are ignored, SSIP/SEIP still work.
    await bench.commit(CSRRW, CSR_MIP, source=MIE_SSIE | MIE_STIE | MIE_SEIE)
    assert int(dut.mip.value) == (MIE_SSIE | MIE_SEIE)
    assert int(dut.sip.value) == (MIE_SSIE | MIE_SEIE)
    # Trigger sstc_stip_r = 1 via stimecmp <= mtime: writes clearing mip[5] are ignored!
    await bench.commit(CSRRW, CSR_STIMECMP, source=100)
    assert int(dut.mip.value) == (MIE_SSIE | MIE_STIE | MIE_SEIE)
    await bench.commit(CSRRW, CSR_MIP, source=0)
    assert int(dut.mip.value) == MIE_STIE
    await bench.commit(CSRRC, CSR_MIP, source=MIE_STIE, source_field=1)
    assert int(dut.mip.value) == MIE_STIE
    # STCE 1 -> 0: reverts to preserved legacy stip_r (1), and M-mode can clear it again.
    await bench.commit(CSRRW, CSR_MENVCFG, source=0)
    assert int(dut.mip.value) == MIE_STIE
    await bench.commit(CSRRC, CSR_MIP, source=MIE_STIE, source_field=1)
    assert int(dut.mip.value) == 0
    # With STCE == 0 and stip_r == 0, even mtime >= stimecmp does NOT assert mip.STIP!
    bench.drive(mtime_value=200)
    await bench.tick()
    assert int(dut.mip.value) == 0

    # 5. Exact Sstc v1.0 access-gating matrix across (priv, menvcfg.STCE, mcounteren.TM).
    # M-mode: stimecmp (0x14D) ALWAYS legal for all 4 (STCE, TM) combos; 0x15D ALWAYS illegal!
    for stce in (0, 1):
        for tm in (0, 1):
            await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT if stce else 0)
            await bench.commit(CSRRW, CSR_MCOUNTEREN, source=0x2 if tm else 0)
            val = 0x1000 + (stce << 4) + tm
            await bench.commit(CSRRW, CSR_STIMECMP, source=val)
            assert await bench.query(CSRRS, CSR_STIMECMP, rd=1, source=0) == (val, False)
            assert await bench.query(CSRRS, 0x15D, rd=1, source=0) == (0, True)
            assert await bench.query(CSRRW, 0x15D, rd=0, source=0) == (0, True)

    # S-mode: legal iff STCE == 1 && mcounteren.TM == 1 (independent of scounteren.TM & mstatus.TVM!).
    for stce in (0, 1):
        for tm in (0, 1):
            await bench.reset()
            await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT if stce else 0)
            await bench.commit(CSRRW, CSR_MCOUNTEREN, source=0x2 if tm else 0)
            await bench.commit(CSRRW, CSR_SCOUNTEREN, source=0)  # scounteren.TM=0!
            await bench.commit(CSRRW, CSR_STIMECMP, source=0x5555)
            await bench.commit(
                CSRRW, CSR_MSTATUS, source=0x0800 | MSTATUS_TVM_BIT
            )  # MPP=S, TVM=1
            await bench.mret()
            assert int(dut.privilege.value) == 1
            allowed = bool(stce and tm)
            # Both pure read (rs1=0) and write must obey gating!
            got_rd, ill_rd = await bench.query(CSRRS, CSR_STIMECMP, rd=2, source=0, source_field=0)
            got_wr, ill_wr = await bench.query(CSRRW, CSR_STIMECMP, rd=2, source=0x9999, source_field=1)
            assert ill_rd == (not allowed), f"S read (STCE={stce}, TM={tm}): ill={ill_rd}"
            assert ill_wr == (not allowed), f"S write (STCE={stce}, TM={tm}): ill={ill_wr}"
            if allowed:
                assert got_rd == 0x5555 and got_wr == 0x5555
                await bench.commit(CSRRW, CSR_STIMECMP, source=0xCAFE_BABE)
                assert int(dut.stimecmp.value) == 0xCAFE_BABE
                # sip.STIP remains RO in S-mode even when stimecmp is accessible.
                bench.drive(mtime_value=0xCAFE_BABE)
                await bench.tick()
                await bench.commit(CSRRC, CSR_SIP, source=MIE_STIE, source_field=1)
                assert (int(dut.mip.value) & MIE_STIE) != 0
            else:
                assert got_rd == 0 and got_wr == 0
                # Attempted write must NOT mutate stimecmp.
                bench.drive(
                    csr_check=1, csr_commit=1, csr_op=CSRRW,
                    csr_address=CSR_STIMECMP, csr_source=0xDEAD, csr_rd=0,
                )
                await bench.tick()
                bench.drive(csr_check=0, csr_commit=0)
                assert int(dut.stimecmp.value) == 0x5555
            # RV32 stimecmph (0x15D) ALWAYS illegal in S-mode.
            assert await bench.query(CSRRS, 0x15D, rd=1, source=0) == (0, True)

    # U-mode: ALWAYS illegal even when STCE=1, mcounteren.TM=1, scounteren.TM=1!
    await bench.reset()
    await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT)
    await bench.commit(CSRRW, CSR_MCOUNTEREN, source=0x7)
    await bench.commit(CSRRW, CSR_SCOUNTEREN, source=0x7)
    await bench.commit(CSRRW, CSR_MSTATUS, source=0)  # MPP=U
    await bench.mret()
    assert int(dut.privilege.value) == 0
    assert await bench.query(CSRRS, CSR_STIMECMP, rd=1, source=0) == (0, True)
    assert await bench.query(CSRRW, CSR_STIMECMP, rd=0, source=0) == (0, True)
    assert await bench.query(CSRRS, 0x15D, rd=1, source=0) == (0, True)

    # 6. Delegated vs non-delegated interrupt pending/cause/trap_to_s/vectored stvec.
    await bench.reset()
    await bench.commit(CSRRW, CSR_MENVCFG, source=MENVCFG_STCE_BIT)
    await bench.commit(CSRRW, CSR_MCOUNTEREN, source=0x2)
    await bench.commit(CSRRW, CSR_MIDELEG, source=MIE_STIE)
    await bench.commit(CSRRW, CSR_MIE, source=MIE_STIE)
    await bench.commit(CSRRW, CSR_STVEC, source=0x1001)  # vectored mode!
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x0800 | MSTATUS_SIE_BIT)  # MPP=S, SIE=1
    await bench.mret()
    bench.drive(mtime_value=50)
    await bench.commit(CSRRW, CSR_STIMECMP, source=50)
    stip_cause = IRQ_CAUSE_BIT | IRQ_CODE_S_TIMER
    assert int(dut.interrupt_pending.value) == 1
    assert int(dut.interrupt_cause.value) == stip_cause
    bench.drive(trap_cause=stip_cause)
    await _settle()
    assert int(dut.trap_to_s.value) == 1
    assert int(dut.trap_target.value) == 0x1000 + 4 * IRQ_CODE_S_TIMER


@cocotb.test()
async def zihpm_hardwired_zero_csrs_privilege_and_ro_rules(dut):
    """Verify all 87 Zihpm CSRs (mhpmevent3..31, mhpmcounter3..31, hpmcounter3..31)."""
    bench = CsrBench(dut)
    await bench.reset()

    # M-mode: mhpmevent3..31 (MRW) and mhpmcounter3..31 (MRW) read 0 and ignore writes.
    for addr in MHPMEVENT_CSRS + MHPMCOUNTER_CSRS:
        for op in ALL_OPS:
            old, illegal = await bench.query(
                op, addr, rd=5, source=MASK64, source_field=0x1F, expect_legal=True
            )
            assert not illegal and old == 0
        await bench.commit(CSRRW, addr, rd=5, source=MASK64, source_field=1)
        after, illegal = await bench.query(CSRRS, addr, rd=5, source=0, expect_legal=True)
        assert not illegal and after == 0

    # M-mode: hpmcounter3..31 (URO) pure reads return 0; ALL write forms trap Illegal!
    ro_write_cases = (
        (CSRRW, 0, 0, 0),
        (CSRRW, 5, MASK64, 1),
        (CSRRWI, 0, 0, 0),
        (CSRRS, 5, 0, 1),       # rs1 != x0 even with runtime 0 -> writes -> illegal
        (CSRRC, 5, 0, 2),
        (CSRRSI, 5, 0, 1),
        (CSRRCI, 5, 0, 1),
    )
    for addr in HPMCOUNTER_CSRS:
        for op in (CSRRS, CSRRC, CSRRSI, CSRRCI):
            val, illegal = await bench.query(
                op, addr, rd=5, source=MASK64, source_field=0, expect_legal=True
            )
            assert not illegal and val == 0
        for op, rd, src, field in ro_write_cases:
            val, illegal = await bench.query(op, addr, rd=rd, source=src, source_field=field)
            assert illegal and val == 0, f"hpmcounter {addr:#x} write op={op} must trap"

    # mcounteren/scounteren/mcountinhibit keep HPM bits [31:3] WARL-0.
    await bench.commit(CSRRW, CSR_MCOUNTEREN, source=MASK64)
    assert int(dut.mcounteren.value) == 0x7
    await bench.commit(CSRRW, CSR_SCOUNTEREN, source=MASK64)
    assert int(dut.scounteren.value) == 0x7
    await bench.commit(CSRRW, CSR_MCOUNTINHIBIT, source=MASK64)
    assert int(dut.mcountinhibit.value) == 0x5

    # Adjacent gaps & RV32 *h high-half counters remain Illegal in M-mode.
    for bad in (0x321, 0x322, 0xB01, 0xB20, 0xB80, 0xB83, 0xB9F, 0xC20, 0xC80, 0xC83, 0xC9F):
        val, illegal = await bench.query(CSRRS, bad, rd=5, source=0)
        assert illegal and val == 0, f"unsupported addr {bad:#x} must trap in M-mode"

    # Drop to S-mode: mhpmevent*/mhpmcounter* trap (M-only), hpmcounter* trap (mcounteren[31:3]==0).
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x0800)
    await bench.mret()
    assert int(dut.privilege.value) == 1
    for addr in ZIHPM_CSRS:
        val, illegal = await bench.query(CSRRS, addr, rd=5, source=0)
        assert illegal and val == 0, f"S-mode read of {addr:#x} must trap"
        val, illegal = await bench.query(CSRRW, addr, rd=0, source=1)
        assert illegal and val == 0, f"S-mode write of {addr:#x} must trap"

    # Drop to U-mode: all 87 Zihpm CSRs trap on read and write.
    await bench.commit(CSRRW, CSR_SSTATUS, source=0)
    await bench.sret()
    assert int(dut.privilege.value) == 0
    for addr in ZIHPM_CSRS:
        val, illegal = await bench.query(CSRRS, addr, rd=5, source=0)
        assert illegal and val == 0, f"U-mode read of {addr:#x} must trap"
        val, illegal = await bench.query(CSRRW, addr, rd=0, source=1)
        assert illegal and val == 0, f"U-mode write of {addr:#x} must trap"


@cocotb.test()
async def model_cross_check_random_sequences(dut):
    bench = CsrBench(dut)
    await bench.reset()
    model = MachineCsrModel()
    rng = random.Random(0xC5C5)
    pool = (
        ALL_CSRS
        + SUPERVISOR_CSRS
        + DELEG_CSRS
        + ENVCFG_CSRS
        + ZICNTR_CSRS
        + ZIHPM_CSRS
        + (CSR_MISA,)
        + MACHINE_INFO_CSRS
        + UNSUPPORTED_ADDRS
    )
    for step in range(450):
        # Randomize live IRQ inputs and live mtime_value (including values near
        # model.stimecmp to exercise Sstc >= boundaries), then compare all state.
        sw, timer, ext = rng.randrange(2), rng.randrange(2), rng.randrange(2)
        if rng.random() < 0.35:
            mt = (model.stimecmp + rng.choice((-1, 0, 1))) & MASK64
        else:
            mt = rng.getrandbits(64)
        retire = bool(rng.randrange(2))
        model.irq_software = bool(sw)
        model.irq_timer = bool(timer)
        model.irq_external = bool(ext)
        model.mtime_value = mt
        bench.drive(mtime_value=mt, instret_retire=int(retire))
        await bench.set_irqs(sw, timer, ext)
        assert_dut_matches_model(dut, model, trap_cause=0)

        action = rng.randrange(12)
        if action < 6:
            address = rng.choice(pool)
            op = rng.choice(ALL_OPS + ILLEGAL_OPS)
            rd = rng.choice((0, 0, rng.randrange(1, 32)))
            source = rng.getrandbits(64)
            field = rng.randrange(32)
            expected_read, expected_illegal = model.csr_query(
                op, address, rd, source, field
            )
            bench.drive(
                csr_check=1,
                csr_commit=0,
                csr_op=op,
                csr_address=address,
                csr_rd=rd,
                csr_source=source,
                csr_source_field=field,
            )
            await _settle()
            assert bool(int(dut.csr_illegal.value)) == expected_illegal
            assert int(dut.csr_read_value.value) == expected_read
            if not expected_illegal and rng.random() < 0.7:
                bench.drive(
                    csr_check=1,
                    csr_commit=1,
                    csr_op=op,
                    csr_address=address,
                    csr_rd=rd,
                    csr_source=source,
                    csr_source_field=field,
                    trap_valid=0,
                    mret_valid=0,
                    sret_valid=0,
                )
                await bench.tick()
                model.csr_commit(
                    op, address, rd, source, field,
                    instret_retire=retire, advance_counters=True,
                )
            bench.drive(csr_check=0, csr_commit=0)
            await _settle()
        elif action < 9:
            cause = rng.choice(
                (
                    rng.randrange(16),
                    IRQ_CAUSE_BIT | rng.choice((1, 3, 5, 7, 9, 11)),
                    rng.getrandbits(64),
                )
            )
            pc = rng.getrandbits(64)
            tval = rng.getrandbits(64)
            await bench.trap(cause, pc, tval)
            model.trap(cause, pc, tval)
            model.tick_counters(instret_retire=retire)
        elif action == 9:
            await bench.mret()
            model.mret()
            model.tick_counters(instret_retire=retire)
        elif action == 10:
            await bench.sret()
            model.sret()
            model.tick_counters(instret_retire=retire)
        else:
            await bench.reset()
            model.reset()
            bench.drive(mtime_value=mt, instret_retire=int(retire))
            await bench.set_irqs(sw, timer, ext)
        assert_dut_matches_model(dut, model, trap_cause=0)
