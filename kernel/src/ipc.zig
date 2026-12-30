//! Ordered, ownership-based HPS<->kernel shared-BRAM IPC protocol (Milestone 6).
//!
//! Exclusively carves `handles.ipc` (`0x5000..0x7FFF`, 12 KiB) via
//! `SharedRegion.split()`:
//!   0x5000..0x503F (64 B):     Channel Header (`MAGIC = "INGRIPC1"`, offsets, counts)
//!   0x5040..0x583F (2 KiB):    HPS -> Kernel Request Ring (`8 x 256 B` slots)
//!   0x5840..0x603F (2 KiB):    Kernel -> HPS Reply Ring (`8 x 256 B` slots)
//!   0x6040..0x7FFF (~8 KiB):   Reserved unallocated tail for future streams/DMA
//!
//! Dual-port ownership invariant:
//!   - Each 256 B slot starts with `owner: u64` (`0 = FREE`, `1 = READY`).
//!   - Producer writes metadata + payload bytes first via volatile MMIO, then
//!     publishes `owner = READY (1)` last.
//!   - Consumer reads only while `owner == READY (1)`, checks strict monotonic
//!     `seq == expected_seq` and `payload_len <= 224`, writes the reply slot
//!     (metadata + payload first, `owner = READY` last), and releases the
//!     request slot (`owner = FREE`) last.

const std = @import("std");
const mem = @import("mem.zig");

pub const magic: u64 = 0x494E_4752_4950_4331; // "INGRIPC1"
pub const version: u64 = 1;

pub const header_size: u64 = 64;
pub const slot_count: u64 = 8;
pub const slot_size: u64 = 256;
pub const slot_header_size: u64 = 32;
pub const max_payload_len: usize = @intCast(slot_size - slot_header_size); // 224 B
pub const ring_bytes: u64 = slot_count * slot_size; // 2048 B

pub const req_ring_offset: u64 = header_size; // 0x40
pub const rsp_ring_offset: u64 = header_size + ring_bytes; // 0x840

// Channel header field offsets (relative to `IPC_BASE`).
pub const hdr_magic: u64 = 0x00;
pub const hdr_version: u64 = 0x08;
pub const hdr_ring_spec: u64 = 0x10; // low32 = slot_count, high32 = slot_size
pub const hdr_req_offset: u64 = 0x18;
pub const hdr_rsp_offset: u64 = 0x20;
pub const hdr_rx_count: u64 = 0x28;
pub const hdr_tx_count: u64 = 0x30;
pub const hdr_err_count: u64 = 0x38;

// Per-slot field offsets (relative to slot base).
pub const slot_owner: u64 = 0x00;
pub const slot_seq: u64 = 0x08;
pub const slot_type_status: u64 = 0x10; // low32 = msg_type, high32 = status
pub const slot_len_flags: u64 = 0x18; // low32 = payload_len, high32 = flags
pub const slot_payload: u64 = 0x20;

pub const owner_free: u64 = 0;
pub const owner_ready: u64 = 1;

pub const msg_ping: u32 = 1;
pub const msg_echo: u32 = 2;
pub const msg_get_stats: u32 = 3;

pub const status_ok: u32 = 0;
pub const status_bad_seq: u32 = 1;
pub const status_bad_len: u32 = 2;
pub const status_bad_msg: u32 = 3;

pub const Stats = struct {
    uptime_ticks: u64,
    heartbeat_count: u64,
    heap_used: u64,
    heap_remaining: u64,
    wfi_wakes: u64,
    uart_rx_total: u64,
};

fn packTypeStatus(msg_type: u32, status: u32) u64 {
    return @as(u64, msg_type) | (@as(u64, status) << 32);
}

fn packLenFlags(payload_len: u32, flags: u32) u64 {
    return @as(u64, payload_len) | (@as(u64, flags) << 32);
}

