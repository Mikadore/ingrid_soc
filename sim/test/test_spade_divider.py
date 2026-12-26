"""Handshake, backpressure, and reset checks for the RV64 divider shell."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


DIV, DIVU, REM, REMU = 1, 2, 3, 4
MASK64 = (1 << 64) - 1
SIGN64 = 1 << 63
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
    assert int(dut.request_ready.value) == 1


@cocotb.test()
async def request_capture_backpressure_and_reset(dut):
    await initialize(dut)

    dut.request_valid.value = 1
    dut.request_op.value = DIV
    dut.request_a.value = MASK64
    dut.request_b.value = 7
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1
    await tick(dut)
    dut.request_valid.value = 0

    dut.request_op.value = REMU
    dut.request_a.value = 0x1234
    dut.request_b.value = 0x5678
    # The restoring divider produces one quotient bit per clock (64 steps).
    for _ in range(128):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError("divider response did not become valid")
    held = int(dut.response_result.value) & MASK64
    assert int(dut.request_ready.value) == 0, "accepted request must remain outstanding"

    dut.request_valid.value = 1
    dut.request_op.value = DIVU
    dut.request_a.value = 100
    dut.request_b.value = 9
    for _ in range(3):
        await tick(dut)
        assert int(dut.response_valid.value) == 1, "response_valid dropped under backpressure"
        assert int(dut.response_result.value) == held, "response changed under backpressure"
        assert int(dut.request_ready.value) == 0, "unit accepted a second request while busy"
    dut.request_valid.value = 0

    dut.rst.value = 1
    await tick(dut)
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 0
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1
