"""Internal RV64I ALU, PC-adder and branch-comparator unit checks.

Exercises the flat-port ``ingrid_svc_alu_dut`` top against an independent
Python model: all fifteen ALU operations with W-form sign extension, the
separate 65-bit PC+4 adder and PC+imm adder, and every branch comparator.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

ADD, SUB, SLL, SLT, SLTU, XOR, SRL, SRA, OR, AND, ADDW, SUBW, SLLW, SRLW, SRAW = range(15)
MASK32 = (1 << 31) - 1
MASK64 = (1 << 64) - 1
MASK65 = (1 << 65) - 1
SIGN64 = 1 << 63
SIGN32 = 1 << 31


def sext32(value: int) -> int:
    value &= (1 << 32) - 1
    return (value | ((1 << 64) - (1 << 32))) if value & SIGN32 else value


def signed64(value: int) -> int:
    value &= MASK64
    return value - (1 << 64) if value & SIGN64 else value


def signed32(value: int) -> int:
    value &= (1 << 32) - 1
    return value - (1 << 32) if value & SIGN32 else value


def reference(op: int, a: int, b: int) -> int:
    a &= MASK64
    b &= MASK64
    if op == ADD:
        return (a + b) & MASK64
    if op == SUB:
        return (a - b) & MASK64
    if op == SLL:
        return (a << (b & 0x3F)) & MASK64
    if op == SLT:
        return int(signed64(a) < signed64(b))
    if op == SLTU:
        return int(a < b)
    if op == XOR:
        return a ^ b
    if op == SRL:
        return a >> (b & 0x3F)
    if op == SRA:
        return (signed64(a) >> (b & 0x3F)) & MASK64
    if op == OR:
        return a | b
    if op == AND:
        return a & b
    if op == ADDW:
        return sext32((a + b) & 0xFFFFFFFF)
    if op == SUBW:
        return sext32((a - b) & 0xFFFFFFFF)
    if op == SLLW:
        return sext32(((a & 0xFFFFFFFF) << (b & 0x1F)) & 0xFFFFFFFF)
    if op == SRLW:
        return sext32((a & 0xFFFFFFFF) >> (b & 0x1F))
    if op == SRAW:
        return sext32((signed32(a) >> (b & 0x1F)) & 0xFFFFFFFF)
    raise AssertionError(f"unknown op {op}")


async def settle(dut, *, op=0, a=0, b=0, branch_op=0, cmp_a=0, cmp_b=0):
    dut.op.value = int(op)
    dut.a.value = a & MASK64
    dut.b.value = b & MASK64
    dut.branch_op.value = int(branch_op)
    dut.cmp_a.value = cmp_a & MASK64
    dut.cmp_b.value = cmp_b & MASK64
    await Timer(1, unit="ns")


@cocotb.test()
async def alu_operations_match_reference(dut):
    boundary = [
        (0, 0), (0, MASK64), (1, 0), (MASK64, 1),
        (SIGN64, 0), (SIGN64, 1), (SIGN64 - 1, SIGN64),
        (0x00000000FFFFFFFF, 1), (0x000000007FFFFFFF, 1),
        (0x0000000080000000, 1),
        (0xFFFFFFFF00000000, 0x00000000FFFFFFFF),
        (0x0123456789ABCDEF, 40), (0xFEDCBA9876543210, 60),
    ]
    for op in range(15):
        for a, b in boundary:
            await settle(dut, op=op, a=a, b=b)
            got = int(dut.result.value)
            want = reference(op, a, b)
            assert got == want, (
                f"op={op} a={a:#018x} b={b:#018x}: {got:#018x} != {want:#018x}"
            )
    rng = random.Random(0xA1_0C_0F)
    for _ in range(64):
        a = rng.getrandbits(64)
        b = rng.getrandbits(64)
        for op in range(15):
            await settle(dut, op=op, a=a, b=b)
            assert int(dut.result.value) == reference(op, a, b)


@cocotb.test()
async def pc_adders_keep_65bit_and_full_widths(dut):
    cases = [
        (0x0, 0x0),
        (0x4, 0x100000000),
        (0xFFFFFFFC, 0x100),
        (0xFFFFFFFFFFFFFFFC, 0x0),
        (0xFFFFFFFFFFFFFFFF, 0x20),
        (0xFFFFFFFFFFFFFFF8, 0x100000000),
        (0x7FFFFFFFFFFFFFFF, -4 & MASK64),
    ]
    for pc, imm in cases:
        await settle(dut, op=ADD, a=0, b=0)
        dut.pc.value = pc & MASK64
        dut.pc_imm.value = imm & MASK64
        await Timer(1, unit="ns")
        assert int(dut.pc_plus_imm.value) == ((pc + imm) & MASK64), (
            f"pc={pc:#018x} imm={imm:#018x} pc+imm mismatch"
        )
        assert int(dut.pc_plus_four_wide.value) == ((pc + 4) & MASK65), (
            f"pc={pc:#018x}: pc+4_wide={int(dut.pc_plus_four_wide.value):#020x}"
        )


@cocotb.test()
async def branch_comparators_cover_all_types(dut):
    cases = [
        (0, 0),
        (1, 0),
        (0, 1),
        (0xFFFFFFFFFFFFFFFF, 1),
        (1, 0xFFFFFFFFFFFFFFFF),
        (0x8000000000000000, 0x7FFFFFFFFFFFFFFF),
        (0x7FFFFFFFFFFFFFFF, 0x8000000000000000),
    ]
    for cmp_a, cmp_b in cases:
        a, b = cmp_a & MASK64, cmp_b & MASK64
        expected = {
            1: a == b,
            2: a != b,
            3: signed64(a) < signed64(b),
            4: not (signed64(a) < signed64(b)),
            5: a < b,
            6: not (a < b),
            0: False,
        }
        for branch_op in range(7):
            await settle(dut, branch_op=branch_op, cmp_a=a, cmp_b=b)
            assert int(dut.branch_taken.value) == int(expected[branch_op]), (
                f"branch_op={branch_op} cmp_a={a:#018x} cmp_b={b:#018x}"
            )
        # Comparator must be independent of the ALU operand/data path.
        await settle(dut, op=ADD, a=7, b=9, branch_op=0, cmp_a=a, cmp_b=b)
        assert int(dut.branch_taken.value) == 0
