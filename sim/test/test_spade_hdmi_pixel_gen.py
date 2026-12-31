"""Cocotb contract tests for ``ingrid_hdmi_pixel_gen`` (test pattern + 8x16 font)."""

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
    # Stage 0 -> Stage 1 (cell_rdata) -> Stage 2 (font+palette) -> Stage 3 (vid_r/g/b).
    dut.x.value = x
    dut.y.value = y
    dut.de.value = de
    dut.hs.value = 0
    dut.vs.value = 0
    await RisingEdge(dut.clk)
    dut.cell_rdata.value = cell_word
    await RisingEdge(dut.clk)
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


async def _sample_cell_pixel(
    dut,
    col: int,
    row: int,
    gx: int,
    gy: int,
    cell_word: int,
) -> tuple[int, int]:
    """Drive one pixel in cell (col, row) at (gx, gy); return (pal_idx, rgb)."""
    # Stage 0: present (x, y) -> Stage 1: present cell_rdata -> Stage 2: font+palette -> Stage 3: vid_r/g/b.
    dut.x.value = col * 8 + gx
    dut.y.value = row * 16 + gy
    dut.de.value = 1
    dut.hs.value = 0
    dut.vs.value = 0
    await RisingEdge(dut.clk)
    dut.cell_rdata.value = cell_word
    await RisingEdge(dut.clk)
    await cocotb.triggers.Timer(1, unit="ns")
    pal_idx = int(dut.pal_idx.value)
    dut.pal_rgb.value = VGA_PALETTE[pal_idx]
    await RisingEdge(dut.clk)
    await ReadOnly()
    rgb = (int(dut.vid_r.value) << 16) | (int(dut.vid_g.value) << 8) | int(dut.vid_b.value)
    await RisingEdge(dut.clk)
    return pal_idx, rgb


@cocotb.test()
async def test_cell_ram_addressing_and_font_rendering(dut) -> None:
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
    dut.x.value = 10 * 8 + 3
    dut.y.value = 20 * 16 + 8
    dut.de.value = 1
    await ReadOnly()
    assert int(dut.cell_addr.value) == ((6 << 8) | 10)
    await RisingEdge(dut.clk)

    # 'A' = 0x386C_C6C6_FEC6_C600 (BG=1 Blue, FG=14 Yellow):
    #   font row 0 (gy=0,1): 0x38 (..###...) -> gx=3 is FG, gx=0 is BG
    #   font row 2 (gy=4,5): 0xC6 (##...##.) -> gx=0 is FG, gx=3 is BG (hollow center)
    #   font row 4 (gy=8,9): 0xFE (#######.) -> gx=3 is FG (crossbar), gx=7 is BG (spacing)
    #   font row 7 (gy=14,15): 0x00          -> all BG (clean underline cursor zone)
    cell_a = (1 << 12) | (14 << 8) | ord("A")
    samples = [
        (3, 0, 14),  # apex FG (gy=0)
        (3, 1, 14),  # apex FG doubled (gy=1)
        (0, 0, 1),   # top-left BG
        (0, 5, 14),  # left leg FG
        (3, 5, 1),   # hollow interior BG
        (3, 8, 14),  # crossbar FG
        (7, 8, 1),   # right 1 px spacing column BG
    ]
    for gx, gy, exp_idx in samples:
        idx, rgb = await _sample_cell_pixel(dut, 10, 20, gx, gy, cell_a)
        assert idx == exp_idx, f"'A' ({gx},{gy}): expected pal {exp_idx}, got {idx}"
        assert rgb == VGA_PALETTE[exp_idx]

    # Space and non-printable control chars render pure BG outside cursor scanlines.
    for ch in (0x20, 0x00, 0x1F, 0x7F):
        cell_blank = (1 << 12) | (14 << 8) | ch
        idx, rgb = await _sample_cell_pixel(dut, 10, 20, 3, 8, cell_blank)
        assert idx == 1 and rgb == VGA_PALETTE[1]

    # Cursor underline at gy=14 inverts BG -> FG=14 even on space.
    cell_sp = (1 << 12) | (14 << 8) | 0x20
    idx, rgb = await _sample_cell_pixel(dut, 10, 20, 0, 14, cell_sp)
    assert idx == 14 and rgb == VGA_PALETTE[14]

    # Blink attribute (blink_en=1, BG bit 3 set, frame_cnt_lo=0x20) hides glyph to BG & 7.
    dut.blink_en.value = 1
    dut.frame_cnt_lo.value = 0x20
    cell_blink_a = ((8 | 2) << 12) | (14 << 8) | ord("A")
    idx, rgb = await _sample_cell_pixel(dut, 10, 20, 3, 8, cell_blink_a)
    assert idx == 2 and rgb == VGA_PALETTE[2]
    # During visible phase (frame_cnt_lo=0x00), blinking glyph renders FG=14.
    dut.frame_cnt_lo.value = 0x00
    idx, rgb = await _sample_cell_pixel(dut, 10, 20, 3, 8, cell_blink_a)
    assert idx == 14 and rgb == VGA_PALETTE[14]
