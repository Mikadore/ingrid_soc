//! Composable boot sequence built from the Mailbox and DDR3 protocol modules.
//!
//! Enforces strict DDR3 ownership and docs/19 §6.5 ordering in one reusable
//! call:
//! 1. verify mailbox identity (`ID`);
//! 2. ownership guard: verify core is released, not restarting, bootloader is
//!    `CORE_READY`, not busy, no pending doorbell, and no previously accepted
//!    payload owns DDR3;
//! 3. stage payload bytes into DDR3 (`0x8000_0000..0x83FF_FFFF`) and verify
//!    byte-for-byte readback through the uncached mapping;
//! 4. stage & readback-verify mailbox request fields (`ENTRY_PC`, `IMG_BASE`,
//!    `IMG_LEN`, `REQ_META`);
//! 5. ring doorbell last;
//! 6. wait for the sequence-matched core result (`WaitMode::{Auto, Irq, Poll}`).
//!
//! [`send_request_without_staging`] provides an explicit low-level doorbell
//! path for exercising `BOOT_REASON_PAYLOAD_ACTIVE` without touching DDR3.

use crate::error::{BootError, MailboxError, StagingGuardReason, UioError, WaitError};
use crate::ghrd::RestartStatus;
use crate::irq::IrqWaiter;
use crate::platform;
use crate::protocol::ddr::Ddr;
use crate::protocol::mailbox::{CoreResult, CoreStatus, Mailbox, WaitMode, WaitStrategyUsed};

pub const DEFAULT_TIMEOUT_MS: u64 = 2000;

/// Target privilege mode requested when booting a DDR payload.
///
/// Encoded in `REQ_META[31:8]`: `Machine` (`flags == 0`) preserves 100% legacy
/// M-mode handoff for bare-metal payloads, while `Supervisor` sets
/// `BOOT_FLAG_SMODE` (`1 << 0`) so the resident M-mode BRAM monitor configures
/// PMP/delegation and launches the payload via `mret` with `MPP = S`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum BootMode {
    #[default]
    Machine,
    Supervisor,
}

