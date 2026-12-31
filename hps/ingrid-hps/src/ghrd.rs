//! Reviewed GHRD bridge/reset/status/controls hardware primitives.
//!
//! These constants are GHRD-only bring-up facts recorded in the repository
//! evidence (docs/08, docs/12, docs/15, docs/19, platform/ghrd). They are not
//! the future Ingrid platform map and must not be used as invented QSys/HPS
//! parameters. The Linux `/dev/mem` adapter is private; callers use these
//! primitives through the library API.

use std::sync::Arc;
use std::time::Duration;

use crate::backend::{RealWaitClock, WaitClock};
use crate::error::GhrdError;
use crate::linux::dev_mem::DevMem;
use crate::mapping::MapPlan;
use crate::mmio::Mmio;
use crate::platform;

pub const GHRD_SYSID_ADDR: u64 = 0xff201000;
pub const GHRD_LED_PIO_ADDR: u64 = 0xff203000;
pub const GHRD_LW_BRIDGE_RESET_ADDR: u64 = 0xffd0501c;
pub const GHRD_LW_BRIDGE_RESET_MASK: u32 = 1 << 1;
pub const GHRD_OTHER_BRIDGES_RESET_MASK: u32 = (1 << 0) | (1 << 2);
pub const GHRD_L3_REMAP_ADDR: u64 = 0xff800000;
pub const GHRD_L3_REMAP_ENABLED: u32 = 0x11;
pub const GHRD_SYSID: u32 = 0x494e4752;
pub const GHRD_LED_MASK: u32 = 0x7f;

/// Reviewed GHRD onchip_memory2_0.s1 map behind mm_bridge_0.m0 (32 KiB).
pub const GHRD_BRAM_ADDR: u64 = platform::BRAM_HPS_PHYS_BASE;
pub const GHRD_BRAM_SIZE: u64 = platform::BRAM_SIZE;
pub const GHRD_BRAM_END: u64 = GHRD_BRAM_ADDR + GHRD_BRAM_SIZE - 1;
pub const GHRD_BRAM_UIO_NAME: &str = "ghrd-bram";

/// Ingrid bring-up control/status block (`ingrid_bringup`, docs/15 and
/// docs/19, extended for Goal 2 repeatable warm core restart). Register
/// offsets and bit positions come from the generated `platform` module.
pub const CORE_CONTROL_ADDR: u64 = platform::BRINGUP_HPS_PHYS_BASE + platform::BRINGUP_CONTROL;
pub const CORE_STATUS_ADDR: u64 = platform::BRINGUP_HPS_PHYS_BASE + platform::BRINGUP_STATUS;
pub const CORE_RELEASE_BIT: u32 = platform::BRINGUP_CONTROL_CORE_RELEASE_BIT;
pub const CORE_HALTED_BIT: u32 = platform::BRINGUP_STATUS_HALTED_BIT;
pub const CORE_RELEASED_BIT: u32 = platform::BRINGUP_STATUS_CORE_RELEASED_BIT;
pub const DEFAULT_RESTART_POLL_TIMEOUT_MS: u64 = 2000;
const RESTART_POLL_INTERVAL_MS: u64 = 1;

/// Core-domain quiesce/drain/barrier stage reported by `ingrid_bringup`
/// (`DRAIN_STAGE` / `FAULT_STAGE` / `LIVE_STAGE`, 4-bit Gray-coded across
/// `core_pll -> clk_0`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DrainStage {
    Idle,
    QuiesceCmd,
    WaitCoreRd,
    BarrierBram,
    BarrierMbox,
    BarrierUart,
    BarrierClint,
    BarrierCacheCtrl,
    BarrierPlic,
    DrainDdr,
    InvalCache,
    HoldReset,
    BarrierHdmi,
    Unknown(u8),
}

