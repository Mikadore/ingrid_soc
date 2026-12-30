"""Unit tests for the HPS-facing Ingrid bring-up & warm-restart controller.

The DUT is the real ``ingrid_bringup`` module on its 50 MHz ``clk_0`` clock.
Register offsets, bit positions, field shifts/masks, enum encodings, and
default timeout values are loaded directly from ``build.py`` via
``pybuild.config.project.load_project`` (the same source of truth used to
generate ``ingrid_bringup_map_pkg.sv``).

Covered contract:
  - reset values across all 9 registers + unmapped offsets (64-byte span);
  - backward-compatible sticky W1S ``CONTROL.CORE_RELEASE`` in ``S_IDLE``;
  - coherent cross-clock halt snapshot capture and warm-restart clearing;
  - synchronized ``CORE_RELEASED`` / ``CORE_HELD`` status;
  - full 6-step cross-clock restart handshake (``AUTO_RESUME=0`` and ``1``)
    with independent-phase mock core wrapper, verifying ``mbox_soft_rst``
    timing, ``DONE`` close gating, and monotonic ``RESTART_EPOCH``;
  - overlapping ``RESTART_REQ`` / ``CORE_RELEASE`` / ``RESTART_TIMEOUT``
    handling while busy or faulted (``ERR_OVERLAP`` + W1C);
  - watchdog ``RESTART_TIMEOUT == 0`` (infinite wait) and ``> 0`` expiry
    (``S_TIMEOUT`` -> ``S_TIMEOUT_PARKED`` -> W1C -> ``S_PARKED_READY`` ->
    retry ``RESTART_REQ`` recovery);
  - 60 back-to-back randomized restarts with varied async latencies,
    overlapping probes, and continuous protocol invariant monitoring.
"""

import os
import random
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from pybuild.config.project import load_project

_ROOT = Path(os.environ.get("INGRID_ROOT", Path(__file__).resolve().parents[2]))
_PM = load_project(_ROOT).platform_map

REG = {r.name: r.offset for r in _PM.bringup_regs}
DEFAULT_TIMEOUT_CYCLES = _PM.bringup_default_timeout_cycles

# Bit masks by register and field name.
def _bit(reg_name: str, bit_name: str) -> int:
    for bf in _PM.bringup_bitfields:
        if bf.register == reg_name and bf.name == bit_name:
            return 1 << bf.bit
    raise KeyError((reg_name, bit_name))


def _field(reg_name: str, field_name: str) -> tuple[int, int]:
    for f in _PM.bringup_fields:
        if f.register == reg_name and f.name == field_name:
            return (f.shift, f.mask)
    raise KeyError((reg_name, field_name))


def _enum_map(group: str) -> dict[str, int]:
    return {e.name: e.value for e in _PM.bringup_enums if e.group == group}


CTRL_CORE_RELEASE = _bit("CONTROL", "CORE_RELEASE")

ST_HALTED = _bit("STATUS", "HALTED")
ST_CORE_RELEASED = _bit("STATUS", "CORE_RELEASED")
ST_RESTART_CAPABLE = _bit("STATUS", "RESTART_CAPABLE")
ST_RESTART_BUSY = _bit("STATUS", "RESTART_BUSY")
ST_RESTART_DONE = _bit("STATUS", "RESTART_DONE")
ST_RESTART_ERR_TIMEOUT = _bit("STATUS", "RESTART_ERR_TIMEOUT")
ST_RESTART_ERR_OVERLAP = _bit("STATUS", "RESTART_ERR_OVERLAP")
ST_RESTART_STALL_ACTIVE = _bit("STATUS", "RESTART_STALL_ACTIVE")
ST_CORE_HELD = _bit("STATUS", "CORE_HELD")
ST_FSM_SHIFT, ST_FSM_MASK = _field("STATUS", "FSM_STATE")
ST_STAGE_SHIFT, ST_STAGE_MASK = _field("STATUS", "DRAIN_STAGE")

RCTRL_REQ = _bit("RESTART_CTRL", "RESTART_REQ")
RCTRL_AUTO_RESUME = _bit("RESTART_CTRL", "AUTO_RESUME")

RST_BUSY = _bit("RESTART_STATUS", "BUSY")
RST_DONE = _bit("RESTART_STATUS", "DONE")
RST_ERR_TIMEOUT = _bit("RESTART_STATUS", "ERR_TIMEOUT")
RST_ERR_OVERLAP = _bit("RESTART_STATUS", "ERR_OVERLAP")
RST_STALL_ACTIVE = _bit("RESTART_STATUS", "STALL_ACTIVE")
RST_CORE_HELD = _bit("RESTART_STATUS", "CORE_HELD")
RST_FAULT_SHIFT, RST_FAULT_MASK = _field("RESTART_STATUS", "FAULT_STAGE")
RST_LIVE_SHIFT, RST_LIVE_MASK = _field("RESTART_STATUS", "LIVE_STAGE")

DRAIN_STAGE = _enum_map("DRAIN_STAGE")
FSM_STATE = _enum_map("FSM_STATE")


