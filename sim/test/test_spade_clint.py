"""Standalone Cocotb bench for the Spade Avalon-MM CLINT (`ingrid_clint`).

Verifies the register map (MSIP=0x00, MTIME=0x08, MTIMECMP=0x10), reset state,
40 MHz free-running counter, byte-enabled writes, unsigned 64-bit comparison,
MSIP bit-0 masking, reserved offsets, and synchronous level interrupts.
"""

from __future__ import annotations

import json
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM = json.loads((REPO_ROOT / "build/generated/ingrid_platform.json").read_text())
CLINT_REGS = PLATFORM["clint"]["registers"]
REG_MSIP = CLINT_REGS["MSIP"]
REG_MTIME = CLINT_REGS["MTIME"]
REG_MTIMECMP = CLINT_REGS["MTIMECMP"]
MAX_U64 = (1 << 64) - 1


def start_clock(dut) -> None:
    """Start a 40 MHz clock accepted by both Verilator and Questa."""
    cocotb.start_soon(Clock(dut.clk, 25, unit="ns", period_high=13).start())


async def step(dut, cycles: int = 1) -> None:
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await Timer(1, unit="ns")


async def reset_dut(dut) -> None:
    dut.clk.value = 0
    dut.rst.value = 1
    dut.s_address.value = REG_MTIME
    dut.s_read.value = 1
    dut.s_write.value = 0
    dut.s_writedata.value = 0
    dut.s_byteenable.value = 0xFF
    start_clock(dut)
    await step(dut, 2)
    # Reads during reset must stall (waitrequest=1) and never assert readdatavalid.
    assert int(dut.s_waitrequest.value) == 1
    assert int(dut.s_readdatavalid.value) == 0
    assert int(dut.irq_software.value) == 0
    assert int(dut.irq_timer.value) == 0
    dut.s_read.value = 0
    dut.s_byteenable.value = 0
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0


async def avm_read(dut, offset: int) -> int:
    dut.s_address.value = offset
    dut.s_read.value = 1
    dut.s_write.value = 0
    dut.s_byteenable.value = 0xFF
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0
    assert int(dut.s_readdatavalid.value) == 1
    value = int(dut.s_readdata.value) & MAX_U64
    await step(dut, 1)
    dut.s_read.value = 0
    await Timer(1, unit="ns")
    return value


async def avm_write(dut, offset: int, value: int, byteenable: int = 0xFF) -> None:
    dut.s_address.value = offset
    dut.s_read.value = 0
    dut.s_write.value = 1
    dut.s_writedata.value = value & MAX_U64
    dut.s_byteenable.value = byteenable & 0xFF
    await Timer(1, unit="ns")
    assert int(dut.s_waitrequest.value) == 0
    await step(dut, 1)
    dut.s_write.value = 0
    dut.s_byteenable.value = 0
    await Timer(1, unit="ns")


@cocotb.test()
async def reset_defaults_free_running_mtime_and_reserved_offsets(dut):
    await reset_dut(dut)

    assert await avm_read(dut, REG_MSIP) == 0
    assert await avm_read(dut, REG_MTIMECMP) == MAX_U64
    t0 = await avm_read(dut, REG_MTIME)
    assert t0 >= 2
    assert int(dut.mtime_value.value) == t0 + 1  # incremented on avm_read's edge
    assert int(dut.irq_software.value) == 0
    assert int(dut.irq_timer.value) == 0

    await step(dut, 10)
    assert int(dut.mtime_value.value) == t0 + 11
    t1 = await avm_read(dut, REG_MTIME)
    assert t1 == t0 + 11  # 1 cycle during t0 read + 10 stepped cycles
    assert int(dut.mtime_value.value) == t1 + 1

    # Reserved offsets read 0 and ignore writes without stalling.
    await avm_write(dut, 0x18, 0xDEADBEEFCAFEBABE)
    assert await avm_read(dut, 0x18) == 0
    assert await avm_read(dut, 0xF8) == 0


@cocotb.test()
async def msip_controls_irq_software_and_masks_upper_bits(dut):
    await reset_dut(dut)

    # Writing only upper bits (bit 0 clear) leaves MSIP deasserted.
    await avm_write(dut, REG_MSIP, 0xFFFFFFFFFFFFFFFE)
    assert await avm_read(dut, REG_MSIP) == 0
    assert int(dut.irq_software.value) == 0

    # Writing bit 0 with lane 0 disabled is ignored.
    await avm_write(dut, REG_MSIP, 1, byteenable=0xFE)
    assert await avm_read(dut, REG_MSIP) == 0
    assert int(dut.irq_software.value) == 0

    # Writing bit 0 with lane 0 enabled asserts irq_software; upper bits read 0.
    await avm_write(dut, REG_MSIP, 0xDEADBEEF00000001, byteenable=0x01)
    assert int(dut.irq_software.value) == 1
    assert await avm_read(dut, REG_MSIP) == 1

    # Clearing bit 0 deasserts irq_software.
    await avm_write(dut, REG_MSIP, 0xFFFFFFFE, byteenable=0x01)
    assert int(dut.irq_software.value) == 0
    assert await avm_read(dut, REG_MSIP) == 0

    # Synchronous reset clears an active software interrupt.
    await avm_write(dut, REG_MSIP, 1)
    assert int(dut.irq_software.value) == 1
    dut.rst.value = 1
    await Timer(1, unit="ns")
    assert int(dut.irq_software.value) == 0
    await step(dut, 1)
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.irq_software.value) == 0
    assert await avm_read(dut, REG_MSIP) == 0


