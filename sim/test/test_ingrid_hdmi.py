"""Integrated 3-clock cocotb test for ``ingrid_hdmi_wrapper`` (variable modes + PLL relock)."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from pybuild.hdmi_font import default_font_words_u64, glyph_rows

REG_ID = 0x000
REG_CAPS = 0x008
REG_GEOMETRY = 0x010
REG_CTRL = 0x018
REG_SCROLL_ROW = 0x020
REG_CURSOR_SHAPE = 0x030
REG_COMMIT = 0x040
REG_STATUS = 0x048
REG_FRAME_COUNT = 0x050
REG_IRQ_ENABLE = 0x058
REG_IRQ_PENDING = 0x060
REG_IRQ_CLEAR = 0x068
REG_MODE_TIMING_H = 0x100
REG_MODE_TIMING_V = 0x108
REG_MODE_CONFIG = 0x110
REG_MODE_PRESET = 0x118

VGA_PALETTE = [
    0x000000, 0x0000AA, 0x00AA00, 0x00AAAA,
    0xAA0000, 0xAA00AA, 0xAA5500, 0xAAAAAA,
    0x555555, 0x5555FF, 0x55FF55, 0x55FFFF,
    0xFF5555, 0xFF55FF, 0xFFFF55, 0xFFFFFF,
]


async def _init_wrapper(dut) -> None:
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
    dut.s_font_address.value = 0
    dut.s_font_read.value = 0
    dut.s_font_write.value = 0
    dut.s_font_writedata.value = 0
    dut.s_font_byteenable.value = 0xFF
    dut.hdmi_tx_int.value = 1
    dut.hdmi_i2c_sda_in.value = 1

    for _ in range(5):
        await RisingEdge(dut.clk)
    dut.reset.value = 0
    dut.pix_reset.value = 0
    dut.i2c_reset.value = 0
    for _ in range(6):
        await RisingEdge(dut.clk)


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


async def _font_write(dut, offset: int, data: int, be: int = 0xFF) -> None:
    dut.s_font_address.value = offset
    dut.s_font_read.value = 0
    dut.s_font_write.value = 1
    dut.s_font_writedata.value = data
    dut.s_font_byteenable.value = be
    await ReadOnly()
    assert int(dut.s_font_waitrequest.value) == 0
    await RisingEdge(dut.clk)
    dut.s_font_write.value = 0


async def _font_read(dut, offset: int) -> int:
    dut.s_font_address.value = offset
    dut.s_font_read.value = 1
    dut.s_font_write.value = 0
    dut.s_font_byteenable.value = 0xFF
    await ReadOnly()
    assert int(dut.s_font_waitrequest.value) == 0
    await RisingEdge(dut.clk)
    dut.s_font_read.value = 0
    await ReadOnly()
    assert int(dut.s_font_readdatavalid.value) == 1
    val = int(dut.s_font_readdata.value)
    await RisingEdge(dut.clk)
    return val


async def _capture_first_cell_rows(dut, num_rows: int = 16) -> list[list[int]]:
    """Wait for the start of a fresh active frame and capture the first 8 px of ``num_rows`` lines."""
    if int(dut.hdmi_tx_vs.value) == 0:
        await RisingEdge(dut.hdmi_tx_vs)
    await FallingEdge(dut.hdmi_tx_vs)

    rows: list[list[int]] = []
    for _ in range(num_rows):
        if int(dut.hdmi_tx_de.value) == 0:
            await RisingEdge(dut.hdmi_tx_de)
        row_pixels: list[int] = []
        for _ in range(8):
            await ReadOnly()
            row_pixels.append(int(dut.hdmi_tx_d.value))
            await RisingEdge(dut.pix_clk)
        rows.append(row_pixels)
        if int(dut.hdmi_tx_de.value) == 1:
            await FallingEdge(dut.hdmi_tx_de)
    return rows


@cocotb.test()
async def test_cell_ram_byte_enables_and_test_pattern_boot(dut) -> None:
    await _init_wrapper(dut)

    # Verify CSR ID, combined CAPS (FONT_RAM | VAR_MODES | PLL_RECONFIG), and PLL_LOCKED status bit.
    assert await _ctrl_read(dut, REG_ID) == 0x494E475248444D49
    caps = await _ctrl_read(dut, REG_CAPS)
    assert caps == 0x00000000007D0001, f"expected CAPS=0x7D0001, got {caps:#x}"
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
    assert expected_bars.issubset(seen_bar_colors)
    assert saw_hsync
    await RisingEdge(dut.clk)

    # Exercise 32 KiB Cell Framebuffer RAM 64-bit R/W and partial byte-enable masking.
    word0 = (0x1E41 << 0) | (0x2F42 << 16) | (0x3C43 << 32) | (0x4D44 << 48)
    await _fb_write(dut, 0x0000, word0, be=0xFF)
    assert await _fb_read(dut, 0x0000) == word0

    await _fb_write(dut, 0x0000, 0x995A << 32, be=0x30)
    expected = (0x1E41 << 0) | (0x2F42 << 16) | (0x995A << 32) | (0x4D44 << 48)
    assert await _fb_read(dut, 0x0000) == expected

    await _fb_write(dut, 0x7FF8, 0xCAFEBABE12345678, be=0xFF)
    assert await _fb_read(dut, 0x7FF8) == 0xCAFEBABE12345678

    # Runtime mode switch to 480p60 (640x480, 80x30, -HS/-VS) + simulated PLL relock!
    # Disable output, switch preset to 1 (480p60), simulate pix_reset pulse (PLL reconfig),
    # then re-enable and verify 640 active pixels/line + negative HSYNC polarity on wire.
    await _ctrl_write(dut, REG_CTRL, 0x0C)  # ENABLE=0, AUTO_COMMIT=1, TEST_PATTERN=1
    await _ctrl_write(dut, REG_MODE_PRESET, 1)  # 480p60
    assert await _ctrl_read(dut, REG_GEOMETRY) == ((64 << 48) | (256 << 32) | (30 << 16) | 80)

    # Simulate hdmi_pll losing lock and relocking during dynamic reconfiguration.
    dut.pix_reset.value = 1
    for _ in range(8):
        await RisingEdge(dut.clk)
    assert (await _ctrl_read(dut, REG_STATUS) & (1 << 5)) == 0  # PLL_LOCKED dropped
    dut.pix_reset.value = 0
    for _ in range(10):
        await RisingEdge(dut.clk)
    assert (await _ctrl_read(dut, REG_STATUS) & (1 << 5)) != 0  # PLL_LOCKED restored

    # Re-enable display (CTRL = 0x0D) and wait for shadow commit to latch into pix_clk.
    await _ctrl_write(dut, REG_CTRL, 0x0D)
    for _ in range(20):
        await RisingEdge(dut.clk)

    # Measure one active horizontal line in 480p60 (800 total px, 640 active DE, 96 low HSYNC).
    # First wait for DE to rise cleanly.
    for _ in range(1000):
        await RisingEdge(dut.pix_clk)
        await ReadOnly()
        if int(dut.hdmi_tx_de.value) == 0:
            break
    for _ in range(1000):
        await RisingEdge(dut.pix_clk)
        await ReadOnly()
        if int(dut.hdmi_tx_de.value) == 1:
            break

    de_px = 0
    hs_low_px = 0
    for idx in range(800):
        if idx > 0:
            await ReadOnly()
        de_px += int(dut.hdmi_tx_de.value)
        if int(dut.hdmi_tx_hs.value) == 0:
            hs_low_px += 1
        await RisingEdge(dut.pix_clk)
    assert de_px == 640, f"expected 640 active pixels in 480p60 line, got {de_px}"
    assert hs_low_px == 96, f"expected 96 active-low HSYNC pixels in 480p60 line, got {hs_low_px}"
    await RisingEdge(dut.clk)

    # Verify warm soft_reset preserves Cell RAM, CSR CTRL, and mode preset while clearing IRQs.
    await _ctrl_write(dut, REG_IRQ_ENABLE, 0x07)
    await _ctrl_write(dut, REG_SCROLL_ROW, 5)
    dut.soft_reset.value = 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.soft_reset.value = 0
    await RisingEdge(dut.clk)
    assert await _ctrl_read(dut, REG_SCROLL_ROW) == 5
    assert await _ctrl_read(dut, REG_MODE_PRESET) == 1
    assert await _ctrl_read(dut, REG_IRQ_ENABLE) == 0
    assert await _fb_read(dut, 0x0000) == expected
    assert await _fb_read(dut, 0x7FF8) == 0xCAFEBABE12345678


@cocotb.test()
async def test_font_ram_power_on_default_runtime_load_and_soft_reset(dut) -> None:
    await _init_wrapper(dut)
    default_words = default_font_words_u64()

    # 1. Verify power-on pre-initialized Font RAM matches `pybuild.hdmi_font`.
    for ch in (0x00, ord(" "), ord("0"), ord("A"), ord("g"), 0xDB, 0xFE, 0xFF):
        lo = await _font_read(dut, ch * 16 + 0)
        hi = await _font_read(dut, ch * 16 + 8)
        assert lo == default_words[ch * 2 + 0], f"glyph {ch:#x} lo mismatch: {lo:#x}"
        assert hi == default_words[ch * 2 + 1], f"glyph {ch:#x} hi mismatch: {hi:#x}"

    # 2. Switch from test pattern to text mode (disable cursor so cell (0,0) is pure glyph)
    #    and place 'A' (FG=14 Yellow, BG=1 Blue) at cell (0, 0).
    fg_rgb = VGA_PALETTE[14]
    bg_rgb = VGA_PALETTE[1]
    cell_a = (1 << 12) | (14 << 8) | ord("A")
    await _fb_write(dut, 0x0000, cell_a, be=0x03)
    await _ctrl_write(dut, REG_CURSOR_SHAPE, 0x00F0E)  # cursor_en = 0
    await _ctrl_write(dut, REG_CTRL, 0x05)             # ENABLE=1, AUTO_COMMIT=1, TEST_PATTERN=0

    # Wait until `STATUS.COMMIT_PENDING == 0` (the initial boot snapshot clears on VSYNC #1
    # and our queued `TEST_PATTERN=0` snapshot latches on VSYNC #2).
    while True:
        await RisingEdge(dut.hdmi_tx_vs)
        for _ in range(10):
            await RisingEdge(dut.clk)
        if (await _ctrl_read(dut, REG_STATUS) & 0x02) == 0:
            break

    # Capture cell (0,0) scanlines 0..15 directly from `hdmi_tx_d` on the newly latched frame.
    # (We are currently inside VSYNC of that frame, so wait for VSYNC to end and read lines 0..15.)
    await FallingEdge(dut.hdmi_tx_vs)
    rendered_default: list[list[int]] = []
    for _ in range(16):
        if int(dut.hdmi_tx_de.value) == 0:
            await RisingEdge(dut.hdmi_tx_de)
        row_pixels: list[int] = []
        for _ in range(8):
            await ReadOnly()
            row_pixels.append(int(dut.hdmi_tx_d.value))
            await RisingEdge(dut.pix_clk)
        rendered_default.append(row_pixels)
        if int(dut.hdmi_tx_de.value) == 1:
            await FallingEdge(dut.hdmi_tx_de)
    expected_a_rows = glyph_rows(ord("A"))
    for gy, row_byte in enumerate(expected_a_rows):
        expected_px = [fg_rgb if (row_byte & (0x80 >> gx)) else bg_rgb for gx in range(8)]
        assert rendered_default[gy] == expected_px, (
            f"default 'A' scanline {gy}: expected {[hex(p) for p in expected_px]}, "
            f"got {[hex(p) for p in rendered_default[gy]]}"
        )

    # 3. Runtime-load a custom 8x16 glyph into 'A' (0x41) via `s_font` (64-bit + partial BE)
    #    and verify immediate readback AND live HDMI pixel update!
    await RisingEdge(dut.clk)
    custom_rows = [
        0xFF, 0x81, 0xAA, 0x55, 0xF0, 0x0F, 0xC3, 0x3C,
        0x18, 0x24, 0x42, 0x81, 0x81, 0x42, 0x24, 0xFF,
    ]
    lo_word = int.from_bytes(bytes(custom_rows[0:8]), "little")
    hi_word = int.from_bytes(bytes(custom_rows[8:16]), "little")
    await _font_write(dut, ord("A") * 16 + 0, lo_word, be=0xFF)
    await _font_write(dut, ord("A") * 16 + 8, hi_word, be=0xFF)

    # Patch single scanline byte 2 (0xAA -> 0x99) using partial byte enable `be = 0x04`.
    custom_rows[2] = 0x99
    lo_word_patched = int.from_bytes(bytes(custom_rows[0:8]), "little")
    await _font_write(dut, ord("A") * 16 + 0, 0x99 << 16, be=0x04)
    assert await _font_read(dut, ord("A") * 16 + 0) == lo_word_patched
    assert await _font_read(dut, ord("A") * 16 + 8) == hi_word

    # Capture cell (0,0) on the next frame (zero CTRL re-commit needed: Font RAM updates live!).
    rendered_custom = await _capture_first_cell_rows(dut, num_rows=16)

    for gy, row_byte in enumerate(custom_rows):
        expected_px = [fg_rgb if (row_byte & (0x80 >> gx)) else bg_rgb for gx in range(8)]
        assert rendered_custom[gy] == expected_px, (
            f"custom 'A' scanline {gy}: expected {[hex(p) for p in expected_px]}, "
            f"got {[hex(p) for p in rendered_custom[gy]]}"
        )

    # 4. Warm `soft_reset` gates `s_font_waitrequest` and preserves loaded custom glyphs!
    await RisingEdge(dut.clk)
    dut.soft_reset.value = 1
    await ReadOnly()
    assert int(dut.s_font_waitrequest.value) == 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.soft_reset.value = 0
    await RisingEdge(dut.clk)
    assert await _font_read(dut, ord("A") * 16 + 0) == lo_word_patched
    assert await _font_read(dut, ord("A") * 16 + 8) == hi_word
    # Neighboring glyphs remain untouched at their power-on defaults.
    assert await _font_read(dut, ord("B") * 16 + 0) == default_words[ord("B") * 2 + 0]


@cocotb.test()
async def test_i2c_mode_cdc_updates_atomically_without_reinit(dut) -> None:
    """Mode/CTRL writes cross atomically to i2c_clk even without COMMIT.I2C_REINIT."""
    await _init_wrapper(dut)

    # Boot defaults inside i2c_clk capture flops: 720p60 DVI (VIC=4, +H/+V, 16:9).
    await ReadOnly()
    assert int(dut.i2c_hdmi_mode_cap_i.value) == 0
    assert int(dut.i2c_hsync_neg_cap_i.value) == 0
    assert int(dut.i2c_vsync_neg_cap_i.value) == 0
    assert int(dut.i2c_aspect_16_9_cap_i.value) == 1
    assert int(dut.i2c_avi_vic_cap_i.value) == 4
    init_reinit_tog = int(dut.i2c_reinit_tog_i.value)
    await RisingEdge(dut.clk)

    # Switch to 480p60 (VIC=1, -H/-V, 4:3) + HDMI_MODE=1 WITHOUT COMMIT.I2C_REINIT.
    await _ctrl_write(dut, REG_MODE_PRESET, 1)
    await _ctrl_write(dut, REG_CTRL, 0x2D)
    for _ in range(25):
        await RisingEdge(dut.i2c_clk)
    await ReadOnly()
    assert int(dut.i2c_hdmi_mode_cap_i.value) == 1
    assert int(dut.i2c_hsync_neg_cap_i.value) == 1
    assert int(dut.i2c_vsync_neg_cap_i.value) == 1
    assert int(dut.i2c_aspect_16_9_cap_i.value) == 0
    assert int(dut.i2c_avi_vic_cap_i.value) == 1
    assert int(dut.i2c_reinit_tog_i.value) == init_reinit_tog
    await RisingEdge(dut.clk)

    # Now switch to 1080p60 (VIC=16, +H/+V, 16:9) and issue COMMIT.I2C_REINIT
    # on the very next cycle: captured mode AND reinit toggle must both advance!
    await _ctrl_write(dut, REG_MODE_PRESET, 4)
    await _ctrl_write(dut, REG_COMMIT, 0x02)
    for _ in range(30):
        await RisingEdge(dut.i2c_clk)
    await ReadOnly()
    assert int(dut.i2c_hdmi_mode_cap_i.value) == 1
    assert int(dut.i2c_hsync_neg_cap_i.value) == 0
    assert int(dut.i2c_vsync_neg_cap_i.value) == 0
    assert int(dut.i2c_aspect_16_9_cap_i.value) == 1
    assert int(dut.i2c_avi_vic_cap_i.value) == 16
    assert int(dut.i2c_reinit_tog_i.value) != init_reinit_tog