def to_gray4(val: int) -> int:
    val &= 0xF
    return val ^ (val >> 1)


def _int(value) -> int:
    return int(value)


class Bench:
    """Driver for ingrid_bringup on clk_0 (50 MHz, 20 ns period)."""

    def __init__(self, dut):
        self.dut = dut
        cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
        self.drive_idle()
        dut.reset.value = 1

    def drive_idle(self):
        d = self.dut
        d.halt.value = 0
        d.halt_reason.value = 0
        d.halt_pc.value = 0
        d.core_released.value = 0
        d.drain_ack.value = 0
        d.reset_ack.value = 0
        d.drain_stage_gray.value = to_gray4(DRAIN_STAGE["IDLE"])
        d.s0_address.value = 0
        d.s0_read.value = 0
        d.s0_write.value = 0
        d.s0_writedata.value = 0
        d.s0_byteenable.value = 0xF

    async def reset(self, cycles: int = 3):
        self.dut.reset.value = 1
        self.drive_idle()
        for _ in range(cycles):
            await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")
        self.dut.reset.value = 0
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")

    async def step(self, cycles: int = 1):
        for _ in range(cycles):
            await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")

    async def write(self, address: int, value: int, byteenable: int = 0xF):
        d = self.dut
        d.s0_address.value = address
        d.s0_writedata.value = value
        d.s0_byteenable.value = byteenable
        d.s0_write.value = 1
        d.s0_read.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk)
        await Timer(1, unit="ns")
        d.s0_write.value = 0
        d.s0_address.value = 0

    async def read(self, address: int) -> int:
        d = self.dut
        d.s0_address.value = address
        d.s0_read.value = 1
        d.s0_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk)
        await Timer(1, unit="ns")
        value = _int(d.s0_readdata.value)
        d.s0_read.value = 0
        d.s0_address.value = 0
        return value

    async def wait_for(self, predicate, *, max_cycles: int = 300, msg: str = ""):
        for _ in range(max_cycles):
            if predicate():
                return
            await self.step(1)
        raise AssertionError(f"timed out after {max_cycles} cycles: {msg}")


class MockCoreWrapper:
    """Interactive asynchronous core-wrapper responder on an independent clock.

    Models the core-side 6-step handshake:
      - monitors ``core_release``, ``restart_req``, ``reset_phase_go``;
      - steps through ``QUIESCE_CMD -> WAIT_CORE_RD -> BARRIER_* -> HOLD_RESET``
        with configurable per-stage latencies (and Gray-coded ``drain_stage_gray``);
      - clears ``halt`` and ``core_released`` upon entering ``HOLD_RESET`` and
        asserts ``drain_ack``;
      - asserts ``reset_ack`` after ``reset_phase_go`` plus flush latency;
      - closes handshake when ``restart_req == 0 && reset_phase_go == 0`` and
        either resumes (``core_released = 1`` if ``core_release == 1``) or stays
        held (``core_released = 0``).
    """

    def __init__(self, dut, *, core_period_ns: int = 25, phase_offset_ns: int = 7):
        self.dut = dut
        self.core_period_ns = core_period_ns
        self.phase_offset_ns = phase_offset_ns
        self.stage_latencies = [1, 1, 2, 2, 1, 1, 1, 2, 1]  # 9 drain stages before HOLD_RESET
        self.flush_cycles = 4
        self.close_cycles = 1
        self.running = True
        self.held = True
        self.handshakes_completed = 0
        self._task = None

    def start(self):
        self._task = cocotb.start_soon(self._run())
        return self._task

    def stop(self):
        self.running = False
        if self._task is not None:
            self._task.kill()
            self._task = None

    async def _core_tick(self, cycles: int = 1):
        for _ in range(cycles):
            await Timer(self.core_period_ns, unit="ns")

    async def _run(self):
        d = self.dut
        if self.phase_offset_ns > 0:
            await Timer(self.phase_offset_ns, unit="ns")

        stages = (
            DRAIN_STAGE["QUIESCE_CMD"],
            DRAIN_STAGE["WAIT_CORE_RD"],
            DRAIN_STAGE["BARRIER_BRAM"],
            DRAIN_STAGE["BARRIER_MBOX"],
            DRAIN_STAGE["BARRIER_UART"],
            DRAIN_STAGE["BARRIER_CLINT"],
            DRAIN_STAGE["BARRIER_CACHE_CTRL"],
            DRAIN_STAGE["DRAIN_DDR"],
            DRAIN_STAGE["INVAL_CACHE"],
        )

        while self.running:
            if _int(d.reset.value) == 1:
                self.held = True
                d.core_released.value = 0
                d.drain_ack.value = 0
                d.reset_ack.value = 0
                d.drain_stage_gray.value = to_gray4(DRAIN_STAGE["IDLE"])
                await self._core_tick(1)
                continue

            if _int(d.restart_req.value) == 1:
                # Walk all 9 drain stages with configured latencies.
                for stage, lat in zip(stages, self.stage_latencies):
                    d.drain_stage_gray.value = to_gray4(stage)
                    await self._core_tick(max(1, lat))

                # Enter HOLD_RESET: core held, halt snapshot cleared, drain_ack=1.
                self.held = True
                d.core_released.value = 0
                d.halt.value = 0
                d.halt_reason.value = 0
                d.halt_pc.value = 0
                d.drain_stage_gray.value = to_gray4(DRAIN_STAGE["HOLD_RESET"])
                d.drain_ack.value = 1

                # Wait for clk_0 to assert reset_phase_go.
                while self.running and _int(d.reset_phase_go.value) == 0:
                    if _int(d.reset.value) == 1:
                        break
                    await self._core_tick(1)
                if not self.running or _int(d.reset.value) == 1:
                    continue

                await self._core_tick(max(1, self.flush_cycles))
                d.reset_ack.value = 1

                # Wait for clk_0 to deassert both restart_req and reset_phase_go.
                while self.running and (
                    _int(d.restart_req.value) == 1 or _int(d.reset_phase_go.value) == 1
                ):
                    if _int(d.reset.value) == 1:
                        break
                    await self._core_tick(1)
                if not self.running or _int(d.reset.value) == 1:
                    continue

                await self._core_tick(max(1, self.close_cycles))
                d.drain_ack.value = 0
                d.reset_ack.value = 0
                d.drain_stage_gray.value = to_gray4(DRAIN_STAGE["IDLE"])
                if _int(d.core_release.value) == 1:
                    self.held = False
                    d.core_released.value = 1
                else:
                    self.held = True
                    d.core_released.value = 0
                self.handshakes_completed += 1
            else:
                if self.held and _int(d.core_release.value) == 1:
                    await self._core_tick(2)
                    if _int(d.restart_req.value) == 0 and _int(d.core_release.value) == 1:
                        self.held = False
                        d.core_released.value = 1
                await self._core_tick(1)


