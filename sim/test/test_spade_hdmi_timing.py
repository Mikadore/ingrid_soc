"""Cocotb contract tests for ``ingrid_hdmi_timing`` (programmable modes)."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly

MODE_720P60 = dict(
    h_active=1280, h_sync_start=1390, h_sync_end=1430, h_total=1650,
    v_active=720, v_sync_start=725, v_sync_end=730, v_total=750,
    hsync_neg=0, vsync_neg=0,
)
MODE_480P60 = dict(
    h_active=640, h_sync_start=656, h_sync_end=752, h_total=800,
    v_active=480, v_sync_start=490, v_sync_end=492, v_total=525,
    hsync_neg=1, vsync_neg=1,
)
MODE_1080P60 = dict(
    h_active=1920, h_sync_start=2008, h_sync_end=2052, h_total=2200,
    v_active=1080, v_sync_start=1084, v_sync_end=1089, v_total=1125,
    hsync_neg=0, vsync_neg=0,
)


def _apply_mode(dut, mode: dict[str, int]) -> None:
    dut.h_active.value = mode["h_active"]
    dut.h_sync_start.value = mode["h_sync_start"]
    dut.h_sync_end.value = mode["h_sync_end"]
    dut.h_total.value = mode["h_total"]
    dut.v_active.value = mode["v_active"]
    dut.v_sync_start.value = mode["v_sync_start"]
    dut.v_sync_end.value = mode["v_sync_end"]
    dut.v_total.value = mode["v_total"]
    dut.hsync_neg.value = mode["hsync_neg"]
    dut.vsync_neg.value = mode["vsync_neg"]


async def _reset(dut, mode: dict[str, int] = MODE_720P60) -> None:
    dut.rst.value = 1
    dut.enable.value = 0
    _apply_mode(dut, mode)
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_disabled_holds_zero(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut, MODE_480P60)
    for _ in range(10):
        await ReadOnly()
        assert int(dut.x.value) == 0
        assert int(dut.y.value) == 0
        assert int(dut.de.value) == 0
        assert int(dut.hs.value) == 0
        assert int(dut.vs.value) == 0
        assert int(dut.vblank.value) == 1
        await RisingEdge(dut.clk)


@cocotb.test()
async def test_720p60_horizontal_and_vertical_timing(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut, MODE_720P60)
    dut.enable.value = 1

    de_count = 0
    hs_count = 0
    frame_starts = 0
    for col in range(MODE_720P60["h_total"]):
        await ReadOnly()
        assert int(dut.x.value) == col
        assert int(dut.y.value) == 0
        assert int(dut.de.value) == (1 if col < 1280 else 0)
        assert int(dut.hs.value) == (1 if 1390 <= col < 1430 else 0)
        assert int(dut.vs.value) == 0
        assert int(dut.vblank.value) == 0
        assert int(dut.frame_start.value) == (1 if col == 0 else 0)
        assert int(dut.vsync_rise.value) == 0
        de_count += int(dut.de.value)
        hs_count += int(dut.hs.value)
        frame_starts += int(dut.frame_start.value)
        await RisingEdge(dut.clk)

    assert de_count == 1280
    assert hs_count == 40
    assert frame_starts == 1

    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 1


@cocotb.test()
async def test_480p60_negative_sync_polarity_full_frame(dut) -> None:
    """CEA-861 VIC 1 (640x480@60) uses active-low HSYNC and VSYNC."""
    cocotb.start_soon(Clock(dut.clk, 40, unit="ns").start())
    await _reset(dut, MODE_480P60)
    dut.enable.value = 1

    # Verify line 0 exact negative HSYNC pulse (0 during 656..751, 1 otherwise).
    hs_low_count = 0
    de_count = 0
    for col in range(MODE_480P60["h_total"]):
        await ReadOnly()
        assert int(dut.x.value) == col
        assert int(dut.y.value) == 0
        assert int(dut.de.value) == (1 if col < 640 else 0)
        exp_hs = 0 if 656 <= col < 752 else 1
        assert int(dut.hs.value) == exp_hs
        assert int(dut.vs.value) == 1  # inactive high for negative VSYNC
        if int(dut.hs.value) == 0:
            hs_low_count += 1
        de_count += int(dut.de.value)
        await RisingEdge(dut.clk)
    assert de_count == 640
    assert hs_low_count == 96

    # Walk remaining lines 1..524 and verify negative VSYNC & vsync_rise at row 490.
    vs_low_lines = 0
    vsync_rises = 0
    for row in range(1, MODE_480P60["v_total"]):
        await ReadOnly()
        assert int(dut.x.value) == 0
        assert int(dut.y.value) == row
        exp_vs = 0 if 490 <= row < 492 else 1
        assert int(dut.vs.value) == exp_vs
        if exp_vs == 0:
            vs_low_lines += 1
        if row == 490:
            assert int(dut.vsync_rise.value) == 1
            vsync_rises += 1
        else:
            assert int(dut.vsync_rise.value) == 0
        for _ in range(MODE_480P60["h_total"]):
            await RisingEdge(dut.clk)

    assert vs_low_lines == 2
    assert vsync_rises == 1
    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 0
    assert int(dut.frame_start.value) == 1


@cocotb.test()
async def test_1080p60_wide_counters_and_dynamic_shrink(dut) -> None:
    """Verify 12-bit H (2200) & 11-bit V (1125) counters plus clean shrink wrap."""
    cocotb.start_soon(Clock(dut.clk, 7, unit="ns").start())
    await _reset(dut, MODE_1080P60)
    dut.enable.value = 1

    # Walk one full 1080p60 line (2200 px) confirming 12-bit x > 2047.
    hs_count = 0
    de_count = 0
    for col in range(MODE_1080P60["h_total"]):
        await ReadOnly()
        assert int(dut.x.value) == col
        assert int(dut.de.value) == (1 if col < 1920 else 0)
        assert int(dut.hs.value) == (1 if 2008 <= col < 2052 else 0)
        de_count += int(dut.de.value)
        hs_count += int(dut.hs.value)
        await RisingEdge(dut.clk)
    assert de_count == 1920
    assert hs_count == 44
    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 1

    # Advance x to 1500, then dynamically shrink h_total to 800 -> must wrap immediately.
    for _ in range(1500):
        await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.x.value) == 1500
    await RisingEdge(dut.clk)
    _apply_mode(dut, MODE_480P60)
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 2


@cocotb.test()
async def test_720p60_full_frame_vsync_and_wrap(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut, MODE_720P60)
    dut.enable.value = 1

    vsync_rises = 0
    active_lines = 0
    vsync_lines = 0
    for row in range(MODE_720P60["v_total"]):
        await ReadOnly()
        assert int(dut.x.value) == 0
        assert int(dut.y.value) == row
        if row < 720:
            assert int(dut.de.value) == 1
            assert int(dut.vblank.value) == 0
            active_lines += 1
        else:
            assert int(dut.de.value) == 0
            assert int(dut.vblank.value) == 1
        if 725 <= row < 730:
            assert int(dut.vs.value) == 1
            vsync_lines += 1
        else:
            assert int(dut.vs.value) == 0
        if row == 725:
            assert int(dut.vsync_rise.value) == 1
            vsync_rises += 1
        else:
            assert int(dut.vsync_rise.value) == 0
        for _ in range(MODE_720P60["h_total"]):
            await RisingEdge(dut.clk)

    assert active_lines == 720
    assert vsync_lines == 5
    assert vsync_rises == 1
    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 0
    assert int(dut.frame_start.value) == 1
