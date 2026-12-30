//! Composable boot sequence built from the Mailbox and BRAM protocol modules.
//! This is the docs/19 §6.5 ordering in one reusable call:
//! verify mailbox identity -> guard against active payload ->
//! stage+verify image -> stage+verify request ->
//! ring doorbell last -> wait for the sequence-matched core result.

use crate::error::{BootError, MailboxError, UioError, WaitError};
use crate::irq::IrqWaiter;
use crate::platform;
use crate::protocol::bram::Bram;
use crate::protocol::mailbox::{CoreStatus, Mailbox, WaitMode, WaitStrategyUsed};

pub const DEFAULT_TIMEOUT_MS: u64 = 2000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootOptions {
    pub base: u64,
    pub entry: u64,
    pub seq: u64,
    pub timeout_ms: u64,
    pub cmd: u64,
    /// Bypass the active-payload guard and stage into BRAM even when
    /// `CORE_STATUS` reports an already running payload (`LAST_RESULT ==
    /// accepted` or `LAST_REASON == PAYLOAD_ACTIVE`).
    pub force_restage: bool,
}

impl Default for BootOptions {
    fn default() -> Self {
        Self {
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: 1,
            timeout_ms: DEFAULT_TIMEOUT_MS,
            cmd: platform::MBOX_CMD_BOOT,
            force_restage: false,
        }
    }
}

/// Executes the ordered boot request with explicit polling wait mode
/// (backward-compatible entrypoint).
pub fn execute(
    mailbox: &Mailbox,
    bram: &Bram,
    payload: &[u8],
    options: &BootOptions,
) -> Result<CoreStatus, BootError> {
    let (status, _) = execute_with_mode(mailbox, bram, payload, options, WaitMode::Poll, None)?;
    Ok(status)
}

/// Executes the ordered boot request using the requested [`WaitMode`].
///
/// The mailbox identity is verified before any device writes. Unless
/// `options.force_restage` is set, `CORE_STATUS` is checked before any BRAM
/// write: if a payload is already active (`CoreStatus::is_payload_active`),
/// the call returns [`BootError::PayloadActive`] without touching BRAM,
/// staging registers, or the doorbell. Otherwise image staging verifies
/// readback before staging fields, staging fields verify readback before the
/// doorbell, and the doorbell is the last write of the request sequence.
/// Callers supplying an [`IrqWaiter`] should open `/dev/uioN` *before* calling
/// this function so the kernel listener counter snapshots before the doorbell
/// is rung.
pub fn execute_with_mode(
    mailbox: &Mailbox,
    bram: &Bram,
    payload: &[u8],
    options: &BootOptions,
    wait_mode: WaitMode,
    waiter: Option<&dyn IrqWaiter>,
) -> Result<(CoreStatus, WaitStrategyUsed), BootError> {
    tracing::debug!(
        payload_len = payload.len(),
        base = options.base,
        entry = options.entry,
        seq = options.seq,
        wait_mode = wait_mode.name(),
        force_restage = options.force_restage,
        "starting ordered boot sequence"
    );
    mailbox.id()?;
    if !options.force_restage {
        let status = mailbox.core_status().map_err(MailboxError::Access)?;
        if status.is_payload_active() {
            tracing::warn!(
                core_status = format_args!("0x{:016x}", status.raw),
                result = status.result_name(),
                reason = status.reason_name(),
                seq = status.seq,
                "refusing to stage payload into BRAM while a payload is already active"
            );
            return Err(BootError::PayloadActive(status));
        }
    }
    if wait_mode == WaitMode::Irq {
        if waiter.is_none() {
            return Err(BootError::Wait(WaitError::Irq(UioError::IrqNotAvailable)));
        }
        if !mailbox.caps()?.hps_notify {
            return Err(BootError::Wait(WaitError::HpsNotificationUnsupported));
        }
    }
    bram.load_image(payload, options.base)?;
    mailbox.write_staging(
        options.entry,
        options.base,
        payload.len() as u64,
        options.cmd,
        options.seq,
    )?;
    mailbox.ring_doorbell()?;
    tracing::debug!(
        seq = options.seq,
        timeout_ms = options.timeout_ms,
        wait_mode = wait_mode.name(),
        "doorbell rung; waiting for core result"
    );
    let outcome = mailbox.wait_result_with_mode(options.seq, options.timeout_ms, wait_mode, waiter)?;
    Ok(outcome)
}
