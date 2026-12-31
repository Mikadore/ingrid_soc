"""Handshake, backpressure, and reset checks for the RV64M multiplier."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


MUL, MULH, MULHU, MULHSU = 1, 2, 3, 4
MASK64 = (1 << 64) - 1
SIGN64 = 1 << 63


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
    assert int(dut.request_ready.value) == 1


@cocotb.test()
async def request_capture_backpressure_and_reset(dut):
    await initialize(dut)

    dut.request_valid.value = 1
    dut.request_op.value = MULH
    dut.request_a.value = SIGN64
    dut.request_b.value = MASK64
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1
    await tick(dut)
    dut.request_valid.value = 0

    # Change every request input after acceptance. They must not alter the
    # captured operation or a response stalled by downstream backpressure.
    dut.request_op.value = MULHU
    dut.request_a.value = 0x1234
    dut.request_b.value = 0x5678
    for _ in range(64):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError("multiplier response did not become valid")
    held = int(dut.response_result.value) & MASK64
    assert int(dut.request_ready.value) == 0, "accepted request must remain outstanding"

    dut.request_valid.value = 1
    dut.request_op.value = MUL
    dut.request_a.value = 2
    dut.request_b.value = 3
    for _ in range(3):
        await tick(dut)
        assert int(dut.response_valid.value) == 1, "response_valid dropped under backpressure"
        assert int(dut.response_result.value) == held, "response changed under backpressure"
        assert int(dut.request_ready.value) == 0, "unit accepted a second request while busy"
    dut.request_valid.value = 0

    # Reset discards a pending response and returns the unit to its idle state.
    dut.rst.value = 1
    await tick(dut)
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 0
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1


@cocotb.test()
async def accepts_replacement_on_response_consumption(dut):
    await initialize(dut)

    dut.request_valid.value = 1
    dut.request_op.value = MUL
    dut.request_a.value = 2
    dut.request_b.value = 3
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1
    await tick(dut)
    dut.request_valid.value = 0

    for _ in range(8):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError("first multiplier response did not become valid")
    assert int(dut.response_result.value) == 6

    # A full response slot can be popped and replaced on the same edge.
    dut.response_ready.value = 1
    dut.request_valid.value = 1
    dut.request_op.value = MULH
    dut.request_a.value = SIGN64
    dut.request_b.value = 1
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1
    await tick(dut)
    dut.response_ready.value = 0
    dut.request_valid.value = 0
    # Change inputs immediately after acceptance to confirm capture.
    dut.request_op.value = MUL
    dut.request_a.value = 99
    dut.request_b.value = 77
    for _ in range(8):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError("replacement multiplier response did not become valid")
    assert int(dut.response_result.value) == MASK64, (
        "replacement request payload was not captured on the response edge"
    )