class HandshakeMonitor:
    """Continuous clk_0 protocol invariant checker for ingrid_bringup."""

    def __init__(self, dut):
        self.dut = dut
        self.mbox_rst_pulses = 0
        self.mbox_rst_seen_after_reset_ack = False
        self._prev_mbox_rst = 0
        self._task = None

    def start(self):
        self._task = cocotb.start_soon(self._run())
        return self._task

    def stop(self):
        if self._task is not None:
            self._task.kill()
            self._task = None

    async def _run(self):
        d = self.dut
        while True:
            await RisingEdge(d.clk)
            await Timer(1, unit="ns")
            if _int(d.reset.value) == 1:
                self._prev_mbox_rst = 0
                continue

            mbox_rst = _int(d.mbox_soft_rst.value)
            drain_ack = _int(d.drain_ack.value)
            reset_ack = _int(d.reset_ack.value)
            restart_req = _int(d.restart_req.value)
            reset_phase_go = _int(d.reset_phase_go.value)

            # mbox_soft_rst MUST ONLY assert after drain_ack is high.
            if mbox_rst == 1:
                assert drain_ack == 1, (
                    "mbox_soft_rst asserted while drain_ack == 0"
                )
            if mbox_rst == 1 and self._prev_mbox_rst == 0:
                self.mbox_rst_pulses += 1
            if mbox_rst == 0 and self._prev_mbox_rst == 1:
                assert reset_ack == 1, (
                    "mbox_soft_rst deasserted before reset_ack rose"
                )
                self.mbox_rst_seen_after_reset_ack = True
            self._prev_mbox_rst = mbox_rst

            # If restart_done internal flop is high (while in IDLE), handshake
            # outputs and acks must already be cleanly closed.
            if _int(d.restart_done.value) == 1:
                assert mbox_rst == 0, "DONE high while mbox_soft_rst == 1"
                assert restart_req == 0, "DONE high while restart_req == 1"
                assert reset_phase_go == 0, "DONE high while reset_phase_go == 1"
                assert drain_ack == 0, "DONE high while drain_ack == 1"
                assert reset_ack == 0, "DONE high while reset_ack == 1"


@cocotb.test()
async def reset_values_and_avalon_reads(dut):
    """Reset values across all 9 registers, outputs, and unmapped offsets."""
    bench = Bench(dut)
    await bench.reset()

    assert await bench.read(REG["CONTROL"]) == 0
    status = await bench.read(REG["STATUS"])
    assert status == (ST_RESTART_CAPABLE | ST_CORE_HELD), f"unexpected reset STATUS {status:#x}"
    assert await bench.read(REG["HALT_REASON"]) == 0
    assert await bench.read(REG["HALT_PC_LO"]) == 0
    assert await bench.read(REG["HALT_PC_HI"]) == 0
    assert await bench.read(REG["RESTART_CTRL"]) == 0
    rstatus = await bench.read(REG["RESTART_STATUS"])
    assert rstatus == RST_CORE_HELD, f"unexpected reset RESTART_STATUS {rstatus:#x}"
    assert await bench.read(REG["RESTART_TIMEOUT"]) == DEFAULT_TIMEOUT_CYCLES
    assert await bench.read(REG["RESTART_EPOCH"]) == 0

    for address in (0x24, 0x28, 0x30, 0x3C):
        assert await bench.read(address) == 0, f"unmapped offset {address:#x}"

    assert _int(dut.core_release.value) == 0
    assert _int(dut.restart_req.value) == 0
    assert _int(dut.reset_phase_go.value) == 0
    assert _int(dut.mbox_soft_rst.value) == 0


