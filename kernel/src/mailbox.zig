//! S-mode mailbox notification bridge for the Ingrid kernel.
//!
//! `ingrid_mailbox` (`0x20000`) is M-mode-only via PMP: the resident M-mode
//! monitor owns hardware doorbell ACK, `CMD_BOOT` -> `PAYLOAD_ACTIVE`
//! rejection, `CMD_IPC` epoch wakeup, and `CMD_EVENT` validation. S-mode
//! triggers core-to-HPS `HPS_NOTIFY` (GIC SPI 43) via `SBI_NOTIFY_HPS`
//! after committing shared-BRAM IPC v2 rings.

const sbi = @import("sbi.zig");

/// Pulse core-to-HPS `HPS_NOTIFY` (W1S bit 0) via the resident M-mode monitor.
/// Callers must commit shared-BRAM reply/event state before calling this.
pub inline fn notifyHps() void {
    sbi.notifyHps();
}
