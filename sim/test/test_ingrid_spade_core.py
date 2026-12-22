"""Run small programs through the connected Spade core and Avalon host."""

import cocotb
from cocotb.triggers import Timer


def i_type(imm, rs1, funct3, rd, opcode=0x13):
    return ((imm & 0xFFF) << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode


def r_type(rs2, rs1, funct3, rd, funct7=0, opcode=0x33):
    return (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode


def s_type(imm, rs2, rs1, funct3):
    imm &= 0xFFF
    return ((imm >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | ((imm & 31) << 7) | 0x23


def branch(imm, rs2, rs1, funct3):
    imm &= 0x1FFF
    return (((imm >> 12) & 1) << 31) | (((imm >> 5) & 0x3F) << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (((imm >> 1) & 15) << 8) | (((imm >> 11) & 1) << 7) | 0x63


def jal(imm, rd):
    imm &= 0x1FFFFF
    return (((imm >> 20) & 1) << 31) | (((imm >> 1) & 0x3FF) << 21) | (((imm >> 11) & 1) << 20) | (((imm >> 12) & 0xFF) << 12) | (rd << 7) | 0x6F


async def run_program(dut, instructions):
    memory = bytearray(512)
    for pos, insn in enumerate(instructions):
        memory[pos * 4:pos * 4 + 4] = insn.to_bytes(4, 'little')
    for name in ('clk', 'avm_waitrequest', 'avm_readdata', 'avm_readdatavalid', 'irq_software', 'irq_timer', 'irq_external'):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await Timer(1, unit='ns')
    dut.clk.value = 1
    await Timer(1, unit='ns')
    dut.clk.value = 0
    dut.rst.value = 0
    pending = None
    held = None
    writes = []
    last_command = 0
    for cycle in range(1200):
        # Insert regular stalls and return reads two cycles after acceptance.
        wait = cycle % 7 in (1, 2)
        dut.avm_waitrequest.value = wait
        if pending is not None and pending[0] == cycle:
            dut.avm_readdatavalid.value = 1
            dut.avm_readdata.value = pending[1]
            pending = None
        else:
            dut.avm_readdatavalid.value = 0
        await Timer(1, unit='ns')
        read = int(dut.avm_read.value)
        write = int(dut.avm_write.value)
        address = int(dut.avm_address.value)
        byteenable = int(dut.avm_byteenable.value)
        writedata = int(dut.avm_writedata.value)
        assert not (read and write)
        command = (read, write, address, byteenable, writedata)
        if held is not None:
            assert command == held, f'command changed during waitrequest at cycle {cycle}'
        held = command if (read or write) and wait else None
        if (read or write) and not wait:
            assert address % 8 == 0 and address + 8 <= len(memory)
            last_command = cycle
            if read:
                assert pending is None
                pending = (cycle + 2, int.from_bytes(memory[address:address + 8], 'little'))
            else:
                writes.append((address, byteenable, writedata))
                for lane in range(8):
                    if byteenable & (1 << lane):
                        memory[address + lane] = (writedata >> (8 * lane)) & 0xFF
        dut.clk.value = 1
        await Timer(1, unit='ns')
        dut.clk.value = 0
        await Timer(1, unit='ns')
        # EBREAK halts the MVP. Require a long quiet period after the last command.
        if cycle > 30 and cycle - last_command > 35 and pending is None:
            return memory, writes
    raise AssertionError('core did not halt within 1200 cycles')


@cocotb.test()
async def executes_arithmetic_load_store_and_branch(dut):
    program = [
        i_type(5, 0, 0, 1),              # addi x1,x0,5
        i_type(7, 0, 0, 2),              # addi x2,x0,7
        r_type(2, 1, 0, 3),              # add x3,x1,x2
        s_type(0x100, 3, 0, 3),          # sd x3,0x100(x0)
        i_type(0x100, 0, 3, 4, 0x03),   # ld x4,0x100(x0)
        branch(8, 4, 3, 0),              # beq x3,x4,+8
        i_type(99, 0, 0, 5),             # skipped
        i_type(42, 0, 0, 5),
        s_type(0x108, 5, 0, 2),          # sw x5,0x108(x0)
        0x00100073,                       # ebreak
    ]
    memory, writes = await run_program(dut, program)
    assert int.from_bytes(memory[0x100:0x108], 'little') == 12
    assert int.from_bytes(memory[0x108:0x10c], 'little') == 42
    assert [(address, mask) for address, mask, _ in writes] == [(0x100, 0xFF), (0x108, 0x0F)]


@cocotb.test()
async def jump_and_word_operations(dut):
    program = [
        jal(8, 1),                        # x1=4; skip next instruction
        i_type(77, 0, 0, 2),
        i_type(-1, 0, 0, 2, 0x1B),      # addiw x2,x0,-1
        s_type(0x100, 1, 0, 3),          # store link
        s_type(0x108, 2, 0, 3),          # store sign-extended word
        0x00100073,
    ]
    memory, writes = await run_program(dut, program)
    assert int.from_bytes(memory[0x100:0x108], 'little') == 4
    assert int.from_bytes(memory[0x108:0x110], 'little') == 0xFFFFFFFFFFFFFFFF
    assert len(writes) == 2


@cocotb.test()
async def signed_branch_and_register_jump(dut):
    program = [
        i_type(-1, 0, 0, 1),             # x1 = -1
        i_type(1, 0, 0, 2),              # x2 = 1
        branch(8, 2, 1, 4),              # blt x1,x2,+8
        i_type(99, 0, 0, 3),             # skipped
        i_type(40, 0, 0, 6),             # target address
        i_type(0, 6, 0, 7, 0x67),       # jalr x7,0(x6); link=24
        i_type(99, 0, 0, 3),             # skipped
        i_type(99, 0, 0, 3),             # skipped
        i_type(99, 0, 0, 3),             # skipped
        i_type(99, 0, 0, 3),             # skipped
        s_type(0x100, 7, 0, 3),
        0x00100073,
    ]
    memory, writes = await run_program(dut, program)
    assert int.from_bytes(memory[0x100:0x108], 'little') == 24
    assert len(writes) == 1


@cocotb.test()
async def misaligned_store_halts_without_bus_write(dut):
    program = [i_type(5, 0, 0, 1), s_type(0x101, 1, 0, 2), s_type(0x108, 1, 0, 3), 0x00100073]
    _, writes = await run_program(dut, program)
    assert writes == []
