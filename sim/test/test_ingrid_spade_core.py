"""Directed RV64I coverage for the connected Spade core.

Every instruction family runs as a small program against the harness's
Avalon memory model; architectural results are observed through the core's
debug register port and the memory image, not just control signals. Fault
tests pin the completion contract from ``src/main.spade``: a faulting
instruction commits nothing, the PC does not move, and the core halts with
``halt_reason``/``halt_pc`` set.
"""

import cocotb

from sim.test.spade_core_harness import (
    HALT_ADDRESS_FAULT,
    HALT_EBREAK,
    HALT_ECALL,
    HALT_ILLEGAL_INSTRUCTION,
    HALT_NEXT_PC_FAULT,
    HALT_TARGET_FAULT,
    CoreBench,
    StallPattern,
    addi,
    b_type,
    ebreak,
    ecall,
    fence,
    i_type,
    jal,
    jalr,
    r_type,
    run_core,
    s_type,
    u_type,
)

MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1

# --- opcode groups ----------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Reset and program start
# ---------------------------------------------------------------------------


@cocotb.test()
async def reset_fetches_from_zero(dut):
    words = [addi(11, 0, 5), ebreak()]
    result = await run_core(dut, words)
    result.assert_halted_ok()
    assert result.first_command_address == 0, (
        f"first bus command was {result.first_command_address:#x}, expected 0"
    )
    expect_regs(result, {5: 11})


# ---------------------------------------------------------------------------
# OP-IMM: arithmetic, logic, comparisons, shifts, immediate boundaries
# ---------------------------------------------------------------------------


