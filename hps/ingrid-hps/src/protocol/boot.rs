//! Composable boot sequence built from the Mailbox and BRAM protocol modules.
//! This is the docs/19 §6.5 ordering in one reusable call:
//! verify mailbox identity -> stage+verify image -> stage+verify request ->
//! ring doorbell last -> wait for the sequence-matched core result.

use crate::error::BootError;
use crate::platform;
use crate::protocol::bram::Bram;
use crate::protocol::mailbox::{CoreStatus, Mailbox};

pub const DEFAULT_TIMEOUT_MS: u64 = 2000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootOptions {
    pub base: u64,
    pub entry: u64,
    pub seq: u64,
    pub timeout_ms: u64,
    pub cmd: u64,
}

impl Default for BootOptions {
    fn default() -> Self {
        Self {
            base: platform::PAYLOAD_BASE,
            entry: platform::PAYLOAD_BASE,
            seq: 1,
            timeout_ms: DEFAULT_TIMEOUT_MS,
            cmd: platform::MBOX_CMD_BOOT,
        }
    }
}

/// Executes the ordered boot request. The mailbox identity is verified before
/// any device writes; image staging verifies readback before staging fields,
/// staging fields verify readback before the doorbell, and the doorbell is the
/// last access of the request sequence.
pub fn execute(
    mailbox: &Mailbox,
    bram: &Bram,
    payload: &[u8],
    options: &BootOptions,
) -> Result<CoreStatus, BootError> {
    tracing::debug!(payload_len = payload.len(), base = options.base, entry = options.entry, seq = options.seq, "starting ordered boot sequence");
    mailbox.id()?;
    bram.load_image(payload, options.base)?;
    mailbox.write_staging(
        options.entry,
        options.base,
        payload.len() as u64,
        options.cmd,
        options.seq,
    )?;
    mailbox.ring_doorbell()?;
    tracing::debug!(seq = options.seq, timeout_ms = options.timeout_ms, "doorbell rung; polling core result");
    let status = mailbox.wait_result(options.seq, options.timeout_ms)?;
    Ok(status)
}
