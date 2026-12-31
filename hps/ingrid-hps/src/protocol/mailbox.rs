//! Modular Ingrid mailbox protocol (docs/19 §4).
//!
//! The implementation is deliberately isolated in this module so the mailbox
//! state-machine/protocol contract can be revisited without changing the
//! hardware primitives or the CLI. Register offsets come from the generated
//! platform constants (`build.py`/`pybuild.mapgen`), never copied by hand.
//!
//! Behaviour preserved during migration:
//! - devices are discovered by sysfs name (`ingrid-mbox`), never a hard-coded
//!   `/dev/uioN` index;
//! - the map must be the mailbox HPS window published by the generated map;
//! - 64-bit fields are two ordered 32-bit accesses through explicit `Mmio`;
//! - staging write/readback (`write_staging`) and the doorbell last;
//! - sequence is limited to the 32-bit REQ_META field;
//! - polled result waits use a real deadline, always perform at least one poll,
//!   and distinguish stale results from sticky OVERRUN/ACK_ERROR diagnostics.

use std::sync::Arc;
use std::time::Duration;

use crate::backend::{RealWaitClock, WaitClock};
use crate::config::BoundaryConfig;
use crate::error::{AccessError, MailboxError, UioError, WaitError};
use crate::irq::IrqWaiter;
use crate::linux::uio::{self, MappedMap};
use crate::mapping::{find_map_by_index, plan_map, MapPlan};
use crate::mmio::Mmio;
use crate::platform;

pub const DEVICE_NAME: &str = "ingrid-mbox";
pub const MAP_INDEX: usize = 0;
pub const DEFAULT_TIMEOUT_MS: u64 = 2000;
pub const POLL_INTERVAL_MS: u64 = 1;

pub const HANDOFF_STATE_ACCEPTED: u64 = 1;
pub const HANDOFF_STATE_REJECTED: u64 = 2;

pub fn handoff_state_name(state: u64) -> &'static str {
    match state {
        HANDOFF_STATE_ACCEPTED => "accepted",
        HANDOFF_STATE_REJECTED => "rejected",
        _ => "unknown",
    }
}

pub fn boot_reason_name(reason: u64) -> &'static str {
    match reason {
        platform::BOOT_REASON_NONE => "none",
        platform::BOOT_REASON_BAD_COMMAND => "bad_command",
        platform::BOOT_REASON_BAD_IMAGE => "bad_image",
        platform::BOOT_REASON_BAD_ENTRY => "bad_entry",
        platform::BOOT_REASON_UNEXPECTED => "unexpected",
        platform::BOOT_REASON_ACK_MISMATCH => "ack_mismatch",
        platform::BOOT_REASON_PAYLOAD_ACTIVE => "payload_active",
        platform::BOOT_REASON_INTERNAL => "internal",
        _ => "unknown",
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CoreResult {
    None,
    Accepted,
    Rejected,
    Unknown(u64),
}

impl CoreResult {
    pub fn decode(raw: u64) -> Self {
        match raw & platform::MBOX_CORE_STATUS_RESULT_MASK {
            platform::MBOX_RESULT_NONE => CoreResult::None,
            platform::MBOX_RESULT_ACCEPTED => CoreResult::Accepted,
            platform::MBOX_RESULT_REJECTED => CoreResult::Rejected,
            other => CoreResult::Unknown(other),
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            CoreResult::None => "none",
            CoreResult::Accepted => "accepted",
            CoreResult::Rejected => "rejected",
            CoreResult::Unknown(_) => "unknown",
        }
    }

    pub fn code(self) -> u64 {
        match self {
            CoreResult::None => 0,
            CoreResult::Accepted => 1,
            CoreResult::Rejected => 2,
            CoreResult::Unknown(value) => value,
        }
    }
}

/// Decoded IRQ_STATUS (docs/19 §4.2).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IrqStatus {
    pub raw: u64,
    pub pending: bool,
    pub overrun: bool,
    pub ack_error: bool,
    pub pending_seq: u64,
}

impl IrqStatus {
    pub fn decode(raw: u64) -> Self {
        Self {
            raw,
            pending: (raw & (1u64 << platform::MBOX_IRQ_PENDING_BIT)) != 0,
            overrun: (raw & (1u64 << platform::MBOX_IRQ_OVERRUN_BIT)) != 0,
            ack_error: (raw & (1u64 << platform::MBOX_IRQ_ACK_ERROR_BIT)) != 0,
            pending_seq: raw >> platform::MBOX_IRQ_PENDING_SEQ_SHIFT,
        }
    }
}

/// Decoded CORE_STATUS (docs/19 §4.2).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CoreStatus {
    pub raw: u64,
    pub ready: bool,
    pub busy: bool,
    pub result: CoreResult,
    pub reason: u64,
    pub seq: u64,
}

impl CoreStatus {
    pub fn decode(raw: u64) -> Self {
        Self {
            raw,
            ready: (raw & (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)) != 0,
            busy: (raw & (1u64 << platform::MBOX_CORE_STATUS_BUSY_BIT)) != 0,
            result: CoreResult::decode(
                (raw >> platform::MBOX_CORE_STATUS_RESULT_SHIFT)
                    & platform::MBOX_CORE_STATUS_RESULT_MASK,
            ),
            reason: (raw >> platform::MBOX_CORE_STATUS_REASON_SHIFT)
                & platform::MBOX_CORE_STATUS_REASON_MASK,
            seq: raw >> platform::MBOX_CORE_STATUS_SEQ_SHIFT,
        }
    }