pub const Channel = struct {
    hdr: mem.SharedRegion,
    req_ring: mem.SharedRegion,
    rsp_ring: mem.SharedRegion,
    req_tail: usize = 0,
    rsp_head: usize = 0,
    expected_seq: u64 = 1,
    rx_count: u64 = 0,
    tx_count: u64 = 0,
    err_count: u64 = 0,

    /// Carve header + request/reply rings exclusively out of `ipc_region`,
    /// zero all slot owners to `FREE`, and publish `MAGIC` last.
    pub fn init(ipc_region: *mem.SharedRegion) mem.AccessError!Channel {
        const hdr = try ipc_region.split(header_size);
        const req_ring = try ipc_region.split(ring_bytes);
        const rsp_ring = try ipc_region.split(ring_bytes);

        // Clear magic first so HPS never observes half-initialized state.
        try hdr.writeU64(hdr_magic, 0);
        try hdr.writeU64(hdr_version, version);
        try hdr.writeU64(hdr_ring_spec, slot_count | (slot_size << 32));
        try hdr.writeU64(hdr_req_offset, req_ring_offset);
        try hdr.writeU64(hdr_rsp_offset, rsp_ring_offset);
        try hdr.writeU64(hdr_rx_count, 0);
        try hdr.writeU64(hdr_tx_count, 0);
        try hdr.writeU64(hdr_err_count, 0);

        for (0..slot_count) |idx| {
            const off = @as(u64, @intCast(idx)) * slot_size;
            try req_ring.writeU64(off + slot_owner, owner_free);
            try req_ring.writeU64(off + slot_seq, 0);
            try rsp_ring.writeU64(off + slot_owner, owner_free);
            try rsp_ring.writeU64(off + slot_seq, 0);
        }

        // Publish channel magic LAST after every slot is cleanly FREE.
        try hdr.writeU64(hdr_magic, magic);

        return .{
            .hdr = hdr,
            .req_ring = req_ring,
            .rsp_ring = rsp_ring,
        };
    }

    /// Process at most one ready request slot if a reply slot is free.
    /// Returns `true` when a reply was committed to the reply ring.
    pub fn pollOnce(self: *Channel, stats: Stats) mem.AccessError!bool {
        const req_base = @as(u64, @intCast(self.req_tail)) * slot_size;
        if (try self.req_ring.readU64(req_base + slot_owner) != owner_ready) {
            return false;
        }

        // Backpressure: if HPS has not freed the next reply slot, leave the
        // request untouched until reply space becomes available.
        const rsp_base = @as(u64, @intCast(self.rsp_head)) * slot_size;
        if (try self.rsp_ring.readU64(rsp_base + slot_owner) != owner_free) {
            return false;
        }

        const seq = try self.req_ring.readU64(req_base + slot_seq);
        const type_status = try self.req_ring.readU64(req_base + slot_type_status);
        const len_flags = try self.req_ring.readU64(req_base + slot_len_flags);

        const msg_type: u32 = @truncate(type_status);
        const payload_len: u32 = @truncate(len_flags);

        var reply_status: u32 = status_ok;
        var reply_len: u32 = 0;

        if (seq != self.expected_seq) {
            reply_status = status_bad_seq;
            self.err_count +%= 1;
        } else if (payload_len > max_payload_len) {
            reply_status = status_bad_len;
            self.err_count +%= 1;
            self.expected_seq +%= 1;
        } else {
            switch (msg_type) {
                msg_ping => {
                    try self.rsp_ring.writeU64(rsp_base + slot_payload, stats.uptime_ticks);
                    reply_len = 8;
                    self.rx_count +%= 1;
                    self.expected_seq +%= 1;
                },
                msg_echo => {
                    var copy_buf: [max_payload_len]u8 = undefined;
                    const slice = copy_buf[0..@as(usize, @intCast(payload_len))];
                    try self.req_ring.readBytes(req_base + slot_payload, slice);
                    try self.rsp_ring.writeBytes(rsp_base + slot_payload, slice);
                    reply_len = payload_len;
                    self.rx_count +%= 1;
                    self.expected_seq +%= 1;
                },
                msg_get_stats => {
                    try self.rsp_ring.writeU64(rsp_base + slot_payload + 0, stats.uptime_ticks);
                    try self.rsp_ring.writeU64(rsp_base + slot_payload + 8, stats.heartbeat_count);
                    try self.rsp_ring.writeU64(rsp_base + slot_payload + 16, stats.heap_used);
                    try self.rsp_ring.writeU64(rsp_base + slot_payload + 24, stats.heap_remaining);
                    try self.rsp_ring.writeU64(rsp_base + slot_payload + 32, stats.wfi_wakes);
                    try self.rsp_ring.writeU64(rsp_base + slot_payload + 40, stats.uart_rx_total);
                    reply_len = 48;
                    self.rx_count +%= 1;
                    self.expected_seq +%= 1;
                },
                else => {
                    reply_status = status_bad_msg;
                    self.err_count +%= 1;
                    self.expected_seq +%= 1;
                },
            }
        }

        // Commit reply metadata + channel counters BEFORE flipping reply owner
        // to READY so HPS observes consistent counters as soon as the reply is
        // visible (even before HPS_NOTIFY arrives).
        self.req_tail = (self.req_tail + 1) % @as(usize, @intCast(slot_count));
        self.rsp_head = (self.rsp_head + 1) % @as(usize, @intCast(slot_count));
        self.tx_count +%= 1;

        try self.hdr.writeU64(hdr_rx_count, self.rx_count);
        try self.hdr.writeU64(hdr_tx_count, self.tx_count);
        try self.hdr.writeU64(hdr_err_count, self.err_count);

        try self.rsp_ring.writeU64(rsp_base + slot_seq, seq);
        try self.rsp_ring.writeU64(rsp_base + slot_type_status, packTypeStatus(msg_type, reply_status));
        try self.rsp_ring.writeU64(rsp_base + slot_len_flags, packLenFlags(reply_len, 0));
        try self.rsp_ring.writeU64(rsp_base + slot_owner, owner_ready);

        // Release request slot LAST after all reads completed.
        try self.req_ring.writeU64(req_base + slot_owner, owner_free);

        return true;
    }

    /// Drain up to `slot_count` ready requests in order and return replies posted.
    pub fn pollAll(self: *Channel, stats: Stats) mem.AccessError!u32 {
        var posted: u32 = 0;
        while (posted < slot_count) {
            if (!try self.pollOnce(stats)) break;
            posted += 1;
        }
        return posted;
    }
};

