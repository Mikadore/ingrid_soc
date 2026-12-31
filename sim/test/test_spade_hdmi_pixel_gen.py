"""Cocotb contract tests for ``ingrid_hdmi_pixel_gen`` (variable modes + M10K 8x16 font)."""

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

# Sample native 8x16 glyph for 'A' (16 distinct scanlines, not 2x-doubled 8x8).
GLYPH_A_8X16 = (
    0x00, 0x00, 0x10, 0x38, 0x6C, 0xC6, 0xC6, 0xFE,
    0xC6, 0xC6, 0xC6, 0xC6, 0x00, 0x00, 0x00, 0x00,
)


async def _reset(
    dut,
    *,
    h_active: int = 1280,
    v_active: int = 720,
    vis_cols: int = 160,
    vis_rows: int = 45,
) -> None:
    dut.rst.value = 1
    dut.x.value = 0
    dut.y.value = 0
    dut.de.value = 0
    dut.hs.value = 0
    dut.vs.value = 0
    dut.h_active.value = h_active
    dut.v_active.value = v_active
    dut.vis_cols.value = vis_cols
    dut.vis_rows.value = vis_rows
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
    dut.font_rdata.value = 0
    dut.pal_rgb.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _sample_pixel(
    dut,
    x: int,
    y: int,
    de: int = 1,
    cell_word: int = 0,
    font_byte: int = 0,
) -> int:
    # 5-stage pipeline:
    #   S0: x/y/de -> cell_addr
    #   S1: cell_rdata
    #   S2: cell_rdata_s2 -> font_addr
    #   S3: font_rdata
    #   S4: font_row_s4 + palette -> S5: vid_r/g/b
    dut.x.value = x
    dut.y.value = y
    dut.de.value = de
    dut.hs.value = 0
    dut.vs.value = 0
    await RisingEdge(dut.clk)
    dut.cell_rdata.value = cell_word
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.font_rdata.value = font_byte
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

    # White outer 2 px border at 720p60.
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
async def test_480p60_and_1080p60_adaptive_pattern_and_border_clamp(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 7, unit="ns").start())

    # 480p60 (640x480): 80 px bars and outer border at (639, 479).
    await _reset(dut, h_active=640, v_active=480, vis_cols=80, vis_rows=30)
    dut.test_pattern.value = 1
    assert await _sample_pixel(dut, 639, 479) == 0xFFFFFF
    assert await _sample_pixel(dut, 40, 100) == 0xFFFFFF   # bar 0
    assert await _sample_pixel(dut, 120, 100) == 0xFFFF00  # bar 1
    assert await _sample_pixel(dut, 520, 100) == 0x0000FF  # bar 6
    assert await _sample_pixel(dut, 600, 100) == 0x000000  # bar 7

    # 1080p60 (1920x1080, 240x64 text grid): test pattern + y>=1024 border clamping.
    await _reset(dut, h_active=1920, v_active=1080, vis_cols=240, vis_rows=64)
    dut.test_pattern.value = 1
    assert await _sample_pixel(dut, 1919, 1079) == 0xFFFFFF
    assert await _sample_pixel(dut, 120, 100) == 0xFFFFFF   # bar 0 (240 px wide)
    assert await _sample_pixel(dut, 360, 100) == 0xFFFF00   # bar 1
    assert await _sample_pixel(dut, 1560, 100) == 0x0000FF  # bar 6

    # Text mode in 1080p60: row 63 (y=1020) uses Cell RAM, row 64 (y=1024) must
    # render border_rgb instead of aliasing back to ring row 0!
    dut.test_pattern.value = 0
    dut.border_rgb.value = 0x123456
    dut.pal_rgb.value = 0xABCDEF
    assert await _sample_pixel(dut, 239 * 8, 63 * 16, cell_word=0x0F41) == 0xABCDEF
    assert await _sample_pixel(dut, 0, 64 * 16, cell_word=0x0F41) == 0x123456