@cocotb.test()
async def control_is_sticky_write_one_to_set(dut):
    """Backward-compatible initial CORE_RELEASE is sticky W1S in S_IDLE."""
    bench = Bench(dut)
    await bench.reset()

    # Writes with bit 0 clear, or without lane-0 byte enable, must do nothing.
    await bench.write(REG["CONTROL"], 0x00000000)
    assert await bench.read(REG["CONTROL"]) == 0
    await bench.write(REG["CONTROL"], 0x00000002)
    assert await bench.read(REG["CONTROL"]) == 0
    await bench.write(REG["CONTROL"], 0x00000001, byteenable=0x2)
    assert await bench.read(REG["CONTROL"]) == 0

    # Writing bit 0 with lane 0 enabled sets the sticky release bit.
    await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
    assert await bench.read(REG["CONTROL"]) == 1
    assert _int(dut.core_release.value) == 1

    # Writing 0 (or other bits/registers) cannot clear it.
    await bench.write(REG["CONTROL"], 0x00000000)
    assert await bench.read(REG["CONTROL"]) == 1
    await bench.write(REG["STATUS"], 0xFFFFFFFF)
    assert await bench.read(REG["CONTROL"]) == 1
    assert _int(dut.core_release.value) == 1

    # Base reset clears the sticky release.
    await bench.reset()
    assert await bench.read(REG["CONTROL"]) == 0
    assert _int(dut.core_release.value) == 0


@cocotb.test()
async def status_transfer_is_coherent_and_latched(dut):
    """Halt payload is captured coherently after synchronizer settling."""
    bench = Bench(dut)
    await bench.reset()

    # Status HALTED remains zero while halt is low, regardless of payload bits.
    dut.halt_reason.value = 0b101
    dut.halt_pc.value = 0xDEADBEEFCAFEBABE
    await bench.step(4)
    assert (await bench.read(REG["STATUS"]) & ST_HALTED) == 0
    assert await bench.read(REG["HALT_REASON"]) == 0
    assert await bench.read(REG["HALT_PC_LO"]) == 0
    assert await bench.read(REG["HALT_PC_HI"]) == 0

    # Assert halt; payload must not capture on the first destination edge.
    dut.halt_reason.value = 0b011  # Ebreak
    dut.halt_pc.value = 0x0000000100000148
    dut.halt.value = 1
    await bench.step(1)
    assert _int(dut.halted_capture.value) == 0
    await bench.step(5)

    assert (await bench.read(REG["STATUS"]) & ST_HALTED) == ST_HALTED
    assert await bench.read(REG["HALT_REASON"]) == 3
    assert await bench.read(REG["HALT_PC_LO"]) == 0x00000148
    assert await bench.read(REG["HALT_PC_HI"]) == 0x00000001
    assert _int(dut.halt_sync_d.value) == 1

    # Later source mutations cannot tear the captured snapshot.
    dut.halt_reason.value = 0b111
    dut.halt_pc.value = 0xFFFFFFFFFFFFFFFF
    await bench.step(3)
    assert (await bench.read(REG["STATUS"]) & ST_HALTED) == ST_HALTED
    assert await bench.read(REG["HALT_REASON"]) == 3
    assert await bench.read(REG["HALT_PC_LO"]) == 0x00000148
    assert await bench.read(REG["HALT_PC_HI"]) == 0x00000001

    # Base reset clears captured halt state.
    await bench.reset()
    assert (await bench.read(REG["STATUS"]) & ST_HALTED) == 0
    assert await bench.read(REG["HALT_REASON"]) == 0
    assert await bench.read(REG["HALT_PC_LO"]) == 0
    assert await bench.read(REG["HALT_PC_HI"]) == 0


@cocotb.test()
async def core_released_status_is_synchronized(dut):
    """CORE_RELEASED and CORE_HELD track synchronized core_released."""
    bench = Bench(dut)
    await bench.reset()
    st = await bench.read(REG["STATUS"])
    assert (st & ST_CORE_RELEASED) == 0
    assert (st & ST_CORE_HELD) == ST_CORE_HELD
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_CORE_HELD) == RST_CORE_HELD

    dut.core_released.value = 1
    await bench.step(1)
    assert (await bench.read(REG["STATUS"]) & ST_CORE_RELEASED) == 0
    await bench.step(3)
    st = await bench.read(REG["STATUS"])
    assert (st & ST_CORE_RELEASED) == ST_CORE_RELEASED
    assert (st & ST_CORE_HELD) == 0
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_CORE_HELD) == 0

    dut.core_released.value = 0
    await bench.step(3)
    st = await bench.read(REG["STATUS"])
    assert (st & ST_CORE_RELEASED) == 0
    assert (st & ST_CORE_HELD) == ST_CORE_HELD


