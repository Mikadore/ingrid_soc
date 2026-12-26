"""Directed RV64I coverage for the connected Spade core (M-mode trap MVP).

Every instruction family runs as a small program against the harness's
Avalon memory model; architectural results are observed through the core's
debug register port and the memory image. Programs end with an accepted
mailbox store (docs/18 §9); EBREAK/ECALL/traps are never completion signals.
Fault/trap/CSR/MRET cases live in ``test_ingrid_spade_traps.py`` and
interrupt cases in ``test_ingrid_spade_interrupts.py``.
"""

import cocotb

from sim.test.spade_core_harness import (
    CoreBench,
    StallPattern,
    addi,
    b_type,
    fence,
    i_type,
    jal,
    jalr,
    mailbox_store,
    r_type,
    run_core,
    s_type,
    u_type,
)

MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1

OP = 0x33
OP32 = 0x3B
OPIMM = 0x13
OPIMM32 = 0x1B
LOAD = 0x03
STORE = 0x23
LUI = 0x37
AUIPC = 0x17


def expect_regs(result, expected: dict[int, int], note: str = "") -> None:
    for index, value in expected.items():
        actual = result.reg(index)
        assert actual == (value & MASK64), (
            f"{note}x{index}: got {actual:#018x}, expected {value & MASK64:#018x}"
        )


def sext64_of32(value: int) -> int:
    """RV64 word results: 32-bit value sign-extended to 64 bits."""
    value &= MASK32
    return value | (MASK64 & ~MASK32) if value & (1 << 31) else value


def sext(value: int, bits: int) -> int:
    """Sign-extend an unsigned ``bits``-wide value to 64 bits."""
    value &= (1 << bits) - 1
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


@cocotb.test()
async def reset_fetches_from_zero(dut):
    words = [addi(11, 0, 5), mailbox_store()]
    result = await run_core(dut, words)
    result.assert_completed()
    assert result.first_command_address == 0, (
        f"first bus command was {result.first_command_address:#x}, expected 0"
    )
    expect_regs(result, {5: 11})


@cocotb.test()
async def immediate_arithmetic_logic_boundaries(dut):
    program = [
        addi(0, 0, 1),
        addi(1, 0, 2),
        addi(-1, 0, 3),
        i_type(-2048, 0, 0, 4, OPIMM),
        i_type(2047, 0, 0, 5, OPIMM),
        i_type(2047, 4, 0, 6, OPIMM),
        i_type(-2048, 5, 0, 7, OPIMM),
        i_type(0, 3, 2, 8, OPIMM),
        i_type(-2048, 5, 2, 9, OPIMM),
        i_type(2047, 4, 2, 10, OPIMM),
        i_type(-1, 0, 3, 11, OPIMM),
        i_type(1, 2, 3, 12, OPIMM),
        i_type(0xFFF, 3, 4, 13, OPIMM),
        i_type(0x0F0, 3, 6, 14, OPIMM),
        i_type(0x0F0, 3, 7, 15, OPIMM),
        i_type(0, 3, 1, 16, OPIMM),
        i_type(63, 3, 1, 17, OPIMM),
        i_type(63, 3, 5, 18, OPIMM),
        i_type((0x400 | 63) & 0xFFF, 3, 5, 19, OPIMM),
        i_type(2047, 5, 0, 20, OPIMM),
        i_type(-2048, 5, 0, 21, OPIMM),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {
        1: 0, 2: 1, 3: MASK64, 4: sext64_of32(0xFFFFF800), 5: 2047,
        6: MASK64, 7: MASK64,
        8: 1, 9: 0, 10: 1,
        11: 1, 12: 0,
        13: 0, 14: MASK64, 15: 0xF0,
        16: MASK64, 17: (1 << 63) & MASK64, 18: 1, 19: MASK64,
        20: 4094, 21: MASK64,
    })


