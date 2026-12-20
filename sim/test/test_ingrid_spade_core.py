"""Smoke-test the generated Spade module and its core-slot port contract.

This verifies the compiled top-level module's names and widths through the
normal Cocotb/Verilator runner. The Spade source is intentionally an inactive
shell, so this is not CPU or transaction-level verification.
"""

import cocotb
from cocotb.triggers import Timer


def _value(signal):
    return int(signal.value)


@cocotb.test()
async def test_spade_shell_exposes_idle_slot_ports(dut):
    expected_widths = {
        "clk": 1,
        "rst": 1,
        "imem_req_valid": 1,
        "imem_req_ready": 1,
        "imem_req_addr": 32,
        "imem_rsp_valid": 1,
        "imem_rsp_ready": 1,
        "imem_rsp_rdata": 32,
        "imem_rsp_fault": 1,
        "dmem_req_valid": 1,
        "dmem_req_ready": 1,
        "dmem_req_addr": 32,
        "dmem_req_write": 1,
        "dmem_req_size": 2,
        "dmem_req_wdata": 64,
        "dmem_req_wstrb": 8,
        "dmem_rsp_valid": 1,
        "dmem_rsp_ready": 1,
        "dmem_rsp_rdata": 64,
        "dmem_rsp_fault": 1,
        "irq_software": 1,
        "irq_timer": 1,
        "irq_external": 1,
    }
    for name, width in expected_widths.items():
        assert len(getattr(dut, name)) == width, f"{name} must be {width} bits"

    dut.clk.value = 0
    dut.rst.value = 1
    for name in (
        "imem_req_ready",
        "imem_rsp_valid",
        "imem_rsp_fault",
        "dmem_req_ready",
        "dmem_rsp_valid",
        "dmem_rsp_fault",
        "irq_software",
        "irq_timer",
        "irq_external",
    ):
        getattr(dut, name).value = 0
    dut.imem_rsp_rdata.value = 0
    dut.dmem_rsp_rdata.value = 0
    await Timer(1, unit="ns")

    for name in (
        "imem_req_valid",
        "imem_req_addr",
        "dmem_req_valid",
        "dmem_req_addr",
        "dmem_req_write",
        "dmem_req_size",
        "dmem_req_wdata",
        "dmem_req_wstrb",
        "imem_rsp_ready",
        "dmem_rsp_ready",
    ):
        assert _value(getattr(dut, name)) == 0, f"reset output {name} must be idle"

    # Toggle all external response/interrupt inputs; the empty shell keeps its
    # requests inactive and accepts responses only after reset is released.
    dut.rst.value = 0
    for name in (
        "imem_req_ready",
        "imem_rsp_valid",
        "imem_rsp_fault",
        "dmem_req_ready",
        "dmem_rsp_valid",
        "dmem_rsp_fault",
        "irq_software",
        "irq_timer",
        "irq_external",
    ):
        getattr(dut, name).value = 1
    dut.imem_rsp_rdata.value = 0xA5A55A5A
    dut.dmem_rsp_rdata.value = 0x0123456789ABCDEF
    await Timer(1, unit="ns")

    assert _value(dut.imem_rsp_ready) == 1
    assert _value(dut.dmem_rsp_ready) == 1
    for name in (
        "imem_req_valid",
        "imem_req_addr",
        "dmem_req_valid",
        "dmem_req_addr",
        "dmem_req_write",
        "dmem_req_size",
        "dmem_req_wdata",
        "dmem_req_wstrb",
    ):
        assert _value(getattr(dut, name)) == 0, f"inactive shell output {name} changed"