@cocotb.test()
async def warm_restart_handshake_auto_resume_and_hold(dut):
    """Full 6-step handshake for AUTO_RESUME=1, AUTO_RESUME=0, and restart
    while already held, verifying epoch monotonicity, halt clear, and timing."""
    bench = Bench(dut)
    await bench.reset()

    mock = MockCoreWrapper(dut, core_period_ns=25, phase_offset_ns=7)
    mon = HandshakeMonitor(dut)
    mock.start()
    mon.start()
    try:
        # Initial CORE_RELEASE brings core out of reset.
        await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
        await bench.wait_for(
            lambda: _int(dut.core_released.value) == 1,
            msg="initial core release",
        )
        await bench.step(3)
        assert (await bench.read(REG["STATUS"]) & ST_CORE_RELEASED) == ST_CORE_RELEASED

        # Simulate core halting before warm restart.
        dut.halt_reason.value = 3
        dut.halt_pc.value = 0x0000_0001_0000_0148
        dut.halt.value = 1
        await bench.step(5)
        assert (await bench.read(REG["STATUS"]) & ST_HALTED) == ST_HALTED
        assert await bench.read(REG["HALT_PC_LO"]) == 0x0000_0148

        # --- Restart #1: AUTO_RESUME = 1 ---
        await bench.write(REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        assert await bench.read(REG["RESTART_CTRL"]) == 0, "RESTART_CTRL must read 0"
        rs = await bench.read(REG["RESTART_STATUS"])
        assert (rs & RST_BUSY) == RST_BUSY
        assert (rs & RST_DONE) == 0

        await bench.wait_for(
            lambda: _int(dut.restart_done.value) == 1,
            msg="AUTO_RESUME=1 restart completion",
        )
        await bench.step(4)

        rs = await bench.read(REG["RESTART_STATUS"])
        st = await bench.read(REG["STATUS"])
        assert (rs & (RST_BUSY | RST_ERR_TIMEOUT | RST_ERR_OVERLAP | RST_STALL_ACTIVE)) == 0
        assert (rs & RST_DONE) == RST_DONE
        assert (st & ST_RESTART_DONE) == ST_RESTART_DONE
        assert (st & ST_HALTED) == 0, "warm restart must clear HALTED capture"
        assert await bench.read(REG["HALT_REASON"]) == 0
        assert await bench.read(REG["HALT_PC_LO"]) == 0
        assert await bench.read(REG["HALT_PC_HI"]) == 0
        assert await bench.read(REG["RESTART_EPOCH"]) == 1
        assert await bench.read(REG["CONTROL"]) == 1
        assert _int(dut.core_release.value) == 1
        assert (st & ST_CORE_RELEASED) == ST_CORE_RELEASED
        assert (st & ST_CORE_HELD) == 0
        assert mon.mbox_rst_pulses == 1
        assert mon.mbox_rst_seen_after_reset_ack

        # --- Restart #2: AUTO_RESUME = 0 (restart-and-hold) ---
        await bench.write(REG["RESTART_CTRL"], RCTRL_REQ)
        await bench.wait_for(
            lambda: _int(dut.restart_done.value) == 1,
            msg="AUTO_RESUME=0 restart completion",
        )
        await bench.step(4)

        st = await bench.read(REG["STATUS"])
        rs = await bench.read(REG["RESTART_STATUS"])
        assert await bench.read(REG["RESTART_EPOCH"]) == 2
        assert await bench.read(REG["CONTROL"]) == 0
        assert _int(dut.core_release.value) == 0
        assert (st & ST_CORE_RELEASED) == 0
        assert (st & ST_CORE_HELD) == ST_CORE_HELD
        assert (rs & RST_CORE_HELD) == RST_CORE_HELD
        assert (rs & RST_DONE) == RST_DONE
        assert mon.mbox_rst_pulses == 2

        # --- Restart #3: restart while ALREADY held (AUTO_RESUME = 0) ---
        await bench.write(REG["RESTART_CTRL"], RCTRL_REQ)
        await bench.wait_for(
            lambda: _int(dut.restart_done.value) == 1,
            msg="restart-from-held completion",
        )
        await bench.step(4)
        assert await bench.read(REG["RESTART_EPOCH"]) == 3
        assert _int(dut.core_release.value) == 0
        assert (await bench.read(REG["STATUS"]) & ST_CORE_HELD) == ST_CORE_HELD

        # Explicit CORE_RELEASE after restart-and-hold resumes execution.
        await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
        await bench.wait_for(
            lambda: _int(dut.core_released.value) == 1,
            msg="CORE_RELEASE after hold",
        )
        await bench.step(3)
        assert (await bench.read(REG["STATUS"]) & ST_CORE_RELEASED) == ST_CORE_RELEASED
    finally:
        mon.stop()
        mock.stop()


@cocotb.test()
async def overlap_rejection_for_restart_req_and_core_release(dut):
    """Overlapping RESTART_REQ / CORE_RELEASE / RESTART_TIMEOUT while BUSY
    set ERR_OVERLAP (W1C) and never disturb the active restart."""
    bench = Bench(dut)
    await bench.reset()

    # Configure known timeout and start a manual-controlled restart (AUTO_RESUME=0).
    await bench.write(REG["RESTART_TIMEOUT"], 500)
    assert await bench.read(REG["RESTART_TIMEOUT"]) == 500
    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ)  # AUTO_RESUME=0

    # In S_DRAIN: duplicate RESTART_REQ with AUTO_RESUME=1 must be rejected.
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_BUSY) == RST_BUSY
    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
    rs = await bench.read(REG["RESTART_STATUS"])
    st = await bench.read(REG["STATUS"])
    assert (rs & RST_ERR_OVERLAP) == RST_ERR_OVERLAP
    assert (st & ST_RESTART_ERR_OVERLAP) == ST_RESTART_ERR_OVERLAP
    assert (rs & RST_BUSY) == RST_BUSY

    # W1C clears ERR_OVERLAP cleanly while still BUSY.
    await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == 0

    # CORE_RELEASE write while BUSY must be rejected and leave core_release=0.
    await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == RST_ERR_OVERLAP
    assert _int(dut.core_release.value) == 0

    # RESTART_TIMEOUT writes while BUSY must be ignored.
    await bench.write(REG["RESTART_TIMEOUT"], 12345)
    assert await bench.read(REG["RESTART_TIMEOUT"]) == 500

    # Clear ERR_OVERLAP, then complete handshake manually and confirm original
    # AUTO_RESUME=0 was preserved undisturbed.
    await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["HOLD_RESET"])
    dut.drain_ack.value = 1
    await bench.wait_for(
        lambda: _int(dut.reset_phase_go.value) == 1,
        msg="wait for reset_phase_go",
    )
    assert _int(dut.mbox_soft_rst.value) == 1
    dut.reset_ack.value = 1
    await bench.wait_for(
        lambda: _int(dut.restart_req.value) == 0 and _int(dut.reset_phase_go.value) == 0,
        msg="wait for handshake release",
    )
    assert _int(dut.mbox_soft_rst.value) == 0
    dut.drain_ack.value = 0
    dut.reset_ack.value = 0
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["IDLE"])
    await bench.wait_for(
        lambda: _int(dut.restart_done.value) == 1,
        msg="wait for DONE",
    )
    rs = await bench.read(REG["RESTART_STATUS"])
    assert (rs & RST_DONE) == RST_DONE
    assert (rs & (RST_BUSY | RST_ERR_OVERLAP | RST_ERR_TIMEOUT)) == 0
    assert await bench.read(REG["RESTART_EPOCH"]) == 1
    assert _int(dut.core_release.value) == 0, "original AUTO_RESUME=0 must stand"


