"""Python-reference arithmetic checks for the Spade RV64 divider.

Handshake-only coverage lives in test_spade_divider.py.
"""

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


DIV, DIVU, REM, REMU, DIVW, DIVUW, REMW, REMUW = 1, 2, 3, 4, 5, 6, 7, 8
MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1
SIGN32 = 1 << 31
SIGN64 = 1 << 63
INT32_MIN = -(1 << 31)
INT64_MIN = -(1 << 63)


def signed32(value: int) -> int:
    value &= MASK32
    return value - (1 << 32) if value & SIGN32 else value


def signed64(value: int) -> int:
    value &= MASK64
    return value - (1 << 64) if value & SIGN64 else value


def sext32(value: int) -> int:
    low = value & MASK32
    return (low | (MASK64 & ~MASK32)) if (low & SIGN32) else low


def truncating_division(a: int, b: int) -> tuple[int, int]:
    quotient_magnitude = abs(a) // abs(b)
    quotient = -quotient_magnitude if (a < 0) != (b < 0) else quotient_magnitude
    return quotient, a - quotient * b


def reference(op: int, a: int, b: int) -> int:
    a &= MASK64
    b &= MASK64
    if op in (DIV, REM):
        signed_a = signed64(a)
        signed_b = signed64(b)
        if b == 0:
            return MASK64 if op == DIV else a
        if signed_a == INT64_MIN and signed_b == -1:
            quotient, remainder = INT64_MIN, 0
        else:
            quotient, remainder = truncating_division(signed_a, signed_b)
        return (quotient if op == DIV else remainder) & MASK64
    if op in (DIVU, REMU):
        if b == 0:
            return MASK64 if op == DIVU else a
        return (a // b if op == DIVU else a % b) & MASK64
    if op in (DIVW, REMW):
        signed_a = signed32(a)
        signed_b = signed32(b)
        if signed_b == 0:
            return MASK64 if op == DIVW else sext32(a)
        if signed_a == INT32_MIN and signed_b == -1:
            quotient, remainder = INT32_MIN, 0
        else:
            quotient, remainder = truncating_division(signed_a, signed_b)
        return sext32(quotient if op == DIVW else remainder)
    if op in (DIVUW, REMUW):
        ua = a & MASK32
        ub = b & MASK32
        if ub == 0:
            return MASK64 if op == DIVUW else sext32(ua)
        return sext32(ua // ub if op == DIVUW else ua % ub)
    raise AssertionError(f"unknown DivOp {op}")


async def tick(dut) -> None:
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")


async def initialize(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    dut.request_valid.value = 0
    dut.request_op.value = DIV
    dut.request_a.value = 0
    dut.request_b.value = 0
    dut.response_ready.value = 0
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await tick(dut)
    await tick(dut)
    dut.rst.value = 0
    await Timer(1, unit="ns")


async def submit_and_collect(dut, op: int, a: int, b: int) -> int:
    dut.response_ready.value = 0
    dut.request_op.value = op
    dut.request_a.value = a & MASK64
    dut.request_b.value = b & MASK64
    dut.request_valid.value = 1
    await Timer(1, unit="ns")
    for _ in range(8):
        if int(dut.request_ready.value):
            break
        await tick(dut)
    else:
        raise AssertionError("divider did not become ready for a request")
    await tick(dut)
    dut.request_valid.value = 0
    # The unit must use its captured request, not these post-accept values.
    dut.request_op.value = REMU
    dut.request_a.value = 0xDEADBEEF12345678
    dut.request_b.value = 0xFEDCBA9876543210

    for _ in range(2048):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            value = int(dut.response_result.value) & MASK64
            dut.response_ready.value = 1
            await tick(dut)
            dut.response_ready.value = 0
            return value
        await tick(dut)
    raise AssertionError("divider did not return a response")


@cocotb.test()
async def rv64_divide_and_remainder_match_python_reference(dut):
    await initialize(dut)
    edge_values = (
        0, 1, 2, 3, MASK64, MASK64 - 1, SIGN64, SIGN64 - 1, SIGN64 + 1,
        0x0000000080000000, 0x0000000180000000, 0x0000000100000000,
        0x00000000FFFFFFFF, 0x7FFFFFFFFFFFFFFF, 0x0123456789ABCDEF,
    )
    cases = [(a, b) for a in edge_values for b in edge_values]
    cases.extend(
        (
            (SIGN64, MASK64),
            (SIGN64, 0),
            (MASK64, 0),
            (MASK64, 1),
            (0x0000000080000000, 0x00000000FFFFFFFF),
            (0x1234567880000000, 0xABCDEF01FFFFFFFF),
            (0x1234567880000005, 0xABCDEF0100000000),
        )
    )
    rng = random.Random(0x444956)
    cases.extend((rng.getrandbits(64), rng.getrandbits(64)) for _ in range(96))
    for op in (DIV, DIVU, REM, REMU, DIVW, DIVUW, REMW, REMUW):
        for a, b in cases:
            actual = await submit_and_collect(dut, op, a, b)
            expected = reference(op, a, b)
            assert actual == expected, (
                f"DivOp={op} a={a:#018x} b={b:#018x}: "
                f"got {actual:#018x}, expected {expected:#018x}"
            )
