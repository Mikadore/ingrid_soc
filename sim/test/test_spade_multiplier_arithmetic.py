"""Python-reference arithmetic checks for the Spade RV64 multiplier.

Handshake-only coverage lives in test_spade_multiplier.py.
"""

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


MUL, MULH, MULHU, MULHSU, MULW = 1, 2, 3, 4, 5
MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1
SIGN32 = 1 << 31
SIGN64 = 1 << 63


def signed64(value: int) -> int:
    value &= MASK64
    return value - (1 << 64) if value & SIGN64 else value


def sext32(value: int) -> int:
    low = value & MASK32
    return (low | (MASK64 & ~MASK32)) if (low & SIGN32) else low


def reference(op: int, a: int, b: int) -> int:
    a &= MASK64
    b &= MASK64
    if op == MUL:
        value = a * b
    elif op == MULH:
        value = signed64(a) * signed64(b) >> 64
    elif op == MULHU:
        value = a * b >> 64
    elif op == MULHSU:
        value = signed64(a) * b >> 64
    elif op == MULW:
        return sext32((a & MASK32) * (b & MASK32))
    else:
        raise AssertionError(f"unknown MulOp {op}")
    return value & MASK64


async def tick(dut) -> None:
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")


async def initialize(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    dut.request_valid.value = 0
    dut.request_op.value = MUL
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
        raise AssertionError("multiplier did not become ready for a request")
    await tick(dut)
    dut.request_valid.value = 0
    # The unit must use its captured request, not these post-accept values.
    dut.request_op.value = MULHU
    dut.request_a.value = 0xDEADBEEF12345678
    dut.request_b.value = 0xFEDCBA9876543210

    for _ in range(256):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            value = int(dut.response_result.value) & MASK64
            dut.response_ready.value = 1
            await tick(dut)
            dut.response_ready.value = 0
            return value
        await tick(dut)
    raise AssertionError("multiplier did not return a response")


@cocotb.test()
async def rv64_multiply_operations_match_python_reference(dut):
    await initialize(dut)
    edge_values = (
        0, 1, 2, MASK64, MASK64 - 1, SIGN64, SIGN64 - 1, SIGN64 + 1,
        0x00000000FFFFFFFF, 0xFFFFFFFF00000000, 0x0000000080000000,
        0x0000000180000000, 0x7FFFFFFFFFFFFFFF, 0x0123456789ABCDEF,
    )
    cases = [(a, b) for a in edge_values for b in edge_values]
    rng = random.Random(0x4D554C)
    cases.extend((rng.getrandbits(64), rng.getrandbits(64)) for _ in range(96))
    for op in (MUL, MULH, MULHU, MULHSU, MULW):
        for a, b in cases:
            actual = await submit_and_collect(dut, op, a, b)
            expected = reference(op, a, b)
            assert actual == expected, (
                f"MulOp={op} a={a:#018x} b={b:#018x}: "
                f"got {actual:#018x}, expected {expected:#018x}"
            )