impl DrainStage {
    pub fn decode(raw: u32) -> Self {
        match raw & platform::BRINGUP_RESTART_STATUS_FAULT_STAGE_MASK {
            platform::BRINGUP_DRAIN_STAGE_IDLE => DrainStage::Idle,
            platform::BRINGUP_DRAIN_STAGE_QUIESCE_CMD => DrainStage::QuiesceCmd,
            platform::BRINGUP_DRAIN_STAGE_WAIT_CORE_RD => DrainStage::WaitCoreRd,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_BRAM => DrainStage::BarrierBram,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_MBOX => DrainStage::BarrierMbox,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_UART => DrainStage::BarrierUart,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_CLINT => DrainStage::BarrierClint,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_CACHE_CTRL => DrainStage::BarrierCacheCtrl,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_PLIC => DrainStage::BarrierPlic,
            platform::BRINGUP_DRAIN_STAGE_DRAIN_DDR => DrainStage::DrainDdr,
            platform::BRINGUP_DRAIN_STAGE_INVAL_CACHE => DrainStage::InvalCache,
            platform::BRINGUP_DRAIN_STAGE_HOLD_RESET => DrainStage::HoldReset,
            platform::BRINGUP_DRAIN_STAGE_BARRIER_HDMI => DrainStage::BarrierHdmi,
            other => DrainStage::Unknown(other as u8),
        }
    }

    pub fn code(self) -> u8 {
        match self {
            DrainStage::Idle => platform::BRINGUP_DRAIN_STAGE_IDLE as u8,
            DrainStage::QuiesceCmd => platform::BRINGUP_DRAIN_STAGE_QUIESCE_CMD as u8,
            DrainStage::WaitCoreRd => platform::BRINGUP_DRAIN_STAGE_WAIT_CORE_RD as u8,
            DrainStage::BarrierBram => platform::BRINGUP_DRAIN_STAGE_BARRIER_BRAM as u8,
            DrainStage::BarrierMbox => platform::BRINGUP_DRAIN_STAGE_BARRIER_MBOX as u8,
            DrainStage::BarrierUart => platform::BRINGUP_DRAIN_STAGE_BARRIER_UART as u8,
            DrainStage::BarrierClint => platform::BRINGUP_DRAIN_STAGE_BARRIER_CLINT as u8,
            DrainStage::BarrierCacheCtrl => platform::BRINGUP_DRAIN_STAGE_BARRIER_CACHE_CTRL as u8,
            DrainStage::BarrierPlic => platform::BRINGUP_DRAIN_STAGE_BARRIER_PLIC as u8,
            DrainStage::DrainDdr => platform::BRINGUP_DRAIN_STAGE_DRAIN_DDR as u8,
            DrainStage::InvalCache => platform::BRINGUP_DRAIN_STAGE_INVAL_CACHE as u8,
            DrainStage::HoldReset => platform::BRINGUP_DRAIN_STAGE_HOLD_RESET as u8,
            DrainStage::BarrierHdmi => platform::BRINGUP_DRAIN_STAGE_BARRIER_HDMI as u8,
            DrainStage::Unknown(code) => code,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            DrainStage::Idle => "idle",
            DrainStage::QuiesceCmd => "quiesce_cmd",
            DrainStage::WaitCoreRd => "wait_core_rd",
            DrainStage::BarrierBram => "barrier_bram",
            DrainStage::BarrierMbox => "barrier_mbox",
            DrainStage::BarrierUart => "barrier_uart",
            DrainStage::BarrierClint => "barrier_clint",
            DrainStage::BarrierCacheCtrl => "barrier_cache_ctrl",
            DrainStage::BarrierPlic => "barrier_plic",
            DrainStage::DrainDdr => "drain_ddr",
            DrainStage::InvalCache => "inval_cache",
            DrainStage::HoldReset => "hold_reset",
            DrainStage::BarrierHdmi => "barrier_hdmi",
            DrainStage::Unknown(_) => "unknown",
        }
    }
}

/// HPS-domain `ingrid_bringup` restart controller FSM state (`STATUS[11:9]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BringupFsmState {
    Idle,
    Drain,
    MboxReset,
    CoreFlush,
    MboxRelease,
    WaitClose,
    Timeout,
    Parked,
}

impl BringupFsmState {
    pub fn decode(raw: u32) -> Self {
        match raw & platform::BRINGUP_STATUS_FSM_STATE_MASK {
            platform::BRINGUP_FSM_STATE_IDLE => BringupFsmState::Idle,
            platform::BRINGUP_FSM_STATE_DRAIN => BringupFsmState::Drain,
            platform::BRINGUP_FSM_STATE_MBOX_RESET => BringupFsmState::MboxReset,
            platform::BRINGUP_FSM_STATE_CORE_FLUSH => BringupFsmState::CoreFlush,
            platform::BRINGUP_FSM_STATE_MBOX_RELEASE => BringupFsmState::MboxRelease,
            platform::BRINGUP_FSM_STATE_WAIT_CLOSE => BringupFsmState::WaitClose,
            platform::BRINGUP_FSM_STATE_TIMEOUT => BringupFsmState::Timeout,
            _ => BringupFsmState::Parked,
        }
    }

