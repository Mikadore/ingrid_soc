"""Cocotb contract tests for ``ingrid_hdmi_ctrl`` (Avalon-MM CSRs, modes & CDC)."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly

REG_ID = 0x000
REG_CAPS = 0x008
REG_GEOMETRY = 0x010
REG_CTRL = 0x018
REG_SCROLL_ROW = 0x020
REG_CURSOR_POS = 0x028
REG_CURSOR_SHAPE = 0x030
REG_BORDER_RGB = 0x038
REG_COMMIT = 0x040
REG_STATUS = 0x048
REG_FRAME_COUNT = 0x050
REG_IRQ_ENABLE = 0x058
REG_IRQ_PENDING = 0x060
REG_IRQ_CLEAR = 0x068
REG_PALETTE_BASE = 0x080
REG_MODE_TIMING_H = 0x100
REG_MODE_TIMING_V = 0x108
REG_MODE_CONFIG = 0x110
REG_MODE_PRESET = 0x118


async def _reset(dut) -> None:
    dut.hard_rst.value = 1
    dut.soft_rst.value = 0
    dut.s_address.value = 0
    dut.s_read.value = 0
    dut.s_write.value = 0
    dut.s_writedata.value = 0
    dut.s_byteenable.value = 0xFF
    dut.vblank_sync.value = 1
    dut.vsync_pulse.value = 0
    dut.cfg_ack_tog_sync.value = 0
    dut.i2c_cfg_ack_tog_sync.value = 0
    dut.i2c_done_sync.value = 0
    dut.hpd_detected_sync.value = 0
    dut.i2c_nack_sync.value = 0
    dut.pll_locked_sync.value = 1
    dut.i2c_init_count_sync.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.hard_rst.value = 0
    await RisingEdge(dut.clk)


async def _read(dut, offset: int) -> int:
    dut.s_address.value = offset
    dut.s_read.value = 1
    dut.s_write.value = 0
    dut.s_byteenable.value = 0xFF
    await ReadOnly()
    assert int(dut.s_waitrequest.value) == 0
    assert int(dut.s_readdatavalid.value) == 1
    val = int(dut.s_readdata.value)
    await RisingEdge(dut.clk)
    dut.s_read.value = 0
    return val


async def _write(dut, offset: int, data: int, be: int = 0xFF) -> None:
    dut.s_address.value = offset
    dut.s_read.value = 0
    dut.s_write.value = 1
    dut.s_writedata.value = data
    dut.s_byteenable.value = be
    await ReadOnly()
    assert int(dut.s_waitrequest.value) == 0
    await RisingEdge(dut.clk)
    dut.s_write.value = 0


@cocotb.test()
async def test_reset_defaults_and_id_geometry(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await _reset(dut)

    assert await _read(dut, REG_ID) == 0x494E475248444D49
    # v1 | CELL_RAM(16) | I2C_FSM(18) | PALETTE_RW(19) | FONT_RAM(20) | VAR_MODES(21) | PLL_RECONFIG(22)
    assert await _read(dut, REG_CAPS) == 0x00000000007D0001
    assert await _read(dut, REG_GEOMETRY) == 0x00400100002D00A0
    # Reset CTRL = ENABLE(1) | AUTO_COMMIT(4) | TEST_PATTERN(8) = 0x0D.
    assert await _read(dut, REG_CTRL) == 0x0D
    assert await _read(dut, REG_SCROLL_ROW) == 0
    assert await _read(dut, REG_CURSOR_SHAPE) == 0x30F0E
    assert await _read(dut, REG_PALETTE_BASE + 0 * 8) == 0x000000
    assert await _read(dut, REG_PALETTE_BASE + 15 * 8) == 0xFFFFFF
    assert await _read(dut, REG_MODE_TIMING_H) == 0x06720596056E0500
    assert await _read(dut, REG_MODE_TIMING_V) == 0x02EE02DA02D502D0
    assert await _read(dut, REG_MODE_CONFIG) == 0x00404
    assert await _read(dut, REG_MODE_PRESET) == 0
    assert int(dut.irq_hdmi.value) == 0


@cocotb.test()
async def test_mode_presets_custom_timing_and_pll_relock_recommit(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await _reset(dut)

    # Acknowledge boot snapshot.
    await RisingEdge(dut.clk)
    await ReadOnly()
    req_tog = int(dut.cfg_req_tog.value)
    assert req_tog == 1
    await RisingEdge(dut.clk)
    dut.cfg_ack_tog_sync.value = req_tog
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)

    # Test all 5 presets: (id, timing_h, timing_v, cfg, cols, rows, hs_neg, vs_neg, ar169, vic)
    presets = [
        (1, 0x032002F002900280, 0x020D01EC01EA01E0, 0x10103, 80, 30, 1, 1, 0, 1),
        (2, 0x042003C803480320, 0x0274025D02590258, 0x20000, 100, 37, 0, 0, 0, 0),
        (3, 0x054004A004180400, 0x0326030903030300, 0x30003, 128, 48, 1, 1, 0, 0),
        (4, 0x0898080407D80780, 0x04650441043C0438, 0x41004, 240, 64, 0, 0, 1, 16),
        (0, 0x06720596056E0500, 0x02EE02DA02D502D0, 0x00404, 160, 45, 0, 0, 1, 4),
    ]
    for pid, th, tv, cfg, cols, rows, hneg, vneg, ar169, vic in presets:
        old_i2c_tog = int(dut.i2c_cfg_req_tog.value)
        await _write(dut, REG_MODE_PRESET, pid)
        assert await _read(dut, REG_MODE_PRESET) == pid
        assert await _read(dut, REG_MODE_TIMING_H) == th
        assert await _read(dut, REG_MODE_TIMING_V) == tv
        assert await _read(dut, REG_MODE_CONFIG) == cfg
        exp_geom = (64 << 48) | (256 << 32) | (rows << 16) | cols
        assert await _read(dut, REG_GEOMETRY) == exp_geom
        await ReadOnly()
        assert int(dut.i2c_cfg_req_tog.value) != old_i2c_tog
        assert int(dut.i2c_do_reinit_out.value) == 0
        assert int(dut.i2c_hsync_neg_out.value) == hneg
        assert int(dut.i2c_vsync_neg_out.value) == vneg
        assert int(dut.i2c_aspect_16_9_out.value) == ar169
        assert int(dut.i2c_avi_vic_out.value) == vic
        assert int(dut.snap_timing_h.value) == th
        assert int(dut.snap_timing_v.value) == tv
        assert int(dut.snap_mode_cfg.value) == (cfg & 0x7F07)
        req_tog = int(dut.cfg_req_tog.value)
        i2c_tog = int(dut.i2c_cfg_req_tog.value)
        await RisingEdge(dut.clk)
        dut.cfg_ack_tog_sync.value = req_tog
        dut.i2c_cfg_ack_tog_sync.value = i2c_tog
        await RisingEdge(dut.clk)

    # Out-of-range preset (>4) must be ignored.
    await _write(dut, REG_MODE_PRESET, 6)
    assert await _read(dut, REG_MODE_PRESET) == 0

    # Custom timing write sets PRESET_ID=7 and updates dynamic GEOMETRY (capped at 256x64).
    custom_h = (2600 << 48) | (2400 << 32) | (2300 << 16) | 2200
    custom_v = (1250 << 48) | (1210 << 32) | (1205 << 16) | 1200
    await _write(dut, REG_MODE_TIMING_H, custom_h)
    await _write(dut, REG_MODE_TIMING_V, custom_v)
    await _write(dut, REG_MODE_CONFIG, (31 << 8) | 0x05)  # HSYNC_NEG=1, ASPECT_16_9=1, VIC=31
    assert await _read(dut, REG_MODE_PRESET) == 7
    assert await _read(dut, REG_MODE_TIMING_H) == custom_h
    assert await _read(dut, REG_MODE_TIMING_V) == custom_v
    assert await _read(dut, REG_MODE_CONFIG) == ((7 << 16) | (31 << 8) | 0x05)
    # 2200/8 = 275 -> capped to 256; 1200/16 = 75 -> capped to 64.
    assert await _read(dut, REG_GEOMETRY) == ((64 << 48) | (256 << 32) | (64 << 16) | 256)

    # Disable AUTO_COMMIT and acknowledge any in-flight/queued commits.
    await _write(dut, REG_CTRL, 0x01)
    for _ in range(4):
        await RisingEdge(dut.clk)
        await ReadOnly()
        req_tog = int(dut.cfg_req_tog.value)
        await RisingEdge(dut.clk)
        dut.cfg_ack_tog_sync.value = req_tog
        await RisingEdge(dut.clk)
        if (await _read(dut, REG_STATUS) & 0x02) == 0:
            break
    assert (await _read(dut, REG_STATUS) & 0x02) == 0

    # Simulate dynamic PLL reconfiguration: pll_locked_sync drops 1 -> 0 -> 1.
    # Even with AUTO_COMMIT=0, PLL relock must auto-rearm a fresh shadow CDC commit.
    dut.pll_locked_sync.value = 0
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.pll_locked_sync.value = 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.cfg_req_tog.value) != req_tog, "expected PLL relock to trigger shadow recommit"
    assert int(dut.snap_timing_h.value) == custom_h
    assert int(dut.snap_timing_v.value) == custom_v


@cocotb.test()
async def test_shadow_commit_cdc_palette_and_irqs(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await _reset(dut)

    await RisingEdge(dut.clk)
    await ReadOnly()
    req_tog = int(dut.cfg_req_tog.value)
    assert req_tog == 1
    await RisingEdge(dut.clk)
    dut.cfg_ack_tog_sync.value = req_tog
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)

    # Disable AUTO_COMMIT and TEST_PATTERN; update scroll, cursor, palette.
    await _write(dut, REG_CTRL, 0x01)  # ENABLE=1, AUTO_COMMIT=0, TEST_PATTERN=0
    await RisingEdge(dut.clk)
    await ReadOnly()
    i2c_tog = int(dut.i2c_cfg_req_tog.value)
    await RisingEdge(dut.clk)
    dut.i2c_cfg_ack_tog_sync.value = i2c_tog
    await RisingEdge(dut.clk)
    await _write(dut, REG_SCROLL_ROW, 17)
    await _write(dut, REG_CURSOR_POS, (12 << 8) | 34)
    await _write(dut, REG_BORDER_RGB, 0x112233)
    await _write(dut, REG_PALETTE_BASE + 4 * 8, 0xDEADBE)
    await RisingEdge(dut.clk)

    # Without explicit COMMIT, snapshot must not have launched yet.
    assert int(dut.cfg_req_tog.value) == req_tog
    assert (await _read(dut, REG_STATUS) & 0x02) == 0

    # Enable all 3 IRQs and trigger explicit COMMIT + I2C_REINIT.
    await _write(dut, REG_IRQ_ENABLE, 0x07)
    await _write(dut, REG_IRQ_CLEAR, 0x07)
    old_i2c_tog = int(dut.i2c_cfg_req_tog.value)
    await _write(dut, REG_COMMIT, 0x03)
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.i2c_cfg_req_tog.value) != old_i2c_tog
    assert int(dut.i2c_do_reinit_out.value) == 1
    new_req = int(dut.cfg_req_tog.value)
    assert new_req != req_tog
    assert int(dut.snap_ctrl.value) == 0x01
    assert int(dut.snap_scroll_row.value) == 17
    assert int(dut.snap_cursor_pos.value) == ((12 << 8) | 34)
    assert int(dut.snap_border_rgb.value) == 0x112233
    pal_flat = int(dut.snap_palette_flat.value)
    assert ((pal_flat >> (4 * 24)) & 0xFFFFFF) == 0xDEADBE

    # Complete handshake + pulse VSYNC.
    await RisingEdge(dut.clk)
    dut.cfg_ack_tog_sync.value = new_req
    dut.vsync_pulse.value = 1
    dut.hpd_detected_sync.value = 1
    await RisingEdge(dut.clk)
    dut.vsync_pulse.value = 0
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.irq_hdmi.value) == 1
    await RisingEdge(dut.clk)

    assert await _read(dut, REG_FRAME_COUNT) == 1
    assert await _read(dut, REG_IRQ_PENDING) == 0x07
    await _write(dut, REG_IRQ_CLEAR, 0x07)
    assert await _read(dut, REG_IRQ_PENDING) == 0
    assert int(dut.irq_hdmi.value) == 0


@cocotb.test()
async def test_soft_reset_preserves_display_and_clears_irqs(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await _reset(dut)

    await _write(dut, REG_CTRL, 0x25)  # ENABLE=1, AUTO_COMMIT=1, HDMI_MODE=1
    await _write(dut, REG_SCROLL_ROW, 9)
    await _write(dut, REG_MODE_PRESET, 4)  # 1080p60
    await _write(dut, REG_IRQ_ENABLE, 0x01)
    dut.vsync_pulse.value = 1
    await RisingEdge(dut.clk)
    dut.vsync_pulse.value = 0
    await RisingEdge(dut.clk)
    assert int(dut.irq_hdmi.value) == 1

    # Pulse warm soft_rst.
    dut.soft_rst.value = 1
    await ReadOnly()
    assert int(dut.s_waitrequest.value) == 1
    assert int(dut.irq_hdmi.value) == 0
    await RisingEdge(dut.clk)
    dut.soft_rst.value = 0
    await RisingEdge(dut.clk)

    # Display + mode state preserved, IRQs cleared.
    assert await _read(dut, REG_CTRL) == 0x25
    assert await _read(dut, REG_SCROLL_ROW) == 9
    assert await _read(dut, REG_MODE_PRESET) == 4
    assert await _read(dut, REG_MODE_TIMING_H) == 0x0898080407D80780
    assert await _read(dut, REG_IRQ_ENABLE) == 0
    assert await _read(dut, REG_IRQ_PENDING) == 0
    assert int(dut.irq_hdmi.value) == 0


@cocotb.test()
async def test_i2c_mode_snapshot_freezes_in_flight_and_rearms(dut) -> None:
    """Verify frozen 12-bit I2C CDC snapshot never mutates while in-flight."""
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await _reset(dut)

    # Write preset 1 (480p60: VIC=1, -H/-V, 4:3, DVI) and let handshake launch.
    await _write(dut, REG_MODE_PRESET, 1)
    await RisingEdge(dut.clk)
    await ReadOnly()
    tog1 = int(dut.i2c_cfg_req_tog.value)
    assert tog1 == 1
    assert int(dut.hdmi_mode_out.value) == 0
    assert int(dut.i2c_hsync_neg_out.value) == 1
    assert int(dut.i2c_vsync_neg_out.value) == 1
    assert int(dut.i2c_aspect_16_9_out.value) == 0
    assert int(dut.i2c_avi_vic_out.value) == 1
    assert int(dut.i2c_do_reinit_out.value) == 0

    # While handshake #1 is unacknowledged, overwrite MODE_PRESET -> 4 (1080p60),
    # set CTRL.HDMI_MODE=1, and request COMMIT.I2C_REINIT. Frozen outputs MUST
    # stay at 480p60/DVI/do_reinit=0 until ack arrives!
    await RisingEdge(dut.clk)
    await _write(dut, REG_MODE_PRESET, 4)
    await _write(dut, REG_CTRL, 0x2D)  # HDMI_MODE=1
    await _write(dut, REG_COMMIT, 0x02)  # I2C_REINIT
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.i2c_cfg_req_tog.value) == tog1
    assert int(dut.hdmi_mode_out.value) == 0
    assert int(dut.i2c_hsync_neg_out.value) == 1
    assert int(dut.i2c_vsync_neg_out.value) == 1
    assert int(dut.i2c_aspect_16_9_out.value) == 0
    assert int(dut.i2c_avi_vic_out.value) == 1
    assert int(dut.i2c_do_reinit_out.value) == 0

    # Acknowledge handshake #1 -> handshake #2 immediately launches atomically
    # with 1080p60 (VIC=16, +H/+V, 16:9), HDMI_MODE=1, and do_reinit=1.
    await RisingEdge(dut.clk)
    dut.i2c_cfg_ack_tog_sync.value = tog1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.i2c_cfg_req_tog.value) != tog1
    assert int(dut.hdmi_mode_out.value) == 1
    assert int(dut.i2c_hsync_neg_out.value) == 0
    assert int(dut.i2c_vsync_neg_out.value) == 0
    assert int(dut.i2c_aspect_16_9_out.value) == 1
    assert int(dut.i2c_avi_vic_out.value) == 16
    assert int(dut.i2c_do_reinit_out.value) == 1
