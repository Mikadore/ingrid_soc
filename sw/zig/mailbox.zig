// sw/zig/mailbox.zig -- docs/19 mailbox protocol and handoff publication.
//
// Register offsets, bit positions, reason codes and magic values all come from
// the generated platform module (build.py PlatformMapConfig -> mapgen). The
// core-visible registers are 64-bit byte-addressed at INGRID_MAILBOX_BASE.
//
// Ordering contract preserved (docs/19 sections 4.3, 6.2, 7.5):
//   * mark BUSY while handling a real request;
//   * read the shadow request fields latched atomically by the doorbell;
//   * validate in exact section 6.3 order with guarded unsigned arithmetic;
//   * write the HANDOFF record first, then full-replace CORE_STATUS, then ACK
//     (seq-checked by hardware; can never clear a newer doorbell), and finally
//     ring HPS_NOTIFY so HPS observes committed state when its IRQ arrives.

const mmio = @import("mmio.zig");
const platform = @import("platform");

pub const BootRequest = struct {
    entry_pc: u64,
    img_base: u64,
    img_len: u64,
    req_meta: u64,
};

pub inline fn readIrqStatus() u64 {
    return mmio.read64(@as(u64, platform.mbox.base) + @as(u64, platform.mbox.irq_status));
}

pub inline fn pending(raw_irq_status: u64) bool {
    return (raw_irq_status & (@as(u64, 1) << platform.mbox.irq_pending_bit)) != 0;
}

/// Assert the core-to-HPS mailbox notification (W1S bit 0 of HPS_NOTIFY).
/// Reusable by both the bootloader and payloads, independent of any
/// HPS-to-core doorbell. Callers must publish associated state first.
pub inline fn notifyHps() void {
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.hps_notify),
        @as(u64, 1) << platform.mbox.hps_notify_pending_bit,
    );
}

/// Read the raw 64-bit HPS_NOTIFY register (bit 0 = PENDING, [63:32] = COUNT).
pub inline fn readHpsNotify() u64 {
    return mmio.read64(@as(u64, platform.mbox.base) + @as(u64, platform.mbox.hps_notify));
}

/// Return true if a core-to-HPS mailbox notification is currently pending.
pub inline fn hpsNotifyPending() bool {
    return (readHpsNotify() & (@as(u64, 1) << platform.mbox.hps_notify_pending_bit)) != 0;
}

/// Return the monotonic 32-bit core-to-HPS notification counter.
pub inline fn hpsNotifyCount() u32 {
    return @truncate(readHpsNotify() >> platform.mbox.hps_notify_count_shift);
}

pub inline fn publishReady() void {
    const status: u64 = @as(u64, 1) << platform.mbox.core_status_ready_bit;
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.core_status),
        status,
    );
    notifyHps();
}

/// Bootloader marks READY|BUSY (LAST_RESULT none, seq zero) while validating.
pub inline fn markBootBusy() void {
    const status: u64 = (@as(u64, 1) << platform.mbox.core_status_ready_bit)
        | (@as(u64, 1) << platform.mbox.core_status_busy_bit);
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.core_status),
        status,
    );
}

/// Payload-active rejection marks READY|BUSY|seq while publishing rejection.
pub inline fn markPayloadActiveBusy(seq: u64) void {
    var status: u64 = (@as(u64, 1) << platform.mbox.core_status_ready_bit)
        | (@as(u64, 1) << platform.mbox.core_status_busy_bit);
    status |= (seq & 0xFFFFFFFF) << platform.mbox.core_status_seq_shift;
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.core_status),
        status,
    );
}

pub inline fn readRequest() BootRequest {
    const base: u64 = @as(u64, platform.mbox.base);
    return .{
        .entry_pc = mmio.read64(base + @as(u64, platform.mbox.entry_pc)),
        .img_base = mmio.read64(base + @as(u64, platform.mbox.img_base)),
        .img_len = mmio.read64(base + @as(u64, platform.mbox.img_len)),
        .req_meta = mmio.read64(base + @as(u64, platform.mbox.req_meta)),
    };
}

pub inline fn requestSeq(req_meta: u64) u64 {
    return req_meta >> platform.mbox.req_meta_seq_shift;
}

pub inline fn requestCmd(req_meta: u64) u64 {
    return req_meta & platform.mbox.req_meta_cmd_mask;
}

pub inline fn requestFlags(req_meta: u64) u64 {
    return (req_meta >> platform.mbox.req_meta_flags_shift) & platform.mbox.req_meta_flags_mask;
}

/// Sequence-checked doorbell ACK (clears hardware PENDING iff seq matches).
pub inline fn ackSeq(seq: u64) void {
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.ack),
        (seq & 0xFFFF_FFFF) << platform.mbox.req_meta_seq_shift,
    );
}