    pub fn code(self) -> u8 {
        match self {
            BringupFsmState::Idle => platform::BRINGUP_FSM_STATE_IDLE as u8,
            BringupFsmState::Drain => platform::BRINGUP_FSM_STATE_DRAIN as u8,
            BringupFsmState::MboxReset => platform::BRINGUP_FSM_STATE_MBOX_RESET as u8,
            BringupFsmState::CoreFlush => platform::BRINGUP_FSM_STATE_CORE_FLUSH as u8,
            BringupFsmState::MboxRelease => platform::BRINGUP_FSM_STATE_MBOX_RELEASE as u8,
            BringupFsmState::WaitClose => platform::BRINGUP_FSM_STATE_WAIT_CLOSE as u8,
            BringupFsmState::Timeout => platform::BRINGUP_FSM_STATE_TIMEOUT as u8,
            BringupFsmState::Parked => platform::BRINGUP_FSM_STATE_PARKED as u8,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            BringupFsmState::Idle => "idle",
            BringupFsmState::Drain => "drain",
            BringupFsmState::MboxReset => "mbox_reset",
            BringupFsmState::CoreFlush => "core_flush",
            BringupFsmState::MboxRelease => "mbox_release",
            BringupFsmState::WaitClose => "wait_close",
            BringupFsmState::Timeout => "timeout",
            BringupFsmState::Parked => "parked",
        }
    }
}

/// Complete decoded `ingrid_bringup` status (control + status + restart block).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RestartStatus {
    pub control: u32,
    pub status: u32,
    pub restart_status_raw: u32,
    pub requested: bool,
    pub halted: bool,
    pub released: bool,
    pub restart_capable: bool,
    pub busy: bool,
    pub done: bool,
    pub err_timeout: bool,
    pub err_overlap: bool,
    pub stall_active: bool,
    pub core_held: bool,
    pub fsm_state: BringupFsmState,
    pub fault_stage: DrainStage,
    pub live_stage: DrainStage,
    pub epoch: u32,
    pub timeout_cycles: u32,
}

impl RestartStatus {
    pub fn decode(
        control: u32,
        status: u32,
        restart_status_raw: u32,
        epoch: u32,
        timeout_cycles: u32,
    ) -> Self {
        let restart_capable = (status & platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK) != 0;
        let busy = (restart_status_raw & platform::BRINGUP_RESTART_STATUS_BUSY_MASK) != 0;
        let done = (restart_status_raw & platform::BRINGUP_RESTART_STATUS_DONE_MASK) != 0;
        let err_timeout =
            (restart_status_raw & platform::BRINGUP_RESTART_STATUS_ERR_TIMEOUT_MASK) != 0;
        let err_overlap =
            (restart_status_raw & platform::BRINGUP_RESTART_STATUS_ERR_OVERLAP_MASK) != 0;
        let stall_active =
            (restart_status_raw & platform::BRINGUP_RESTART_STATUS_STALL_ACTIVE_MASK) != 0;
        let core_held =
            (restart_status_raw & platform::BRINGUP_RESTART_STATUS_CORE_HELD_MASK) != 0;
        let fsm_state =
            BringupFsmState::decode(status >> platform::BRINGUP_STATUS_FSM_STATE_SHIFT);
        let fault_stage = DrainStage::decode(
            restart_status_raw >> platform::BRINGUP_RESTART_STATUS_FAULT_STAGE_SHIFT,
        );
        let live_stage = DrainStage::decode(
            restart_status_raw >> platform::BRINGUP_RESTART_STATUS_LIVE_STAGE_SHIFT,
        );
        Self {
            control,
            status,
            restart_status_raw,
            requested: core_release_requested(control),
            halted: core_status_halted(status),
            released: core_status_released(status),
            restart_capable,
            busy,
            done,
            err_timeout,
            err_overlap,
            stall_active,
            core_held,
            fsm_state,
            fault_stage,
            live_stage,
            epoch,
            timeout_cycles,
        }
    }

