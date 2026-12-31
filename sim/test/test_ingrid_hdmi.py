"""Integrated 3-clock cocotb test for ``ingrid_hdmi_wrapper``."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly

REG_ID = 0x00
REG_CTRL = 0x18
REG_SCROLL_ROW = 0x20
REG_COMMIT = 0x40
REG_STATUS = 0x48
REG_FRAME_COUNT = 0x50
REG_IRQ_ENABLE = 0x58
REG_IRQ_PENDING = 0x60
REG_IRQ_CLEAR = 0x68


async def _ctrl_read(dut, offset: int) -> int:
    dut.s_ctrl_address.value = offset
    dut.s_ctrl_read.value = 1
    dut.s_ctrl_write.value = 0
    dut.s_ctrl_byteenable.value = 0xFF
    await ReadOnly()
    assert int(dut.s_ctrl_waitrequest.value) == 0
    assert int(dut.s_ctrl_readdatavalid.value) == 1
    val = int(dut.s_ctrl_readdata.value)
    await RisingEdge(dut.clk)
    dut.s_ctrl_read.value = 0
    return val


async def _ctrl_write(dut, offset: int, data: int, be: int = 0xFF) -> None:
    dut.s_ctrl_address.value = offset
    dut.s_ctrl_read.value = 0
    dut.s_ctrl_write.value = 1
    dut.s_ctrl_writedata.value = data
    dut.s_ctrl_byteenable.value = be
    await ReadOnly()
    assert int(dut.s_ctrl_waitrequest.value) == 0
    await RisingEdge(dut.clk)
    dut.s_ctrl_write.value = 0


async def _fb_write(dut, offset: int, data: int, be: int = 0xFF) -> None:
    dut.s_fb_address.value = offset
    dut.s_fb_read.value = 0
    dut.s_fb_write.value = 1
    dut.s_fb_writedata.value = data
    dut.s_fb_byteenable.value = be
    await ReadOnly()
    assert int(dut.s_fb_waitrequest.value) == 0
    await RisingEdge(dut.clk)
    dut.s_fb_write.value = 0


async def _fb_read(dut, offset: int) -> int:
    dut.s_fb_address.value = offset
    dut.s_fb_read.value = 1
    dut.s_fb_write.value = 0
    dut.s_fb_byteenable.value = 0xFF
    await ReadOnly()
    assert int(dut.s_fb_waitrequest.value) == 0
    await RisingEdge(dut.clk)
    dut.s_fb_read.value = 0
    await ReadOnly()
    assert int(dut.s_fb_readdatavalid.value) == 1
    val = int(dut.s_fb_readdata.value)
    await RisingEdge(dut.clk)
    return val


@cocotb.test()
async def test_cell_ram_byte_enables_and_test_pattern_boot(dut) -> None:
    # 50 MHz core_pll, ~74.25 MHz hdmi_pll (13.47 ns), 50 MHz clk_0.
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    cocotb.start_soon(Clock(dut.pix_clk, 13468, unit="ps").start())
    cocotb.start_soon(Clock(dut.i2c_clk, 20, unit="ns").start())

    dut.reset.value = 1
    dut.soft_reset.value = 0
    dut.pix_reset.value = 1
    dut.i2c_reset.value = 1
    dut.s_ctrl_address.value = 0
    dut.s_ctrl_read.value = 0
    dut.s_ctrl_write.value = 0
    dut.s_ctrl_writedata.value = 0
    dut.s_ctrl_byteenable.value = 0xFF
    dut.s_fb_address.value = 0
    dut.s_fb_read.value = 0
    dut.s_fb_write.value = 0
    dut.s_fb_writedata.value = 0
    dut.s_fb_byteenable.value = 0xFF
    dut.hdmi_tx_int.value = 1
    dut.hdmi_i2c_sda_in.value = 1

    for _ in range(5):
        await RisingEdge(dut.clk)
    dut.reset.value = 0
    dut.pix_reset.value = 0
    dut.i2c_reset.value = 0
    for _ in range(6):
        await RisingEdge(dut.clk)

    # Verify CSR ID and PLL_LOCKED status bit.
    assert await _ctrl_read(dut, REG_ID) == 0x494E475248444D49
    status = await _ctrl_read(dut, REG_STATUS)
    assert (status & (1 << 5)) != 0, f"expected PLL_LOCKED set, status={status:#x}"

    # Verify boot-time 720p60 test pattern outputs active pixels (white border at (0,0)),
    # all 8 vertical SMPTE/RGB color bars on line 2, and HSYNC pulse during blanking.
    saw_active_white = False
    for _ in range(30):
        await RisingEdge(dut.pix_clk)
        await ReadOnly()
        if int(dut.hdmi_tx_de.value) == 1 and int(dut.hdmi_tx_d.value) == 0xFFFFFF:
            saw_active_white = True
            break
    assert saw_active_white, "expected white 2 px test-pattern border right out of reset"

    # Walk through lines 0..2 and verify all 8 color bars + HSYNC pulse on line 2.
    seen_bar_colors: set[int] = set()
    saw_hsync = False
    for _ in range(1650 * 3):
        await RisingEdge(dut.pix_clk)
        await ReadOnly()
        if int(dut.hdmi_tx_hs.value) == 1:
            saw_hsync = True
        if int(dut.hdmi_tx_de.value) == 1:
            seen_bar_colors.add(int(dut.hdmi_tx_d.value))
    expected_bars = {
        0xFFFFFF, 0xFFFF00, 0x00FFFF, 0x00FF00,
        0xFF00FF, 0xFF0000, 0x0000FF, 0x000000,
    }
    assert expected_bars.issubset(seen_bar_colors), (
        f"missing SMPTE/RGB color bars in wrapper output: got {[hex(c) for c in sorted(seen_bar_colors)]}"
    )
    assert saw_hsync, "expected HSYNC pulse during horizontal blanking"
    await RisingEdge(dut.clk)

    # Exercise 32 KiB Cell Framebuffer RAM 64-bit R/W and partial byte-enable masking.
    word0 = (0x1E41 << 0) | (0x2F42 << 16) | (0x3C43 << 32) | (0x4D44 << 48)
    await _fb_write(dut, 0x0000, word0, be=0xFF)
    assert await _fb_read(dut, 0x0000) == word0

    # Partial 16-bit write to cell 2 (bytes 4..5) must preserve cells 0, 1, 3.
    await _fb_write(dut, 0x0000, 0x995A << 32, be=0x30)
    expected = (0x1E41 << 0) | (0x2F42 << 16) | (0x995A << 32) | (0x4D44 << 48)
    assert await _fb_read(dut, 0x0000) == expected

    # Write near top of 32 KiB window (row 63, col 252..255 -> byte offset 0x7FF8).
    await _fb_write(dut, 0x7FF8, 0xCAFEBABE12345678, be=0xFF)
    assert await _fb_read(dut, 0x7FF8) == 0xCAFEBABE12345678

    # Verify warm soft_reset preserves Cell RAM and CSR CTRL while clearing IRQs.
    await _ctrl_write(dut, REG_IRQ_ENABLE, 0x07)
    await _ctrl_write(dut, REG_SCROLL_ROW, 5)
    dut.soft_reset.value = 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.soft_reset.value = 0
    await RisingEdge(dut.clk)
    assert await _ctrl_read(dut, REG_SCROLL_ROW) == 5
    assert await _ctrl_read(dut, REG_IRQ_ENABLE) == 0
    assert await _fb_read(dut, 0x0000) == expected
    assert await _fb_read(dut, 0x7FF8) == 0xCAFEBABE12345678