@cocotb.test()
async def immediate_arithmetic_logic_boundaries(dut):
    program = [
        addi(0, 0, 1),                     # x1 = 0
        addi(1, 0, 2),                     # x2 = 1
        addi(-1, 0, 3),                    # x3 = -1
        i_type(-2048, 0, 0, 4, OPIMM),     # x4 = -2048
        i_type(2047, 0, 0, 5, OPIMM),      # x5 = 2047
        i_type(2047, 4, 0, 6, OPIMM),      # x6 = -2048 + 2047 = -1
        i_type(-2048, 5, 0, 7, OPIMM),     # x7 = 2047 - 2048 = -1
        # slti: signed compare against the sign-extended immediate
        i_type(0, 3, 2, 8, OPIMM),         # x8 = (-1 < 0) = 1
        i_type(-2048, 5, 2, 9, OPIMM),     # x9 = (2047 < -2048) = 0
        i_type(2047, 4, 2, 10, OPIMM),     # x10 = (-2048 < 2047) = 1
        # sltiu: unsigned compare; the immediate is sign-extended first
        i_type(-1, 0, 3, 11, OPIMM),       # x11 = (0 < 0xFF..FF) = 1
        i_type(1, 2, 3, 12, OPIMM),        # x12 = (1 < 1) = 0
        # xori / ori / andi
        i_type(0xFFF, 3, 4, 13, OPIMM),    # x13 = ~0 ^ sext(0xFFF) = 0xFF..F000
        i_type(0x0F0, 3, 6, 14, OPIMM),    # x14 = -1 | sext(0x0F0) = -1
        i_type(0x0F0, 3, 7, 15, OPIMM),    # x15 = -1 & sext(0x0F0) = 0xFF..FFF0
        # shifts by 0, 1, 63
        i_type(0, 3, 1, 16, OPIMM),        # x16 = -1 << 0 = -1
        i_type(63, 3, 1, 17, OPIMM),       # x17 = -1 << 63
        i_type(63, 3, 5, 18, OPIMM),       # x18 = -1 >> 63 (logical) = 1
        i_type((0x400 | 63) & 0xFFF, 3, 5, 19, OPIMM),  # srai x19, x3, 63 = -1
        # immediate extremes on addi
        i_type(2047, 5, 0, 20, OPIMM),     # x20 = 4094
        i_type(-2048, 5, 0, 21, OPIMM),    # x21 = -1
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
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
    # x1 = 0x8000000000000000 (minimum), x2 = 0x7FFFFFFFFFFFFFFF (maximum),
    # x3 = -1, x4 = 1.
    program = [
        addi(1, 0, 4),                     # x4 = 1
        addi(-1, 0, 3),                    # x3 = -1
        i_type(1, 3, 5, 2, OPIMM),         # x2 = srli(-1, 1) = max positive
        i_type(63, 3, 1, 1, OPIMM),        # x1 = slli(-1, 63) = min negative
        r_type(0, 4, 1, 0, 5, OP),         # x5 = x1 + 1
        r_type(0, 3, 1, 0, 6, OP),         # x6 = x1 + -1 (wraps)
        r_type(0x20, 4, 1, 0, 7, OP),      # x7 = x1 - 1
        r_type(0, 4, 1, 1, 8, OP),         # x8 = x1 << 1 = 0
        r_type(0, 3, 1, 5, 9, OP),         # x9 = x1 >> 63 (logical) = 1
        r_type(0x20, 4, 1, 5, 10, OP),     # x10 = x1 >>a 1
        r_type(0, 2, 1, 2, 11, OP),        # x11 = x1 <  x2 (signed) = 1
        r_type(0, 1, 2, 2, 12, OP),        # x12 = x2 <  x1 (signed) = 0
        r_type(0, 2, 1, 3, 13, OP),        # x13 = x1 <  x2 (unsigned) = 1
        r_type(0, 3, 1, 3, 14, OP),        # x14 = x1 <  x3 (unsigned) = 1
        r_type(0, 4, 1, 3, 15, OP),        # x15 = x1 <  1 (unsigned) = 0
        r_type(0, 4, 1, 4, 16, OP),        # x16 = x1 ^ 1
        r_type(0, 2, 1, 6, 17, OP),        # x17 = x1 | x2 = -1
        r_type(0, 2, 1, 7, 18, OP),        # x18 = x1 & x2 = min negative
        r_type(0, 0, 3, 0, 19, OP),        # x19 = -1 + 0
        r_type(0, 4, 4, 0, 0, OP),         # add x0, x4, x4 -- discarded
        i_type(0x100, 0, 3, 20, LOAD),     # x20 = mem[0x100] = 0
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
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
async def rv64_word_operations_sign_extend(dut):
    program = [
        addi(-1, 0, 1),                        # x1 = -1
        addi(31, 0, 2),                        # x2 = 31
        addi(32, 0, 3),                        # x3 = 32
        r_type(0, 3, 1, 0, 5, OP32),           # addw x5, x1, x3 = sext(0x1F)
        r_type(0x20, 2, 1, 0, 6, OP32),        # subw x6, x1, x2 = sext(-32)
        r_type(0, 3, 2, 1, 7, OP32),           # sllw x7, x2, x3: shamt = rs2[4:0] = 0
        r_type(0, 3, 1, 5, 8, OP32),           # srlw x8, x1, x3: shamt = 0 -> 0xFFFFFFFF
        r_type(0x20, 3, 1, 5, 9, OP32),        # sraw x9, x1, x3: shamt = 0 -> 0xFFFFFFFF
        i_type(-32, 1, 0, 10, OPIMM32),        # addiw x10, x1, -32
        i_type(4, 2, 1, 11, OPIMM32),          # slliw x11, x2, 4
        i_type(31, 1, 5, 12, OPIMM32),         # srliw x12, x1, 31
        i_type((0x400 | 31) & 0xFFF, 1, 5, 13, OPIMM32),  # sraiw x13, x1, 31
        r_type(0, 2, 2, 1, 14, OP32),          # sllw x14, x2, x2: 31 << 31
        r_type(0, 2, 1, 5, 15, OP32),          # srlw x15, x1, x2: 0xFFFFFFFF >> 31
        r_type(0x20, 2, 1, 5, 16, OP32),       # sraw x16, x1, x2: arithmetic >> 31
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {
        1: MASK64, 2: 31, 3: 32,
        5: sext64_of32(0xFFFFFFFF + 32),        # 0x1F
        6: sext64_of32(0xFFFFFFE0),
        7: sext64_of32(31),                     # SLLW shift amount = rs2[4:0] = 0
        8: sext64_of32(MASK32),                 # SRLW shift amount = 0 -> 0xFFFFFFFF
        9: sext64_of32(MASK32),                 # SRAW shift amount = 0 -> 0xFFFFFFFF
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
        u_type(0xABCDE, 5, LUI),               # x5 = sext(0xABCDE000)
        u_type(0x00000, 6, LUI),               # x6 = 0
        u_type(0xFFFFF, 7, LUI),               # x7 = sext(0xFFFFF000)
        jal(12, 8),                            # x8 = 16; pc -> 24
        u_type(0x11, 2, LUI),                  # skipped
        u_type(0x22, 2, LUI),                  # skipped
        u_type(0x12345, 9, AUIPC),             # x9 = 24 + 0x12345000
        u_type(0xFFFFF, 10, AUIPC),            # x10 = 28 + sext(0xFFFFF000)
        u_type(0x00001, 11, LUI),              # x11 = 0x1000
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {
        5: sext64_of32(0xABCDE000),
        6: 0,
        7: sext64_of32(0xFFFFF000),
        8: 16,
        9: (24 + (0x12345 << 12)) & MASK64,
        10: (28 + sext64_of32(0xFFFFF000)) & MASK64,
        11: 0x1000,
    })


# ---------------------------------------------------------------------------
# Loads and stores: every width, byte lane, and extension
# ---------------------------------------------------------------------------

SEED_WORD = 0x80F1F2F3F4F5F6F7
SEED_BYTES = {0x200 + i: (SEED_WORD >> (8 * i)) & 0xFF for i in range(8)}


@cocotb.test()
async def load_all_widths_lanes_and_extensions(dut):
    program = [
        u_type(0, 1, LUI),                     # x1 = 0
        addi(0x200, 1, 1),                     # x1 = 0x200
        i_type(0, 1, 0, 10, LOAD),             # lb  x10, 0(x1)
        i_type(1, 1, 0, 11, LOAD),             # lb  x11, 1(x1)
        i_type(7, 1, 4, 12, LOAD),             # lbu x12, 7(x1)
        i_type(0, 1, 1, 13, LOAD),             # lh  x13, 0(x1)
        i_type(2, 1, 1, 14, LOAD),             # lh  x14, 2(x1)
        i_type(6, 1, 5, 15, LOAD),             # lhu x15, 6(x1)
        i_type(0, 1, 2, 16, LOAD),             # lw  x16, 0(x1)
        i_type(4, 1, 6, 17, LOAD),             # lwu x17, 4(x1)
        i_type(0, 1, 3, 18, LOAD),             # ld  x18, 0(x1)
        ebreak(),
    ]
    result = await run_core(dut, program, seed_memory=dict(SEED_BYTES))
    result.assert_halted_ok()
    expect_regs(result, {
        10: sext(0xF7, 8), 11: sext(0xF6, 8), 12: 0x80,
        13: sext(0xF6F7, 16), 14: sext(0xF4F5, 16), 15: 0x80F1,
        16: sext(0xF4F5F6F7, 32), 17: 0x80F1F2F3,
        18: SEED_WORD,
    })


@cocotb.test()
async def store_all_widths_lanes(dut):
    program = [
        addi(-1, 0, 1),                        # x1 = 0xFF..FF (all-ones data)
        addi(64, 0, 2),                        # x2 = 64
        u_type(0, 3, LUI),                     # x3 = 0
        addi(0x300, 3, 3),                     # x3 = 0x300
        s_type(0, 1, 3, 0),                    # sb x1, 0(x3)   -> byte 0
        s_type(1, 2, 3, 0),                    # sb x2, 1(x3)   -> byte 1
        s_type(2, 1, 3, 1),                    # sh x1, 2(x3)   -> bytes 2-3
        s_type(4, 2, 3, 1),                    # sh x2, 4(x3)   -> bytes 4-5
        s_type(8, 1, 3, 2),                    # sw x1, 8(x3)   -> bytes 8-11
        s_type(16, 2, 3, 2),                   # sw x2, 16(x3)  -> bytes 16-19
        s_type(24, 1, 3, 3),                   # sd x1, 24(x3)  -> bytes 24-31
        s_type(32, 2, 3, 3),                   # sd x2, 32(x3)  -> bytes 32-39
        i_type(0, 3, 3, 10, LOAD),             # x10 = word at 0x300
        i_type(8, 3, 3, 11, LOAD),             # x11 = word at 0x308
        i_type(24, 3, 3, 12, LOAD),            # x12 = word at 0x318
        i_type(32, 3, 3, 13, LOAD),            # x13 = word at 0x320
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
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
        10: 0x00000040FFFF40FF,  # bytes FF,40,FF,FF,40,00,00,00 little-endian
        11: 0xFFFFFFFF, 12: MASK64, 13: 64,
    })
    masks = {(address, mask) for _, address, mask, _ in result.writes}
    assert (0x300, 0x01) in masks
    assert (0x300, 0x0C) in masks
    assert (0x308, 0x0F) in masks
    assert (0x318, 0xFF) in masks


# ---------------------------------------------------------------------------
# Branches: all six comparisons, taken and not taken, boundary values
# ---------------------------------------------------------------------------


@cocotb.test()
async def branch_comparisons_taken_and_not_taken(dut):
    # Each branch jumps over exactly one LUI marker when taken. Values sit on
    # comparison boundaries: x1 = -1, x2 = 1, x3 = min, x4 = max, x5 = 0.
    program = [
        addi(-1, 0, 1),
        addi(1, 0, 2),
        i_type(63, 1, 1, 3, OPIMM),            # x3 = min (slli x3, x1, 63)
        addi(-1, 3, 4),                        # x4 = max
        b_type(8, 2, 1, 0),                    # beq  x1,x2 -> not taken
        u_type(0x10, 21, LUI),
        b_type(8, 2, 2, 0),                    # beq  x2,x2 -> taken
        u_type(0x20, 22, LUI),
        b_type(8, 2, 1, 1),                    # bne  x1,x2 -> taken
        u_type(0x30, 23, LUI),
        b_type(8, 1, 1, 1),                    # bne  x1,x1 -> not taken
        u_type(0x40, 24, LUI),
        b_type(8, 2, 1, 4),                    # blt  x1,x2 -> taken (-1 < 1)
        u_type(0x50, 25, LUI),
        b_type(8, 1, 3, 4),                    # blt  x3,x1 -> taken (min < -1)
        u_type(0x60, 26, LUI),
        b_type(8, 2, 4, 4),                    # blt  x4,x2 -> not taken (max > 1)
        u_type(0x70, 27, LUI),
        b_type(8, 2, 1, 5),                    # bge  x1,x2 -> not taken
        u_type(0x80, 28, LUI),
        b_type(8, 2, 4, 5),                    # bge  x4,x2 -> taken
        u_type(0x90, 29, LUI),
        b_type(8, 1, 3, 6),                    # bltu x3,x1 -> taken (unsigned!)
        u_type(0xA0, 30, LUI),
        b_type(8, 1, 4, 7),                    # bgeu x4,x1 -> NOT taken (max < all-ones)
        u_type(0xB0, 31, LUI),
        b_type(8, 1, 2, 7),                    # bgeu x2,x1 -> not taken (1 < all-ones)
        u_type(0xC0, 20, LUI),
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {
        20: 0xC0 << 12,   # untaken bgeu fell through
        21: 0x10 << 12,   # beq x1,x2 not taken
        22: 0,            # beq x2,x2 taken
        23: 0,            # bne x1,x2 taken
        24: 0x40 << 12,   # bne x1,x1 not taken
        25: 0,            # blt x1,x2 taken
        26: 0,            # blt x3,x1 taken
        27: 0x70 << 12,   # blt x4,x2 not taken
        28: 0x80 << 12,   # bge x1,x2 not taken
        29: 0,            # bge x4,x2 taken
        30: 0,            # bltu x3,x1 taken
        31: 0xB0 << 12,   # bgeu x4,x1 not taken
    })


@cocotb.test()
async def branch_and_operands_see_the_previous_writeback(dut):
    # Operand-capture alignment across the execute cycles (docs/17): a
    # register written by the immediately preceding instruction must be
    # visible as a branch operand, as ALU operand and as store data. The
    # commit of instruction N happens before instruction N+1 reaches the
    # operand-capture cycle, so no forwarding or replay is involved.
    program = [
        addi(1, 0, 1),                          # x1 = 1 (fresh write)
        b_type(8, 1, 0, 1),                     # bne x0, x1 -> taken on x1
        addi(0xBAD, 0, 21),                     # skipped when taken
        addi(22, 0, 22),                        # fallthrough target
        addi(0x5A, 0, 6),                       # x6 = 0x5A (fresh write)
        s_type(0x100, 6, 0, 0),                 # sb x6, 0x100(x0): fresh data
        i_type(0x100, 0, 4, 8, LOAD),           # lbu x8 = 0x5A
        addi(3, 0, 9),                          # x9 = 3 (fresh write)
        r_type(0, 9, 9, 0, 10, 0x33),           # add x10, x9, x9 = 6
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {1: 1, 21: 0, 22: 22, 6: 0x5A, 8: 0x5A, 10: 6})
    assert result.memory.word(0x100, 1) == 0x5A


@cocotb.test()
async def branch_offset_boundaries(dut):
    # A bounded countdown loop exercises the backward branch; the largest
    # forward branch offset (+4092) lands on the program's last word.
    program = [
        addi(4, 0, 1),                         # x1 = 4
        addi(-1, 1, 1),                        # x1 -= 1
        b_type(-4, 0, 1, 1),                   # bne x1, x0, -4 (loop)
        s_type(0x100, 1, 0, 3),                # sd x1 -> 0 at 0x100
        addi(1, 0, 2),                         # x2 = 1
        b_type(4092, 2, 0, 1),                 # bne x2, x0, +4092 (taken, at pc 20)
    ]
    fill = (20 + 4092 - len(program) * 4) // 4
    program += [addi(0, 0, 0)] * fill          # NOPs up to pc 4112
    program.append(ebreak())
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {1: 0, 2: 1})
    assert result.memory.word(0x100, 8) == 0


# ---------------------------------------------------------------------------
# Jumps: JAL and JALR, links, both 64-bit fetch halves, x0 links
# ---------------------------------------------------------------------------


@cocotb.test()
async def jal_links_and_fetch_halves(dut):
    program = [
        jal(12, 1),                            # x1 = 4; pc -> 12
        u_type(0x11, 2, LUI),                  # skipped
        u_type(0x22, 2, LUI),                  # skipped
        u_type(0x33, 2, LUI),                  # executed at pc 12 (high half of word 1)
        jal(16, 3),                            # x3 = 20; pc -> 32
        u_type(0x44, 4, LUI),                  # skipped
        u_type(0x55, 5, LUI),                  # skipped
        u_type(0x66, 6, LUI),                  # skipped
        s_type(0x100, 1, 0, 3),                # executed at pc 32 (low half of word 8)
        s_type(0x108, 2, 0, 3),
        s_type(0x110, 3, 0, 3),
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {1: 4, 2: 0x33000, 3: 20, 4: 0, 5: 0, 6: 0})
    assert result.memory.word(0x100, 8) == 4
    assert result.memory.word(0x108, 8) == 0x33000
    assert result.memory.word(0x110, 8) == 20


@cocotb.test()
async def jalr_clears_bit_zero(dut):
    program = [
        addi(21, 0, 1),                        # x1 = 21 (bit 0 set)
        jalr(0, 1, 2),                         # target = 20 (bit 0 cleared); x2 = 8
        u_type(0x11, 3, LUI),                  # skipped
        u_type(0x22, 3, LUI),                  # skipped
        u_type(0x33, 3, LUI),                  # skipped
        u_type(0x44, 3, LUI),                  # executed at 20
        s_type(0x100, 2, 0, 3),                # sd x2 = 8
        addi(52, 0, 6),                        # x6 = 52 (0x34)
        jalr(-8, 6, 7),                        # target = 44; x7 = 36
        u_type(0x55, 8, LUI),                  # skipped
        u_type(0x77, 8, LUI),                  # skipped
        u_type(0x66, 8, LUI),                  # executed at 44 (high half)
        s_type(0x108, 7, 0, 3),                # sd x7 = 36
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {1: 21, 2: 8, 3: 0x44000, 6: 52, 7: 36, 8: 0x66000})
    assert result.memory.word(0x100, 8) == 8
    assert result.memory.word(0x108, 8) == 36


# ---------------------------------------------------------------------------
# Fault contract: jump/branch targets, data access faults, illegal encodings
# ---------------------------------------------------------------------------


@cocotb.test()
async def jal_to_out_of_range_faults_without_link_write(dut):
    # JAL with a negative offset from pc 4 wraps to a huge 64-bit target:
    # detected on the jump itself; the link register keeps its old value.
    program = [
        addi(123, 0, 5),                       # x5 = 123 (must survive)
        jal(-8, 5),                            # target = 4 - 8 < 0 -> TargetFault
        ebreak(),                              # never reached
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_TARGET_FAULT
    assert result.halt_pc == 4
    expect_regs(result, {5: 123})
    assert result.writes == []
    assert result.commands == 2  # only fetches: pc 0 and pc 4


@cocotb.test()
async def branch_to_out_of_range_faults_without_side_effects(dut):
    # A taken branch with a negative offset from a low PC wraps out of range.
    program = [
        addi(50, 0, 5),                        # x5 = 50 (must survive)
        addi(0, 0, 1),                         # x1 = 0 (make the branch taken)
        b_type(-4096, 0, 1, 0),                # beq x1, x0, -4096 -> out of range
        ebreak(),
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_TARGET_FAULT
    assert result.halt_pc == 8
    expect_regs(result, {5: 50, 1: 0})
    assert result.writes == []


@cocotb.test()
async def jalr_to_misaligned_target_faults_without_link_write(dut):
    # JALR clears bit 0 only; a target with bit 1 set is misaligned.
    program = [
        addi(0x16, 0, 1),                      # x1 = 22 (0x16): bit 1 set
        addi(77, 0, 6),                        # x6 = 77 (must survive)
        jalr(0, 1, 6),                         # target 0x16 & ~1 = 0x16 -> misaligned
        ebreak(),
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_TARGET_FAULT
    assert result.halt_pc == 8
    expect_regs(result, {1: 0x16, 6: 77})
    assert result.writes == []
    assert result.commands == 3


@cocotb.test()
async def jalr_out_of_range_faults(dut):
    program = [
        addi(-1, 0, 1),                        # x1 = -1
        i_type(63, 1, 1, 1, OPIMM),            # x1 = 0x8000000000000000
        jalr(0, 1, 2),                         # target outside the 32-bit bus
        ebreak(),
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_TARGET_FAULT
    assert result.halt_pc == 8
    assert result.writes == []
    assert result.commands == 3


@cocotb.test()
async def sequential_pc_overflow_faults_before_commit(dut):
    # Execute an instruction at 0xFFFFFFFC; its next sequential fetch address
    # (0x100000000) cannot be served, so the instruction must NOT commit.
    setup = [
        addi(-4, 0, 1),                        # x1 = 0xFFFFFFFFFFFFFFFC
        i_type(32, 1, 5, 1, OPIMM),            # srli x1, x1, 32 -> 0xFFFFFFFF
        addi(-3, 1, 1),                        # x1 = 0x00000000FFFFFFFC
        jalr(0, 1, 2),                         # x2 = 16; pc -> 0xFFFFFFFC
    ]
    result = await run_core(
        dut,
        setup,
        extra_words={0xFFFFFFFC: addi(55, 0, 8)},  # x8 must stay 0 (no commit)
    )
    assert result.halt_reason == HALT_NEXT_PC_FAULT
    assert result.halt_pc == 0xFFFFFFFC
    expect_regs(result, {8: 0, 1: 0xFFFFFFFC})
    assert result.writes == []


@cocotb.test()
async def jump_at_top_of_memory_keeps_full_link(dut):
    # A JAL at 0xFFFFFFFC to a valid target commits with the full 64-bit
    # link value pc+4 = 0x100000000 (no truncation of architectural values).
    setup = [
        addi(-4, 0, 1),
        i_type(32, 1, 5, 1, OPIMM),            # x1 = 0xFFFFFFFF
        addi(-3, 1, 1),                        # x1 = 0xFFFFFFFC
        jalr(0, 1, 2),                         # x2 = 16; pc -> 0xFFFFFFFC
    ]
    result = await run_core(
        dut,
        setup,
        extra_words={
            0xFFFFFFFC: jal(-16, 9),           # x9 = 0x100000000; back to 0xFFFFFFEC
            0xFFFFFFEC: ebreak(),
        },
    )
    result.assert_halted_ok()
    expect_regs(result, {2: 16, 9: 1 << 32, 1: 0xFFFFFFFC})


@cocotb.test()
async def misaligned_loads_and_stores_fault_without_access(dut):
    seed = {0x300 + i: 0xB0 + i for i in range(8)}
    program = [
        u_type(0, 1, LUI),                     # x1 = 0
        addi(0x301, 1, 2),                     # x2 = 0x301
        i_type(0, 2, 1, 10, LOAD),             # lh x10, 0(x2) -> AddressFault
        ebreak(),
    ]
    result = await run_core(dut, program, seed_memory=seed)
    assert result.halt_reason == HALT_ADDRESS_FAULT
    assert result.halt_pc == 8
    assert result.writes == []
    expect_regs(result, {10: 0, 2: 0x301})
    # the seeded data region is untouched
    assert result.memory.word(0x300, 8) == int.from_bytes(
        bytes([0xB0 + i for i in range(8)]), "little"
    )


@cocotb.test()
async def misaligned_word_and_doubleword_faults(dut):
    # (offset, width): width is the store/load funct3 (1=half, 2=word, 3=double)
    for offset, width in ((1, 1), (2, 2), (2, 3), (4, 3)):
        program = [
            addi(1234, 0, 5),
            s_type(0x310 + offset, 5, 0, width),   # misaligned store
            ebreak(),
        ]
        result = await run_core(dut, program)
        assert result.halt_reason == HALT_ADDRESS_FAULT, f"store width {width} offset {offset}"
        assert result.halt_pc == 4
        assert result.writes == []

        program = [
            addi(1234, 0, 5),
            i_type(0x310 + offset, 0, width, 10, LOAD),  # misaligned load
            ebreak(),
        ]
        result = await run_core(dut, program)
        assert result.halt_reason == HALT_ADDRESS_FAULT, f"load width {width} offset {offset}"
        assert result.halt_pc == 4
        expect_regs(result, {10: 0})


@cocotb.test()
async def data_address_out_of_range_faults(dut):
    setup = [
        addi(2, 0, 1),                         # x1 = 2
        i_type(31, 1, 1, 1, OPIMM),            # x1 = 0x100000000
        i_type(0, 1, 3, 10, LOAD),             # ld x10, 0(x1) -> out of range
        ebreak(),
    ]
    result = await run_core(dut, setup)
    assert result.halt_reason == HALT_ADDRESS_FAULT
    assert result.halt_pc == 8
    assert result.writes == []
    expect_regs(result, {10: 0})

    # and the store flavour: no bus write, PC unchanged
    setup = [
        addi(2, 0, 1),
        i_type(31, 1, 1, 1, OPIMM),
        s_type(0, 1, 1, 3),                    # sd x1, 0(x1)
        ebreak(),
    ]
    result = await run_core(dut, setup)
    assert result.halt_reason == HALT_ADDRESS_FAULT
    assert result.halt_pc == 8
    assert result.writes == []


# ---------------------------------------------------------------------------
# System instructions and illegal encodings
# ---------------------------------------------------------------------------


@cocotb.test()
async def ecall_and_ebreak_halt_with_reason_and_pc(dut):
    program = [
        addi(11, 0, 5),
        s_type(0x100, 5, 0, 3),                # committed store before the stop
        ecall(),                               # at pc 8
        addi(99, 0, 6),                        # never reached
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_ECALL
    assert result.halt_pc == 8
    expect_regs(result, {5: 11, 6: 0})
    assert result.memory.word(0x100, 8) == 11

    program = [
        addi(22, 0, 5),
        ebreak(),                              # at pc 4
        addi(99, 0, 6),
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_EBREAK
    assert result.halt_pc == 4
    expect_regs(result, {5: 22, 6: 0})


@cocotb.test()
async def privileged_and_unsupported_encodings_are_illegal(dut):
    illegal_words = [
        0x0000000B,                                 # custom-0 opcode
        0x0000007B,                                 # custom-3 opcode
        0x02A00033,                                 # mul (M extension)
        0x023302B3,                                 # div (M extension)
        i_type(0, 0, 0, 0, 0x0F) | (1 << 12),       # fence.i (Zifencei)
        0x10500073,                                 # wfi
        0x10200073,                                 # sret
        0x30200073,                                 # mret (privileged)
        0x40000033 | (1 << 12),                     # sub with funct3=1 (invalid)
        i_type(0x401, 0, 1, 5, OPIMM),              # slli with funct6=010000 (illegal)
        i_type(1, 0, 7, 5, LOAD),                   # load funct3=7
        s_type(0, 1, 0, 4),                         # store funct3=4
        b_type(8, 1, 2, 2),                         # branch funct3=2
        b_type(8, 1, 2, 3),                         # branch funct3=3
        i_type(0x300, 0, 1, 0, 0x73),               # csrrw mstatus
        i_type(0x305, 0, 2, 0, 0x73),               # csrrs mtvec
        i_type(5, 0, 5, 0, 0x73),                   # csrrwi
    ]
    for index, word in enumerate(illegal_words):
        program = [
            addi(1000 + index, 0, 5),          # x5 must survive each fault
            word,
            ebreak(),
        ]
        result = await run_core(dut, program)
        assert result.halt_reason == HALT_ILLEGAL_INSTRUCTION, (
            f"encoding {word:#010x} halted with {result.reason_name()}"
        )
        assert result.halt_pc == 4
        expect_regs(result, {5: 1000 + index})
        assert result.writes == []


# ---------------------------------------------------------------------------
# FENCE and x0
# ---------------------------------------------------------------------------


@cocotb.test()
async def fence_completes_without_data_traffic(dut):
    program = [
        addi(7, 0, 5),
        s_type(0x100, 5, 0, 3),                # store before the fence
        fence(),                               # no-op: serialized bus contract
        i_type(0x100, 0, 3, 10, LOAD),         # load after the fence
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {5: 7, 10: 7})
    assert result.memory.word(0x100, 8) == 7


@cocotb.test()
async def x0_stays_zero_through_every_writer(dut):
    program = [
        addi(5, 0, 0),                         # addi x0
        u_type(0xFFFFF, 0, LUI),               # lui x0
        u_type(0xFFFFF, 0, AUIPC),             # auipc x0
        jal(12, 0),                            # jal x0 (no link); pc -> 24
        addi(77, 0, 1),                        # skipped
        u_type(0x11, 2, LUI),                  # skipped
        i_type(0x200, 0, 3, 0, LOAD),          # ld x0, 0x200(x0) -- executed
        addi(44, 0, 1),                        # x1 = 44
        jalr(0, 1, 0),                         # jalr x0, 0(x1) -> pc 44, no link
        addi(88, 0, 2),                        # skipped
        u_type(0x22, 2, LUI),                  # skipped
        s_type(0x100, 0, 0, 3),                # sd x0 -> 0
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    expect_regs(result, {0: 0, 1: 44, 2: 0})
    assert result.memory.word(0x100, 8) == 0
    assert result.memory.word(0x200, 8) == 0


# ---------------------------------------------------------------------------
# The preserved MVP program checks (ported onto the shared harness)
# ---------------------------------------------------------------------------


@cocotb.test()
async def executes_arithmetic_load_store_and_branch(dut):
    program = [
        addi(5, 0, 1),                         # addi x1,x0,5
        addi(7, 0, 2),                         # addi x2,x0,7
        r_type(0, 2, 1, 0, 3, OP),             # add x3,x1,x2
        s_type(0x100, 3, 0, 3),                # sd x3,0x100(x0)
        i_type(0x100, 0, 3, 4, LOAD),          # ld x4,0x100(x0)
        b_type(8, 4, 3, 0),                    # beq x3,x4,+8
        addi(99, 0, 5),                        # skipped
        addi(42, 0, 5),
        s_type(0x108, 5, 0, 2),                # sw x5,0x108(x0)
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    assert result.memory.word(0x100, 8) == 12
    assert result.memory.word(0x108, 4) == 42
    expect_regs(result, {1: 5, 2: 7, 3: 12, 4: 12, 5: 42})


@cocotb.test()
async def jump_and_word_operations(dut):
    program = [
        jal(8, 1),                             # x1=4; skip next instruction
        addi(77, 0, 2),
        i_type(-1, 0, 0, 2, OPIMM32),          # addiw x2,x0,-1
        s_type(0x100, 1, 0, 3),
        s_type(0x108, 2, 0, 3),
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    assert result.memory.word(0x100, 8) == 4
    assert result.memory.word(0x108, 8) == MASK64
    expect_regs(result, {1: 4, 2: MASK64})


@cocotb.test()
async def signed_branch_and_register_jump(dut):
    program = [
        addi(-1, 0, 1),                        # x1 = -1
        addi(1, 0, 2),                         # x2 = 1
        b_type(8, 2, 1, 4),                    # blt x1,x2,+8
        addi(99, 0, 3),                        # skipped
        addi(40, 0, 6),                        # x6 = 40 (target address)
        jalr(0, 6, 7),                         # jalr x7,0(x6); link=24
        addi(99, 0, 3),
        addi(99, 0, 3),
        addi(99, 0, 3),
        addi(99, 0, 3),
        s_type(0x100, 7, 0, 3),
        ebreak(),
    ]
    result = await run_core(dut, program)
    result.assert_halted_ok()
    assert result.memory.word(0x100, 8) == 24
    expect_regs(result, {1: MASK64, 2: 1, 6: 40, 7: 24})


@cocotb.test()
async def misaligned_store_halts_without_bus_write(dut):
    program = [
        addi(5, 0, 1),
        s_type(0x101, 1, 0, 2),                # sw at a misaligned address
        s_type(0x108, 1, 0, 3),
        ebreak(),
    ]
    result = await run_core(dut, program)
    assert result.halt_reason == HALT_ADDRESS_FAULT
    assert result.halt_pc == 4
    assert result.writes == []
    expect_regs(result, {1: 5})


# ---------------------------------------------------------------------------
# Avalon timing: stalls, delayed reads, same-cycle responses, back-to-back
# ---------------------------------------------------------------------------

TIMING_PROGRAM = [
    addi(1, 0, 1),                             # x1 = 1
    addi(2, 0, 2),                             # x2 = 2
    r_type(0, 2, 1, 0, 3, OP),                 # x3 = 3
    s_type(0x100, 3, 0, 3),                    # sd x3, 0x100
    i_type(0x100, 0, 3, 4, LOAD),              # x4 = 3
    addi(5, 0, 5),                             # x5 = 5
    s_type(0x108, 5, 0, 2),                    # sw x5, 0x108
    jal(8, 6),                                 # x6 = 32; pc -> 36
    addi(77, 0, 7),                            # skipped
    b_type(4, 4, 3, 0),                        # beq x4, x3 (taken) -> pc 40
    addi(88, 0, 8),                            # x8 = 88
    s_type(0x110, 8, 0, 3),                    # sd x8, 0x110
    fence(),
    ebreak(),
]


@cocotb.test()
async def timing_variations_converge_to_the_same_state(dut):
    baseline = await run_core(dut, TIMING_PROGRAM)
    baseline.assert_halted_ok()
    expect_regs(baseline, {1: 1, 2: 2, 3: 3, 4: 3, 5: 5, 6: 32, 7: 0, 8: 88})
    assert baseline.memory.word(0x100, 8) == 3
    assert baseline.memory.word(0x108, 8) == 5
    assert baseline.memory.word(0x110, 8) == 88

    for latency in (0, 1, 2, 3, 5):
        for stall in (None, StallPattern(period=7, stall=2), StallPattern(period=2, stall=1),
                      StallPattern(period=5, stall=4, offset=3)):
            try:
                result = await run_core(dut, TIMING_PROGRAM, stall=stall, read_latency=latency)
            except AssertionError as exc:
                raise AssertionError(f"latency={latency} stall={stall and (stall.period, stall.stall, stall.offset)}: {exc}") from exc
            result.assert_halted_ok()
            assert result.registers == baseline.registers, (
                f"registers diverged (latency={latency}, "
                f"stall={stall and (stall.period, stall.stall, stall.offset)})"
            )
            for address in (0x100, 0x108, 0x110):
                assert result.memory.word(address, 8) == baseline.memory.word(address, 8)
    # the baseline really exercised back-to-back commands
    assert baseline.commands > len(TIMING_PROGRAM)


@cocotb.test()
async def reset_discards_outstanding_read_and_restarts(dut):
    bench = CoreBench(dut, read_latency=3)
    await bench.reset()
    bench.load_program([addi(17, 0, 5), ebreak()])

    # Accept the first fetch but never respond to it, then reset.
    for _ in range(6):
        await bench.step()
        if bench.first_command_address is not None:
            break
    assert bench.pending is not None
    assert bench.first_command_address == 0
    # Documented reset contract: the slave must discard the outstanding
    # response. The bench drops it and drives the core through reset.
    await bench.reset()
    # The core restarts cleanly: same program, correct result, no stale data.
    result = await bench.run_until_halt()
    result.assert_halted_ok()
    assert result.first_command_address == 0
    expect_regs(result, {5: 17})


@cocotb.test()
async def reset_pc_zero_executes_zero_word_as_illegal(dut):
    # With no program loaded, the reset PC 0 fetches all-zero memory; word 0
    # is not a valid instruction, so the core must halt as illegal at pc 0.
    bench = CoreBench(dut)
    bench.drive_defaults(rst=1)
    for _ in range(3):
        await bench.step()
        assert int(bench.dut.avm_read.value) == 0
        assert int(bench.dut.avm_write.value) == 0
    await bench.reset()
    result = await bench.run_until_halt()
    assert result.halt_reason == HALT_ILLEGAL_INSTRUCTION
    assert result.halt_pc == 0
    assert result.first_command_address == 0
    assert result.writes == []