// ---------------------------------------------------------------------------
// Host unit tests (`ninja -f build/build.ninja test-kernel-host`)
// ---------------------------------------------------------------------------

fn testSubmitReq(
    req_ring: mem.SharedRegion,
    slot_idx: usize,
    seq: u64,
    msg_type: u32,
    payload: []const u8,
) !void {
    const base = @as(u64, @intCast(slot_idx)) * slot_size;
    try std.testing.expectEqual(owner_free, try req_ring.readU64(base + slot_owner));
    try req_ring.writeU64(base + slot_seq, seq);
    try req_ring.writeU64(base + slot_type_status, packTypeStatus(msg_type, 0));
    try req_ring.writeU64(base + slot_len_flags, packLenFlags(@intCast(payload.len), 0));
    try req_ring.writeBytes(base + slot_payload, payload);
    try req_ring.writeU64(base + slot_owner, owner_ready);
}

fn testTakeRsp(
    rsp_ring: mem.SharedRegion,
    slot_idx: usize,
    out_buf: []u8,
) !struct { seq: u64, msg_type: u32, status: u32, len: u32 } {
    const base = @as(u64, @intCast(slot_idx)) * slot_size;
    try std.testing.expectEqual(owner_ready, try rsp_ring.readU64(base + slot_owner));
    const seq = try rsp_ring.readU64(base + slot_seq);
    const ts = try rsp_ring.readU64(base + slot_type_status);
    const lf = try rsp_ring.readU64(base + slot_len_flags);
    const len: u32 = @truncate(lf);
    try rsp_ring.readBytes(base + slot_payload, out_buf[0..@intCast(len)]);
    try rsp_ring.writeU64(base + slot_owner, owner_free);
    return .{
        .seq = seq,
        .msg_type = @truncate(ts),
        .status = @truncate(ts >> 32),
        .len = len,
    };
}

test "Channel init publishes header and handles PING, ECHO, and GET_STATS" {
    var backing: [12288]u8 align(8) = @splat(0xAA);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };

    var ch = try Channel.init(&ipc_reg);
    try std.testing.expectEqual(magic, try ch.hdr.readU64(hdr_magic));
    try std.testing.expectEqual(version, try ch.hdr.readU64(hdr_version));
    try std.testing.expectEqual(req_ring_offset, try ch.hdr.readU64(hdr_req_offset));
    try std.testing.expectEqual(rsp_ring_offset, try ch.hdr.readU64(hdr_rsp_offset));
    try std.testing.expectEqual(@as(u64, 12288 - 64 - 4096), ipc_reg.size());

    const stats = Stats{
        .uptime_ticks = 0x1234_5678,
        .heartbeat_count = 42,
        .heap_used = 64,
        .heap_remaining = 70000,
        .wfi_wakes = 99,
        .uart_rx_total = 3,
    };

    // 1. PING
    try testSubmitReq(ch.req_ring, 0, 1, msg_ping, "");
    try std.testing.expectEqual(@as(u32, 1), try ch.pollAll(stats));
    var out: [max_payload_len]u8 = undefined;
    const r1 = try testTakeRsp(ch.rsp_ring, 0, &out);
    try std.testing.expectEqual(@as(u64, 1), r1.seq);
    try std.testing.expectEqual(status_ok, r1.status);
    try std.testing.expectEqual(@as(u32, 8), r1.len);
    try std.testing.expectEqual(stats.uptime_ticks, std.mem.readInt(u64, out[0..8], .little));

    // 2. ECHO
    try testSubmitReq(ch.req_ring, 1, 2, msg_echo, "hello-ingrid");
    try std.testing.expectEqual(@as(u32, 1), try ch.pollAll(stats));
    const r2 = try testTakeRsp(ch.rsp_ring, 1, &out);
    try std.testing.expectEqual(@as(u64, 2), r2.seq);
    try std.testing.expectEqual(status_ok, r2.status);
    try std.testing.expectEqualStrings("hello-ingrid", out[0..r2.len]);

    // 3. GET_STATS
    try testSubmitReq(ch.req_ring, 2, 3, msg_get_stats, "");
    try std.testing.expectEqual(@as(u32, 1), try ch.pollAll(stats));
    const r3 = try testTakeRsp(ch.rsp_ring, 2, &out);
    try std.testing.expectEqual(@as(u64, 3), r3.seq);
    try std.testing.expectEqual(status_ok, r3.status);
    try std.testing.expectEqual(@as(u32, 48), r3.len);
    try std.testing.expectEqual(stats.heartbeat_count, std.mem.readInt(u64, out[8..16], .little));
    try std.testing.expectEqual(stats.wfi_wakes, std.mem.readInt(u64, out[32..40], .little));
}

