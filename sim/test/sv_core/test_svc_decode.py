"""Trivial milestone-2 decoder smoke; expanded in milestone 4."""

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def addi_decodes_as_alu(dut):
    # addi x5, x0, 1 = 0x00100293
    dut.instr.value = 0x00100293
    await Timer(1, unit="ns")
    assert int(dut.kind.value) == 2  # KIND_ALU
    assert int(dut.rs1.value) == 0
    assert int(dut.rd.value) == 5
    assert int(dut.immediate.value) == 1
    assert int(dut.alu_op.value) == 0  # ALU_OP_ADD
    assert int(dut.illegal.value) == 0