    /// True when a timed-out bus target later unstalled and the controller is
    /// parked waiting for HPS to W1C `ERR_TIMEOUT`.
    pub fn is_timeout_parked(&self) -> bool {
        self.fsm_state == BringupFsmState::Parked && self.err_timeout
    }

    /// True when `ERR_TIMEOUT` has been cleared after a late unstall and a
    /// fresh `RESTART_REQ` can immediately complete the reset phase.
    pub fn is_parked_ready(&self) -> bool {
        self.fsm_state == BringupFsmState::Parked && !self.err_timeout
    }
}

/// Options for an HPS-requested repeatable warm core restart.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CoreRestartOptions {
    /// `true`: release the restarted core automatically (`AUTO_RESUME=1`);
    /// `false`: hold the restarted core in reset (`AUTO_RESUME=0`, `CORE_HELD=1`)
    /// until HPS calls `core_release()`.
    pub auto_resume: bool,
    /// Optional hardware drain watchdog timeout in `clk_0` cycles (`Some(0)`
    /// disables the hardware watchdog for infinite wait; `None` preserves the
    /// current `RESTART_TIMEOUT` register value).
    pub hw_timeout_cycles: Option<u32>,
    /// Software poll deadline in milliseconds while waiting for completion.
    pub poll_timeout_ms: u64,
}

impl Default for CoreRestartOptions {
    fn default() -> Self {
        Self {
            auto_resume: true,
            hw_timeout_cycles: None,
            poll_timeout_ms: DEFAULT_RESTART_POLL_TIMEOUT_MS,
        }
    }
}

/// Outcome of a completed warm core restart.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CoreRestartOutcome {
    pub epoch_before: u32,
    pub epoch_after: u32,
    pub auto_resume: bool,
    pub status: RestartStatus,
}

/// Outcome of acknowledging sticky restart error flags (`W1C`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RestartClearOutcome {
    pub cleared_timeout: bool,
    pub cleared_overlap: bool,
    pub status: RestartStatus,
}

/// Register-level transport for `ingrid_bringup` (implemented for both
/// direct `Mmio` windows in unit tests and `GhrdHardware` `/dev/mem` access).
pub trait BringupBus {
    fn read_reg(&self, offset: u64) -> Result<u32, GhrdError>;
    fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError>;
}

impl BringupBus for Mmio {
    fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
        Ok(self.read32(offset as usize)?)
    }

    fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
        Ok(self.write32(offset as usize, value)?)
    }
}

impl BringupBus for Box<dyn BringupBus> {
    fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
        (**self).read_reg(offset)
    }

    fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
        (**self).write_reg(offset, value)
    }
}

/// Reusable `ingrid_bringup` protocol controller over any [`BringupBus`].
#[derive(Debug)]
pub struct BringupControl<B> {
    bus: B,
    clock: Arc<dyn WaitClock>,
}

impl BringupControl<Mmio> {
    /// Wraps an MMIO window covering `platform::BRINGUP_HPS_SPAN` bytes
    /// (for tests and future UIO-backed bring-up nodes).
    pub fn from_mmio(mmio: Mmio) -> Self {
        Self::new(mmio)
    }
}

impl<B: BringupBus> BringupControl<B> {
    pub fn new(bus: B) -> Self {
        Self::with_clock(bus, RealWaitClock::shared())
    }

    pub fn with_clock(bus: B, clock: Arc<dyn WaitClock>) -> Self {
        Self { bus, clock }
    }

    pub fn core_status(&self) -> Result<CoreControlState, GhrdError> {
        let control = self.bus.read_reg(platform::BRINGUP_CONTROL)?;
        let status = self.bus.read_reg(platform::BRINGUP_STATUS)?;
        Ok(CoreControlState {
            control,
            status,
            requested: core_release_requested(control),
            halted: core_status_halted(status),
            released: core_status_released(status),
        })
    }

    pub fn restart_status(&self) -> Result<RestartStatus, GhrdError> {
        let control = self.bus.read_reg(platform::BRINGUP_CONTROL)?;
        let status = self.bus.read_reg(platform::BRINGUP_STATUS)?;
        let restart_capable = (status & platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK) != 0;
        if !restart_capable {
            return Ok(RestartStatus::decode(control, status, 0, 0, 0));
        }
        let restart_status_raw = self.bus.read_reg(platform::BRINGUP_RESTART_STATUS)?;
        let epoch = self.bus.read_reg(platform::BRINGUP_RESTART_EPOCH)?;
        let timeout_cycles = self.bus.read_reg(platform::BRINGUP_RESTART_TIMEOUT)?;
        Ok(RestartStatus::decode(
            control,
            status,
            restart_status_raw,
            epoch,
            timeout_cycles,
        ))
    }

