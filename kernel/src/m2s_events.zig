//! S-mode consumer for the M-mode monitor -> S-mode SPSC event queue
//! (`0x4800..0x4FFF`, 2 KiB inside uncached shared BRAM).
//!
//! Ownership invariant (strictly SPSC, zero shared consumers):
//!   - M-mode resident monitor is the SOLE producer of `m2s_events` slots and
//!     header fields `0x00..0x28`, `0x38..0x48`.
//!   - S-mode kernel is the SOLE consumer of `m2s_events` slots and SOLE writer
//!     of `hdr_cons_count (0x30)` and `hdr_usb_tx_* (0x50..0x68)`.
//!   - S-mode NEVER trusts raw addresses from events: `USB_TX_DATA` carries
//!     only a validated `(buf_offset, len)` pair inside `USB_TX_BUF` (896 B)
//!     and a `transfer_cookie` — zero executable pointers.

const std = @import("std");
const mem = @import("mem.zig");
const platform = @import("platform");

const m2s = platform.m2s_events;

pub const fnv1a_offset_basis: u64 = 0xcbf29ce484222325;
pub const fnv1a_prime: u64 = 0x00000100000001b3;

pub const Error = mem.AccessError || error{
    BadMagic,
    BadVersion,
    BadGeometry,
};

pub const Event = struct {
    event_id: u16,
    flags: u16,
    event_seq: u32,
    mbox_seq: u32,
    arg0: u64,
    arg1: u64,
    arg2: u64,
    timestamp: u64,
    inline_data: [16]u8,
};

pub const UsbTxReceipt = struct {
    event_seq: u32,
    mbox_seq: u32,
    transfer_cookie: u64,
    len: u64,
    checksum: u64,
};

/// Compute standard 64-bit FNV-1a checksum over `data`.
pub fn fnv1a64(data: []const u8) u64 {
    return fnv1a64Update(fnv1a_offset_basis, data);
}

pub fn fnv1a64Update(seed: u64, data: []const u8) u64 {
    var h: u64 = seed;
    for (data) |b| {
        h ^= @as(u64, b);
        h *%= fnv1a_prime;
    }
    return h;
}