@cocotb.test()
async def watchdog_timeout_zero_waits_indefinitely(dut):
    """RESTART_TIMEOUT == 0 disables watchdog: stays BUSY indefinitely until
    drain_ack arrives, then finishes cleanly."""
    bench = Bench(dut)
    await bench.reset()

    await bench.write(REG["RESTART_TIMEOUT"], 0)
    assert await bench.read(REG["RESTART_TIMEOUT"]) == 0

    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["BARRIER_MBOX"])
    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)

    # Stay stalled for 200 clk_0 cycles; must remain BUSY with zero errors.
    await bench.step(200)
    rs = await bench.read(REG["RESTART_STATUS"])
    st = await bench.read(REG["STATUS"])
    assert (rs & RST_BUSY) == RST_BUSY
    assert (rs & (RST_DONE | RST_ERR_TIMEOUT | RST_STALL_ACTIVE)) == 0
    assert ((rs >> RST_LIVE_SHIFT) & RST_LIVE_MASK) == DRAIN_STAGE["BARRIER_MBOX"]
    assert ((st >> ST_FSM_SHIFT) & ST_FSM_MASK) == FSM_STATE["DRAIN"]
    assert _int(dut.restart_req.value) == 1
    assert _int(dut.mbox_soft_rst.value) == 0
    assert await bench.read(REG["RESTART_EPOCH"]) == 0

    # Now unstall and finish handshake.
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["HOLD_RESET"])
    dut.drain_ack.value = 1
    await bench.wait_for(lambda: _int(dut.reset_phase_go.value) == 1)
    dut.reset_ack.value = 1
    await bench.wait_for(
        lambda: _int(dut.restart_req.value) == 0 and _int(dut.reset_phase_go.value) == 0
    )
    dut.drain_ack.value = 0
    dut.reset_ack.value = 0
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["IDLE"])
    await bench.wait_for(lambda: _int(dut.restart_done.value) == 1)
    assert await bench.read(REG["RESTART_EPOCH"]) == 1
    assert _int(dut.core_release.value) == 1


