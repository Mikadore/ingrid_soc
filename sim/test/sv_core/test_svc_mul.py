"""Internal RV64M multiplier unit checks.

Exercises ``ingrid_svc_mul_dut``: one-entry request/response protocol,
backpressure stability, reset mid-operation, and MUL/MULH/MULHU/MULHSU/MULW
arithmetic against an independent Python model.
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

NONE, MUL, MULH, MULHU, MULHSU, MULW = 0, 1, 2, 3, 4, 5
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


def model(op: int, a: int, b: int) -> int:
    a &= MASK64
    b &= MASK64
    if op == MUL:
        return (signed64(a) * signed64(b)) & MASK64
    if op == MULH:
        return ((signed64(a) * signed64(b)) >> 64) & MASK64
    if op == MULHU:
        return ((a * b) >> 64) & MASK64
    if op == MULHSU:
        return ((signed64(a) * b) >> 64) & MASK64
    if op == MULW:
        low = (low_a := a & MASK32, low_b := b & MASK32)
        return ((signed32(low_a) * signed32(low_b)) & MASK32) | (
            ((1 << 64) - (1 << 32)) if ((low_a * low_b) & 0x80000000) else 0
        )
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
    dut.request_op.value = MUL
    dut.request_a.value = 0
    dut.request_b.value = 0
    dut.response_ready.value = 0
    await tick(dut)
    await tick(dut)
    dut.rst.value = 0
    await settle()
    assert int(dut.request_ready.value) == 1


async def request_one(dut, op: int, a: int, b: int, hold: int = 3) -> int:
    dut.request_valid.value = 1
    dut.request_op.value = op
    dut.request_a.value = a & MASK64
    dut.request_b.value = b & MASK64
    await settle()
    assert int(dut.request_ready.value) == 1, f"multiplier not idle for op {op}"
    await tick(dut)
    dut.request_valid.value = 0
    # Scramble inputs after acceptance; captured payload must remain stable.
    dut.request_op.value = (op % 5) + 1
    dut.request_a.value = 0x1234
    dut.request_b.value = 0x5678
    for _ in range(16):
        await settle()
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError(f"multiplier response timeout for op {op}")
    held = int(dut.response_result.value) & MASK64
    want = model(op, a, b)
    assert held == want, (
        f"op={op} a={a:#018x} b={b:#018x}: result {held:#018x}, expected {want:#018x}"
    )
    assert int(dut.request_ready.value) == 0, "busy multiplier accepted second request"
    for _ in range(hold):
        await tick(dut)
        assert int(dut.response_valid.value) == 1, "response_valid dropped under stall"
        assert int(dut.response_result.value) & MASK64 == held, "stalled result changed"
        assert int(dut.request_ready.value) == 0, "accepted while response stalled"
    dut.response_ready.value = 1
    await settle()
    assert int(dut.request_ready.value) == 1, "consumed response did not free slot"
    await tick(dut)
    dut.response_ready.value = 0
    await settle()
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 1
    return held


@cocotb.test()
async def multiplier_all_operations_and_corners(dut):
    await initialize(dut)
    corners = [
        (0, 0), (1, 0), (0, 1), (1, -1), (-1, 1),
        (SIGN64, SIGN64), (SIGN64, MASK64), (SIGN64, 1),
        (MASK64, MASK64), (0x8000000080000000, 0x8000000080000000),
        (0x0000000180000000, 0x0000000200000000),
        (0x0000000080000000, 0x00000001FFFFFFFF),
        (0xFFFFFFFF80000000, 0xFFFFFFFFFFFFFFFF),
        (0x123456789ABCDEF, 0x7EDCBA987654321),
    ]
    for op in range(1, 6):
        for a, b in corners:
            await request_one(dut, op, a, b, hold=1)
    rng = random.Random(0x20E1_CAFE)
    for _ in range(64):
        a = rng.getrandbits(64)
        b = rng.getrandbits(64)
        for op in range(1, 6):
            await request_one(dut, op, a, b, hold=0)


@cocotb.test()
async def reset_mid_operation_clears_everything(dut):
    await initialize(dut)
    dut.request_valid.value = 1
    dut.request_op.value = MULH
    dut.request_a.value = SIGN64
    dut.request_b.value = MASK64
    await settle()
    await tick(dut)
    dut.request_valid.value = 0
    # reset before/around response validity: unit must return idle and no stale
    # response may survive.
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
    assert await request_one(dut, MUL, 6, 7, hold=0) == 42