    pub fn result_name(&self) -> &'static str {
        self.result.name()
    }

    pub fn reason_name(&self) -> &'static str {
        boot_reason_name(self.reason)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Caps {
    pub raw: u64,
    pub version: u16,
    pub stage_shadow: bool,
    pub seq_ack: bool,
    pub overrun_flag: bool,
    pub ack_error_flag: bool,
    pub doorbell_count: bool,
    pub hps_notify: bool,
}

impl Caps {
    pub fn decode(raw: u64) -> Self {
        Self {
            raw,
            version: (raw & 0xFFFF) as u16,
            stage_shadow: (raw & (1u64 << 16)) != 0,
            seq_ack: (raw & (1u64 << 17)) != 0,
            overrun_flag: (raw & (1u64 << 18)) != 0,
            ack_error_flag: (raw & (1u64 << 19)) != 0,
            doorbell_count: (raw & (1u64 << 20)) != 0,
            hps_notify: (raw & (1u64 << platform::MBOX_CAPS_HPS_NOTIFY_BIT)) != 0,
        }
    }
}

/// Decoded `HPS_NOTIFY` (offset `0x58`): low bit is the active-high level
/// driving `irq_hps`, high 32 bits are the wrapping monotonic count of
/// accepted core-to-HPS notifications since reset.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HpsNotifyStatus {
    pub raw: u64,
    pub pending: bool,
    pub count: u32,
}

impl HpsNotifyStatus {
    pub fn decode(raw: u64) -> Self {
        Self {
            raw,
            pending: (raw & (1u64 << platform::MBOX_HPS_NOTIFY_PENDING_BIT)) != 0,
            count: (raw >> platform::MBOX_HPS_NOTIFY_COUNT_SHIFT) as u32,
        }
    }
}

/// Result of waiting for a generic core-to-HPS notification event.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HpsNotifyEvent {
    /// Register state sampled when the notification was observed.
    pub status_before_ack: HpsNotifyStatus,
    /// `HPS_NOTIFY.PENDING` read back after optional W1C acknowledgement
    /// (`true` when not acknowledged or when a concurrent new event arrived).
    pub pending_after_ack: bool,
    /// Cumulative UIO kernel IRQ count if the call blocked on an interrupt.
    pub uio_irq_count: Option<u32>,
    /// Whether the call actually waited on the UIO interrupt handle.
    pub waited_on_irq: bool,
}

/// Requested wait strategy for mailbox result waits and `boot run`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum WaitMode {
    /// Use UIO IRQ waiting when hardware (`CAPS.hps_notify`) and `/dev/uioN`
    /// interrupt delivery are available; fall back to polling on legacy
    /// bitstreams or IRQ-less DTBs (`UIO_IRQ_NONE`).
    #[default]
    Auto,
    /// Require UIO IRQ waiting; fail explicitly if hardware or kernel IRQ
    /// support is unavailable (never silently poll).
    Irq,
    /// Poll `CORE_STATUS`/`IRQ_STATUS` without using the UIO interrupt path.
    Poll,
}

impl WaitMode {
    pub fn name(self) -> &'static str {
        match self {
            WaitMode::Auto => "auto",
            WaitMode::Irq => "irq",
            WaitMode::Poll => "poll",
        }
    }
}

/// Actual wait mechanism used by a completed wait operation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WaitStrategyUsed {
    Irq,
    Poll,
    PolledFallback,
}

