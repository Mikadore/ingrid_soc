"""Cocotb contract tests for ``ingrid_hdmi_ctrl`` (Avalon-MM CSRs & CDC)."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly

REG_ID = 0x00
REG_CAPS = 0x08
REG_GEOMETRY = 0x10
REG_CTRL = 0x18
REG_SCROLL_ROW = 0x20
REG_CURSOR_POS = 0x28
REG_CURSOR_SHAPE = 0x30
REG_BORDER_RGB = 0x38
REG_COMMIT = 0x40
REG_STATUS = 0x48
REG_FRAME_COUNT = 0x50
REG_IRQ_ENABLE = 0x58
REG_IRQ_PENDING = 0x60
REG_IRQ_CLEAR = 0x68
REG_PALETTE_BASE = 0x80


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
    assert await _read(dut, REG_CAPS) == 0x00000000000D0001
    assert await _read(dut, REG_GEOMETRY) == 0x00400100002D00A0
    # Reset CTRL = ENABLE(1) | AUTO_COMMIT(4) | TEST_PATTERN(8) = 0x0D.
    assert await _read(dut, REG_CTRL) == 0x0D
    assert await _read(dut, REG_SCROLL_ROW) == 0
    assert await _read(dut, REG_CURSOR_SHAPE) == 0x30F0E
    assert await _read(dut, REG_PALETTE_BASE + 0 * 8) == 0x000000
    assert await _read(dut, REG_PALETTE_BASE + 15 * 8) == 0xFFFFFF
    assert int(dut.irq_hdmi.value) == 0


@cocotb.test()
async def test_shadow_commit_cdc_palette_and_irqs(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await _reset(dut)

    # Acknowledge initial reset snapshot.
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
    old_reinit = int(dut.i2c_reinit_tog.value)
    await _write(dut, REG_COMMIT, 0x03)
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.i2c_reinit_tog.value) != old_reinit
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

    # Display state preserved, IRQs cleared.
    assert await _read(dut, REG_CTRL) == 0x25
    assert await _read(dut, REG_SCROLL_ROW) == 9
    assert await _read(dut, REG_IRQ_ENABLE) == 0
    assert await _read(dut, REG_IRQ_PENDING) == 0
    assert int(dut.irq_hdmi.value) == 0