pub const Consumer = struct {
    hdr: mem.SharedRegion,
    slots: mem.SharedRegion,
    usb_tx_buf: mem.SharedRegion,

    cons_idx: usize = 0,
    cons_count: u64 = 0,
    last_ipc_epoch: u64 = 0,
    usb_tx_done_count: u64 = 0,
    malformed_s_count: u64 = 0,

    /// Exclusively carve `m2s_region` (`0x4800..0x4FFF`) into header, 16-slot
    /// SPSC ring, and 896 B `USB_TX_BUF`, and verify the M-monitor header.
    pub fn attach(m2s_region: *mem.SharedRegion) Error!Consumer {
        const hdr = try m2s_region.split(m2s.header_size);
        const slots = try m2s_region.split(m2s.slot_count * m2s.slot_size);
        const usb_tx_buf = try m2s_region.split(m2s.usb_tx_buf_size);

        if (try hdr.readU64(m2s.hdr_magic) != m2s.magic) return error.BadMagic;
        if (try hdr.readU64(m2s.hdr_version) != m2s.version) return error.BadVersion;
        if (try hdr.readU64(m2s.hdr_slot_count) != m2s.slot_count) return error.BadGeometry;
        if (try hdr.readU64(m2s.hdr_slot_size) != m2s.slot_size) return error.BadGeometry;

        return .{
            .hdr = hdr,
            .slots = slots,
            .usb_tx_buf = usb_tx_buf,
        };
    }

    /// Peek without mutating state (safe inside `waitForWork()` with `SIE=0`).
    pub fn hasPendingWork(self: *const Consumer) mem.AccessError!bool {
        if (try self.hdr.readU64(m2s.hdr_ipc_doorbell_epoch) != self.last_ipc_epoch) {
            return true;
        }
        const slot_base = @as(u64, @intCast(self.cons_idx)) * m2s.slot_size;
        return (try self.slots.readU32(slot_base + m2s.slot_owner)) == m2s.owner_ready;
    }

    /// Returns `true` if M-monitor bumped `ipc_doorbell_epoch` since last poll.
    pub fn takeIpcEpochBump(self: *Consumer) mem.AccessError!bool {
        const epoch = try self.hdr.readU64(m2s.hdr_ipc_doorbell_epoch);
        if (epoch != self.last_ipc_epoch) {
            self.last_ipc_epoch = epoch;
            return true;
        }
        return false;
    }

    /// Pop the next `READY` typed event from the 16-slot M->S ring, updating
    /// `hdr_cons_count` and releasing `owner = FREE` LAST.
    pub fn popEvent(self: *Consumer) mem.AccessError!?Event {
        const slot_base = @as(u64, @intCast(self.cons_idx)) * m2s.slot_size;
        if (try self.slots.readU32(slot_base + m2s.slot_owner) != m2s.owner_ready) {
            return null;
        }

        const id_flags = try self.slots.readU32(slot_base + m2s.slot_event_id);
        const event_seq = try self.slots.readU32(slot_base + m2s.slot_event_seq);
        const mbox_seq = try self.slots.readU32(slot_base + m2s.slot_mbox_seq);
        const arg0 = try self.slots.readU64(slot_base + m2s.slot_arg0);
        const arg1 = try self.slots.readU64(slot_base + m2s.slot_arg1);
        const arg2 = try self.slots.readU64(slot_base + m2s.slot_arg2);
        const timestamp = try self.slots.readU64(slot_base + m2s.slot_timestamp);
        var inline_data: [16]u8 = undefined;
        try self.slots.readBytes(slot_base + m2s.slot_inline_data, &inline_data);

        self.cons_idx = (self.cons_idx + 1) & @as(usize, @intCast(m2s.slot_count - 1));
        self.cons_count +%= 1;
        try self.hdr.writeU64(m2s.hdr_cons_count, self.cons_count);

        // Release slot back to M-monitor LAST after all reads completed.
        try self.slots.writeU32(slot_base + m2s.slot_owner, m2s.owner_free);

        return .{
            .event_id = @truncate(id_flags),
            .flags = @truncate(id_flags >> 16),
            .event_seq = event_seq,
            .mbox_seq = mbox_seq,
            .arg0 = arg0,
            .arg1 = arg1,
            .arg2 = arg2,
            .timestamp = timestamp,
            .inline_data = inline_data,
        };
    }

    /// Defensively validate a `USB_TX_DATA` event, compute the FNV-1a 64-bit
    /// checksum over `USB_TX_BUF[buf_offset..buf_offset+len]`, and publish
    /// S-mode completion evidence to the header (`usb_tx_done_count` LAST).
    pub fn processUsbTxData(self: *Consumer, ev: Event) mem.AccessError!?UsbTxReceipt {
        const buf_offset = ev.arg0;
        const len = ev.arg1;
        const cookie = ev.arg2;
        if (ev.event_id != m2s.event_usb_tx_data or
            len == 0 or
            len > m2s.usb_tx_buf_size or
            buf_offset > (m2s.usb_tx_buf_size - len))
        {
            self.malformed_s_count +%= 1;
            return null;
        }

        // Stream in 64 B chunks so stack footprint stays small.
        var hash: u64 = fnv1a_offset_basis;
        var chunk: [64]u8 = undefined;
        var pos: u64 = 0;
        while (pos < len) {
            const step: usize = @intCast(@min(@as(u64, chunk.len), len - pos));
            try self.usb_tx_buf.readBytes(buf_offset + pos, chunk[0..step]);
            hash = fnv1a64Update(hash, chunk[0..step]);
            pos += @as(u64, @intCast(step));
        }

        self.usb_tx_done_count +%= 1;
        try self.hdr.writeU64(m2s.hdr_last_usb_tx_cookie, cookie);
        try self.hdr.writeU64(m2s.hdr_last_usb_tx_len, len);
        try self.hdr.writeU64(m2s.hdr_last_usb_tx_checksum, hash);
        // Publish count LAST so HPS observes consistent cookie/len/checksum.
        try self.hdr.writeU64(m2s.hdr_usb_tx_done_count, self.usb_tx_done_count);

        return .{
            .event_seq = ev.event_seq,
            .mbox_seq = ev.mbox_seq,
            .transfer_cookie = cookie,
            .len = len,
            .checksum = hash,
        };
    }
};

// ---------------------------------------------------------------------------
// Host unit tests (`ninja -f build/build.ninja test-kernel-host`)
// ---------------------------------------------------------------------------

fn initMockM2sBacking(backing: *[2048]u8) mem.SharedRegion {
    @memset(backing, 0);
    var reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(backing), .size = backing.len },
    };
    reg.writeU64(m2s.hdr_magic, m2s.magic) catch unreachable;
    reg.writeU64(m2s.hdr_version, m2s.version) catch unreachable;
    reg.writeU64(m2s.hdr_slot_count, m2s.slot_count) catch unreachable;
    reg.writeU64(m2s.hdr_slot_size, m2s.slot_size) catch unreachable;
    return reg;
}