    pub fn restart_epoch(&self) -> Result<u32, GhrdError> {
        let status = self.restart_status()?;
        if !status.restart_capable {
            return Err(GhrdError::RestartUnsupported);
        }
        Ok(status.epoch)
    }

    pub fn restart_timeout_cycles(&self) -> Result<u32, GhrdError> {
        let status = self.restart_status()?;
        if !status.restart_capable {
            return Err(GhrdError::RestartUnsupported);
        }
        Ok(status.timeout_cycles)
    }

    pub fn set_restart_timeout_cycles(&self, cycles: u32) -> Result<u32, GhrdError> {
        let status = self.restart_status()?;
        if !status.restart_capable {
            return Err(GhrdError::RestartUnsupported);
        }
        if status.busy {
            return Err(GhrdError::RestartBusy);
        }
        self.bus
            .write_reg(platform::BRINGUP_RESTART_TIMEOUT, cycles)?;
        self.bus.read_reg(platform::BRINGUP_RESTART_TIMEOUT)
    }

    /// Clears sticky `ERR_TIMEOUT` and/or `ERR_OVERLAP` flags via W1C.
    /// Refuses clearing `ERR_TIMEOUT` while `STALL_ACTIVE == 1`.
    pub fn clear_restart_errors(
        &self,
        clear_timeout: bool,
        clear_overlap: bool,
    ) -> Result<RestartClearOutcome, GhrdError> {
        let before = self.restart_status()?;
        if !before.restart_capable {
            return Err(GhrdError::RestartUnsupported);
        }
        if clear_timeout && before.stall_active {
            return Err(GhrdError::RestartStalled {
                live_stage: before.live_stage,
            });
        }
        let mut mask = 0u32;
        if clear_timeout {
            mask |= platform::BRINGUP_RESTART_STATUS_ERR_TIMEOUT_MASK;
        }
        if clear_overlap {
            mask |= platform::BRINGUP_RESTART_STATUS_ERR_OVERLAP_MASK;
        }
        if mask != 0 {
            self.bus.write_reg(platform::BRINGUP_RESTART_STATUS, mask)?;
        }
        let after = self.restart_status()?;
        Ok(RestartClearOutcome {
            cleared_timeout: clear_timeout && !after.err_timeout,
            cleared_overlap: clear_overlap && !after.err_overlap,
            status: after,
        })
    }

    /// Issues the raw `RESTART_CTRL` write (`RESTART_REQ | optional AUTO_RESUME`).
    pub fn request_restart(&self, auto_resume: bool) -> Result<(), GhrdError> {
        let mut value = platform::BRINGUP_RESTART_CTRL_RESTART_REQ_MASK;
        if auto_resume {
            value |= platform::BRINGUP_RESTART_CTRL_AUTO_RESUME_MASK;
        }
        self.bus.write_reg(platform::BRINGUP_RESTART_CTRL, value)
    }

    /// Releases the core (`CONTROL.CORE_RELEASE = 1`), checking restart state
    /// first on restart-capable hardware so busy/timeout/parked conditions
    /// surface cleanly instead of silently failing.
    pub fn core_release(&self) -> Result<CoreControlState, GhrdError> {
        let control_before = self.bus.read_reg(platform::BRINGUP_CONTROL)?;
        let status_before = self.bus.read_reg(platform::BRINGUP_STATUS)?;
        let restart_capable = (status_before & platform::BRINGUP_STATUS_RESTART_CAPABLE_MASK) != 0;
        if restart_capable {
            let rs_before = self.restart_status()?;
            if rs_before.busy {
                return Err(GhrdError::RestartBusy);
            }
            if rs_before.err_timeout {
                return Err(GhrdError::RestartTimeout {
                    fault_stage: rs_before.fault_stage,
                    stall_active: rs_before.stall_active,
                });
            }
            if rs_before.fsm_state == BringupFsmState::Parked {
                return Err(GhrdError::RestartOverlap);
            }
        }
        if !core_release_requested(control_before) {
            self.bus
                .write_reg(platform::BRINGUP_CONTROL, core_release_write_value())?;
            let _ = self.clock.settle_after_core_release();
        }
        if restart_capable {
            let rs_after = self.restart_status()?;
            if rs_after.err_overlap {
                return Err(GhrdError::RestartOverlap);
            }
        }
        self.core_status()
    }

