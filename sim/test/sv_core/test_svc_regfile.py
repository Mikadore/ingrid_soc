"""Internal register-file checks for both REGFILE_STYLE implementations.

Runs the same architectural checks against the flop array (style_mlab=0) and
the replicated MLAB arrays with a 31-bit written-since-reset mask
(style_mlab=1): reset all-zero reads, synchronous writes, three independent
asynchronous read ports, x0 read/write suppression, disabled writes, held
writes across reset, and read-during-write visibility after the rising edge.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import Timer

MASK64 = (1 << 64) - 1


async def settle() -> None:
    await Timer(1, unit="ns")


async def tick(dut) -> None:
    await settle()
    dut.clk.value = 1
    await settle()
    dut.clk.value = 0
    await settle()


async def check(dut, model: list[int], rs1: int, rs2: int, dbg: int) -> None:
    dut.rs1.value = rs1
    dut.rs2.value = rs2
    dut.dbg_addr.value = dbg
    await settle()
    assert int(dut.rs1_data.value) == model[rs1], f"rs1=x{rs1}"
    assert int(dut.rs2_data.value) == model[rs2], f"rs2=x{rs2}"
    assert int(dut.dbg_data.value) == model[dbg], f"dbg=x{dbg}"


@cocotb.test()
async def both_styles_share_architectural_behavior(dut):
    dut.clk.value = 0
    dut.rs1.value = 0
    dut.rs2.value = 0
    dut.dbg_addr.value = 0
    dut.wr_valid.value = 0
    dut.wr_rd.value = 0
    dut.wr_data.value = 0

    for style_mlab in (0, 1):
        dut.style_mlab.value = style_mlab
        dut.rst.value = 1
        dut.wr_valid.value = 1
        dut.wr_rd.value = 31
        dut.wr_data.value = MASK64
        await tick(dut)
        await tick(dut)
        dut.rst.value = 0
        dut.wr_valid.value = 0
        model = [0] * 32
        for rs1, rs2, dbg in ((0, 0, 0), (0, 31, 15), (31, 1, 30), (15, 16, 7)):
            await check(dut, model, rs1, rs2, dbg)

        # Fill x1..x31 with distinct values and verify all three read ports.
        for rd in range(1, 32):
            value = ((0x9E3779B97F4A7C15 * rd) ^ (1 << (rd % 64))) & MASK64
            dut.wr_valid.value = 1
            dut.wr_rd.value = rd
            dut.wr_data.value = value
            await tick(dut)
            dut.wr_valid.value = 0
            model[rd] = value
            await check(dut, model, rd, (rd + 1) % 32, rd)
            # Reads observe the synchronous write's new value after the edge.
            assert int(dut.dbg_data.value) == value

        for rs1, rs2, dbg in ((31, 7, 2), (2, 30, 15), (17, 18, 1), (0, 0, 0)):
            await check(dut, model, rs1, rs2, dbg)

        # x0 ignores writes; disabled write leaves destination intact even when
        # wr_rd/wr_data change.
        dut.wr_valid.value = 1
        dut.wr_rd.value = 0
        dut.wr_data.value = MASK64
        await tick(dut)
        dut.wr_valid.value = 0
        await check(dut, model, 0, 12, 12)
        dut.wr_rd.value = 12
        dut.wr_data.value = 0xDEADBEEFCAFEBABE
        await tick(dut)
        await check(dut, model, 12, 0, 12)

        # Reset clears everything including a held write attempt.
        dut.rst.value = 1
        dut.wr_valid.value = 1
        dut.wr_rd.value = 31
        dut.wr_data.value = MASK64
        await tick(dut)
        dut.rst.value = 0
        dut.wr_valid.value = 0
        model = [0] * 32
        for rs1, rs2, dbg in ((0, 31, 12), (1, 30, 15), (15, 16, 1), (31, 31, 31)):
            await check(dut, model, rs1, rs2, dbg)
