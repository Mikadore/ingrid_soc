"""Internal RV64M divider unit checks.

Exercises ``ingrid_svc_div_dut``: one-entry request/response protocol,
backpressure stability, reset mid-operation, fast divide-by-zero/signed
overflow responses, and the documented W=32 / 64-bit=64 radix-2 iteration
counts against an independent Python model.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

NONE, DIV, DIVU, REM, REMU, DIVW, DIVUW, REMW, REMUW = range(9)
MASK64 = (1 << 64) - 1
MASK32 = 0xFFFFFFFF
SIGN64 = 1 << 63
SIGN32 = 1 << 31


def signed64(value: int) -> int:
    value &= MASK64
    return value - (1 << 64) if value & SIGN64 else value


def signed32(value: int) -> int:
    value &= MASK32
    return value - (1 << 32) if value & SIGN32 else value


def sext32(value: int) -> int:
    value &= MASK32
    return (value | ((1 << 64) - (1 << 32))) if value & SIGN32 else value


def trunc_div(a: int, b: int) -> int:
    quotient = abs(a) // abs(b)
    return -quotient if (a < 0) != (b < 0) else quotient


def model(op: int, a: int, b: int) -> int:
    a &= MASK64
    b &= MASK64
    la = a & MASK32
    lb = b & MASK32
    raw_a = a
    if op in (DIV, DIVU, REM, REMU):
        divisor = b
        raw_b = b
    else:
        divisor = lb
        raw_b = lb
    if op in (DIVW, REMW):
        dividend = sext32(la)
        divisor_s = sext32(lb)
    elif op in (DIVUW, REMUW):
        dividend = la
        divisor_s = lb
    elif op in (DIV, REM):
        dividend = a
        divisor_s = b
    else:
        dividend = a
        divisor_s = b
    if divisor_s == 0:
        if op in (DIV, DIVU, DIVW, DIVUW):
            return MASK64
        if op in (REM, REMU):
            return raw_a
        return sext32(la)
    if op == DIV:
        sa, sb = signed64(a), signed64(b)
        if sa == -(1 << 63) and sb == -1:
            return 1 << 63
        return trunc_div(sa, sb) & MASK64
    if op == REM:
        sa, sb = signed64(a), signed64(b)
        if sa == -(1 << 63) and sb == -1:
            return 0
        q = trunc_div(sa, sb)
        return (sa - q * sb) & MASK64
    if op == DIVU:
        return (a // b) & MASK64
    if op == REMU:
        return (a % b) & MASK64
    if op == DIVW:
        sa, sb = signed32(la), signed32(lb)
        if sa == -(1 << 31) and sb == -1:
            return sext32(1 << 31)
        return sext32(trunc_div(sa, sb) & MASK32)
    if op == REMW:
        sa, sb = signed32(la), signed32(lb)
        if sa == -(1 << 31) and sb == -1:
            return 0
        q = trunc_div(sa, sb)
        return sext32((sa - q * sb) & MASK32)
    if op == DIVUW:
        return sext32(la // lb)
    if op == REMUW:
        return sext32(la % lb)
    raise AssertionError(op)


async def settle() -> None:
    await Timer(1, unit="ns")


async def tick(dut) -> None:
    await settle()
    dut.clk.value = 1
    await settle()
    dut.clk.value = 0
    await settle()


async def initialize(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    dut.request_valid.value = 0
    dut.request_op.value = DIV
    dut.request_a.value = 0
    dut.request_b.value = 0
    dut.response_ready.value = 0
    await tick(dut)
    await tick(dut)
    dut.rst.value = 0
    await settle()
    assert int(dut.request_ready.value) == 1


async def request_one(dut, op: int, a: int, b: int, *, hold: int = 2) -> int:
    dut.request_valid.value = 1
    dut.request_op.value = op
    dut.request_a.value = a & MASK64
    dut.request_b.value = b & MASK64
    await settle()
    assert int(dut.request_ready.value) == 1, f"divider not idle for op {op}"
    await tick(dut)
    dut.request_valid.value = 0
    # Scramble request inputs after acceptance.
    dut.request_op.value = (op % 8) + 1
    dut.request_a.value = 0x1234
    dut.request_b.value = 0x5678
    ticks = 0
    await settle()
    while not int(dut.response_valid.value):
        await tick(dut)
        ticks += 1
        if ticks > 160:
            raise AssertionError(f"divider timeout for op {op}")
    # The W forms use 32 iterations and 64-bit forms 64; fast paths complete
    # in zero CALC ticks (valid already in RESP after acceptance).
    if op in (DIVW, DIVUW, REMW, REMUW):
        expect_ticks = 0 if divisor_fast_path(op, a, b) else 32
    else:
        expect_ticks = 0 if divisor_fast_path(op, a, b) else 64
    assert ticks == expect_ticks, (
        f"op={op} a={a:#018x} b={b:#018x}: {ticks} ticks, expected {expect_ticks}"
    )
    held = int(dut.response_result.value) & MASK64
    want = model(op, a, b)
    assert held == want, (
        f"op={op} a={a:#018x} b={b:#018x}: result {held:#018x}, expected {want:#018x}"
    )
    assert int(dut.request_ready.value) == 0, "busy divider accepted second request"
    for _ in range(hold):
        await tick(dut)
        assert int(dut.response_valid.value) == 1, "response_valid dropped under stall"
        assert int(dut.response_result.value) & MASK64 == held, "stalled result changed"
        assert int(dut.request_ready.value) == 0, "accepted request while response held"
    dut.response_ready.value = 1
    await settle()
    assert int(dut.request_ready.value) == 0, "divider returns idle only after edge"
    await tick(dut)
    dut.response_ready.value = 0
    await settle()
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 1
    assert int(dut.response_result.value) & MASK64 == held
    return held


def divisor_fast_path(op: int, a: int, b: int) -> bool:
    if op in (DIV, DIVU, REM, REMU):
        divisor = b
    elif op in (DIVW, DIVUW, REMW, REMUW):
        divisor = b & MASK32
    else:
        raise AssertionError(op)
    if divisor == 0:
        return True
    if op in (DIV, REM) and signed64(a) == -(1 << 63) and signed64(b) == -1:
        return True
    if op in (DIVW, REMW) and signed32(a & MASK32) == -(1 << 31) and signed32(b & MASK32) == -1:
        return True
    return False


@cocotb.test()
async def divider_all_operations_and_corners(dut):
    await initialize(dut)
    corners = [
        (0, 1), (1, 0), (-1, 0), (5, 0),
        (1, 1), (MASK64, 1), (MASK64, 2), (SIGN64, 1),
        (SIGN64, MASK64), (SIGN64, SIGN64),
        (0x80000000, 1), (0x0000000180000000, 0x0000000100000000),
        (0x0000000180000000, 0x0000000100000001),
        (0x0000000180000005, 0x0000000100000000),
        (0x00000001FFFFFFFF, 0x00000002FFFFFFFF),
    ]
    for op in range(1, 9):
        for a, b in corners:
            await request_one(dut, op, a, b, hold=1)
    rng = random.Random(0xD1F_1DE_C0DE)
    for _ in range(12):
        a = rng.getrandbits(64)
        b = rng.getrandbits(64) | 1
        for op in range(1, 9):
            await request_one(dut, op, a, b, hold=0)


@cocotb.test()
async def reset_mid_operation_returns_clean_idle(dut):
    await initialize(dut)
    dut.request_valid.value = 1
    dut.request_op.value = DIVU
    dut.request_a.value = 0x123456789ABCDEF0
    dut.request_b.value = 3
    await settle()
    await tick(dut)
    dut.request_valid.value = 0
    for _ in range(10):
        await tick(dut)
        assert int(dut.response_valid.value) == 0
        assert int(dut.request_ready.value) == 0
    dut.rst.value = 1
    await tick(dut)
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 0
    dut.rst.value = 0
    await settle()
    assert int(dut.request_ready.value) == 1
    for _ in range(8):
        await tick(dut)
        assert int(dut.response_valid.value) == 0
        assert int(dut.request_ready.value) == 1
    assert await request_one(dut, DIV, 17, 5, hold=0) == 3
