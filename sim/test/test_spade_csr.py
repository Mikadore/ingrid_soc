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
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MIE,
    CSR_MIP,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_NAMES,
    CSR_RESETS,
    CSRRCI,
    CSRRWI,
    CSRRC,
    CSRRS,
    CSRRSI,
    CSRRW,
    IRQ_CAUSE_BIT,
    IRQ_CODE_EXTERNAL,
    IRQ_CODE_SOFTWARE,
    IRQ_CODE_TIMER,
    MASK64,
    MIE_MEIE,
    MIE_MSIE,
    MIE_MTIE,
    MSTATUS_MIE_BIT,
    MSTATUS_MPIE_BIT,
    MSTATUS_MPP_FIXED,
    MSTATUS_MPP_U,
    csr_mstatus_mpp_warl,
    MachineCsrModel,
    csr_interrupt_cause,
    csr_interrupt_pending,
    csr_mepc_warl,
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
    0x000, 0x100, 0x301, 0x302, 0x303, 0x306, 0x33F, 0x345,
    0x3A1, 0x3A2, 0x3A3, 0x3B8, 0x3BF, 0x7C0, 0xFFF,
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
            irq_software=0,
            irq_timer=0,
            irq_external=0,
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
        )
        await self.tick()
        self.drive(mret_valid=0)
        await _settle()

    async def set_irqs(self, software: int = 0, timer: int = 0, external: int = 0) -> None:
        self.drive(
            irq_software=software,
            irq_timer=timer,
            irq_external=external,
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
    assert int(dut.interrupt_pending.value) == int(model.interrupt_pending)
    assert int(dut.interrupt_cause.value) == model.interrupt_cause
    assert int(dut.mret_target.value) == model.mret_target
    assert int(dut.trap_target.value) == model.trap_target(trap_cause)
    assert int(dut.privilege.value) == model.privilege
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
    # mstatus: MPP is WARL over M (3) and U (0); encodings 01/10 normalize
    # to U (0), and only MIE/MPIE are writable besides MPP.
    cases = [
        (0, 0x0000),
        (MASK64, 0x1888),
        (MSTATUS_MIE_BIT, 0x0008),
        (MSTATUS_MPIE_BIT, 0x0080),
        (0x0000000000001800, 0x1800),
        (0x0000000000000800, 0x0000),  # MPP=01 illegal -> U
        (0x0000000000001000, 0x0000),  # MPP=10 illegal -> U
        (0x0000000000001008, 0x0008),  # MPP=10 illegal -> U, MIE kept
        (0x00000000FFFFF777, 0x0000),
    ]
    for source, expected in cases:
        await bench.commit(CSRRW, CSR_MSTATUS, source=source)
        assert int(dut.mstatus.value) == expected
    # mie mask.
    for source, expected in (
        (0, 0),
        (MASK64, 0x888),
        (0x0000000000000888, 0x888),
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
    # mip reads live zero and ignores writes.
    old = await bench.commit(CSRRW, CSR_MIP, source=MASK64)
    assert old == 0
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
                op, CSR_MIP, rd=3, source=MASK64, source_field=0x1F
            )
            assert not illegal
            assert old == expected_mip
            bench.drive(
                csr_check=1,
                csr_commit=1,
                csr_op=op,
                csr_address=CSR_MIP,
                csr_source=MASK64,
                csr_source_field=0x1F,
                csr_rd=3,
            )
            await bench.tick()
            bench.drive(csr_check=0, csr_commit=0)
            await _settle()
            assert int(dut.mip.value) == expected_mip, "mip write must be ignored"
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

    # Trap with old MIE=1: MIE<=0, MPIE<=1, MPP fixed 3; mepc masked;
    # mcause/mtval full; mtvec/mie/mscratch unchanged.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0x1800 | MSTATUS_MIE_BIT)
    assert int(dut.mstatus.value) == 0x1808
    cause = IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
    await bench.trap(cause, 0x100000003, 0xFFFFFFFFFFFFFFFF)
    snap = await bench.snapshot()
    assert snap["mstatus"] == csr_mstatus_read(False, True) == 0x1880
    assert snap["mepc"] == 0x100000000
    assert snap["mcause"] == cause
    assert snap["mtval"] == MASK64
    assert snap["mtvec"] == 0x501
    assert snap["mie"] == 0x808
    assert snap["mscratch"] == 0x1122334455667788
    assert snap["mret_target"] == 0x100000000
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
    assert snap["mstatus"] == 0x1800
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
    assert snap["mstatus"] == 0x0088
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
    assert int(dut.mstatus.value) == 0x0080
    assert int(dut.privilege.value) == 3
    # Case old MPP=U -> MRET drops to U; M-mode CSRs become privilege-illegal
    # until a trap returns to M.
    await bench.commit(CSRRW, CSR_MSTATUS, source=0)
    await bench.mret()
    assert int(dut.privilege.value) == 0
    assert int(dut.mstatus.value) == 0x0080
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
    assert snap["mstatus"] == 0x1800, "MRET update must lose to trap"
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
    assert snap["mstatus"] == csr_mstatus_read(True, True, mpp=MSTATUS_MPP_U) == 0x0088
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
async def model_cross_check_random_sequences(dut):
    bench = CsrBench(dut)
    await bench.reset()
    model = MachineCsrModel()
    rng = random.Random(0xC5C5)
    for step in range(300):
        # Randomize live IRQ inputs, then compare all combinational state.
        sw, timer, ext = rng.randrange(2), rng.randrange(2), rng.randrange(2)
        model.irq_software = bool(sw)
        model.irq_timer = bool(timer)
        model.irq_external = bool(ext)
        await bench.set_irqs(sw, timer, ext)
        assert_dut_matches_model(dut, model, trap_cause=0)

        action = rng.randrange(10)
        if action < 6:
            address = rng.choice(ALL_CSRS + UNSUPPORTED_ADDRS)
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
                )
                await bench.tick()
                model.csr_commit(op, address, rd, source, field)
            bench.drive(csr_check=0, csr_commit=0)
            await _settle()
        elif action < 8:
            cause = rng.choice(
                (
                    rng.randrange(12),
                    IRQ_CAUSE_BIT | rng.choice((3, 7, 11)),
                    rng.getrandbits(64),
                )
            )
            pc = rng.getrandbits(64)
            tval = rng.getrandbits(64)
            await bench.trap(cause, pc, tval)
            model.trap(cause, pc, tval)
        elif action == 8:
            await bench.mret()
            model.mret()
        else:
            await bench.reset()
            model.reset()
            await bench.set_irqs(sw, timer, ext)
        assert_dut_matches_model(dut, model, trap_cause=0)