    /// Executes an HPS-requested repeatable warm core restart:
    /// checks `RESTART_CAPABLE`, rejects busy or unacknowledged errors,
    /// optionally updates `RESTART_TIMEOUT`, snapshots `RESTART_EPOCH`,
    /// writes `RESTART_CTRL`, and polls until `DONE` (verifying epoch advance)
    /// or a typed hardware/software timeout or overlap error.
    pub fn core_restart(
        &self,
        options: &CoreRestartOptions,
    ) -> Result<CoreRestartOutcome, GhrdError> {
        let before = self.restart_status()?;
        if !before.restart_capable {
            return Err(GhrdError::RestartUnsupported);
        }
        if before.busy {
            return Err(GhrdError::RestartBusy);
        }
        if before.err_timeout || before.err_overlap {
            return Err(GhrdError::RestartPendingError {
                err_timeout: before.err_timeout,
                err_overlap: before.err_overlap,
                stall_active: before.stall_active,
                fault_stage: before.fault_stage,
            });
        }
        if let Some(cycles) = options.hw_timeout_cycles {
            self.bus
                .write_reg(platform::BRINGUP_RESTART_TIMEOUT, cycles)?;
            let _ = self.bus.read_reg(platform::BRINGUP_RESTART_TIMEOUT)?;
        }
        let epoch_before = before.epoch;
        self.request_restart(options.auto_resume)?;

        let start_ns = self.clock.now_ns();
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(options.poll_timeout_ms));
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let st = self.restart_status()?;
            if st.err_timeout {
                return Err(GhrdError::RestartTimeout {
                    fault_stage: st.fault_stage,
                    stall_active: st.stall_active,
                });
            }
            if st.err_overlap {
                return Err(GhrdError::RestartOverlap);
            }
            if st.done && !st.busy {
                if st.epoch == epoch_before {
                    return Err(GhrdError::RestartEpochUnchanged { epoch: st.epoch });
                }
                let final_status = if options.auto_resume && self.clock.settle_after_core_release()
                {
                    self.restart_status()?
                } else {
                    st
                };
                return Ok(CoreRestartOutcome {
                    epoch_before,
                    epoch_after: final_status.epoch,
                    auto_resume: options.auto_resume,
                    status: final_status,
                });
            }
            if self.clock.now_ns() >= deadline_ns {
                return Err(GhrdError::RestartPollTimeout {
                    busy: st.busy,
                    stall_active: st.stall_active,
                    live_stage: st.live_stage,
                });
            }
            self.clock
                .sleep_poll(Duration::from_millis(RESTART_POLL_INTERVAL_MS));
        }
    }
}

pub fn ghrd_lw_bridge_enabled(reset_register: u32) -> bool {
    reset_register & GHRD_LW_BRIDGE_RESET_MASK == 0
}

pub fn ghrd_lw_bridge_deassert_value(reset_register: u32) -> u32 {
    reset_register & !GHRD_LW_BRIDGE_RESET_MASK
}

pub fn ghrd_other_bridges_are_reset(reset_register: u32) -> bool {
    reset_register & GHRD_OTHER_BRIDGES_RESET_MASK == GHRD_OTHER_BRIDGES_RESET_MASK
}

pub fn core_release_requested(control: u32) -> bool {
    control & (1u32 << CORE_RELEASE_BIT) != 0
}

pub fn core_release_write_value() -> u32 {
    1u32 << CORE_RELEASE_BIT
}

pub fn core_status_halted(status: u32) -> bool {
    status & (1u32 << CORE_HALTED_BIT) != 0
}

pub fn core_status_released(status: u32) -> bool {
    status & (1u32 << CORE_RELEASED_BIT) != 0
}