/// Validate docs/19 section 6.3 in contract order; returns a generated reason.
pub noinline fn validateRequest(req: BootRequest) u64 {
    const bad_command: u64 = @as(u64, platform.boot_reason.bad_command);
    const bad_image: u64 = @as(u64, platform.boot_reason.bad_image);
    const bad_entry: u64 = @as(u64, platform.boot_reason.bad_entry);

    // (1) command: REQ_META[7:0] must be BOOT (1).
    const cmd: u64 = req.req_meta & platform.mbox.req_meta_cmd_mask;
    if (cmd != platform.mbox.cmd_boot) return bad_command;

    // (2) image bounds in DDR payload window [0x8000_0000, 0x8400_0000):
    //     full 64-bit unsigned zero-extended comparisons reject any nonzero
    //     upper-32-bit address (including sign-extended 0xFFFF_FFFF_8000_xxxx)
    //     and overflow-free unsigned subtraction prevents wrap-around.
    if (req.img_len == 0) return bad_image;
    if ((req.img_base >> 32) != 0) return bad_image;
    if (req.img_base < platform.payload_base) return bad_image;
    if (req.img_len > platform.payload_size) return bad_image;
    if (req.img_base >= platform.payload_end) return bad_image;
    if (req.img_len > (platform.payload_end - req.img_base)) return bad_image;

    // (3) entry point: zero-extended 32-bit physical address, 4-byte aligned,
    //     and strictly inside [IMG_BASE, IMG_BASE + IMG_LEN).
    if ((req.entry_pc >> 32) != 0) return bad_entry;
    if ((req.entry_pc & 3) != 0) return bad_entry;
    if (req.entry_pc < req.img_base) return bad_entry;
    const offset = req.entry_pc - req.img_base;
    if (offset >= req.img_len) return bad_entry;

    return @as(u64, platform.boot_reason.none);
}

inline fn writeHandoff(
    seq: u64,
    state: u64,
    reason: u64,
    entry_pc: u64,
    img_base: u64,
    img_len: u64,
) void {
    const base: u64 = @as(u64, platform.handoff.base);
    // Magic first, matching the original bootloader write order.
    mmio.write64(base + @as(u64, platform.handoff.magic_offset), @as(u64, platform.handoff.magic));
    mmio.write64(base + @as(u64, platform.handoff.seq_offset), seq);
    mmio.write64(base + @as(u64, platform.handoff.state_offset), state);
    mmio.write64(base + @as(u64, platform.handoff.reason_offset), reason);
    mmio.write64(base + @as(u64, platform.handoff.entry_pc_offset), entry_pc);
    mmio.write64(base + @as(u64, platform.handoff.img_base_offset), img_base);
    mmio.write64(base + @as(u64, platform.handoff.img_len_offset), img_len);
    mmio.write64(base + @as(u64, platform.handoff.mailbox_base_offset), @as(u64, platform.mbox.base));
}

/// Publication order: HANDOFF record, CORE_STATUS full replace, ACK last.
pub noinline fn publishBootResult(
    req: BootRequest,
    accepted: bool,
    reason: u64,
) void {
    const seq = requestSeq(req.req_meta);
    const state: u64 = if (accepted) platform.mbox.result_accepted else platform.mbox.result_rejected;
    writeHandoff(seq, state, reason, req.entry_pc, req.img_base, req.img_len);

    var status: u64 = @as(u64, 1) << platform.mbox.core_status_ready_bit;
    status |= (state & platform.mbox.core_status_result_mask)
        << platform.mbox.core_status_result_shift;
    status |= (reason & platform.mbox.core_status_reason_mask)
        << platform.mbox.core_status_reason_shift;
    status |= (seq & 0xFFFFFFFF) << platform.mbox.core_status_seq_shift;
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.core_status),
        status,
    );

    // ACK = seq << 32 in data[63:32], written after HANDOFF and CORE_STATUS
    // so the result is already visible when hardware clears PENDING and can
    // never clear a newer one; notify HPS last.
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.ack),
        seq << platform.mbox.req_meta_seq_shift,
    );
    notifyHps();
}

/// Non-mailbox trap path: RECORD rejected/UNEXPECTED (seq 0), no HIND/ACK.
/// READY is kept; BUSY is already clear; handoff is untouched.
pub noinline fn publishUnexpectedTrap() void {
    var status: u64 = @as(u64, 1) << platform.mbox.core_status_ready_bit;
    status |= (platform.mbox.result_rejected & platform.mbox.core_status_result_mask)
        << platform.mbox.core_status_result_shift;
    status |= (@as(u64, platform.boot_reason.unexpected) & platform.mbox.core_status_reason_mask)
        << platform.mbox.core_status_reason_shift;
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.core_status),
        status,
    );
    notifyHps();
}

/// A payload-owned handler rejects a later mailbox request as PAYLOAD_ACTIVE,
/// publishes the rejection handoff/CORE_STATUS before ACK, and never jumps.
/// Sequence comes from IRQ_STATUS.PENDING_SEQ[63:32] as in the Rust demo
/// contract (docs/19 section 6.3). Returns after ACK publication.
pub noinline fn rejectPayloadActive() void {
    const raw_irq = readIrqStatus();
    if (!pending(raw_irq)) return;
    const seq: u64 = raw_irq >> platform.mbox.irq_pending_seq_shift;
    markPayloadActiveBusy(seq);

    const req = readRequest();
    const reason: u64 = @as(u64, platform.boot_reason.payload_active);
    const rejected: u64 = platform.mbox.result_rejected;
    writeHandoff(seq, rejected, reason, req.entry_pc, req.img_base, req.img_len);

    var status: u64 = @as(u64, 1) << platform.mbox.core_status_ready_bit;
    status |= (rejected & platform.mbox.core_status_result_mask)
        << platform.mbox.core_status_result_shift;
    status |= (reason & platform.mbox.core_status_reason_mask)
        << platform.mbox.core_status_reason_shift;
    status |= (seq & 0xFFFFFFFF) << platform.mbox.core_status_seq_shift;
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.core_status),
        status,
    );
    mmio.write64(
        @as(u64, platform.mbox.base) + @as(u64, platform.mbox.ack),
        seq << platform.mbox.req_meta_seq_shift,
    );
    notifyHps();
}