impl WaitStrategyUsed {
    pub fn name(self) -> &'static str {
        match self {
            WaitStrategyUsed::Irq => "irq",
            WaitStrategyUsed::Poll => "poll",
            WaitStrategyUsed::PolledFallback => "poll (fallback)",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Staging {
    pub entry_pc: u64,
    pub img_base: u64,
    pub img_len: u64,
    pub cmd: u64,
    pub flags: u32,
    pub seq: u64,
}

#[derive(Debug)]
pub struct Mailbox {
    _mapped: Option<MappedMap>,
    pub mmio: Mmio,
    pub index: usize,
    pub plan: Option<MapPlan>,
    pub device_name: String,
    clock: Arc<dyn WaitClock>,
}

impl Mailbox {
    /// Opens `ingrid-mbox` by sysfs name, map 0, with the generated
    /// `MAILBOX_CORE_SPAN` resource length and verifies the HPS window.
    pub fn open(config: &BoundaryConfig, device_name: &str) -> Result<Self, MailboxError> {
        tracing::debug!(device_name, sysfs_root = %config.sysfs_root, dev_root = %config.dev_root, "opening mailbox device");
        let devices = uio::discover_io_devices(&config.sysfs_root)?;
        let idx = uio::find_device_by_name(&devices, device_name)?;
        let device = &devices[idx];
        let map = find_map_by_index(device, MAP_INDEX)?;
        let page_size = uio::page_size();
        let plan = plan_map(map, page_size)?;
        if plan.physical_start != platform::MAILBOX_HPS_PHYS_BASE {
            return Err(MailboxError::MapWindowMismatch);
        }
        let mapped = uio::open_map_in(
            &config.dev_root,
            device,
            MAP_INDEX,
            page_size,
            platform::MAILBOX_CORE_SPAN,
        )?;
        let mmio = mapped.mmio();
        Ok(Self {
            _mapped: Some(mapped),
            mmio,
            index: device.index,
            plan: Some(plan),
            device_name: device_name.to_string(),
            clock: RealWaitClock::shared(),
        })
    }

    /// Wraps an existing MMIO window over the register file (advanced/test
    /// instantiation). The window must cover `MAILBOX_CORE_SPAN` bytes.
    pub fn from_mmio(mmio: Mmio) -> Self {
        Self::from_mmio_with_clock(mmio, RealWaitClock::shared())
    }

    /// Wraps an existing MMIO window with an explicit [`WaitClock`].
    pub fn from_mmio_with_clock(mmio: Mmio, clock: Arc<dyn WaitClock>) -> Self {
        Self {
            _mapped: None,
            mmio,
            index: 0,
            plan: None,
            device_name: DEVICE_NAME.to_string(),
            clock,
        }
    }

    pub(crate) fn from_backend_parts(
        mmio: Mmio,
        index: usize,
        plan: Option<MapPlan>,
        device_name: String,
        clock: Arc<dyn WaitClock>,
    ) -> Self {
        Self {
            _mapped: None,
            mmio,
            index,
            plan,
            device_name,
            clock,
        }
    }

    pub fn read_id_raw(&self) -> Result<u64, AccessError> {
        self.mmio.read64(platform::MBOX_ID as usize)
    }

    pub fn read_caps_raw(&self) -> Result<u64, AccessError> {
        self.mmio.read64(platform::MBOX_CAPS as usize)
    }

    /// Reads ID and refuses anything that is not the Ingrid mailbox.
    pub fn id(&self) -> Result<u64, MailboxError> {
        let value = self
            .mmio
            .read64(platform::MBOX_ID as usize)
            .map_err(MailboxError::Access)?;
        if value != platform::MBOX_ID_VALUE {
            return Err(MailboxError::NotIngridMbox);
        }
        Ok(value)
    }

    /// Verifies ID and CAPS version, returning decoded CAPS. Feature bits are
    /// decoded, not required to equal the generated golden value.
    pub fn caps(&self) -> Result<Caps, MailboxError> {
        self.id()?;
        let raw = self
            .mmio
            .read64(platform::MBOX_CAPS as usize)
            .map_err(MailboxError::Access)?;
        let decoded = Caps::decode(raw);
        let expected_version: u16 = (platform::MBOX_CAPS_VALUE & 0xFFFF) as u16;
        if decoded.version != expected_version {
            return Err(MailboxError::NotIngridMbox);
        }
        Ok(decoded)
    }

    pub fn irq_status(&self) -> Result<IrqStatus, AccessError> {
        Ok(IrqStatus::decode(
            self.mmio.read64(platform::MBOX_IRQ_STATUS as usize)?,
        ))
    }

    pub fn core_status(&self) -> Result<CoreStatus, AccessError> {
        Ok(CoreStatus::decode(
            self.mmio.read64(platform::MBOX_CORE_STATUS as usize)?,
        ))
    }

    pub fn doorbell_count(&self) -> Result<u64, AccessError> {
        self.mmio.read64(platform::MBOX_DOORBELL_COUNT as usize)
    }

    fn require_hps_notify(&self) -> Result<(), MailboxError> {
        if !self.caps()?.hps_notify {
            return Err(MailboxError::HpsNotificationUnsupported);
        }
        Ok(())
    }

    fn require_hps_notify_for_wait(&self) -> Result<(), WaitError> {
        match self.caps() {
            Ok(caps) if caps.hps_notify => Ok(()),
            Ok(_) => Err(WaitError::HpsNotificationUnsupported),
            Err(MailboxError::NotIngridMbox) => Err(WaitError::NotIngridMbox),
            Err(MailboxError::Access(err)) => Err(WaitError::Access(err)),
            Err(_) => Err(WaitError::NotIngridMbox),
        }
    }

    /// Reads the full `HPS_NOTIFY` register (`PENDING` bit 0 + 32-bit
    /// monotonic `NOTIFY_COUNT` in bits `[63:32]`).
    pub fn hps_notify_status(&self) -> Result<HpsNotifyStatus, MailboxError> {
        self.require_hps_notify()?;
        let raw = self.mmio.read64(platform::MBOX_HPS_NOTIFY as usize)?;
        Ok(HpsNotifyStatus::decode(raw))
    }

    /// Reads `HPS_NOTIFY.PENDING` (single 32-bit read of the low word).
    pub fn hps_notify_pending(&self) -> Result<bool, MailboxError> {
        self.require_hps_notify()?;
        let lo = self.mmio.read32(platform::MBOX_HPS_NOTIFY as usize)?;
        Ok((lo & (1u32 << platform::MBOX_HPS_NOTIFY_PENDING_BIT)) != 0)
    }

    fn acknowledge_hps_notify_unchecked(&self) -> Result<bool, AccessError> {
        let mask = 1u32 << platform::MBOX_HPS_NOTIFY_PENDING_BIT;
        // W1C clears `hps_pending` on clk_0; the mandatory MMIO readback (both
        // separated by `dmb sy` inside `Mmio`) ensures the write has drained
        // through the lightweight bridge and `irq_hps` has deasserted before
        // userspace unmasks the GIC via UIO, while also reporting if a
        // simultaneous/immediate new core event already re-asserted the flag.
        self.mmio
            .write32(platform::MBOX_HPS_NOTIFY as usize, mask)?;
        let readback = self.mmio.read32(platform::MBOX_HPS_NOTIFY as usize)?;
        Ok((readback & mask) != 0)
    }

    /// Acknowledges (W1C) the core-to-HPS notification level and reads it back
    /// before re-arming UIO. Returns `true` if the level is still asserted
    /// (e.g., a concurrent new core event arrived on or after the W1C edge).
    pub fn acknowledge_hps_notify(&self) -> Result<bool, MailboxError> {
        self.require_hps_notify()?;
        Ok(self.acknowledge_hps_notify_unchecked()?)
    }

    pub fn read_staging(&self) -> Result<Staging, AccessError> {
        let entry_pc = self.mmio.read64(platform::MBOX_ENTRY_PC as usize)?;
        let img_base = self.mmio.read64(platform::MBOX_IMG_BASE as usize)?;
        let img_len = self.mmio.read64(platform::MBOX_IMG_LEN as usize)?;
        let req_meta = self.mmio.read64(platform::MBOX_REQ_META as usize)?;
        Ok(Staging {
            entry_pc,
            img_base,
            img_len,
            cmd: req_meta & platform::MBOX_REQ_META_CMD_MASK,
            flags: ((req_meta >> platform::MBOX_REQ_META_FLAGS_SHIFT)
                & platform::MBOX_REQ_META_FLAGS_MASK) as u32,
            seq: req_meta >> platform::MBOX_REQ_META_SEQ_SHIFT,
        })
    }

    fn check_sequence(seq: u64) -> Result<(), MailboxError> {
        if seq > u32::MAX as u64 {
            return Err(MailboxError::SequenceOutOfRange);
        }
        Ok(())
    }

    fn check_flags(flags: u32) -> Result<(), MailboxError> {
        if u64::from(flags) > platform::MBOX_REQ_META_FLAGS_MASK {
            return Err(MailboxError::FlagsOutOfRange);
        }
        Ok(())
    }

    fn pack_req_meta(cmd: u64, flags: u32, seq: u64) -> u64 {
        (seq << platform::MBOX_REQ_META_SEQ_SHIFT)
            | ((u64::from(flags) & platform::MBOX_REQ_META_FLAGS_MASK)
                << platform::MBOX_REQ_META_FLAGS_SHIFT)
            | (cmd & platform::MBOX_REQ_META_CMD_MASK)
    }

    /// Writes the four staging fields only (no readback) with `flags == 0`.
    pub fn stage_request(
        &self,
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        seq: u64,
    ) -> Result<(), MailboxError> {
        self.stage_request_with_flags(entry_pc, img_base, img_len, cmd, 0, seq)
    }

    /// Writes the four staging fields with an explicit 24-bit `REQ_META[31:8]`
    /// `flags` / `event_id` field (no readback).
    pub fn stage_request_with_flags(
        &self,
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        flags: u32,
        seq: u64,
    ) -> Result<(), MailboxError> {
        Self::check_sequence(seq)?;
        Self::check_flags(flags)?;
        let req_meta = Self::pack_req_meta(cmd, flags, seq);
        self.mmio
            .write64(platform::MBOX_ENTRY_PC as usize, entry_pc)
            .map_err(MailboxError::Access)?;
        self.mmio
            .write64(platform::MBOX_IMG_BASE as usize, img_base)
            .map_err(MailboxError::Access)?;
        self.mmio
            .write64(platform::MBOX_IMG_LEN as usize, img_len)
            .map_err(MailboxError::Access)?;
        self.mmio
            .write64(platform::MBOX_REQ_META as usize, req_meta)
            .map_err(MailboxError::Access)?;
        Ok(())
    }

    /// Reads staging fields back and compares (`flags == 0`); refusal is `StagingMismatch`.
    pub fn verify_staging(
        &self,
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        seq: u64,
    ) -> Result<(), MailboxError> {
        self.verify_staging_with_flags(entry_pc, img_base, img_len, cmd, 0, seq)
    }

    /// Reads staging fields back and compares including 24-bit `flags`.
    pub fn verify_staging_with_flags(
        &self,
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        flags: u32,
        seq: u64,
    ) -> Result<(), MailboxError> {
        Self::check_sequence(seq)?;
        Self::check_flags(flags)?;
        let staged = self
            .read_staging()
            .map_err(MailboxError::Access)?;
        let expected_meta = Self::pack_req_meta(cmd, flags, seq);
        let staged_meta = Self::pack_req_meta(staged.cmd, staged.flags, staged.seq);
        if staged.entry_pc != entry_pc
            || staged.img_base != img_base
            || staged.img_len != img_len
            || staged_meta != expected_meta
        {
            return Err(MailboxError::StagingMismatch);
        }
        Ok(())
    }

    /// Writes staging fields (two ordered 32-bit stores each, `flags == 0`) and
    /// verifies readback.
    pub fn write_staging(
        &self,
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        seq: u64,
    ) -> Result<(), MailboxError> {
        self.write_staging_with_flags(entry_pc, img_base, img_len, cmd, 0, seq)
    }

    /// Writes staging fields including 24-bit `REQ_META[31:8]` flags and
    /// verifies readback. Call `ring_doorbell` only after any payload memory
    /// write is separately verified.
    pub fn write_staging_with_flags(
        &self,
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        flags: u32,
        seq: u64,
    ) -> Result<(), MailboxError> {
        tracing::debug!(
            entry_pc,
            img_base,
            img_len,
            cmd,
            flags,
            seq,
            "staging and verifying mailbox request fields"
        );
        self.stage_request_with_flags(entry_pc, img_base, img_len, cmd, flags, seq)?;
        self.verify_staging_with_flags(entry_pc, img_base, img_len, cmd, flags, seq)
    }

    /// Rings the doorbell: one 32-bit store. Hardware latches the four staging
    /// fields into shadow when PENDING is clear (OVERRUN otherwise).
    pub fn ring_doorbell(&self) -> Result<(), MailboxError> {
        self.mmio
            .write32(platform::MBOX_DOORBELL as usize, 1)
            .map_err(MailboxError::Access)
    }

    /// Polls `IRQ_STATUS` until `PENDING == 0` (meaning the core/M-monitor has
    /// acknowledged the previous doorbell and a new doorbell can be rung
    /// without causing `OVERRUN`).
    pub fn wait_doorbell_idle(&self, timeout_ms: u64) -> Result<IrqStatus, WaitError> {
        let start_ns = self.clock.now_ns();
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let irq = self.irq_status().map_err(WaitError::Access)?;
            if irq.overrun {
                return Err(WaitError::DoorbellOverrun);
            }
            if irq.ack_error {
                return Err(WaitError::AckError);
            }
            if !irq.pending {
                return Ok(irq);
            }
            if self.clock.now_ns() >= deadline_ns {
                return Err(WaitError::Timeout);
            }
            self.clock
                .sleep_poll(Duration::from_millis(POLL_INTERVAL_MS));
        }
    }

    /// Non-blocking typed mailbox event submission (`MBOX_CMD_EVENT = 3`).
    ///
    /// Wire mapping (`#67`/`#71`):
    /// - `REQ_META = (seq << 32) | ((event_id & 0xFFFFFF) << 8) | MBOX_CMD_EVENT`
    /// - `IMG_BASE = arg0` (e.g. `USB_TX_BUF` offset)
    /// - `IMG_LEN  = arg1` (e.g. payload byte length)
    /// - `ENTRY_PC = arg2` (e.g. transfer cookie; typed value only, never executed)
    ///
    /// Returns `Ok(false)` without writing staging registers or ringing the
    /// doorbell when `IRQ_STATUS.PENDING` is already set (avoiding `OVERRUN`).
    pub fn try_send_event(
        &self,
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
        seq: u64,
    ) -> Result<bool, MailboxError> {
        Self::check_sequence(seq)?;
        Self::check_flags(event_id)?;
        if self.irq_status()?.pending {
            return Ok(false);
        }
        self.write_staging_with_flags(arg2, arg0, arg1, platform::MBOX_CMD_EVENT, event_id, seq)?;
        self.ring_doorbell()?;
        Ok(true)
    }

    /// Waits for `IRQ_STATUS.PENDING == 0`, stages and rings `MBOX_CMD_EVENT`,
    /// and optionally waits for the M-mode monitor to acknowledge the doorbell.
    #[allow(clippy::too_many_arguments)]
    pub fn send_event(
        &self,
        event_id: u32,
        arg0: u64,
        arg1: u64,
        arg2: u64,
        seq: u64,
        timeout_ms: u64,
        wait_for_ack: bool,
    ) -> Result<(), WaitError> {
        if seq > u32::MAX as u64 {
            return Err(WaitError::SequenceOutOfRange);
        }
        if u64::from(event_id) > platform::MBOX_REQ_META_FLAGS_MASK {
            return Err(WaitError::Access(AccessError::AccessOutOfBounds));
        }
        self.wait_doorbell_idle(timeout_ms)?;
        self.write_staging_with_flags(arg2, arg0, arg1, platform::MBOX_CMD_EVENT, event_id, seq)
            .map_err(|err| match err {
                MailboxError::Access(acc) => WaitError::Access(acc),
                MailboxError::SequenceOutOfRange => WaitError::SequenceOutOfRange,
                _ => WaitError::NotIngridMbox,
            })?;
        self.ring_doorbell().map_err(|err| match err {
            MailboxError::Access(acc) => WaitError::Access(acc),
            _ => WaitError::NotIngridMbox,
        })?;
        if wait_for_ack {
            self.wait_doorbell_idle(timeout_ms)?;
        }
        Ok(())
    }

    /// Checks authoritative `CORE_STATUS` (with torn-read double-read confirm)
    /// and `IRQ_STATUS` diagnostics once. Returns `Ok(Some(status))` when a
    /// matching result is published, `Ok(None)` when still in flight.
    fn sample_result(&self, seq: u64) -> Result<Option<CoreStatus>, WaitError> {
        let mut status = self.core_status().map_err(WaitError::Access)?;
        if status.result != CoreResult::None && status.seq == seq {
            // The HPS view reads the 64-bit register as two ordered
            // 32-bit halves. Confirm that a matching result was not a
            // torn old-low/new-high sample across a core status update.
            let confirm = self.core_status().map_err(WaitError::Access)?;
            if confirm.raw == status.raw {
                return Ok(Some(confirm));
            }
            status = confirm;
        }
        let irq = self.irq_status().map_err(WaitError::Access)?;
        if irq.overrun {
            return Err(WaitError::DoorbellOverrun);
        }
        if irq.ack_error {
            return Err(WaitError::AckError);
        }
        if status.result != CoreResult::None
            && status.seq != seq
            && irq.pending_seq != seq
        {
            // Confirm this was not a torn low/high 32-bit read across a
            // concurrent 64-bit CORE_STATUS update before reporting StaleResult.
            let confirm = self.core_status().map_err(WaitError::Access)?;
            if confirm.raw == status.raw {
                return Err(WaitError::StaleResult);
            }
        }
        Ok(None)
    }

    fn sample_ready(&self) -> Result<Option<CoreStatus>, WaitError> {
        let status = self.core_status().map_err(WaitError::Access)?;
        if status.ready {
            let confirm = self.core_status().map_err(WaitError::Access)?;
            if confirm.raw == status.raw {
                return Ok(Some(confirm));
            }
        }
        Ok(None)
    }

    fn wait_result_budget_ns(&self, seq: u64, budget_ns: u64) -> Result<CoreStatus, WaitError> {
        if seq > u32::MAX as u64 {
            return Err(WaitError::SequenceOutOfRange);
        }
        let start_ns = self.clock.now_ns();
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            if let Some(status) = self.sample_result(seq)? {
                return Ok(status);
            }
            if self.clock.now_ns() >= deadline_ns {
                return Err(WaitError::Timeout);
            }
            self.clock
                .sleep_poll(Duration::from_millis(POLL_INTERVAL_MS));
        }
    }