impl BootMode {
    pub fn flags(self) -> u32 {
        match self {
            BootMode::Machine => 0,
            BootMode::Supervisor => platform::BOOT_FLAG_SMODE as u32,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            BootMode::Machine => "M-mode",
            BootMode::Supervisor => "S-mode",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootOptions {
    pub base: u64,
    pub entry: u64,
    pub seq: u64,
    pub timeout_ms: u64,
    pub cmd: u64,
    pub mode: BootMode,
}

impl Default for BootOptions {
    fn default() -> Self {
        Self {
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: 1,
            timeout_ms: DEFAULT_TIMEOUT_MS,
            cmd: platform::MBOX_CMD_BOOT,
            mode: BootMode::Machine,
        }
    }
}

/// Pre-validates a DDR boot image range and entry point against the exact
/// bootloader contract (`sw/zig/mailbox.zig::validateRequest`) before touching
/// any reset, DDR, or mailbox register.
pub fn validate_boot_range(base: u64, entry: u64, img_len: u64) -> Result<(), BootError> {
    if img_len == 0 {
        return Err(BootError::InvalidBootRange {
            base,
            entry,
            img_len,
            reason: "payload image length must be non-zero",
        });
    }
    if (base >> 32) != 0 || base < platform::PAYLOAD_BASE || base >= platform::PAYLOAD_END {
        return Err(BootError::InvalidBootRange {
            base,
            entry,
            img_len,
            reason: "base address is outside the 64 MiB DDR payload window [0x80000000..0x84000000)",
        });
    }
    if img_len > platform::PAYLOAD_SIZE || img_len > (platform::PAYLOAD_END - base) {
        return Err(BootError::InvalidBootRange {
            base,
            entry,
            img_len,
            reason: "image range [base..base+len) exceeds the 64 MiB DDR payload window",
        });
    }
    if (entry >> 32) != 0 || entry < base || (entry - base) >= img_len {
        return Err(BootError::InvalidBootRange {
            base,
            entry,
            img_len,
            reason: "entry_pc lies outside the staged image range [base..base+len)",
        });
    }
    if (entry & 0x3) != 0 {
        return Err(BootError::InvalidBootRange {
            base,
            entry,
            img_len,
            reason: "entry_pc must be 4-byte aligned for bootloader handoff",
        });
    }
    Ok(())
}

/// Checks `ingrid_bringup` (when supplied) and `ingrid_mailbox` status to
/// ensure the bootloader owns the core and no running payload owns DDR3 before
/// HPS writes into DDR3.
pub fn check_staging_ownership(
    mailbox: &Mailbox,
    bringup: Option<&RestartStatus>,
) -> Result<(), BootError> {
    if let Some(rs) = bringup {
        if rs.busy {
            return Err(BootError::StagingRefused(StagingGuardReason::RestartBusy));
        }
        if rs.err_timeout || rs.err_overlap {
            return Err(BootError::StagingRefused(
                StagingGuardReason::RestartErrorPending {
                    err_timeout: rs.err_timeout,
                    err_overlap: rs.err_overlap,
                },
            ));
        }
        if rs.core_held || !rs.released {
            return Err(BootError::StagingRefused(
                StagingGuardReason::CoreHeldInReset,
            ));
        }
    }

    let core = mailbox.core_status().map_err(MailboxError::Access)?;
    let irq = mailbox.irq_status().map_err(MailboxError::Access)?;

    if core.result == CoreResult::Accepted {
        return Err(BootError::StagingRefused(
            StagingGuardReason::PayloadActive { seq: core.seq },
        ));
    }
    if irq.pending {
        return Err(BootError::StagingRefused(
            StagingGuardReason::DoorbellPending {
                pending_seq: irq.pending_seq,
            },
        ));
    }
    if core.busy {
        return Err(BootError::StagingRefused(StagingGuardReason::CoreBusy));
    }
    if !core.ready {
        return Err(BootError::StagingRefused(
            StagingGuardReason::BootloaderNotReady,
        ));
    }

    Ok(())
}

/// Executes the ordered boot request with explicit polling wait mode.
pub fn execute(
    mailbox: &Mailbox,
    ddr: &Ddr,
    payload: &[u8],
    options: &BootOptions,
) -> Result<CoreStatus, BootError> {
    let (status, _) = execute_with_mode(mailbox, ddr, payload, options, WaitMode::Poll, None)?;
    Ok(status)
}

/// Executes the ordered boot request using the requested [`WaitMode`].
///
/// The mailbox identity and DDR ownership guard are verified before any device
/// writes; DDR image staging verifies readback before mailbox staging fields,
/// staging fields verify readback before the doorbell, and the doorbell is the
/// last write of the request sequence. Callers supplying an [`IrqWaiter`]
/// should open `/dev/uioN` *before* calling this function so the kernel
/// listener counter snapshots before the doorbell is rung.
pub fn execute_with_mode(
    mailbox: &Mailbox,
    ddr: &Ddr,
    payload: &[u8],
    options: &BootOptions,
    wait_mode: WaitMode,
    waiter: Option<&dyn IrqWaiter>,
) -> Result<(CoreStatus, WaitStrategyUsed), BootError> {
    execute_with_guard(mailbox, ddr, payload, options, wait_mode, waiter, None)
}

/// Variant of [`execute_with_mode`] that also incorporates a pre-sampled
/// `ingrid_bringup` [`RestartStatus`] into the ownership guard before staging.
pub fn execute_with_guard(
    mailbox: &Mailbox,
    ddr: &Ddr,
    payload: &[u8],
    options: &BootOptions,
    wait_mode: WaitMode,
    waiter: Option<&dyn IrqWaiter>,
    bringup: Option<&RestartStatus>,
) -> Result<(CoreStatus, WaitStrategyUsed), BootError> {
    tracing::debug!(
        payload_len = payload.len(),
        base = options.base,
        entry = options.entry,
        seq = options.seq,
        wait_mode = wait_mode.name(),
        "starting ordered DDR boot sequence"
    );
    mailbox.id()?;
    if wait_mode == WaitMode::Irq {
        if waiter.is_none() {
            return Err(BootError::Wait(WaitError::Irq(UioError::IrqNotAvailable)));
        }
        if !mailbox.caps()?.hps_notify {
            return Err(BootError::Wait(WaitError::HpsNotificationUnsupported));
        }
    }
    check_staging_ownership(mailbox, bringup)?;
    ddr.load_image(payload, options.base)?;
    mailbox.write_staging_with_flags(
        options.entry,
        options.base,
        payload.len() as u64,
        options.cmd,
        options.mode.flags(),
        options.seq,
    )?;
    mailbox.ring_doorbell()?;
    tracing::debug!(
        seq = options.seq,
        timeout_ms = options.timeout_ms,
        wait_mode = wait_mode.name(),
        "doorbell rung; waiting for core result"
    );
    let outcome =
        mailbox.wait_result_with_mode(options.seq, options.timeout_ms, wait_mode, waiter)?;
    Ok(outcome)
}

/// Low-level mailbox request helper that writes mailbox staging fields, rings
/// the doorbell, and waits for a result **without** modifying DDR or enforcing
/// the active-payload ownership guard.
///
/// Preserves the explicit test path for verifying hardware/payload
/// `BOOT_REASON_PAYLOAD_ACTIVE` rejection when a payload is already running.
pub fn send_request_without_staging(
    mailbox: &Mailbox,
    img_len: u64,
    options: &BootOptions,
    wait_mode: WaitMode,
    waiter: Option<&dyn IrqWaiter>,
) -> Result<(CoreStatus, WaitStrategyUsed), BootError> {
    mailbox.id()?;
    if wait_mode == WaitMode::Irq {
        if waiter.is_none() {
            return Err(BootError::Wait(WaitError::Irq(UioError::IrqNotAvailable)));
        }
        if !mailbox.caps()?.hps_notify {
            return Err(BootError::Wait(WaitError::HpsNotificationUnsupported));
        }
    }
    mailbox.write_staging_with_flags(
        options.entry,
        options.base,
        img_len,
        options.cmd,
        options.mode.flags(),
        options.seq,
    )?;
    mailbox.ring_doorbell()?;
    let outcome =
        mailbox.wait_result_with_mode(options.seq, options.timeout_ms, wait_mode, waiter)?;
    Ok(outcome)
}