@cocotb.test()
async def watchdog_timeout_fault_stage_and_late_unstall_recovery(dut):
    """Watchdog expiry latches FAULT_STAGE with STALL_ACTIVE=1 and restart_req=1;
    late unstall transitions S_TIMEOUT -> S_TIMEOUT_PARKED -> W1C -> S_PARKED_READY
    -> retry RESTART_REQ completes cleanly."""
    bench = Bench(dut)
    await bench.reset()

    await bench.write(REG["RESTART_TIMEOUT"], 24)
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["DRAIN_DDR"])
    await bench.step(3)  # let 4-bit Gray stage (>=8) cross 2-FF sync before trigger

    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)

    # Wait for watchdog expiry -> S_TIMEOUT.
    await bench.wait_for(
        lambda: _int(dut.err_timeout.value) == 1,
        max_cycles=60,
        msg="watchdog expiry",
    )
    rs = await bench.read(REG["RESTART_STATUS"])
    st = await bench.read(REG["STATUS"])
    assert (rs & RST_BUSY) == 0
    assert (rs & RST_DONE) == 0
    assert (rs & RST_ERR_TIMEOUT) == RST_ERR_TIMEOUT
    assert (rs & RST_STALL_ACTIVE) == RST_STALL_ACTIVE
    assert ((rs >> RST_FAULT_SHIFT) & RST_FAULT_MASK) == DRAIN_STAGE["DRAIN_DDR"]
    assert ((rs >> RST_LIVE_SHIFT) & RST_LIVE_MASK) == DRAIN_STAGE["DRAIN_DDR"]
    assert ((st >> ST_STAGE_SHIFT) & ST_STAGE_MASK) == DRAIN_STAGE["DRAIN_DDR"]
    assert ((st >> ST_FSM_SHIFT) & ST_FSM_MASK) == FSM_STATE["TIMEOUT"]
    assert _int(dut.restart_req.value) == 1, "restart_req must stay 1 while stalled"
    assert _int(dut.mbox_soft_rst.value) == 0, "never soft-reset mailbox on timeout"
    assert _int(dut.reset_phase_go.value) == 0
    assert await bench.read(REG["RESTART_EPOCH"]) == 0

    # While STALL_ACTIVE=1, W1C to ERR_TIMEOUT MUST be ignored.
    await bench.write(REG["RESTART_STATUS"], RST_ERR_TIMEOUT)
    rs = await bench.read(REG["RESTART_STATUS"])
    assert (rs & RST_ERR_TIMEOUT) == RST_ERR_TIMEOUT
    assert (rs & RST_STALL_ACTIVE) == RST_STALL_ACTIVE

    # Overlapping RESTART_REQ and CORE_RELEASE while stalled set ERR_OVERLAP.
    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == RST_ERR_OVERLAP
    await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == 0
    await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == RST_ERR_OVERLAP
    await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)

    # Late unstall: core wrapper reaches HOLD_RESET and raises drain_ack.
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["HOLD_RESET"])
    dut.drain_ack.value = 1
    await bench.step(4)

    # Now in S_TIMEOUT_PARKED: STALL_ACTIVE drops, ERR_TIMEOUT & FAULT_STAGE persist.
    rs = await bench.read(REG["RESTART_STATUS"])
    st = await bench.read(REG["STATUS"])
    assert (rs & RST_STALL_ACTIVE) == 0
    assert (rs & RST_ERR_TIMEOUT) == RST_ERR_TIMEOUT
    assert (rs & RST_DONE) == 0
    assert (rs & RST_BUSY) == 0
    assert ((rs >> RST_FAULT_SHIFT) & RST_FAULT_MASK) == DRAIN_STAGE["DRAIN_DDR"]
    assert ((st >> ST_FSM_SHIFT) & ST_FSM_MASK) == FSM_STATE["PARKED"]
    assert _int(dut.restart_req.value) == 1
    assert _int(dut.mbox_soft_rst.value) == 0
    assert await bench.read(REG["RESTART_EPOCH"]) == 0

    # RESTART_REQ in S_TIMEOUT_PARKED is still rejected until ERR_TIMEOUT W1C.
    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == RST_ERR_OVERLAP
    await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)

    # Acknowledge timeout via W1C -> S_PARKED_READY.
    await bench.write(REG["RESTART_STATUS"], RST_ERR_TIMEOUT)
    rs = await bench.read(REG["RESTART_STATUS"])
    st = await bench.read(REG["STATUS"])
    assert (rs & RST_ERR_TIMEOUT) == 0
    assert ((rs >> RST_FAULT_SHIFT) & RST_FAULT_MASK) == 0
    assert (rs & RST_STALL_ACTIVE) == 0
    assert ((st >> ST_FSM_SHIFT) & ST_FSM_MASK) == FSM_STATE["PARKED"]
    assert _int(dut.restart_req.value) == 1

    # CORE_RELEASE in S_PARKED_READY is still rejected (mid-handshake).
    await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
    assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == RST_ERR_OVERLAP
    await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)

    # Retry RESTART_REQ jumps straight to S_MBOX_RESET and completes cleanly!
    await bench.write(REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
    assert _int(dut.mbox_soft_rst.value) == 1, "retry from S_PARKED_READY must enter S_MBOX_RESET"
    await bench.wait_for(lambda: _int(dut.reset_phase_go.value) == 1)
    dut.reset_ack.value = 1
    await bench.wait_for(
        lambda: _int(dut.restart_req.value) == 0 and _int(dut.reset_phase_go.value) == 0
    )
    assert _int(dut.mbox_soft_rst.value) == 0
    dut.drain_ack.value = 0
    dut.reset_ack.value = 0
    dut.drain_stage_gray.value = to_gray4(DRAIN_STAGE["IDLE"])
    await bench.wait_for(lambda: _int(dut.restart_done.value) == 1)

    rs = await bench.read(REG["RESTART_STATUS"])
    assert (rs & RST_DONE) == RST_DONE
    assert (rs & (RST_BUSY | RST_ERR_TIMEOUT | RST_ERR_OVERLAP | RST_STALL_ACTIVE)) == 0
    assert await bench.read(REG["RESTART_EPOCH"]) == 1
    assert _int(dut.core_release.value) == 1


@cocotb.test()
async def randomized_back_to_back_restarts_60_cycles(dut):
    """60 back-to-back randomized restarts with varied async latencies,
    halt assertions, and overlapping probes under continuous monitoring."""
    bench = Bench(dut)
    await bench.reset()

    rng = random.Random(0xB21D_6000)
    mock = MockCoreWrapper(dut, core_period_ns=17, phase_offset_ns=5)
    mon = HandshakeMonitor(dut)
    mock.start()
    mon.start()
    try:
        for epoch in range(1, 61):
            mock.stage_latencies = [rng.randint(1, 4) for _ in range(9)]
            mock.flush_cycles = rng.randint(1, 5)
            mock.close_cycles = rng.randint(1, 3)

            auto_resume = rng.randint(0, 1)
            timeout_val = 0 if rng.randrange(5) == 0 else rng.randint(300, 2000)
            await bench.write(REG["RESTART_TIMEOUT"], timeout_val)

            # Occasionally assert a core halt before triggering restart.
            if rng.randrange(3) == 0:
                dut.halt_reason.value = rng.randint(1, 6)
                dut.halt_pc.value = rng.getrandbits(64)
                dut.halt.value = 1
                await bench.step(4)

            cmd = RCTRL_REQ | (RCTRL_AUTO_RESUME if auto_resume else 0)
            await bench.write(REG["RESTART_CTRL"], cmd)

            # Randomly inject an overlapping RESTART_REQ or CORE_RELEASE probe
            # while busy and verify ERR_OVERLAP is flagged without disruption.
            probed = False
            if rng.randrange(2) == 0:
                await bench.step(rng.randint(0, 2))
                if (await bench.read(REG["RESTART_STATUS"]) & RST_BUSY) != 0:
                    probed = True
                    if rng.randrange(2) == 0:
                        await bench.write(
                            REG["RESTART_CTRL"],
                            RCTRL_REQ | (0 if auto_resume else RCTRL_AUTO_RESUME),
                        )
                    else:
                        await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)

            await bench.wait_for(
                lambda: _int(dut.restart_done.value) == 1,
                max_cycles=400,
                msg=f"epoch {epoch} completion",
            )
            await bench.step(3)

            rs = await bench.read(REG["RESTART_STATUS"])
            st = await bench.read(REG["STATUS"])
            assert (rs & RST_DONE) == RST_DONE, f"epoch {epoch}: DONE not set"
            assert (rs & (RST_BUSY | RST_ERR_TIMEOUT | RST_STALL_ACTIVE)) == 0
            if probed:
                assert (rs & RST_ERR_OVERLAP) == RST_ERR_OVERLAP, (
                    f"epoch {epoch}: expected ERR_OVERLAP on busy probe"
                )
                await bench.write(REG["RESTART_STATUS"], RST_ERR_OVERLAP)
                assert (await bench.read(REG["RESTART_STATUS"]) & RST_ERR_OVERLAP) == 0

            assert await bench.read(REG["RESTART_EPOCH"]) == epoch
            assert (st & ST_HALTED) == 0, f"epoch {epoch}: halt capture not cleared"
            assert _int(dut.core_release.value) == auto_resume
            if auto_resume:
                assert (st & ST_CORE_RELEASED) == ST_CORE_RELEASED
                assert (st & ST_CORE_HELD) == 0
            else:
                assert (st & ST_CORE_RELEASED) == 0
                assert (st & ST_CORE_HELD) == ST_CORE_HELD
                # Half the time after hold, manually release before next restart.
                if rng.randrange(2) == 0:
                    await bench.write(REG["CONTROL"], CTRL_CORE_RELEASE)
                    await bench.wait_for(
                        lambda: _int(dut.core_released.value) == 1,
                        msg=f"epoch {epoch} manual release",
                    )
                    await bench.step(3)

        assert mon.mbox_rst_pulses == 60
        assert mock.handshakes_completed == 60
    finally:
        mon.stop()
        mock.stop()