test "Channel wraps across 8 slots, enforces strict seq/len/msg, and honors backpressure" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    const stats = Stats{
        .uptime_ticks = 1,
        .heartbeat_count = 2,
        .heap_used = 3,
        .heap_remaining = 4,
        .wfi_wakes = 5,
        .uart_rx_total = 6,
    };
    var out: [max_payload_len]u8 = undefined;

    // Wrap cleanly past 8 slots (12 messages).
    for (0..12) |i| {
        const slot = i % @as(usize, @intCast(slot_count));
        const seq: u64 = @intCast(i + 1);
        try testSubmitReq(ch.req_ring, slot, seq, msg_ping, "");
        try std.testing.expect(try ch.pollOnce(stats));
        const r = try testTakeRsp(ch.rsp_ring, slot, &out);
        try std.testing.expectEqual(seq, r.seq);
        try std.testing.expectEqual(status_ok, r.status);
    }

    // Out-of-order seq=99 returns BAD_SEQ without advancing expected_seq (13).
    const slot_bad_seq = 12 % @as(usize, @intCast(slot_count));
    try testSubmitReq(ch.req_ring, slot_bad_seq, 99, msg_ping, "");
    try std.testing.expect(try ch.pollOnce(stats));
    const r_bad_seq = try testTakeRsp(ch.rsp_ring, slot_bad_seq, &out);
    try std.testing.expectEqual(@as(u64, 99), r_bad_seq.seq);
    try std.testing.expectEqual(status_bad_seq, r_bad_seq.status);

    // Oversized payload_len (> 224) with valid seq=13 returns BAD_LEN and advances to 14.
    const slot_bad_len = 13 % @as(usize, @intCast(slot_count));
    const bad_len_base = @as(u64, @intCast(slot_bad_len)) * slot_size;
    try ch.req_ring.writeU64(bad_len_base + slot_seq, 13);
    try ch.req_ring.writeU64(bad_len_base + slot_type_status, packTypeStatus(msg_echo, 0));
    try ch.req_ring.writeU64(bad_len_base + slot_len_flags, packLenFlags(225, 0));
    try ch.req_ring.writeU64(bad_len_base + slot_owner, owner_ready);
    try std.testing.expect(try ch.pollOnce(stats));
    const r_bad_len = try testTakeRsp(ch.rsp_ring, slot_bad_len, &out);
    try std.testing.expectEqual(status_bad_len, r_bad_len.status);

    // Unknown msg_type with seq=14 returns BAD_MSG and advances to 15.
    const slot_bad_msg = 14 % @as(usize, @intCast(slot_count));
    try testSubmitReq(ch.req_ring, slot_bad_msg, 14, 99, "");
    try std.testing.expect(try ch.pollOnce(stats));
    const r_bad_msg = try testTakeRsp(ch.rsp_ring, slot_bad_msg, &out);
    try std.testing.expectEqual(status_bad_msg, r_bad_msg.status);

    // Reply-ring backpressure: mark next reply slot BUSY (READY), submit seq=15,
    // verify pollOnce leaves seq=15 untouched until reply slot is freed.
    const slot_bp = 15 % @as(usize, @intCast(slot_count));
    const bp_base = @as(u64, @intCast(slot_bp)) * slot_size;
    try ch.rsp_ring.writeU64(bp_base + slot_owner, owner_ready);
    try testSubmitReq(ch.req_ring, slot_bp, 15, msg_ping, "");
    try std.testing.expect(!(try ch.pollOnce(stats)));
    try std.testing.expectEqual(owner_ready, try ch.req_ring.readU64(bp_base + slot_owner));

    // Free reply slot; now seq=15 drains cleanly.
    try ch.rsp_ring.writeU64(bp_base + slot_owner, owner_free);
    try std.testing.expect(try ch.pollOnce(stats));
    const r_bp = try testTakeRsp(ch.rsp_ring, slot_bp, &out);
    try std.testing.expectEqual(@as(u64, 15), r_bp.seq);
    try std.testing.expectEqual(status_ok, r_bp.status);
    try std.testing.expectEqual(@as(u64, 3), try ch.hdr.readU64(hdr_err_count));
}
