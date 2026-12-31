"""Cocotb contract tests for ``ingrid_hdmi_timing`` (CEA-861 720p60)."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly

H_ACTIVE = 1280
H_SYNC_START = 1390
H_SYNC_END = 1430
H_TOTAL = 1650

V_ACTIVE = 720
V_SYNC_START = 725
V_SYNC_END = 730
V_TOTAL = 750


async def _reset(dut) -> None:
    dut.rst.value = 1
    dut.enable.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_disabled_holds_zero(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut)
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
    await _reset(dut)
    dut.enable.value = 1

    # Walk one complete horizontal line (line 0) and verify exact transitions.
    de_count = 0
    hs_count = 0
    frame_starts = 0
    for col in range(H_TOTAL):
        await ReadOnly()
        x = int(dut.x.value)
        y = int(dut.y.value)
        assert x == col, f"expected x={col}, got {x}"
        assert y == 0, f"expected y=0, got {y}"
        assert int(dut.de.value) == (1 if col < H_ACTIVE else 0)
        assert int(dut.hs.value) == (1 if H_SYNC_START <= col < H_SYNC_END else 0)
        assert int(dut.vs.value) == 0
        assert int(dut.vblank.value) == 0
        assert int(dut.frame_start.value) == (1 if col == 0 else 0)
        assert int(dut.vsync_rise.value) == 0
        de_count += int(dut.de.value)
        hs_count += int(dut.hs.value)
        frame_starts += int(dut.frame_start.value)
        await RisingEdge(dut.clk)

    assert de_count == H_ACTIVE
    assert hs_count == (H_SYNC_END - H_SYNC_START)
    assert frame_starts == 1

    # Confirm line 1 starts at (0, 1).
    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 1


@cocotb.test()
async def test_720p60_full_frame_vsync_and_wrap(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 13, unit="ns").start())
    await _reset(dut)
    dut.enable.value = 1

    # Step through one full frame (1650 * 750 = 1,237,500 clocks) quickly by
    # checking key row boundaries every line.
    vsync_rises = 0
    active_lines = 0
    vsync_lines = 0
    for row in range(V_TOTAL):
        await ReadOnly()
        assert int(dut.x.value) == 0
        assert int(dut.y.value) == row
        if row < V_ACTIVE:
            assert int(dut.de.value) == 1
            assert int(dut.vblank.value) == 0
            active_lines += 1
        else:
            assert int(dut.de.value) == 0
            assert int(dut.vblank.value) == 1
        if V_SYNC_START <= row < V_SYNC_END:
            assert int(dut.vs.value) == 1
            vsync_lines += 1
        else:
            assert int(dut.vs.value) == 0
        if row == V_SYNC_START:
            assert int(dut.vsync_rise.value) == 1
            vsync_rises += 1
        else:
            assert int(dut.vsync_rise.value) == 0
        for _ in range(H_TOTAL):
            await RisingEdge(dut.clk)

    assert active_lines == V_ACTIVE
    assert vsync_lines == (V_SYNC_END - V_SYNC_START)
    assert vsync_rises == 1
    await ReadOnly()
    assert int(dut.x.value) == 0
    assert int(dut.y.value) == 0
    assert int(dut.frame_start.value) == 1
