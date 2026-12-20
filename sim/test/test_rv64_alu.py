"""Directed checks for RV64-width shifts and RV64I word-result semantics."""

import cocotb
from cocotb.triggers import Timer


# Values follow alu_op_t in rtl/ingrid/ingrid_pkg.sv.
ALU_ADD = 0
ALU_SLT = 3
ALU_SLTU = 4
ALU_SRA = 7
ALU_SLL = 2
ALU_ADDW = 10
ALU_SUBW = 11
ALU_SLLW = 12
ALU_SRLW = 13
ALU_SRAW = 14


@cocotb.test()
async def rv64_width_and_word_operations(dut):
    cases = (
        (ALU_ADD, 0xFFFFFFFFFFFFFFFF, 1, 0x0000000000000000),
        (ALU_SLL, 1, 40, 0x0000010000000000),
        (ALU_SLT, 0xFFFFFFFFFFFFFFFF, 0, 1),
        (ALU_SLTU, 0xFFFFFFFFFFFFFFFF, 0, 0),
        (ALU_SRA, 0x8000000000000000, 1, 0xC000000000000000),
        (ALU_ADDW, 0x7FFFFFFF, 1, 0xFFFFFFFF80000000),
        (ALU_SUBW, 0, 1, 0xFFFFFFFFFFFFFFFF),
        (ALU_SLLW, 1, 31, 0xFFFFFFFF80000000),
        (ALU_SRLW, 0x80000000, 1, 0x0000000040000000),
        (ALU_SRAW, 0x80000000, 1, 0xFFFFFFFFC0000000),
    )

    for op, a, b, expected in cases:
        dut.op.value = op
        dut.a.value = a
        dut.b.value = b
        await Timer(1, unit="ns")
        actual = int(dut.result.value)
        assert actual == expected, (
            f"op={op}: {a:#018x} op {b:#018x} -> {actual:#018x}, "
            f"expected {expected:#018x}"
        )
