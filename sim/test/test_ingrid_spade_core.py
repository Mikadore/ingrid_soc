"""Check the generated Spade shell's Avalon-MM ports and idle outputs."""

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def test_spade_shell_exposes_idle_avalon_host(dut):
    inputs = {
        "clk": 1,
        "rst": 1,
        "avm_waitrequest": 1,
        "avm_readdata": 64,
        "avm_readdatavalid": 1,
        "irq_software": 1,
        "irq_timer": 1,
        "irq_external": 1,
    }
    outputs = {
        "avm_address": 32,
        "avm_read": 1,
        "avm_write": 1,
        "avm_writedata": 64,
        "avm_byteenable": 8,
    }
    for name, width in (inputs | outputs).items():
        assert len(getattr(dut, name)) == width, f"{name} must be {width} bits"

    for rst in (1, 0):
        for name, width in inputs.items():
            value = (1 << width) - 1 if rst == 0 else 0
            getattr(dut, name).value = value
        dut.clk.value = 0
        dut.rst.value = rst
        await Timer(1, unit="ns")
        for name in outputs:
            assert int(getattr(dut, name).value) == 0, f"idle output {name} changed"
