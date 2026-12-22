"""Synchronous write and asynchronous read checks for the Spade regfile."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


MASK64 = (1 << 64) - 1


async def tick(dut) -> None:
    await RisingEdge(dut.clk)
    # Let the sequential register update and combinational read ports settle.
    await Timer(1, unit="ns")


async def check_reads(dut, model: list[int], rs1: int, rs2: int, dbg: int = 0) -> None:
    dut.rs1.value = rs1
    dut.rs2.value = rs2
    dut.dbg_addr.value = dbg
    await Timer(1, unit="ns")
    assert int(dut.rs1_data.value) == model[rs1], (
        f"rs1={rs1}: got {int(dut.rs1_data.value):#018x}, "
        f"expected {model[rs1]:#018x}"
    )
    assert int(dut.rs2_data.value) == model[rs2], (
        f"rs2={rs2}: got {int(dut.rs2_data.value):#018x}, "
        f"expected {model[rs2]:#018x}"
    )


@cocotb.test()
async def reset_write_zero_register_and_dual_read_ports(dut):
    dut.clk.value = 0
    dut.rst.value = 1
    dut.rs1.value = 0
    dut.rs2.value = 0
    dut.dbg_addr.value = 0
    dut.wr_valid.value = 0
    dut.wr_rd.value = 0
    dut.wr_data.value = 0
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())

    model = [0] * 32
    await tick(dut)
    await tick(dut)
    dut.rst.value = 0
    await check_reads(dut, model, 0, 0)

    # Fill every writable register with a distinct 64-bit value and check both
    # read ports, including independent addresses and the x0 constant.
    for rd in range(1, 32):
        value = ((0x9E3779B97F4A7C15 * rd) ^ (1 << (rd % 64))) & MASK64
        dut.wr_valid.value = 1
        dut.wr_rd.value = rd
        dut.wr_data.value = value
        dut.rs1.value = rd
        dut.rs2.value = (rd - 1) & 0x1F
        dut.dbg_addr.value = rd
        await tick(dut)
        model[rd] = value
        assert int(dut.rs1_data.value) == value, f"write to x{rd} was not visible"
        assert int(dut.rs2_data.value) == model[(rd - 1) & 0x1F]
        assert int(dut.dbg_data.value) == value, f"dbg read of x{rd} was not visible"

    dut.wr_valid.value = 0
    await check_reads(dut, model, 31, 7)
    await check_reads(dut, model, 2, 30)

    # x0 ignores writes, and a disabled write leaves its destination intact.
    dut.wr_valid.value = 1
    dut.wr_rd.value = 0
    dut.wr_data.value = MASK64
    dut.rs1.value = 0
    dut.rs2.value = 12
    await tick(dut)
    assert int(dut.rs1_data.value) == 0
    assert int(dut.rs2_data.value) == model[12]

    dut.wr_valid.value = 0
    dut.wr_rd.value = 12
    dut.wr_data.value = 0xDEADBEEFCAFEBABE
    await tick(dut)
    assert int(dut.rs2_data.value) == model[12], "disabled write changed a register"

    # Reset clears the array, including values near the top of the register
    # file. The held write is also suppressed while reset is active.
    dut.rst.value = 1
    dut.wr_valid.value = 1
    dut.wr_rd.value = 31
    dut.wr_data.value = MASK64
    await tick(dut)
    model = [0] * 32
    dut.rst.value = 0
    dut.wr_valid.value = 0
    for rs1, rs2 in ((0, 31), (1, 30), (15, 16), (31, 31)):
        await check_reads(dut, model, rs1, rs2)
