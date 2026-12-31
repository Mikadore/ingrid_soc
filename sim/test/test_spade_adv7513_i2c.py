"""Cocotb behavioral I2C slave test for ``ingrid_adv7513_i2c``."""

from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly


class Adv7513SlaveModel:
    """Minimal behavioral open-drain I2C slave for ADV7513 (7-bit 0x39)."""

    def __init__(self, dut, *, nack_all: bool = False) -> None:
        self.dut = dut
        self.nack_all = nack_all
        self.regs: dict[int, int] = {0x42: 0x00}
        self.writes: list[tuple[int, int]] = []
        self.reads: list[int] = []
        self._sda_pull_low = False

    async def run(self) -> None:
        prev_scl = 1
        prev_sda = 1
        state = "IDLE"
        bit_cnt = 0
        shift = 0
        cur_reg = 0
        is_read = False
        byte_idx = 0
        tx_byte = 0

        while True:
            await RisingEdge(self.dut.clk)
            await ReadOnly()
            scl = 0 if int(self.dut.scl_drive_low.value) else 1
            master_sda = 0 if int(self.dut.sda_drive_low.value) else 1
            sda = 0 if (master_sda == 0 or self._sda_pull_low) else 1

            # START / Repeated START: SDA falling while SCL high.
            if prev_scl == 1 and scl == 1 and prev_sda == 1 and sda == 0:
                state = "ADDR"
                bit_cnt = 0
                shift = 0
                self._sda_pull_low = False
            # STOP: SDA rising while SCL high.
            elif prev_scl == 1 and scl == 1 and prev_sda == 0 and sda == 1:
                state = "IDLE"
                self._sda_pull_low = False
            # Rising edge of SCL: sample incoming bits from master.
            elif prev_scl == 0 and scl == 1:
                if state in ("ADDR", "WRITE_DATA"):
                    shift = ((shift << 1) | master_sda) & 0xFF
                    bit_cnt += 1
                elif state == "READ_ACK":
                    state = "IDLE"
            # Falling edge of SCL: drive ACK or next read data bit.
            elif prev_scl == 1 and scl == 0:
                if state == "ADDR" and bit_cnt == 8:
                    dev_addr = shift >> 1
                    is_read = bool(shift & 1)
                    if dev_addr == 0x39 and not self.nack_all:
                        self._sda_pull_low = True
                        state = "ACK_ADDR"
                    else:
                        self._sda_pull_low = False
                        state = "IDLE"
                elif state == "ACK_ADDR":
                    self._sda_pull_low = False
                    bit_cnt = 0
                    shift = 0
                    if is_read:
                        tx_byte = self.regs.get(cur_reg, 0x00)
                        self.reads.append(cur_reg)
                        self._sda_pull_low = ((tx_byte & 0x80) == 0)
                        state = "READ_DATA"
                    else:
                        byte_idx = 0
                        state = "WRITE_DATA"
                elif state == "WRITE_DATA" and bit_cnt == 8:
                    if byte_idx == 0:
                        cur_reg = shift
                    else:
                        self.regs[cur_reg] = shift
                        self.writes.append((cur_reg, shift))
                    self._sda_pull_low = not self.nack_all
                    state = "ACK_WRITE"
                elif state == "ACK_WRITE":
                    self._sda_pull_low = False
                    byte_idx += 1
                    bit_cnt = 0
                    shift = 0
                    state = "WRITE_DATA"
                elif state == "READ_DATA":
                    bit_cnt += 1
                    if bit_cnt < 8:
                        self._sda_pull_low = (((tx_byte << bit_cnt) & 0x80) == 0)
                    else:
                        self._sda_pull_low = False
                        state = "READ_ACK"

            prev_scl = scl
            prev_sda = sda
            await cocotb.triggers.Timer(1, unit="ns")
            self.dut.sda_in.value = 0 if self._sda_pull_low else 1


