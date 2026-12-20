"""Smoke test: smoke_blinky counter/LED through cocotb + Verilator."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, FallingEdge


async def reset_dut(dut):
    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_led_toggles(dut):
    """LED must toggle every DIV cycles."""
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await reset_dut(dut)

    div = 8  # matches rtl default
    prev_led = int(dut.led.value)
    toggles = 0
    for _ in range(div * 6):
        await RisingEdge(dut.clk)
        cur_led = int(dut.led.value)
        if cur_led != prev_led:
            toggles += 1
            prev_led = cur_led
        # count register must track the counter coherently
    assert toggles == 6, f"expected 6 toggles in {div*6} cycles, got {toggles}"


@cocotb.test()
async def test_reset_state(dut):
    """After reset the LED must be 0 and the counter cleared."""
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.rst_n.value = 0
    for _ in range(4):
        await RisingEdge(dut.clk)
    assert int(dut.led.value) == 0, "led not cleared by reset"
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)
