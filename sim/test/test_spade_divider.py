"""Handshake, backpressure, divide-by-zero, and reset checks for the RV64M divider."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


DIV, DIVU, REM, REMU, DIVW, DIVUW, REMW, REMUW = 1, 2, 3, 4, 5, 6, 7, 8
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
async def request_capture_backpressure_consume_and_reset(dut):
    await initialize(dut)

    # Submit (-17) / 5 = -3 and verify request_ready stays low during Calculate
    # even when a second request is presented mid-calculation.
    dut.request_valid.value = 1
    dut.request_op.value = DIV
    dut.request_a.value = (MASK64 - 16)
    dut.request_b.value = 5
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1
    await tick(dut)

    # Present a conflicting request while Calculate is running.
    dut.request_valid.value = 1
    dut.request_op.value = REMU
    dut.request_a.value = 0x1234
    dut.request_b.value = 0x5678
    for _ in range(5):
        await Timer(1, unit="ns")
        assert int(dut.request_ready.value) == 0, "divider accepted during Calculate"
        assert int(dut.response_valid.value) == 0, "response_valid rose too early"
        await tick(dut)
    dut.request_valid.value = 0

    # Wait for the 64-step restoring loop to finish.
    for _ in range(128):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError("divider response did not become valid")
    held = int(dut.response_result.value) & MASK64
    assert held == MASK64 - 2, f"expected -3, got {held:#018x}"
    assert int(dut.request_ready.value) == 0, "accepted request must remain outstanding"

    # Hold response under backpressure while another request is presented.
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

    # Consume response; unit must return to Idle and accept a follow-up request.
    dut.response_ready.value = 1
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 0, "divider must not accept on response edge"
    await tick(dut)
    dut.response_ready.value = 0
    await Timer(1, unit="ns")
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 1

    # Start another divide and assert reset while Response is held.
    dut.request_valid.value = 1
    dut.request_op.value = DIV
    dut.request_a.value = MASK64
    dut.request_b.value = 7
    await tick(dut)
    dut.request_valid.value = 0
    for _ in range(128):
        await Timer(1, unit="ns")
        if int(dut.response_valid.value):
            break
        await tick(dut)
    else:
        raise AssertionError("second divider response did not become valid")

    dut.rst.value = 1
    await tick(dut)
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 0
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1


@cocotb.test()
async def reset_mid_calculation_returns_cleanly_to_idle(dut):
    await initialize(dut)

    dut.request_valid.value = 1
    dut.request_op.value = DIVU
    dut.request_a.value = 0x123456789ABCDEF0
    dut.request_b.value = 3
    await tick(dut)
    dut.request_valid.value = 0

    # Run partway through Calculate, then reset.
    for _ in range(10):
        await tick(dut)
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 0

    dut.rst.value = 1
    await tick(dut)
    assert int(dut.response_valid.value) == 0
    assert int(dut.request_ready.value) == 0
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.request_ready.value) == 1

    # Stay idle for several cycles and verify no stale response emerges.
    for _ in range(8):
        await tick(dut)
        assert int(dut.response_valid.value) == 0
        assert int(dut.request_ready.value) == 1


@cocotb.test()
async def divide_by_zero_responds_in_one_cycle(dut):
    await initialize(dut)

    # Includes a 32-bit zero divisor with nonzero upper 32 bits for word ops.
    cases = (
        (DIV, 0x1234, 0, MASK64),
        (REM, 0x1234, 0, 0x1234),
        (DIVW, 0x0000000180000005, 0x0000000100000000, MASK64),
        (REMUW, 0x0000000180000005, 0x0000000100000000, 0xFFFFFFFF80000005),
    )
    for op, a, b, expected in cases:
        dut.request_valid.value = 1
        dut.request_op.value = op
        dut.request_a.value = a
        dut.request_b.value = b
        await Timer(1, unit="ns")
        assert int(dut.request_ready.value) == 1
        await tick(dut)
        dut.request_valid.value = 0
        await Timer(1, unit="ns")
        assert int(dut.response_valid.value) == 1, f"op={op} did not respond in 1 cycle"
        actual = int(dut.response_result.value) & MASK64
        assert actual == expected, f"op={op}: got {actual:#018x}, expected {expected:#018x}"
        dut.response_ready.value = 1
        await tick(dut)
        dut.response_ready.value = 0
        await Timer(1, unit="ns")
        assert int(dut.response_valid.value) == 0