@cocotb.test()
async def register_alu_operations_with_edges(dut):
    program = [
        addi(1, 0, 4),
        addi(-1, 0, 3),
        i_type(1, 3, 5, 2, OPIMM),
        i_type(63, 3, 1, 1, OPIMM),
        r_type(0, 4, 1, 0, 5, OP),
        r_type(0, 3, 1, 0, 6, OP),
        r_type(0x20, 4, 1, 0, 7, OP),
        r_type(0, 4, 1, 1, 8, OP),
        r_type(0, 3, 1, 5, 9, OP),
        r_type(0x20, 4, 1, 5, 10, OP),
        r_type(0, 2, 1, 2, 11, OP),
        r_type(0, 1, 2, 2, 12, OP),
        r_type(0, 2, 1, 3, 13, OP),
        r_type(0, 3, 1, 3, 14, OP),
        r_type(0, 4, 1, 3, 15, OP),
        r_type(0, 4, 1, 4, 16, OP),
        r_type(0, 2, 1, 6, 17, OP),
        r_type(0, 2, 1, 7, 18, OP),
        r_type(0, 0, 3, 0, 19, OP),
        r_type(0, 4, 4, 0, 0, OP),
        i_type(0x100, 0, 3, 20, LOAD),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    top = 1 << 63
    expect_regs(result, {
        4: 1, 3: MASK64, 2: (MASK64 >> 1),
        1: top,
        5: (top + 1) & MASK64,
        6: (top + MASK64) & MASK64,
        7: (top - 1) & MASK64,
        8: 0,
        9: 1,
        10: 0xC000000000000000,
        11: 1, 12: 0, 13: 0, 14: 1, 15: 0,
        16: (top | 1),
        17: MASK64,
        18: 0,
        19: MASK64,
        0: 0,
        20: 0,
    })


@cocotb.test()
async def rv64_multiply_results_commit_through_core(dut):
    # (2, -1) produces distinct values for MUL (-2), MULH (-1), MULHSU (1),
    # and MULHU (1) while (-1, 2) checks negative rs1 on MULHSU. MULW checks
    # 32-bit truncation and sign extension with nonzero upper 32 bits, and
    # mul x0 confirms x0 stays zero.
    program = [
        addi(2, 0, 1),
        addi(-1, 0, 2),
        r_type(1, 2, 1, 0, 3, OP),   # MUL(2, -1) = -2
        r_type(1, 2, 1, 1, 4, OP),   # MULH(2, -1) = -1
        r_type(1, 2, 1, 2, 5, OP),   # MULHSU(2, -1) = 1
        r_type(1, 2, 1, 3, 6, OP),   # MULHU(2, -1) = 1
        r_type(1, 1, 2, 2, 7, OP),   # MULHSU(-1, 2) = -1
        u_type(0x80000, 8, LUI),     # x8 = 0xFFFF_FFFF_8000_0000
        i_type(32, 1, 1, 9, OPIMM),  # x9 = 0x0000_0002_0000_0000
        r_type(0, 9, 8, 6, 8, OP),   # x8 = 0xFFFF_FFFF_8000_0000 (upper bits set)
        addi(1, 0, 10),
        r_type(1, 10, 8, 0, 11, OP32),  # MULW(x8, 1) -> sext32(0x80000000)
        r_type(1, 1, 8, 0, 12, OP32),   # MULW(x8, 2) -> 0 (32-bit wrap)
        r_type(1, 2, 1, 0, 0, OP),      # MUL x0, x1, x2 (ignored)
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {
        0: 0,
        1: 2,
        2: MASK64,
        3: MASK64 - 1,
        4: MASK64,
        5: 1,
        6: 1,
        7: MASK64,
        11: sext64_of32(0x80000000),
        12: 0,
    })


@cocotb.test()
async def rv64_divide_and_remainder_commit_through_core(dut):
    # -17 / 5 checks signed truncation toward zero and signed remainder sign;
    # unsigned forms use the all-ones pattern as a large unsigned dividend.
    # Word forms exercise 32-bit operands (ignoring upper bits), INT32_MIN/-1,
    # divide-by-zero, and 32-bit sign extension.
    unsigned_dividend = MASK64 - 16
    program = [
        addi(-17, 0, 1),
        addi(5, 0, 2),
        r_type(1, 2, 1, 4, 3, OP),   # DIV(-17, 5) = -3
        r_type(1, 2, 1, 5, 4, OP),   # DIVU
        r_type(1, 2, 1, 6, 5, OP),   # REM(-17, 5) = -2
        r_type(1, 2, 1, 7, 6, OP),   # REMU
        # Word ops: x7 = 0x0000_0001_8000_0000 (low32 = INT32_MIN = 0x80000000)
        u_type(0x80000, 7, LUI),
        i_type(32, 7, 1, 7, OPIMM),
        i_type(32, 7, 5, 7, OPIMM),  # x7 = 0x0000_0000_8000_0000
        addi(1, 0, 8),
        i_type(32, 8, 1, 8, OPIMM),  # x8 = 0x0000_0001_0000_0000 (low32 = 0)
        r_type(0, 8, 7, 6, 7, OP),   # x7 = 0x0000_0001_8000_0000
        addi(-1, 0, 9),              # x9 = -1
        r_type(1, 9, 7, 4, 10, OP32),  # DIVW(INT32_MIN, -1) = sext32(0x80000000)
        r_type(1, 9, 7, 6, 11, OP32),  # REMW(INT32_MIN, -1) = 0
        addi(1, 0, 12),
        r_type(1, 12, 7, 5, 13, OP32),  # DIVUW(0x80000000, 1) = sext32(0x80000000)
        r_type(1, 8, 7, 7, 14, OP32),   # REMUW(x7, low32==0) = sext32(0x80000000)
        r_type(1, 8, 7, 5, 15, OP32),   # DIVUW(x7, low32==0) = -1
        r_type(1, 2, 1, 4, 0, OP),      # DIV x0, x1, x2 (ignored)
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {
        0: 0,
        1: unsigned_dividend,
        2: 5,
        3: MASK64 - 2,
        4: unsigned_dividend // 5,
        5: MASK64 - 1,
        6: unsigned_dividend % 5,
        10: sext64_of32(0x80000000),
        11: 0,
        13: sext64_of32(0x80000000),
        14: sext64_of32(0x80000000),
        15: MASK64,
    })


@cocotb.test()
async def rv64_word_operations_sign_extend(dut):
    program = [
        addi(-1, 0, 1),
        addi(31, 0, 2),
        addi(32, 0, 3),
        r_type(0, 3, 1, 0, 5, OP32),
        r_type(0x20, 2, 1, 0, 6, OP32),
        r_type(0, 3, 2, 1, 7, OP32),
        r_type(0, 3, 1, 5, 8, OP32),
        r_type(0x20, 3, 1, 5, 9, OP32),
        i_type(-32, 1, 0, 10, OPIMM32),
        i_type(4, 2, 1, 11, OPIMM32),
        i_type(31, 1, 5, 12, OPIMM32),
        i_type((0x400 | 31) & 0xFFF, 1, 5, 13, OPIMM32),
        r_type(0, 2, 2, 1, 14, OP32),
        r_type(0, 2, 1, 5, 15, OP32),
        r_type(0x20, 2, 1, 5, 16, OP32),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {
        1: MASK64, 2: 31, 3: 32,
        5: sext64_of32(0xFFFFFFFF + 32),
        6: sext64_of32(0xFFFFFFE0),
        7: sext64_of32(31),
        8: sext64_of32(MASK32),
        9: sext64_of32(MASK32),
        10: sext64_of32(0xFFFFFFDF),
        11: sext64_of32(0x1F0),
        12: sext64_of32(1),
        13: sext64_of32(MASK32),
        14: sext(31 << 31, 32),
        15: 1,
        16: MASK64,
    })


@cocotb.test()
async def upper_immediates_and_auipc_pc(dut):
    program = [
        u_type(0xABCDE, 5, LUI),
        u_type(0x00000, 6, LUI),
        u_type(0xFFFFF, 7, LUI),
        jal(12, 8),
        u_type(0x11, 2, LUI),
        u_type(0x22, 2, LUI),
        u_type(0x12345, 9, AUIPC),
        u_type(0xFFFFF, 10, AUIPC),
        u_type(0x00001, 11, LUI),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {
        5: sext64_of32(0xABCDE000),
        6: 0,
        7: sext64_of32(0xFFFFF000),
        8: 16,
        9: (24 + (0x12345 << 12)) & MASK64,
        10: (28 + sext64_of32(0xFFFFF000)) & MASK64,
        11: 0x1000,
    })


SEED_WORD = 0x80F1F2F3F4F5F6F7
SEED_BYTES = {0x200 + i: (SEED_WORD >> (8 * i)) & 0xFF for i in range(8)}


@cocotb.test()
async def load_all_widths_lanes_and_extensions(dut):
    program = [
        u_type(0, 1, LUI),
        addi(0x200, 1, 1),
        i_type(0, 1, 0, 10, LOAD),
        i_type(1, 1, 0, 11, LOAD),
        i_type(7, 1, 4, 12, LOAD),
        i_type(0, 1, 1, 13, LOAD),
        i_type(2, 1, 1, 14, LOAD),
        i_type(6, 1, 5, 15, LOAD),
        i_type(0, 1, 2, 16, LOAD),
        i_type(4, 1, 6, 17, LOAD),
        i_type(0, 1, 3, 18, LOAD),
        mailbox_store(),
    ]
    result = await run_core(dut, program, seed_memory=dict(SEED_BYTES))
    result.assert_completed()
    expect_regs(result, {
        10: sext(0xF7, 8), 11: sext(0xF6, 8), 12: 0x80,
        13: sext(0xF6F7, 16), 14: sext(0xF4F5, 16), 15: 0x80F1,
        16: sext(0xF4F5F6F7, 32), 17: 0x80F1F2F3,
        18: SEED_WORD,
    })


@cocotb.test()
async def store_all_widths_lanes(dut):
    program = [
        addi(-1, 0, 1),
        addi(64, 0, 2),
        u_type(0, 3, LUI),
        addi(0x300, 3, 3),
        s_type(0, 1, 3, 0),
        s_type(1, 2, 3, 0),
        s_type(2, 1, 3, 1),
        s_type(4, 2, 3, 1),
        s_type(8, 1, 3, 2),
        s_type(16, 2, 3, 2),
        s_type(24, 1, 3, 3),
        s_type(32, 2, 3, 3),
        i_type(0, 3, 3, 10, LOAD),
        i_type(8, 3, 3, 11, LOAD),
        i_type(24, 3, 3, 12, LOAD),
        i_type(32, 3, 3, 13, LOAD),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    memory = result.memory
    assert memory.word(0x300, 1) == 0xFF
    assert memory.word(0x301, 1) == 64
    assert memory.word(0x302, 2) == 0xFFFF
    assert memory.word(0x304, 2) == 64
    assert memory.word(0x308, 4) == 0xFFFFFFFF
    assert memory.word(0x310, 4) == 64
    assert memory.word(0x318, 8) == MASK64
    assert memory.word(0x320, 8) == 64
    expect_regs(result, {
        10: 0x00000040FFFF40FF,
        11: 0xFFFFFFFF, 12: MASK64, 13: 64,
    })
    masks = {(address, mask) for _, address, mask, _ in result.writes}
    assert (0x300, 0x01) in masks
    assert (0x300, 0x0C) in masks
    assert (0x308, 0x0F) in masks
    assert (0x318, 0xFF) in masks


@cocotb.test()
async def branch_comparisons_taken_and_not_taken(dut):
    program = [
        addi(-1, 0, 1),
        addi(1, 0, 2),
        i_type(63, 1, 1, 3, OPIMM),
        addi(-1, 3, 4),
        b_type(8, 2, 1, 0),
        u_type(0x10, 21, LUI),
        b_type(8, 2, 2, 0),
        u_type(0x20, 22, LUI),
        b_type(8, 2, 1, 1),
        u_type(0x30, 23, LUI),
        b_type(8, 1, 1, 1),
        u_type(0x40, 24, LUI),
        b_type(8, 2, 1, 4),
        u_type(0x50, 25, LUI),
        b_type(8, 1, 3, 4),
        u_type(0x60, 26, LUI),
        b_type(8, 2, 4, 4),
        u_type(0x70, 27, LUI),
        b_type(8, 2, 1, 5),
        u_type(0x80, 28, LUI),
        b_type(8, 2, 4, 5),
        u_type(0x90, 29, LUI),
        b_type(8, 1, 3, 6),
        u_type(0xA0, 30, LUI),
        b_type(8, 1, 4, 7),
        u_type(0xB0, 31, LUI),
        b_type(8, 1, 2, 7),
        u_type(0xC0, 20, LUI),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {
        20: 0xC0 << 12,
        21: 0x10 << 12,
        22: 0,
        23: 0,
        24: 0x40 << 12,
        25: 0,
        26: 0,
        27: 0x70 << 12,
        28: 0x80 << 12,
        29: 0,
        30: 0,
        31: 0xB0 << 12,
    })


@cocotb.test()
async def branch_and_operands_see_the_previous_writeback(dut):
    program = [
        addi(1, 0, 1),
        b_type(8, 1, 0, 1),
        addi(0xBAD, 0, 21),
        addi(22, 0, 22),
        addi(0x5A, 0, 6),
        s_type(0x100, 6, 0, 0),
        i_type(0x100, 0, 4, 8, LOAD),
        addi(3, 0, 9),
        r_type(0, 9, 9, 0, 10, 0x33),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {1: 1, 21: 0, 22: 22, 6: 0x5A, 8: 0x5A, 10: 6})
    assert result.memory.word(0x100, 1) == 0x5A


@cocotb.test()
async def branch_offset_boundaries(dut):
    program = [
        addi(4, 0, 1),
        addi(-1, 1, 1),
        b_type(-4, 0, 1, 1),
        s_type(0x100, 1, 0, 3),
        addi(1, 0, 2),
        b_type(4092, 2, 0, 1),
    ]
    fill = (20 + 4092 - len(program) * 4) // 4
    program += [addi(0, 0, 0)] * fill
    program.append(mailbox_store())
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {1: 0, 2: 1})
    assert result.memory.word(0x100, 8) == 0


@cocotb.test()
async def jal_links_and_fetch_halves(dut):
    program = [
        jal(12, 1),
        u_type(0x11, 2, LUI),
        u_type(0x22, 2, LUI),
        u_type(0x33, 2, LUI),
        jal(16, 3),
        u_type(0x44, 4, LUI),
        u_type(0x55, 5, LUI),
        u_type(0x66, 6, LUI),
        s_type(0x100, 1, 0, 3),
        s_type(0x108, 2, 0, 3),
        s_type(0x110, 3, 0, 3),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {1: 4, 2: 0x33000, 3: 20, 4: 0, 5: 0, 6: 0})
    assert result.memory.word(0x100, 8) == 4
    assert result.memory.word(0x108, 8) == 0x33000
    assert result.memory.word(0x110, 8) == 20


@cocotb.test()
async def jalr_clears_bit_zero(dut):
    program = [
        addi(21, 0, 1),
        jalr(0, 1, 2),
        u_type(0x11, 3, LUI),
        u_type(0x22, 3, LUI),
        u_type(0x33, 3, LUI),
        u_type(0x44, 3, LUI),
        s_type(0x100, 2, 0, 3),
        addi(52, 0, 6),
        jalr(-8, 6, 7),
        u_type(0x55, 8, LUI),
        u_type(0x77, 8, LUI),
        u_type(0x66, 8, LUI),
        s_type(0x108, 7, 0, 3),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {1: 21, 2: 8, 3: 0x44000, 6: 52, 7: 36, 8: 0x66000})
    assert result.memory.word(0x100, 8) == 8
    assert result.memory.word(0x108, 8) == 36


@cocotb.test()
async def jump_at_top_of_memory_keeps_full_link(dut):
    setup = [
        addi(-4, 0, 1),
        i_type(32, 1, 5, 1, OPIMM),
        addi(-3, 1, 1),
        jalr(0, 1, 2),
    ]
    result = await run_core(
        dut,
        setup,
        extra_words={
            0xFFFFFFFC: jal(-16, 9),
            0xFFFFFFEC: mailbox_store(),
        },
    )
    result.assert_completed()
    expect_regs(result, {2: 16, 9: 1 << 32, 1: 0xFFFFFFFC})


@cocotb.test()
async def fence_completes_without_data_traffic(dut):
    program = [
        addi(7, 0, 5),
        s_type(0x100, 5, 0, 3),
        fence(),
        i_type(0x100, 0, 3, 10, LOAD),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {5: 7, 10: 7})
    assert result.memory.word(0x100, 8) == 7
    write_addresses = [address for _, address, _, _ in result.writes]
    assert write_addresses == [0x100, 0x7F0], (
        f"unexpected writes around FENCE: {result.writes}"
    )
    # Only instruction fetches plus the explicit load access the bus.
    non_fetch = [
        c for c in result.command_log if c[1] == "write" or c[2] == 0x100
    ]
    assert len(non_fetch) == 3, f"unexpected FENCE/data traffic: {result.command_log}"


@cocotb.test()
async def x0_stays_zero_through_every_writer(dut):
    program = [
        addi(5, 0, 0),
        u_type(0xFFFFF, 0, LUI),
        u_type(0xFFFFF, 0, AUIPC),
        jal(12, 0),
        addi(77, 0, 1),
        u_type(0x11, 2, LUI),
        i_type(0x200, 0, 3, 0, LOAD),
        addi(44, 0, 1),
        jalr(0, 1, 0),
        addi(88, 0, 2),
        u_type(0x22, 2, LUI),
        s_type(0x100, 0, 0, 3),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    expect_regs(result, {0: 0, 1: 44, 2: 0})
    assert result.memory.word(0x100, 8) == 0
    assert result.memory.word(0x200, 8) == 0


@cocotb.test()
async def executes_arithmetic_load_store_and_branch(dut):
    program = [
        addi(5, 0, 1),
        addi(7, 0, 2),
        r_type(0, 2, 1, 0, 3, OP),
        s_type(0x100, 3, 0, 3),
        i_type(0x100, 0, 3, 4, LOAD),
        b_type(8, 4, 3, 0),
        addi(99, 0, 5),
        addi(42, 0, 5),
        s_type(0x108, 5, 0, 2),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    assert result.memory.word(0x100, 8) == 12
    assert result.memory.word(0x108, 4) == 42
    expect_regs(result, {1: 5, 2: 7, 3: 12, 4: 12, 5: 42})


@cocotb.test()
async def jump_and_word_operations(dut):
    program = [
        jal(8, 1),
        addi(77, 0, 2),
        i_type(-1, 0, 0, 2, OPIMM32),
        s_type(0x100, 1, 0, 3),
        s_type(0x108, 2, 0, 3),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    assert result.memory.word(0x100, 8) == 4
    assert result.memory.word(0x108, 8) == MASK64
    expect_regs(result, {1: 4, 2: MASK64})


@cocotb.test()
async def signed_branch_and_register_jump(dut):
    program = [
        addi(-1, 0, 1),
        addi(1, 0, 2),
        b_type(8, 2, 1, 4),
        addi(99, 0, 3),
        addi(40, 0, 6),
        jalr(0, 6, 7),
        addi(99, 0, 3),
        addi(99, 0, 3),
        addi(99, 0, 3),
        addi(99, 0, 3),
        s_type(0x100, 7, 0, 3),
        mailbox_store(),
    ]
    result = await run_core(dut, program)
    result.assert_completed()
    assert result.memory.word(0x100, 8) == 24
    expect_regs(result, {1: MASK64, 2: 1, 6: 40, 7: 24})


TIMING_PROGRAM = [
    addi(1, 0, 1),
    addi(2, 0, 2),
    r_type(0, 2, 1, 0, 3, OP),
    s_type(0x100, 3, 0, 3),
    i_type(0x100, 0, 3, 4, LOAD),
    addi(5, 0, 5),
    s_type(0x108, 5, 0, 2),
    jal(8, 6),
    addi(77, 0, 7),
    b_type(4, 4, 3, 0),
    addi(88, 0, 8),
    s_type(0x110, 8, 0, 3),
    fence(),
    mailbox_store(),
]


@cocotb.test()
async def timing_variations_converge_to_the_same_state(dut):
    baseline = await run_core(dut, TIMING_PROGRAM)
    baseline.assert_completed()
    expect_regs(baseline, {1: 1, 2: 2, 3: 3, 4: 3, 5: 5, 6: 32, 7: 0, 8: 88})
    assert baseline.memory.word(0x100, 8) == 3
    assert baseline.memory.word(0x108, 8) == 5
    assert baseline.memory.word(0x110, 8) == 88

    for latency in (0, 1, 2, 3, 5):
        for stall in (None, StallPattern(period=7, stall=2),
                      StallPattern(period=2, stall=1),
                      StallPattern(period=5, stall=4, offset=3)):
            try:
                result = await run_core(
                    dut, TIMING_PROGRAM, stall=stall, read_latency=latency
                )
            except AssertionError as exc:
                raise AssertionError(
                    f"latency={latency} stall={stall and (stall.period, stall.stall, stall.offset)}: {exc}"
                ) from exc
            result.assert_completed()
            assert result.registers == baseline.registers, (
                f"registers diverged (latency={latency}, "
                f"stall={stall and (stall.period, stall.stall, stall.offset)})"
            )
            for address in (0x100, 0x108, 0x110):
                assert result.memory.word(address, 8) == baseline.memory.word(address, 8)
    assert baseline.commands > len(TIMING_PROGRAM)


@cocotb.test()
async def reset_discards_outstanding_read_and_restarts(dut):
    bench = CoreBench(dut, read_latency=3)
    await bench.reset()
    bench.load_program([addi(17, 0, 5), mailbox_store()])

    for _ in range(6):
        await bench.step()
        if bench.first_command_address is not None:
            break
    assert bench.pending is not None
    assert bench.first_command_address == 0
    await bench.reset()
    result = await bench.run_until_completion()
    result.assert_completed()
    assert result.first_command_address == 0
    expect_regs(result, {5: 17})


@cocotb.test()
async def reset_legacy_outputs_and_reset_pc_zero_trap_loop(dut):
    """Reset suppresses bus commands and legacy status; with no program,
    illegal at PC 0 traps to reset mtvec=0 in a bounded loop (no mailbox)."""
    bench = CoreBench(dut)
    bench.drive_defaults(rst=1)
    for _ in range(3):
        await bench.step()
        assert int(dut.avm_read.value) == 0
        assert int(dut.avm_write.value) == 0
        assert int(dut.halt.value) == 0
        assert int(dut.halt_reason.value) == 0
        assert int(dut.halt_pc.value) == 0
    await bench.reset()
    for _ in range(40):
        await bench.step()
        assert int(dut.halt.value) == 0
        assert int(dut.halt_reason.value) == 0
        assert int(dut.halt_pc.value) == 0
        assert int(dut.avm_write.value) == 0
    assert bench.first_command_address == 0
    assert bench.command_log, "core never fetched address 0 after reset"
    assert all(
        direction == "read" and address == 0
        for _, direction, address, _, _ in bench.command_log
    ), f"expected PC-0 illegal trap loop reads only, got {bench.command_log}"
    assert bench.writes == []
    assert bench.completion_write is None