@cocotb.test()
async def mtime_mtimecmp_byte_enables_unsigned_compare_and_reset(dut):
    await reset_dut(dut)

    # Set MTIME to a known value and verify the write takes priority over +1
    # on the write edge, then resumes incrementing by +1 on the next clock.
    await avm_write(dut, REG_MTIME, 100)
    assert await avm_read(dut, REG_MTIME) == 100
    assert await avm_read(dut, REG_MTIME) == 101

    # Schedule MTIMECMP ahead of MTIME and verify irq_timer asserts on the exact
    # cycle mtime reaches mtimecmp.
    await avm_write(dut, REG_MTIMECMP, 105)
    assert int(dut.irq_timer.value) == 0
    # After the MTIMECMP write, mtime is 103.
    assert await avm_read(dut, REG_MTIME) == 103
    assert int(dut.irq_timer.value) == 0
    # Now mtime is 104 -> still low.
    await step(dut, 1)
    # Now mtime is 105 == mtimecmp -> high!
    assert int(dut.irq_timer.value) == 1

    # Raising MTIMECMP clears irq_timer on the write edge.
    await avm_write(dut, REG_MTIMECMP, 1000)
    assert int(dut.irq_timer.value) == 0

    # Partial 32-bit byte-enabled writes update only the addressed half.
    await avm_write(dut, REG_MTIMECMP, 0x000000007FFFFFFF, byteenable=0x0F)
    await avm_write(dut, REG_MTIMECMP, 0x8000000000000000, byteenable=0xF0)
    assert await avm_read(dut, REG_MTIMECMP) == 0x800000007FFFFFFF

    # Zero-byteenable writes leave MTIMECMP unchanged and let MTIME keep counting.
    await avm_write(dut, REG_MTIMECMP, 0, byteenable=0x00)
    assert await avm_read(dut, REG_MTIMECMP) == 0x800000007FFFFFFF
    await avm_write(dut, REG_MTIME, 500)
    await avm_write(dut, REG_MTIME, 0, byteenable=0x00)
    assert await avm_read(dut, REG_MTIME) == 501

    # Partial byte-enabled write to MTIME preserves unwritten lanes (and takes
    # priority over +1 on that write edge).
    await avm_write(dut, REG_MTIME, 0x1122334455667788)
    await avm_write(dut, REG_MTIME, 0x00000000AABBCCDD, byteenable=0x0F)
    assert await avm_read(dut, REG_MTIME) == 0x11223344AABBCCDD

    # MTIME wraps cleanly from 2^64-1 to 0.
    await avm_write(dut, REG_MTIME, MAX_U64)
    assert await avm_read(dut, REG_MTIME) == MAX_U64
    assert await avm_read(dut, REG_MTIME) == 0

    # Unsigned comparison: 0x7FFF_FFFF_FFFF_FFFF < 0x8000_0000_7FFF_FFFF (no IRQ),
    # while 0x8000_0000_7FFF_FFFF >= 0x8000_0000_7FFF_FFFF (IRQ asserts).
    await avm_write(dut, REG_MTIME, 0x7FFFFFFFFFFFFFFF)
    assert int(dut.irq_timer.value) == 0
    await avm_write(dut, REG_MTIME, 0x800000007FFFFFFE)
    assert int(dut.irq_timer.value) == 0
    await step(dut, 1)
    assert int(dut.irq_timer.value) == 1

    # Synchronous reset restores MTIMECMP to MAX_U64 and MTIME to 0.
    dut.rst.value = 1
    await Timer(1, unit="ns")
    assert int(dut.irq_timer.value) == 0
    await step(dut, 1)
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.irq_timer.value) == 0
    assert await avm_read(dut, REG_MTIMECMP) == MAX_U64
    assert await avm_read(dut, REG_MTIME) < 5


@cocotb.test()
async def byte_address_bits_decode_same_register_grid_word(dut):
    """The CLINT register decode uses the shared 8-byte register-grid mask:
    byte-address bits [2:0] select no extra register within a word.
    """
    await reset_dut(dut)
    await avm_write(dut, REG_MSIP + 7, 1, byteenable=0x01)
    assert int(dut.irq_software.value) == 1
    assert await avm_read(dut, REG_MSIP + 3) == 1
    await avm_write(dut, REG_MSIP + 2, 0, byteenable=0x01)
    assert await avm_read(dut, REG_MSIP + 6) == 0
    # Reserved offsets within the same grid word still ignore writes/read zero.
    await avm_write(dut, 0x18 + 5, MAX_U64)
    assert await avm_read(dut, 0x18 + 6) == 0
