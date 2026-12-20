"""Directed decoder checks for RV64I word, load, and store instructions."""

import cocotb
from cocotb.triggers import Timer


ALU_ADDW = 10
ALU_SLLW = 12
ALU_SRAW = 14
MEM_LWU = 6
MEM_LD = 7
MEM_SD = 11
WB_MEM = 1


def encode_i(imm12: int, rs1: int, funct3: int, rd: int, opcode: int) -> int:
    return (
        ((imm12 & 0xFFF) << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | (rd << 7)
        | opcode
    )


def encode_r(funct7: int, rs2: int, rs1: int, funct3: int, rd: int, opcode: int) -> int:
    return (
        (funct7 << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | (rd << 7)
        | opcode
    )


def encode_s(imm12: int, rs2: int, rs1: int, funct3: int, opcode: int) -> int:
    return (
        (((imm12 >> 5) & 0x7F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | ((imm12 & 0x1F) << 7)
        | opcode
    )


async def decode(dut, instruction: int) -> None:
    dut.instr.value = instruction
    await Timer(1, unit="ns")


@cocotb.test()
async def rv64_word_and_memory_decode(dut):
    await decode(dut, encode_i(-1, rs1=2, funct3=0, rd=1, opcode=0x1B))
    assert int(dut.alu_op.value) == ALU_ADDW
    assert int(dut.imm.value) == 0xFFFFFFFFFFFFFFFF
    assert int(dut.rs1_addr.value) == 2
    assert int(dut.rf_we.value) == 1

    await decode(dut, encode_i(31, rs1=2, funct3=1, rd=1, opcode=0x1B))
    assert int(dut.alu_op.value) == ALU_SLLW
    assert int(dut.imm.value) == 31

    sraiw = (0x20 << 5) | 31
    await decode(dut, encode_i(sraiw, rs1=2, funct3=5, rd=1, opcode=0x1B))
    assert int(dut.alu_op.value) == ALU_SRAW
    assert int(dut.imm.value) == 31

    await decode(dut, encode_r(0, rs2=3, rs1=2, funct3=0, rd=1, opcode=0x3B))
    assert int(dut.alu_op.value) == ALU_ADDW
    assert int(dut.rf_we.value) == 1

    await decode(dut, encode_i(8, rs1=2, funct3=3, rd=1, opcode=0x03))
    assert int(dut.mem_op.value) == MEM_LD
    assert int(dut.wb_src.value) == WB_MEM

    await decode(dut, encode_i(0, rs1=2, funct3=6, rd=1, opcode=0x03))
    assert int(dut.mem_op.value) == MEM_LWU

    await decode(dut, encode_s(8, rs2=3, rs1=2, funct3=3, opcode=0x23))
    assert int(dut.mem_op.value) == MEM_SD
    assert int(dut.rf_we.value) == 0
