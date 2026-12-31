"""RV64I operation and comparison checks for the generated Spade ALU."""

import random

import cocotb
from cocotb.triggers import Timer


# Keep these values in the same order as AluOp in src/alu.spade.
ADD = 0
SUB = 1
SLL = 2
SLT = 3
SLTU = 4
XOR = 5
SRL = 6
SRA = 7
OR = 8
AND = 9
ADDW = 10
SUBW = 11
SLLW = 12
SRLW = 13
SRAW = 14
CZERO_EQZ = 15
CZERO_NEZ = 16

MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1
SIGN32 = 1 << 31
SIGN64 = 1 << 63


def signed(value: int, sign_bit: int, width: int) -> int:
    value &= (1 << width) - 1
    return value - (1 << width) if value & sign_bit else value


def sign_extend_word(value: int) -> int:
    value &= MASK32
    return (value | (MASK64 ^ MASK32)) if value & SIGN32 else value


def reference(op: int, a: int, b: int) -> tuple[int, bool, bool, bool]:
    a &= MASK64
    b &= MASK64

    if op == ADD:
        result = a + b
    elif op == SUB:
        result = a - b
    elif op == SLL:
        result = a << (b & 0x3F)
    elif op == SLT:
        result = int(signed(a, SIGN64, 64) < signed(b, SIGN64, 64))
    elif op == SLTU:
        result = int(a < b)
    elif op == XOR:
        result = a ^ b
    elif op == SRL:
        result = a >> (b & 0x3F)
    elif op == SRA:
        result = signed(a, SIGN64, 64) >> (b & 0x3F)
    elif op == OR:
        result = a | b
    elif op == AND:
        result = a & b
    elif op == ADDW:
        result = sign_extend_word((a + b) & MASK32)
    elif op == SUBW:
        result = sign_extend_word((a - b) & MASK32)
    elif op == SLLW:
        result = sign_extend_word((a & MASK32) << (b & 0x1F))
    elif op == SRLW:
        result = sign_extend_word((a & MASK32) >> (b & 0x1F))
    elif op == SRAW:
        result = sign_extend_word(signed(a & MASK32, SIGN32, 32) >> (b & 0x1F))
    elif op == CZERO_EQZ:
        result = 0 if b == 0 else a
    elif op == CZERO_NEZ:
        result = 0 if b != 0 else a
    else:
        raise AssertionError(f"unknown ALU operation {op}")

    return (
        result & MASK64,
        a == b,
        signed(a, SIGN64, 64) < signed(b, SIGN64, 64),
        a < b,
    )


async def check_case(dut, op: int, a: int, b: int) -> None:
    expected_result, expected_eq, expected_lt, expected_ltu = reference(op, a, b)
    dut.op.value = op
    dut.a.value = a & MASK64
    dut.b.value = b & MASK64
    await Timer(1, unit="ns")

    actual_result = int(dut.result.value)
    actual_eq = bool(int(dut.a_eq_b.value))
    actual_lt = bool(int(dut.a_lt_b.value))
    actual_ltu = bool(int(dut.a_ltu_b.value))
    assert actual_result == expected_result, (
        f"op={op} a={a & MASK64:#018x} b={b & MASK64:#018x}: "
        f"result {actual_result:#018x}, expected {expected_result:#018x}"
    )
    assert actual_eq == expected_eq, f"op={op}: equality flag mismatch"
    assert actual_lt == expected_lt, f"op={op}: signed less-than flag mismatch"
    assert actual_ltu == expected_ltu, f"op={op}: unsigned less-than flag mismatch"


@cocotb.test()
async def rv64_operations_and_flags_match_reference(dut):
    boundary_operands = (
        (0, 0),
        (0, MASK64),
        (1, 0),
        (MASK64, 1),
        (SIGN64, 0),
        (SIGN64, 1),
        (SIGN64 - 1, SIGN64),
        (0x00000000FFFFFFFF, 1),
        (0x000000007FFFFFFF, 1),
        (0x0000000080000000, 1),
        (0xFFFFFFFF00000000, 0x00000000FFFFFFFF),
        (0x0123456789ABCDEF, 40),
        (0xFEDCBA9876543210, 63),
    )
    op_count = 17 if len(dut.op) >= 5 else 15
    for op in range(op_count):
        for a, b in boundary_operands:
            await check_case(dut, op, a, b)

    rng = random.Random(0x1A_1B_1D)
    for _ in range(32):
        a = rng.getrandbits(64)
        b = rng.getrandbits(64)
        for op in range(op_count):
            await check_case(dut, op, a, b)