async def _sample_cell_pixel(
    dut,
    col: int,
    row: int,
    gx: int,
    gy: int,
    cell_word: int,
    font_table: dict[int, tuple[int, ...]],
) -> tuple[int, int, int]:
    """Drive one pixel through the 5-stage pipeline; return (font_addr, pal_idx, rgb)."""
    dut.x.value = col * 8 + gx
    dut.y.value = row * 16 + gy
    dut.de.value = 1
    dut.hs.value = 0
    dut.vs.value = 0
    await RisingEdge(dut.clk)

    # Stage 1: Cell RAM returns `cell_rdata`.
    dut.cell_rdata.value = cell_word
    await RisingEdge(dut.clk)

    # Stage 2: DUT drives `font_addr = {ch, gy}` from registered `cell_rdata_s2`.
    await cocotb.triggers.Timer(1, unit="ns")
    faddr = int(dut.font_addr.value)
    ch = (faddr >> 4) & 0xFF
    fy = faddr & 0x0F
    row_byte = font_table.get(ch, (0,) * 16)[fy]
    await RisingEdge(dut.clk)

    # Stage 3: Font RAM returns `font_rdata`.
    dut.font_rdata.value = row_byte
    await RisingEdge(dut.clk)

    # Stage 4: DUT registers `font_row_s4` and drives `pal_idx` -> combinational `pal_rgb`.
    await cocotb.triggers.Timer(1, unit="ns")
    pal_idx = int(dut.pal_idx.value)
    dut.pal_rgb.value = VGA_PALETTE[pal_idx]
    await RisingEdge(dut.clk)

    # Stage 5: Registered `vid_r/g/b` outputs.
    await ReadOnly()
    rgb = (int(dut.vid_r.value) << 16) | (int(dut.vid_g.value) << 8) | int(dut.vid_b.value)
    await RisingEdge(dut.clk)
    return faddr, pal_idx, rgb


@cocotb.test()
async def test_cell_ram_and_font_ram_pipeline_rendering(dut) -> None:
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

    # Native 8x16 'A' + custom high-bit glyph 0xDB (checkerboard alternating rows).
    font_table = {
        ord("A"): GLYPH_A_8X16,
        0xDB: tuple(0xAA if (r & 1) == 0 else 0x55 for r in range(16)),
    }
    cell_a = (1 << 12) | (14 << 8) | ord("A")
    samples = [
        # (gx, gy, expected_pal_idx)
        (3, 2, 14),  # row 2 = 0x10 (...#....): apex FG at gx=3
        (2, 2, 1),   # row 2 = 0x10: gx=2 is BG
        (2, 3, 14),  # row 3 = 0x38 (..###...): gx=2 is FG (distinct from row 2!)
        (0, 5, 14),  # row 5 = 0xC6 (##...##.): left leg FG
        (3, 5, 1),   # row 5 = 0xC6: hollow interior BG
        (3, 7, 14),  # row 7 = 0xFE (#######.): crossbar FG
        (7, 7, 1),   # row 7 = 0xFE: right 1 px spacing BG
        (3, 13, 1),  # row 13 = 0x00: below baseline BG
    ]
    for gx, gy, exp_idx in samples:
        faddr, idx, rgb = await _sample_cell_pixel(dut, 10, 20, gx, gy, cell_a, font_table)
        assert faddr == ((ord("A") << 4) | gy), f"unexpected font_addr {faddr:#x}"
        assert idx == exp_idx, f"'A' ({gx},{gy}): expected pal {exp_idx}, got {idx}"
        assert rgb == VGA_PALETTE[exp_idx]

    # High-bit custom glyph (0xDB >= 0x80) renders full 8-bit scanline rows.
    cell_custom = (1 << 12) | (10 << 8) | 0xDB
    faddr, idx, _ = await _sample_cell_pixel(dut, 10, 20, 0, 0, cell_custom, font_table)
    assert faddr == ((0xDB << 4) | 0) and idx == 10
    faddr, idx, _ = await _sample_cell_pixel(dut, 10, 20, 0, 1, cell_custom, font_table)
    assert faddr == ((0xDB << 4) | 1) and idx == 1
    faddr, idx, _ = await _sample_cell_pixel(dut, 10, 20, 7, 1, cell_custom, font_table)
    assert faddr == ((0xDB << 4) | 1) and idx == 10

    # Space and unpopulated glyphs render pure BG outside cursor scanlines.
    for ch in (0x20, 0x00, 0x1F, 0x7F):
        cell_blank = (1 << 12) | (14 << 8) | ch
        faddr, idx, rgb = await _sample_cell_pixel(dut, 10, 20, 3, 7, cell_blank, font_table)
        assert faddr == ((ch << 4) | 7)
        assert idx == 1 and rgb == VGA_PALETTE[1]

    cell_sp = (1 << 12) | (14 << 8) | 0x20
    _, idx, rgb = await _sample_cell_pixel(dut, 10, 20, 0, 14, cell_sp, font_table)
    assert idx == 14 and rgb == VGA_PALETTE[14]

    dut.blink_en.value = 1
    dut.frame_cnt_lo.value = 0x20
    cell_blink_a = ((8 | 2) << 12) | (14 << 8) | ord("A")
    _, idx, rgb = await _sample_cell_pixel(dut, 10, 20, 3, 7, cell_blink_a, font_table)
    assert idx == 2 and rgb == VGA_PALETTE[2]
    dut.frame_cnt_lo.value = 0x00
    _, idx, rgb = await _sample_cell_pixel(dut, 10, 20, 3, 7, cell_blink_a, font_table)
    assert idx == 14 and rgb == VGA_PALETTE[14]