/// Checks that a UIO map is exactly the reviewed GHRD BRAM window.
pub fn matches_ghrd_bram_plan(plan: &MapPlan) -> bool {
    plan.physical_start == GHRD_BRAM_ADDR
        && plan.mappable_length == GHRD_BRAM_SIZE
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BridgeStatus {
    pub reset_register: u32,
    pub enabled: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SysIdInfo {
    pub id: u32,
    pub timestamp: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BridgeEnableOutcome {
    pub before: u32,
    pub reset_readback: u32,
    pub sysid: SysIdInfo,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CoreControlState {
    pub control: u32,
    pub status: u32,
    pub requested: bool,
    pub halted: bool,
    pub released: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LedReadback {
    pub raw: u32,
    pub value: u8,
}

pub struct GhrdHardware {
    dev_mem: DevMem,
}

impl GhrdHardware {
    pub fn new(dev_mem_path: impl Into<String>) -> Self {
        Self {
            dev_mem: DevMem::new(dev_mem_path),
        }
    }

    fn read32(&self, address: u64, label: &str) -> Result<u32, GhrdError> {
        let value = self
            .dev_mem
            .read32(address)
            .map_err(|err| GhrdError::IoContext(format!("cannot read {label}: {err}"), err))?;
        Ok(value)
    }

    fn write32(&self, address: u64, value: u32, label: &str) -> Result<(), GhrdError> {
        self.dev_mem
            .write32(address, value)
            .map_err(|err| GhrdError::IoContext(format!("cannot write {label}: {err}"), err))
    }

    /// Reads the bridge reset register and reports whether the lightweight
    /// bridge is enabled.
    pub fn bridge_status(&self) -> Result<BridgeStatus, GhrdError> {
        let reset_register = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        Ok(BridgeStatus {
            reset_register,
            enabled: ghrd_lw_bridge_enabled(reset_register),
        })
    }

    /// Reads the GHRD system ID and timestamp. Refuses when the lightweight
    /// bridge reset still asserts reset.
    pub fn sysid(&self) -> Result<SysIdInfo, GhrdError> {
        let reset_register = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        if !ghrd_lw_bridge_enabled(reset_register) {
            return Err(GhrdError::BridgeDisabled);
        }
        let id = self.read32(GHRD_SYSID_ADDR, "the GHRD system ID")?;
        let timestamp = self.read32(GHRD_SYSID_ADDR + 4, "the GHRD system ID timestamp")?;
        Ok(SysIdInfo { id, timestamp })
    }

    /// Enables the GHRD lightweight bridge with the in-tree SoCFPGA bridge
    /// driver's sequence: refuse if another HPS/FPGA bridge is out of reset,
    /// deassert the lightweight bridge bit, write the write-only L3 remap
    /// value, verify reset readback, then require matching GHRD SYSID.
    pub fn enable_bridge(&self) -> Result<BridgeEnableOutcome, GhrdError> {
        let before = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        if !ghrd_other_bridges_are_reset(before) {
            return Err(GhrdError::OtherBridgesNotReset(before));
        }
        let after = ghrd_lw_bridge_deassert_value(before);
        self.write32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            after,
            "the SoCFPGA bridge reset register",
        )?;
        self.write32(
            GHRD_L3_REMAP_ADDR,
            GHRD_L3_REMAP_ENABLED,
            "the SoCFPGA L3 remap register",
        )?;
        let reset_readback = self.read32(
            GHRD_LW_BRIDGE_RESET_ADDR,
            "the SoCFPGA bridge reset register",
        )?;
        if !ghrd_lw_bridge_enabled(reset_readback) {
            return Err(GhrdError::BridgeStillReset(reset_readback));
        }
        let id = self.read32(GHRD_SYSID_ADDR, "the GHRD system ID")?;
        let timestamp = self.read32(GHRD_SYSID_ADDR + 4, "the GHRD system ID timestamp")?;
        let sysid = SysIdInfo { id, timestamp };
        if sysid.id != GHRD_SYSID {
            return Err(GhrdError::BridgeSysIdMismatch {
                actual: sysid.id,
                expected: GHRD_SYSID,
            });
        }
        Ok(BridgeEnableOutcome {
            before,
            reset_readback,
            sysid,
        })
    }

    fn confirm_ghrd_sysid(&self) -> Result<SysIdInfo, GhrdError> {
        let info = self.sysid()?;
        if info.id != GHRD_SYSID {
            return Err(GhrdError::SysIdMismatch {
                actual: info.id,
                expected: GHRD_SYSID,
            });
        }
        Ok(info)
    }

    pub fn led_get(&self) -> Result<u8, GhrdError> {
        self.confirm_ghrd_sysid()?;
        let raw = self.read32(GHRD_LED_PIO_ADDR, "the GHRD LED PIO")?;
        Ok((raw & GHRD_LED_MASK) as u8)
    }

    pub fn led_set(&self, value: u8) -> Result<LedReadback, GhrdError> {
        if value as u32 > GHRD_LED_MASK {
            return Err(GhrdError::LedValueOutOfRange(value));
        }
        self.confirm_ghrd_sysid()?;
        self.write32(GHRD_LED_PIO_ADDR, value as u32, "the GHRD LED PIO")?;
        let readback = self.read32(GHRD_LED_PIO_ADDR, "the GHRD LED PIO readback")?;
        let masked = readback & GHRD_LED_MASK;
        if masked != value as u32 {
            return Err(GhrdError::LedReadbackMismatch {
                actual: masked,
                expected: value as u32,
            });
        }
        Ok(LedReadback {
            raw: readback,
            value: (masked as u8),
        })
    }

    fn bringup_control(&self) -> BringupControl<&Self> {
        BringupControl::new(self)
    }

    /// Sets CORE_RELEASE (write-one-to-set) unless already latched, checking
    /// restart state on restart-capable hardware, then reads CONTROL and
    /// STATUS back.
    pub fn core_release(&self) -> Result<CoreControlState, GhrdError> {
        self.bringup_control().core_release()
    }

    /// Reads CONTROL and STATUS and decodes the bits. Read-only.
    pub fn core_status(&self) -> Result<CoreControlState, GhrdError> {
        self.bringup_control().core_status()
    }

    /// Reads full bring-up + warm-restart status (`CONTROL`, `STATUS`,
    /// `RESTART_STATUS`, `RESTART_EPOCH`, `RESTART_TIMEOUT`).
    pub fn core_restart_status(&self) -> Result<RestartStatus, GhrdError> {
        self.bringup_control().restart_status()
    }

    /// Executes an HPS-requested repeatable warm core restart.
    pub fn core_restart(
        &self,
        options: &CoreRestartOptions,
    ) -> Result<CoreRestartOutcome, GhrdError> {
        self.bringup_control().core_restart(options)
    }

    /// Clears sticky `ERR_TIMEOUT` and/or `ERR_OVERLAP` restart error flags.
    pub fn core_restart_clear_errors(
        &self,
        clear_timeout: bool,
        clear_overlap: bool,
    ) -> Result<RestartClearOutcome, GhrdError> {
        self.bringup_control()
            .clear_restart_errors(clear_timeout, clear_overlap)
    }

    /// Configures `RESTART_TIMEOUT` in `clk_0` cycles and returns readback.
    pub fn core_restart_set_timeout(&self, cycles: u32) -> Result<u32, GhrdError> {
        self.bringup_control().set_restart_timeout_cycles(cycles)
    }
}

impl BringupBus for GhrdHardware {
    fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
        (&self).read_reg(offset)
    }

    fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
        (&self).write_reg(offset, value)
    }
}

impl BringupBus for &GhrdHardware {
    fn read_reg(&self, offset: u64) -> Result<u32, GhrdError> {
        let addr = platform::BRINGUP_HPS_PHYS_BASE + offset;
        let label = match offset {
            platform::BRINGUP_CONTROL => "the bring-up CONTROL register",
            platform::BRINGUP_STATUS => "the bring-up STATUS register",
            platform::BRINGUP_RESTART_STATUS => "the bring-up RESTART_STATUS register",
            platform::BRINGUP_RESTART_TIMEOUT => "the bring-up RESTART_TIMEOUT register",
            platform::BRINGUP_RESTART_EPOCH => "the bring-up RESTART_EPOCH register",
            _ => "the bring-up register",
        };
        self.read32(addr, label)
    }

    fn write_reg(&self, offset: u64, value: u32) -> Result<(), GhrdError> {
        let addr = platform::BRINGUP_HPS_PHYS_BASE + offset;
        let label = match offset {
            platform::BRINGUP_CONTROL => "the bring-up CONTROL register",
            platform::BRINGUP_RESTART_CTRL => "the bring-up RESTART_CTRL register",
            platform::BRINGUP_RESTART_STATUS => "the bring-up RESTART_STATUS register",
            platform::BRINGUP_RESTART_TIMEOUT => "the bring-up RESTART_TIMEOUT register",
            _ => "the bring-up register",
        };
        self.write32(addr, value, label)
    }
}
