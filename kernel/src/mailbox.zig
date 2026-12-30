//! Low-level `ingrid_mailbox` MMIO helpers for the Ingrid kernel (Milestone 6).
//!
//! Register offsets and bitmasks come strictly from `platform.mbox` (generated
//! from `build.py`). Preserves the boot contract: a stray `CMD_BOOT (1)`
//! doorbell while the kernel is running is rejected with `PAYLOAD_ACTIVE (6)`,
//! while `CMD_IPC (2)` ACKs cleanly and wakes the kernel's IPC channel.

const mmio = @import("mmio.zig");
const platform = @import("platform");

const base: u64 = platform.mbox.base;

pub const cmd_boot: u64 = platform.mbox.cmd_boot; // 1
pub const cmd_ipc: u64 = platform.mbox.cmd_ipc; // 2

pub inline fn readIrqStatus() u64 {
    return mmio.read64(base + platform.mbox.irq_status);
}

pub inline fn isPending(raw_irq_status: u64) bool {
    return (raw_irq_status & (@as(u64, 1) << platform.mbox.irq_pending_bit)) != 0;
}

pub inline fn pendingSeq(raw_irq_status: u64) u64 {
    return raw_irq_status >> platform.mbox.irq_pending_seq_shift;
}

pub inline fn readReqMeta() u64 {
    return mmio.read64(base + platform.mbox.req_meta);
}

pub inline fn reqCmd(req_meta: u64) u64 {
    return req_meta & platform.mbox.req_meta_cmd_mask;
}

pub inline fn reqSeq(req_meta: u64) u64 {
    return req_meta >> platform.mbox.req_meta_seq_shift;
}

/// Sequence-checked doorbell ACK: clears `IRQ_STATUS.PENDING` only when `seq`
/// matches hardware's latched `PENDING_SEQ`.
pub inline fn ack(seq: u64) void {
    mmio.write64(
        base + platform.mbox.ack,
        (seq & 0xFFFF_FFFF) << platform.mbox.req_meta_seq_shift,
    );
}

/// Pulse core-to-HPS `HPS_NOTIFY` (W1S bit 0), raising GIC SPI 43 (`ingrid-mbox`).
/// Callers must commit shared-BRAM reply state before calling this.
pub inline fn notifyHps() void {
    mmio.write64(
        base + platform.mbox.hps_notify,
        @as(u64, 1) << platform.mbox.hps_notify_pending_bit,
    );
}

/// Reject a stray `CMD_BOOT` doorbell arriving while the kernel is already
/// running, publishing `PAYLOAD_ACTIVE` to `HANDOFF` and `CORE_STATUS` before
/// ACKing and notifying HPS.
pub fn rejectPayloadActive(seq: u64) void {
    const entry_pc = mmio.read64(base + platform.mbox.entry_pc);
    const img_base = mmio.read64(base + platform.mbox.img_base);
    const img_len = mmio.read64(base + platform.mbox.img_len);

    const rejected: u64 = platform.mbox.result_rejected;
    const reason: u64 = platform.boot_reason.payload_active;

    const hbase: u64 = platform.handoff.base;
    mmio.write64(hbase + platform.handoff.magic_offset, platform.handoff.magic);
    mmio.write64(hbase + platform.handoff.seq_offset, seq);
    mmio.write64(hbase + platform.handoff.state_offset, rejected);
    mmio.write64(hbase + platform.handoff.reason_offset, reason);
    mmio.write64(hbase + platform.handoff.entry_pc_offset, entry_pc);
    mmio.write64(hbase + platform.handoff.img_base_offset, img_base);
    mmio.write64(hbase + platform.handoff.img_len_offset, img_len);
    mmio.write64(hbase + platform.handoff.mailbox_base_offset, base);

    var status: u64 = @as(u64, 1) << platform.mbox.core_status_ready_bit;
    status |= (rejected & platform.mbox.core_status_result_mask)
        << platform.mbox.core_status_result_shift;
    status |= (reason & platform.mbox.core_status_reason_mask)
        << platform.mbox.core_status_reason_shift;
    status |= (seq & 0xFFFF_FFFF) << platform.mbox.core_status_seq_shift;
    mmio.write64(base + platform.mbox.core_status, status);

    ack(seq);
    notifyHps();
}