@cocotb.test()
async def test_autonomous_init_and_hotplug_reinit(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    slave = Adv7513SlaveModel(dut)
    cocotb.start_soon(slave.run())

    dut.rst.value = 1
    dut.quarter_cycles.value = 2
    dut.boot_wait_cycles.value = 8
    dut.poll_wait_cycles.value = 20
    dut.hdmi_mode.value = 0  # DVI default
    dut.hsync_neg.value = 0
    dut.vsync_neg.value = 0
    dut.aspect_16_9.value = 1
    dut.avi_vic.value = 4    # 720p60 VIC 4
    dut.reinit_req_tog.value = 0
    dut.hdmi_tx_int_n.value = 1
    dut.sda_in.value = 1
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0

    # Wait for initial 21-register DVI 720p60 init pass to complete.
    for _ in range(10000):
        await RisingEdge(dut.clk)
        if int(dut.i2c_done.value) == 1:
            break
    assert int(dut.i2c_done.value) == 1
    assert int(dut.i2c_nack_err.value) == 0
    assert int(dut.init_count.value) == 1
    assert len(slave.writes) == 21
    assert slave.writes[0] == (0xD6, 0xC0)   # Soft HPD override
    assert slave.writes[1] == (0x41, 0x10)   # Power up
    assert slave.regs[0x98] == 0x03          # Fixed reg
    assert slave.regs[0x17] == 0x02          # 16:9, +HS/+VS
    assert slave.regs[0x56] == 0x28          # AVI 16:9
    assert slave.regs[0x3C] == 0x04          # VIC 4 (720p60)
    assert slave.regs[0xAF] == 0x04          # DVI mode

    # Assert HPD bit in reg 0x42 and confirm poll detects it and triggers re-init.
    slave.regs[0x42] = 0x60  # HPD + Monitor Sense
    for _ in range(12000):
        await RisingEdge(dut.clk)
        if int(dut.init_count.value) == 2:
            break
    assert int(dut.hpd_detected.value) == 1
    assert int(dut.init_count.value) == 2

    # Switch to HDMI 480p60 (-HS/-VS, 4:3, VIC 1) and trigger software reinit toggle.
    dut.hdmi_mode.value = 1
    dut.hsync_neg.value = 1
    dut.vsync_neg.value = 1
    dut.aspect_16_9.value = 0
    dut.avi_vic.value = 1
    dut.reinit_req_tog.value = 1
    for _ in range(12000):
        await RisingEdge(dut.clk)
        if int(dut.init_count.value) == 3:
            break
    assert int(dut.init_count.value) == 3
    assert slave.regs[0x17] == 0x60          # 4:3, -HS/-VS
    assert slave.regs[0x56] == 0x18          # AVI 4:3
    assert slave.regs[0x3C] == 0x01          # VIC 1 (480p60)
    assert slave.regs[0xAF] == 0x06          # HDMI mode

    # Switch to HDMI 1080p60 (+HS/+VS, 16:9, VIC 16) and reinit.
    dut.hsync_neg.value = 0
    dut.vsync_neg.value = 0
    dut.aspect_16_9.value = 1
    dut.avi_vic.value = 16
    dut.reinit_req_tog.value = 0
    for _ in range(12000):
        await RisingEdge(dut.clk)
        if int(dut.init_count.value) == 4:
            break
    assert int(dut.init_count.value) == 4
    assert slave.regs[0x17] == 0x02          # 16:9, +HS/+VS
    assert slave.regs[0x56] == 0x28          # AVI 16:9
    assert slave.regs[0x3C] == 0x10          # VIC 16 (1080p60)
    assert slave.regs[0xAF] == 0x06          # HDMI mode


@cocotb.test()
async def test_mid_pass_reinit_triggers_fresh_pass(dut) -> None:
    """Toggling reinit_req_tog mid-pass (after reg 0xAF) must trigger a full re-init."""
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    slave = Adv7513SlaveModel(dut)
    cocotb.start_soon(slave.run())

    dut.rst.value = 1
    dut.quarter_cycles.value = 2
    dut.boot_wait_cycles.value = 4
    dut.poll_wait_cycles.value = 1000
    dut.hdmi_mode.value = 0  # Start in DVI mode
    dut.hsync_neg.value = 0
    dut.vsync_neg.value = 0
    dut.aspect_16_9.value = 1
    dut.avi_vic.value = 4
    dut.reinit_req_tog.value = 0
    dut.hdmi_tx_int_n.value = 1
    dut.sda_in.value = 1
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0

    for _ in range(10000):
        await RisingEdge(dut.clk)
        if len(slave.writes) == 19:
            break
    assert len(slave.writes) == 19
    assert slave.regs[0xAF] == 0x04

    dut.hdmi_mode.value = 1
    dut.reinit_req_tog.value = 1

    for _ in range(12000):
        await RisingEdge(dut.clk)
        if int(dut.init_count.value) == 2:
            break
    assert int(dut.init_count.value) == 2
    assert slave.regs[0xAF] == 0x06


@cocotb.test()
async def test_nack_error_reported(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    dut.rst.value = 1
    dut.quarter_cycles.value = 2
    dut.boot_wait_cycles.value = 4
    dut.poll_wait_cycles.value = 50
    dut.hdmi_mode.value = 0
    dut.hsync_neg.value = 0
    dut.vsync_neg.value = 0
    dut.aspect_16_9.value = 1
    dut.avi_vic.value = 4
    dut.reinit_req_tog.value = 0
    dut.hdmi_tx_int_n.value = 1
    dut.sda_in.value = 1
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0

    for _ in range(2000):
        await RisingEdge(dut.clk)
        if int(dut.i2c_nack_err.value) == 1:
            break
    assert int(dut.i2c_nack_err.value) == 1