fn pushMockEvent(
    backing: *[2048]u8,
    idx: usize,
    event_id: u16,
    event_seq: u32,
    mbox_seq: u32,
    arg0: u64,
    arg1: u64,
    arg2: u64,
) void {
    const reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(backing), .size = backing.len },
    };
    const slot_off = m2s.slots_offset + (@as(u64, @intCast(idx)) * m2s.slot_size);
    reg.writeU32(slot_off + m2s.slot_event_id, @as(u32, event_id)) catch unreachable;
    reg.writeU32(slot_off + m2s.slot_event_seq, event_seq) catch unreachable;
    reg.writeU32(slot_off + m2s.slot_mbox_seq, mbox_seq) catch unreachable;
    reg.writeU64(slot_off + m2s.slot_arg0, arg0) catch unreachable;
    reg.writeU64(slot_off + m2s.slot_arg1, arg1) catch unreachable;
    reg.writeU64(slot_off + m2s.slot_arg2, arg2) catch unreachable;
    reg.writeU32(slot_off + m2s.slot_owner, m2s.owner_ready) catch unreachable;
}

test "fnv1a64 matches standard test vectors" {
    try std.testing.expectEqual(@as(u64, 0xcbf29ce484222325), fnv1a64(""));
    try std.testing.expectEqual(@as(u64, 0xaf63dc4c8601ec8c), fnv1a64("a"));
    try std.testing.expectEqual(@as(u64, 0x85944171f73967e8), fnv1a64("foobar"));
}

test "Consumer attaches, validates USB_TX_DATA, wraps past 16 slots, and detects coalesced IPC epochs" {
    var backing: [2048]u8 align(8) = undefined;
    var reg = initMockM2sBacking(&backing);
    var consumer = try Consumer.attach(&reg);
    try std.testing.expect(!(try consumer.hasPendingWork()));

    // Coalesced IPC epoch bump (5 bumps -> 1 poll wake).
    try consumer.hdr.writeU64(m2s.hdr_ipc_doorbell_epoch, 5);
    try std.testing.expect(try consumer.hasPendingWork());
    try std.testing.expect(try consumer.takeIpcEpochBump());
    try std.testing.expect(!(try consumer.takeIpcEpochBump()));

    // Wrap across 24 sequential USB_TX_DATA events (> 16 slots).
    const payload = "INGRID-USB-TX-PAYLOAD-TEST";
    const buf_start: usize = @intCast(m2s.usb_tx_buf_offset + 32);
    @memcpy(backing[buf_start .. buf_start + payload.len], payload);
    const expected_hash = fnv1a64(payload);

    var seq: u32 = 1;
    while (seq <= 24) : (seq += 1) {
        const slot_idx: usize = @intCast((seq - 1) % 16);
        pushMockEvent(&backing, slot_idx, m2s.event_usb_tx_data, seq, seq + 100, 32, payload.len, 0xCAFE_0000 + seq);
        try std.testing.expect(try consumer.hasPendingWork());
        const ev = (try consumer.popEvent()).?;
        try std.testing.expectEqual(seq, ev.event_seq);
        const rcpt = (try consumer.processUsbTxData(ev)).?;
        try std.testing.expectEqual(expected_hash, rcpt.checksum);
        try std.testing.expectEqual(@as(u64, 0xCAFE_0000 + seq), rcpt.transfer_cookie);
    }
    try std.testing.expectEqual(@as(u64, 24), try consumer.hdr.readU64(m2s.hdr_cons_count));
    try std.testing.expectEqual(@as(u64, 24), try consumer.hdr.readU64(m2s.hdr_usb_tx_done_count));
    try std.testing.expectEqual(expected_hash, try consumer.hdr.readU64(m2s.hdr_last_usb_tx_checksum));
    try std.testing.expect(!(try consumer.hasPendingWork()));

    // Defensive S-mode rejection of malformed ID, zero len, and overflowing offset.
    try std.testing.expectEqual(@as(?UsbTxReceipt, null), try consumer.processUsbTxData(.{
        .event_id = 99,
        .flags = 0,
        .event_seq = 1,
        .mbox_seq = 1,
        .arg0 = 0,
        .arg1 = 4,
        .arg2 = 1,
        .timestamp = 0,
        .inline_data = @splat(0),
    }));
    try std.testing.expectEqual(@as(?UsbTxReceipt, null), try consumer.processUsbTxData(.{
        .event_id = m2s.event_usb_tx_data,
        .flags = 0,
        .event_seq = 2,
        .mbox_seq = 2,
        .arg0 = std.math.maxInt(u64) - 2,
        .arg1 = 8,
        .arg2 = 2,
        .timestamp = 0,
        .inline_data = @splat(0),
    }));
    try std.testing.expectEqual(@as(u64, 2), consumer.malformed_s_count);
}