    /// Polls CORE_STATUS and IRQ_STATUS until the core publishes a matching
    /// result, with a real deadline and at least one poll. Sticky OVERRUN /
    /// ACK_ERROR diagnostics are surfaced as errors; an expired deadline is
    /// Timeout; a result for another sequence is StaleResult only when no
    /// matching request remains pending.
    ///
    /// Use [`Self::wait_result_irq`] or [`Self::wait_result_with_mode`] for
    /// UIO interrupt-driven waiting with optional polling fallback.
    pub fn wait_result(&self, seq: u64, timeout_ms: u64) -> Result<CoreStatus, WaitError> {
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        self.wait_result_budget_ns(seq, budget_ns)
    }

    fn wait_result_irq_budget_ns<W: IrqWaiter + ?Sized>(
        &self,
        seq: u64,
        budget_ns: u64,
        waiter: &W,
    ) -> Result<CoreStatus, WaitError> {
        if seq > u32::MAX as u64 {
            return Err(WaitError::SequenceOutOfRange);
        }
        self.require_hps_notify_for_wait()?;
        let start_ns = self.clock.now_ns();
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let still_pending = self
                .acknowledge_hps_notify_unchecked()
                .map_err(WaitError::Access)?;
            if let Some(status) = self.sample_result(seq)? {
                return Ok(status);
            }
            let now_ns = self.clock.now_ns();
            if now_ns >= deadline_ns {
                return Err(WaitError::Timeout);
            }
            if still_pending {
                continue;
            }
            waiter.enable_irq().map_err(WaitError::Irq)?;
            let remaining_ns = deadline_ns.saturating_sub(self.clock.now_ns());
            match waiter.wait_irq(Some(Duration::from_nanos(remaining_ns))) {
                Ok(_count) => continue,
                Err(UioError::IrqTimeout) => {
                    if let Some(status) = self.sample_result(seq)? {
                        return Ok(status);
                    }
                    return Err(WaitError::Timeout);
                }
                Err(err) => return Err(WaitError::Irq(err)),
            }
        }
    }

    /// Race-free UIO interrupt wait for a sequence-matched mailbox result.
    ///
    /// Ordering per iteration (accounts for `uio_pdrv_genirq` mask-on-delivery
    /// and active-high level semantics):
    /// 1. W1C `HPS_NOTIFY` + mandatory MMIO readback (drains write and checks
    ///    concurrent core set).
    /// 2. Check authoritative `CORE_STATUS` (torn-read confirmed) and
    ///    `IRQ_STATUS` diagnostics.
    /// 3. If still unsatisfied and readback reported a concurrent new event,
    ///    loop immediately without sleeping (bounded by `deadline`).
    /// 4. Re-arm UIO (`enable_irq`) and block in `wait_irq(remaining)`.
    ///    If a new event arrived after step 1, the held level immediately
    ///    triggers the GIC upon unmask so no wakeup can be lost.
    pub fn wait_result_irq<W: IrqWaiter + ?Sized>(
        &self,
        seq: u64,
        timeout_ms: u64,
        waiter: &W,
    ) -> Result<CoreStatus, WaitError> {
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        self.wait_result_irq_budget_ns(seq, budget_ns, waiter)
    }

    fn wait_ready_budget_ns(&self, budget_ns: u64) -> Result<CoreStatus, WaitError> {
        let start_ns = self.clock.now_ns();
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            if let Some(status) = self.sample_ready()? {
                return Ok(status);
            }
            let irq = self.irq_status().map_err(WaitError::Access)?;
            if irq.overrun {
                return Err(WaitError::DoorbellOverrun);
            }
            if irq.ack_error {
                return Err(WaitError::AckError);
            }
            if self.clock.now_ns() >= deadline_ns {
                return Err(WaitError::Timeout);
            }
            self.clock
                .sleep_poll(Duration::from_millis(POLL_INTERVAL_MS));
        }
    }

    /// Polls `CORE_STATUS.CORE_READY` until the bootloader publishes ready
    /// (for example after core release or warm restart), with a real bounded
    /// deadline and at least one poll.
    pub fn wait_ready(&self, timeout_ms: u64) -> Result<CoreStatus, WaitError> {
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        self.wait_ready_budget_ns(budget_ns)
    }

    fn wait_ready_irq_budget_ns<W: IrqWaiter + ?Sized>(
        &self,
        budget_ns: u64,
        waiter: &W,
    ) -> Result<CoreStatus, WaitError> {
        self.require_hps_notify_for_wait()?;
        let start_ns = self.clock.now_ns();
        let deadline_ns = start_ns.saturating_add(budget_ns);
        loop {
            let still_pending = self
                .acknowledge_hps_notify_unchecked()
                .map_err(WaitError::Access)?;
            if let Some(status) = self.sample_ready()? {
                return Ok(status);
            }
            let irq = self.irq_status().map_err(WaitError::Access)?;
            if irq.overrun {
                return Err(WaitError::DoorbellOverrun);
            }
            if irq.ack_error {
                return Err(WaitError::AckError);
            }
            let now_ns = self.clock.now_ns();
            if now_ns >= deadline_ns {
                return Err(WaitError::Timeout);
            }
            if still_pending {
                continue;
            }
            waiter.enable_irq().map_err(WaitError::Irq)?;
            let remaining_ns = deadline_ns.saturating_sub(self.clock.now_ns());
            match waiter.wait_irq(Some(Duration::from_nanos(remaining_ns))) {
                Ok(_count) => continue,
                Err(UioError::IrqTimeout) => {
                    if let Some(status) = self.sample_ready()? {
                        return Ok(status);
                    }
                    return Err(WaitError::Timeout);
                }
                Err(err) => return Err(WaitError::Irq(err)),
            }
        }
    }

    /// Race-free UIO interrupt wait for `CORE_STATUS.CORE_READY` (e.g., after
    /// core release or warm restart).
    pub fn wait_ready_irq<W: IrqWaiter + ?Sized>(
        &self,
        timeout_ms: u64,
        waiter: &W,
    ) -> Result<CoreStatus, WaitError> {
        let budget_ns = self
            .clock
            .scale_timeout_ns(Duration::from_millis(timeout_ms));
        self.wait_ready_irq_budget_ns(budget_ns, waiter)
    }

    /// Waits for `CORE_STATUS.CORE_READY` using the requested [`WaitMode`],
    /// returning both the status and the strategy actually used.
    pub fn wait_ready_with_mode(
        &self,
        timeout_ms: u64,
        mode: WaitMode,
        waiter: Option<&dyn IrqWaiter>,
    ) -> Result<(CoreStatus, WaitStrategyUsed), WaitError> {
        match mode {
            WaitMode::Poll => Ok((self.wait_ready(timeout_ms)?, WaitStrategyUsed::Poll)),
            WaitMode::Irq => {
                let waiter = waiter.ok_or(WaitError::Irq(UioError::IrqNotAvailable))?;
                let status = self.wait_ready_irq(timeout_ms, waiter)?;
                Ok((status, WaitStrategyUsed::Irq))
            }
            WaitMode::Auto => {
                let start_ns = self.clock.now_ns();
                let total_budget_ns = self
                    .clock
                    .scale_timeout_ns(Duration::from_millis(timeout_ms));
                if let Some(waiter) = waiter {
                    match self.wait_ready_irq_budget_ns(total_budget_ns, waiter) {
                        Ok(status) => return Ok((status, WaitStrategyUsed::Irq)),
                        Err(
                            WaitError::HpsNotificationUnsupported
                            | WaitError::Irq(
                                UioError::IrqNotAvailable | UioError::IrqControlUnsupported,
                            ),
                        ) => {
                            tracing::info!(
                                "UIO mailbox IRQ unavailable while waiting for CORE_READY; falling back to polling"
                            );
                        }
                        Err(other) => return Err(other),
                    }
                }
                let elapsed_ns = self.clock.now_ns().saturating_sub(start_ns);
                let rem_ns = total_budget_ns.saturating_sub(elapsed_ns);
                let status = self.wait_ready_budget_ns(rem_ns)?;
                Ok((status, WaitStrategyUsed::PolledFallback))
            }
        }
    }

    /// Waits for a generic core-to-HPS notification event (including
    /// unsolicited payload notifications).
    ///
    /// - When `clear_stale_first` is `true`, clears any pre-existing pending
    ///   flag once before waiting (if a concurrent event arrives on the same
    ///   edge, set-wins-over-clear preserves it and step 1 observes it).
    /// - Loops past stale kernel `idev->event` counts if `HPS_NOTIFY.PENDING`
    ///   is clear, preventing spurious false positives.
    /// - When `ack_on_receive` is `true`, clears `HPS_NOTIFY` with mandatory
    ///   readback before returning `HpsNotifyEvent`.
    pub fn wait_hps_notify<W: IrqWaiter + ?Sized>(
        &self,
        waiter: &W,
        timeout: Option<Duration>,
        clear_stale_first: bool,
        ack_on_receive: bool,
    ) -> Result<HpsNotifyEvent, WaitError> {
        self.require_hps_notify_for_wait()?;
        let deadline_ns = timeout.map(|t| {
            let start = self.clock.now_ns();
            let budget = self.clock.scale_timeout_ns(t);
            start.saturating_add(budget)
        });
        if clear_stale_first {
            let _ = self
                .acknowledge_hps_notify_unchecked()
                .map_err(WaitError::Access)?;
        }
        let mut uio_irq_count: Option<u32> = None;
        let mut waited_on_irq = false;
        loop {
            let status = HpsNotifyStatus::decode(
                self.mmio
                    .read64(platform::MBOX_HPS_NOTIFY as usize)
                    .map_err(WaitError::Access)?,
            );
            if status.pending {
                let pending_after_ack = if ack_on_receive {
                    self.acknowledge_hps_notify_unchecked()
                        .map_err(WaitError::Access)?
                } else {
                    true
                };
                return Ok(HpsNotifyEvent {
                    status_before_ack: status,
                    pending_after_ack,
                    uio_irq_count,
                    waited_on_irq,
                });
            }
            if let Some(d) = deadline_ns
                && self.clock.now_ns() >= d
            {
                return Err(WaitError::Timeout);
            }
            waiter.enable_irq().map_err(WaitError::Irq)?;
            let remaining =
                deadline_ns.map(|d| Duration::from_nanos(d.saturating_sub(self.clock.now_ns())));
            match waiter.wait_irq(remaining) {
                Ok(count) => {
                    uio_irq_count = Some(count);
                    waited_on_irq = true;
                }
                Err(UioError::IrqTimeout) => {
                    let final_status = HpsNotifyStatus::decode(
                        self.mmio
                            .read64(platform::MBOX_HPS_NOTIFY as usize)
                            .map_err(WaitError::Access)?,
                    );
                    if final_status.pending {
                        let pending_after_ack = if ack_on_receive {
                            self.acknowledge_hps_notify_unchecked()
                                .map_err(WaitError::Access)?
                        } else {
                            true
                        };
                        return Ok(HpsNotifyEvent {
                            status_before_ack: final_status,
                            pending_after_ack,
                            uio_irq_count,
                            waited_on_irq,
                        });
                    }
                    return Err(WaitError::Timeout);
                }
                Err(err) => return Err(WaitError::Irq(err)),
            }
        }
    }

    /// Waits for a sequence-matched mailbox result using the requested
    /// [`WaitMode`], returning both the status and the strategy actually used.
    pub fn wait_result_with_mode(
        &self,
        seq: u64,
        timeout_ms: u64,
        mode: WaitMode,
        waiter: Option<&dyn IrqWaiter>,
    ) -> Result<(CoreStatus, WaitStrategyUsed), WaitError> {
        match mode {
            WaitMode::Poll => Ok((self.wait_result(seq, timeout_ms)?, WaitStrategyUsed::Poll)),
            WaitMode::Irq => {
                let waiter = waiter.ok_or(WaitError::Irq(UioError::IrqNotAvailable))?;
                let status = self.wait_result_irq(seq, timeout_ms, waiter)?;
                Ok((status, WaitStrategyUsed::Irq))
            }
            WaitMode::Auto => {
                let start_ns = self.clock.now_ns();
                let total_budget_ns = self
                    .clock
                    .scale_timeout_ns(Duration::from_millis(timeout_ms));
                if let Some(waiter) = waiter {
                    match self.wait_result_irq_budget_ns(seq, total_budget_ns, waiter) {
                        Ok(status) => return Ok((status, WaitStrategyUsed::Irq)),
                        Err(
                            WaitError::HpsNotificationUnsupported
                            | WaitError::Irq(
                                UioError::IrqNotAvailable | UioError::IrqControlUnsupported,
                            ),
                        ) => {
                            tracing::info!(
                                "UIO mailbox IRQ unavailable; falling back to polling"
                            );
                        }
                        Err(other) => return Err(other),
                    }
                }
                let elapsed_ns = self.clock.now_ns().saturating_sub(start_ns);
                let rem_ns = total_budget_ns.saturating_sub(elapsed_ns);
                let status = self.wait_result_budget_ns(seq, rem_ns)?;
                Ok((status, WaitStrategyUsed::PolledFallback))
            }
        }
    }
}

