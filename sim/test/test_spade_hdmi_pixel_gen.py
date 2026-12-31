"""Cocotb contract tests for ``ingrid_hdmi_pixel_gen`` (test pattern + cell hook)."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly

VGA_PALETTE = [
    0x000000, 0x0000AA, 0x00AA00, 0x00AAAA,
    0xAA0000, 0xAA00AA, 0xAA5500, 0xAAAAAA,
    0x555555, 0x5555FF, 0x55FF55, 0x55FFFF,
    0xFF5555, 0xFF55FF, 0xFFFF55, 0xFFFFFF,
]


async def _reset(dut) -> None:
    dut.rst.value = 1
    dut.x.value = 0
    dut.y.value = 0
    dut.de.value = 0
    dut.hs.value = 0
    dut.vs.value = 0
    dut.enable.value = 1
    dut.blank.value = 0
    dut.test_pattern.value = 1
    dut.blink_en.value = 0
    dut.scroll_row.value = 0
    dut.cursor_col.value = 0
    dut.cursor_row.value = 0
    dut.cursor_start.value = 14
    dut.cursor_end.value = 15
    dut.cursor_en.value = 0
    dut.cursor_blink.value = 0
    dut.border_rgb.value = 0
    dut.frame_cnt_lo.value = 0
    dut.cell_rdata.value = 0
    dut.pal_rgb.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _sample_pixel(dut, x: int, y: int, de: int = 1, cell_word: int = 0) -> int:
    # Stage 0 -> Stage 1 -> Stage 2 (2 rising edges from input to vid_r/g/b).
    dut.x.value = x
    dut.y.value = y
    dut.de.value = de
    dut.hs.value = 0
    dut.vs.value = 0
    await RisingEdge(dut.clk)
    dut.cell_rdata.value = cell_word
    await RisingEdge(dut.clk)
    await ReadOnly()
    rgb = (int(dut.vid_r.value) << 16) | (int(dut.vid_g.value) << 8) | int(dut.vid_b.value)
    await RisingEdge(dut.clk)
    return rgb


@cocotb.test()
async def test_color_bars_border_and_ramps(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut)
    dut.test_pattern.value = 1

    # White outer 2 px border.
    assert await _sample_pixel(dut, 0, 0) == 0xFFFFFF
    assert await _sample_pixel(dut, 1279, 719) == 0xFFFFFF

    # 8 SMPTE/RGB bars across y = 100.
    expected_bars = [
        (80, 0xFFFFFF),    # White
        (240, 0xFFFF00),   # Yellow
        (400, 0x00FFFF),   # Cyan
        (560, 0x00FF00),   # Green
        (720, 0xFF00FF),   # Magenta
        (880, 0xFF0000),   # Red
        (1040, 0x0000FF),  # Blue
        (1200, 0x000000),  # Black
    ]
    for px, rgb in expected_bars:
        got = await _sample_pixel(dut, px, 100)
        assert got == rgb, f"bar x={px}: expected {rgb:#08x}, got {got:#08x}"

    # Red ramp at y = 580, x = 128 + 100*4 = 528 -> R = 100.
    assert await _sample_pixel(dut, 528, 580) == (100 << 16)
    # Blanking forces RGB = 0.
    assert await _sample_pixel(dut, 80, 100, de=0) == 0x000000


@cocotb.test()
async def test_cell_ram_addressing_and_placeholder_rendering(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut)
    dut.test_pattern.value = 0
    dut.scroll_row.value = 50
    dut.cursor_en.value = 1
    dut.cursor_blink.value = 0
    dut.cursor_col.value = 10
    dut.cursor_row.value = 20
    dut.cursor_start.value = 14
    dut.cursor_end.value = 15

    # Check Stage 0 cell address wrap: row=20, scroll=50 -> (20+50)&63 = 6; col=10.
    dut.x.value = 10 * 8 + 3   # col=10, glyph_x=3 (inside inner box)
    dut.y.value = 20 * 16 + 5  # row=20, glyph_y=5 (inside inner box, not cursor)
    dut.de.value = 1
    await ReadOnly()
    assert int(dut.cell_addr.value) == ((6 << 8) | 10)

    # Cell = {BG=1 (Blue), FG=14 (Yellow), CHAR='A' (0x41)} -> inside inner box uses FG=14.
    await RisingEdge(dut.clk)
    dut.cell_rdata.value = (1 << 12) | (14 << 8) | ord("A")
    await cocotb.triggers.Timer(1, unit="ns")
    assert int(dut.pal_idx.value) == 14
    dut.pal_rgb.value = VGA_PALETTE[14]
    await RisingEdge(dut.clk)
    await ReadOnly()
    got = (int(dut.vid_r.value) << 16) | (int(dut.vid_g.value) << 8) | int(dut.vid_b.value)
    assert got == VGA_PALETTE[14]
    await RisingEdge(dut.clk)

    # Cursor underline at glyph_y = 14 inactivates inner box (inverts BG -> FG=14 even for space).
    dut.x.value = 10 * 8 + 0
    dut.y.value = 20 * 16 + 14
    dut.de.value = 1
    await RisingEdge(dut.clk)
    dut.cell_rdata.value = (1 << 12) | (14 << 8) | 0x20  # space
    await cocotb.triggers.Timer(1, unit="ns")
    assert int(dut.pal_idx.value) == 14
    dut.pal_rgb.value = VGA_PALETTE[14]
    await RisingEdge(dut.clk)
    await ReadOnly()
    got = (int(dut.vid_r.value) << 16) | (int(dut.vid_g.value) << 8) | int(dut.vid_b.value)
    assert got == VGA_PALETTE[14]
