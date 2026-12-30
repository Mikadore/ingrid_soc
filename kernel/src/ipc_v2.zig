//! Bidirectional HPS<->kernel shared-BRAM IPC protocol (v2).
//!
//! Exclusively carves `handles.ipc` (`0x5000..0x7FFF`, 12 KiB) via
//! `SharedRegion.split()`:
//!   0x0000..0x007F (128 B):    Channel Header (`MAGIC = "INGRIPC1"`, `version = 2`)
//!   0x0080..0x087F (2 KiB):    `h2f_req` (`8 x 256 B`, HPS -> Kernel requests)
//!   0x0880..0x107F (2 KiB):    `f2h_rsp` (`8 x 256 B`, Kernel -> HPS replies to `h2f_req`)
//!   0x1080..0x187F (2 KiB):    `f2h_req` (`8 x 256 B`, Kernel -> HPS requests + events)
//!   0x1880..0x207F (2 KiB):    `h2f_rsp` (`8 x 256 B`, HPS -> Kernel replies to `f2h_req`)
//!   0x2080..0x2FFF (3,968 B):  Reserved unallocated tail
//!
//! Dual-port ownership invariant:
//!   - Slot offset `+0x00` is `owner: u32` (`0 = FREE`, `1 = READY`), accessed
//!     as a single 32-bit volatile read/write so handoff is atomic on the
//!     32-bit HPS lightweight bridge.
//!   - Producer checks `owner == FREE`, writes payload + header (`0x04..0x1F`),
//!     and writes `owner = READY` LAST.
//!   - Consumer checks `owner == READY`, reads header + payload, writes any
//!     reply/counters first, and writes `owner = FREE` LAST.

const std = @import("std");
const mem = @import("mem.zig");
const timer = @import("timer.zig");

// ---------------------------------------------------------------------------
// Wire constants (must match the agreed Ingrid IPC v2 contract verbatim)
// ---------------------------------------------------------------------------

pub const magic: u64 = 0x494E_4752_4950_4331; // "INGRIPC1"
pub const version: u64 = 2;

pub const header_size: u64 = 128;
pub const slot_count: u64 = 8;
pub const slot_size: u64 = 256;
pub const slot_header_size: u64 = 32;
pub const max_payload_len: usize = @intCast(slot_size - slot_header_size); // 224 B
pub const ring_bytes: u64 = slot_count * slot_size; // 2048 B

/// Reserve 2 of the 8 `f2h_req` slots exclusively for Kernel -> HPS requests;
/// unsolicited events drop when fewer than `event_min_free_slots` (3) are free.
pub const f2h_req_reserved_for_requests: usize = 2;
pub const event_min_free_slots: usize = f2h_req_reserved_for_requests + 1;

/// Maximum concurrent in-flight Kernel -> HPS requests tracked in static BSS.
pub const max_inflight_requests: usize = 4;

// Ring offsets relative to `IPC_BASE` (`0x5000`).
pub const h2f_req_offset: u64 = header_size; // 0x0080
pub const f2h_rsp_offset: u64 = h2f_req_offset + ring_bytes; // 0x0880
pub const f2h_req_offset: u64 = f2h_rsp_offset + ring_bytes; // 0x1080
pub const h2f_rsp_offset: u64 = f2h_req_offset + ring_bytes; // 0x1880

// Channel header field offsets (relative to `IPC_BASE`).
pub const hdr_magic: u64 = 0x00;
pub const hdr_version: u64 = 0x08;
pub const hdr_ring_spec: u64 = 0x10; // lo32 = slot_count, hi32 = slot_size
pub const hdr_h2f_req_offset: u64 = 0x18;
pub const hdr_f2h_rsp_offset: u64 = 0x20;
pub const hdr_f2h_req_offset: u64 = 0x28;
pub const hdr_h2f_rsp_offset: u64 = 0x30;
pub const hdr_kernel_rx_count: u64 = 0x38;
pub const hdr_kernel_tx_count: u64 = 0x40;
pub const hdr_kernel_err_count: u64 = 0x48;
pub const hdr_dropped_events: u64 = 0x50;
pub const hdr_late_rsp_count: u64 = 0x58;

// Per-slot header field offsets (relative to slot base).
pub const slot_owner: u64 = 0x00; // u32 (0 = FREE, 1 = READY)
pub const slot_flags: u64 = 0x04; // u32
pub const slot_ring_seq: u64 = 0x08; // u32
pub const slot_corr_id: u64 = 0x0C; // u32
pub const slot_op_kind: u64 = 0x10; // u32: opcode[15:0] | kind[23:16] | reserved0[31:24]
pub const slot_status_len: u64 = 0x14; // u32: status[15:0] | payload_len[31:16]
pub const slot_reserved1: u64 = 0x18; // u64
pub const slot_payload: u64 = 0x20; // [224]u8

pub const owner_free: u32 = 0;
pub const owner_ready: u32 = 1;

// Message kinds (`u8`).
pub const kind_request: u8 = 1;
pub const kind_response: u8 = 2;
pub const kind_event: u8 = 3;

// Response status codes (`u16`).
pub const status_ok: u16 = 0;
pub const status_bad_seq: u16 = 1;
pub const status_bad_len: u16 = 2;
pub const status_bad_op: u16 = 3;
pub const status_bad_kind: u16 = 4;
pub const status_bad_payload: u16 = 5;
pub const status_busy: u16 = 6;
pub const status_internal: u16 = 7;

// Milestone 1 opcodes (`u16`).
pub const op_ping: u16 = 0x0001;
pub const op_echo: u16 = 0x0002;
pub const op_get_stats: u16 = 0x0003;
pub const op_test_call_hps: u16 = 0x0004;

pub const op_evt_boot_ready: u16 = 0x0101;
pub const op_evt_heartbeat: u16 = 0x0102;
pub const op_evt_host_call_done: u16 = 0x0103;
pub const op_evt_usb_tx_done: u16 = 0x8003;

pub const op_host_echo: u16 = 0x0201;
pub const op_host_get_time: u16 = 0x0202;

// `EVT_HOST_CALL_DONE` outcome codes (`u16`).
pub const host_call_ok: u16 = 0;
pub const host_call_timeout: u16 = 1;
pub const host_call_remote_err: u16 = 2;

// ---------------------------------------------------------------------------
// Public interface types
// ---------------------------------------------------------------------------

pub const Stats = struct {
    uptime_ticks: u64,
    heartbeat_count: u64,
    heap_used: u64,
    heap_remaining: u64,
    wfi_wakes: u64,
    uart_rx_total: u64,
};

pub const IpcError = mem.AccessError || timer.TimerError || error{
    PayloadTooLarge,
    QueueFull,
    TooManyInFlight,
    NotImplemented,
};

pub const PendingRequest = struct {
    active: bool = false,
    corr_id: u32 = 0,
    opcode: u16 = 0,
    timer_handle: timer.Handle = .{ .slot = 0, .gen = 0 },
    owner_channel: ?*Channel = null,
};

pub const Channel = struct {
    hdr: mem.SharedRegion,
    h2f_req: mem.SharedRegion,
    f2h_rsp: mem.SharedRegion,
    f2h_req: mem.SharedRegion,
    h2f_rsp: mem.SharedRegion,

    // Per-ring slot cursors (0..slot_count-1) and monotonic ring_seq counters.
    h2f_req_tail: usize = 0,
    h2f_req_expected_seq: u32 = 1,

    f2h_rsp_head: usize = 0,
    f2h_rsp_next_seq: u32 = 1,

    f2h_req_head: usize = 0,
    f2h_req_next_seq: u32 = 1,

    h2f_rsp_tail: usize = 0,
    h2f_rsp_expected_seq: u32 = 1,

    // Outbound Kernel -> HPS correlation ID allocator (never 0) and pending table.
    next_corr_id: u32 = 1,
    pending: [max_inflight_requests]PendingRequest = @splat(.{}),

    // Channel counters mirrored into the BRAM header.
    kernel_rx_count: u64 = 0,
    kernel_tx_count: u64 = 0,
    kernel_err_count: u64 = 0,
    dropped_events: u64 = 0,
    late_rsp_count: u64 = 0,

    // Sticky software flag set whenever the kernel commits to `f2h_rsp` or
    // `f2h_req` (including from a timeout callback) so `main.zig` pulses
    // `mailbox.notifyHps()`.
    notify_pending: bool = false,

    // Set when `h2f_req` had a READY request that could not be served because
    // the next `f2h_rsp` slot was still occupied by HPS; cleared once drained.
    backpressure_stalled: bool = false,

    /// Carve 128 B header + 4 x 2 KiB rings exclusively out of `ipc_region`,
    /// zero all 32 slot owners to `FREE`, write metadata/offsets, and publish
    /// `magic` LAST.
    pub fn init(ipc_region: *mem.SharedRegion) IpcError!Channel {
        const hdr = try ipc_region.split(header_size);
        const h2f_req = try ipc_region.split(ring_bytes);
        const f2h_rsp = try ipc_region.split(ring_bytes);
        const f2h_req = try ipc_region.split(ring_bytes);
        const h2f_rsp = try ipc_region.split(ring_bytes);

        // Clear magic first so HPS never observes half-initialized metadata.
        try hdr.writeU64(hdr_magic, 0);
        try hdr.writeU64(hdr_version, version);
        try hdr.writeU64(hdr_ring_spec, slot_count | (slot_size << 32));
        try hdr.writeU64(hdr_h2f_req_offset, h2f_req_offset);
        try hdr.writeU64(hdr_f2h_rsp_offset, f2h_rsp_offset);
        try hdr.writeU64(hdr_f2h_req_offset, f2h_req_offset);
        try hdr.writeU64(hdr_h2f_rsp_offset, h2f_rsp_offset);
        try hdr.writeU64(hdr_kernel_rx_count, 0);
        try hdr.writeU64(hdr_kernel_tx_count, 0);
        try hdr.writeU64(hdr_kernel_err_count, 0);
        try hdr.writeU64(hdr_dropped_events, 0);
        try hdr.writeU64(hdr_late_rsp_count, 0);

        // Zero reserved tail of the 128 B header (0x60..0x7F).
        var res_off: u64 = 0x60;
        while (res_off < header_size) : (res_off += 8) {
            try hdr.writeU64(res_off, 0);
        }

        // Zero every slot's owner (atomic 32-bit FREE) and sequence/correlation IDs.
        for ([_]mem.SharedRegion{ h2f_req, f2h_rsp, f2h_req, h2f_rsp }) |ring| {
            for (0..slot_count) |idx| {
                const base = @as(u64, @intCast(idx)) * slot_size;
                try ring.writeU32(base + slot_owner, owner_free);
                try ring.writeU32(base + slot_flags, 0);
                try ring.writeU32(base + slot_ring_seq, 0);
                try ring.writeU32(base + slot_corr_id, 0);
            }
        }

        // Publish channel magic LAST after all 4 rings are cleanly FREE.
        try hdr.writeU64(hdr_magic, magic);

        return .{
            .hdr = hdr,
            .h2f_req = h2f_req,
            .f2h_rsp = f2h_rsp,
            .f2h_req = f2h_req,
            .h2f_rsp = h2f_rsp,
        };
    }

    /// Consume and clear the pending HPS-notify flag.
    pub fn takeNotifyPending(self: *Channel) bool {
        const pending = self.notify_pending;
        self.notify_pending = false;
        return pending;
    }

    /// Returns `true` if `poll()` left an inbound `h2f_req` slot untouched due
    /// to `f2h_rsp` backpressure and should be re-polled once reply slots free.
    pub fn isBackpressureStalled(self: *const Channel) bool {
        return self.backpressure_stalled;
    }

    fn syncCounters(self: *Channel) mem.AccessError!void {
        try self.hdr.writeU64(hdr_kernel_rx_count, self.kernel_rx_count);
        try self.hdr.writeU64(hdr_kernel_tx_count, self.kernel_tx_count);
        try self.hdr.writeU64(hdr_kernel_err_count, self.kernel_err_count);
        try self.hdr.writeU64(hdr_dropped_events, self.dropped_events);
        try self.hdr.writeU64(hdr_late_rsp_count, self.late_rsp_count);
    }

    fn allocCorrId(self: *Channel) u32 {
        const id = self.next_corr_id;
        self.next_corr_id +%= 1;
        if (self.next_corr_id == 0) self.next_corr_id = 1;
        return id;
    }

    fn countFreeF2hReqSlots(self: *Channel) mem.AccessError!usize {
        var free_slots: usize = 0;
        for (0..slot_count) |idx| {
            const base = @as(u64, @intCast(idx)) * slot_size;
            if (try self.f2h_req.readU32(base + slot_owner) == owner_free) {
                free_slots += 1;
            }
        }
        return free_slots;
    }

    fn emitHostCallDone(
        self: *Channel,
        corr_id: u32,
        outcome: u16,
        remote_status: u16,
        data: []const u8,
    ) void {
        const max_data = max_payload_len - 12;
        const copy_len: usize = @min(data.len, max_data);
        var buf: [max_payload_len]u8 = undefined;
        std.mem.writeInt(u32, buf[0..4], corr_id, .little);
        std.mem.writeInt(u16, buf[4..6], outcome, .little);
        std.mem.writeInt(u16, buf[6..8], remote_status, .little);
        std.mem.writeInt(u32, buf[8..12], @intCast(copy_len), .little);
        if (copy_len > 0) {
            @memcpy(buf[12 .. 12 + copy_len], data[0..copy_len]);
        }
        _ = self.sendEvent(op_evt_host_call_done, buf[0 .. 12 + copy_len]) catch {};
    }

    fn onTimeoutCallback(_: u64, ctx: usize) void {
        const slot: *PendingRequest = @ptrFromInt(ctx);
        if (!slot.active) return;
        const ch = slot.owner_channel orelse return;
        const corr_id = slot.corr_id;
        slot.active = false;
        slot.owner_channel = null;
        ch.emitHostCallDone(corr_id, host_call_timeout, status_ok, "");
    }

    fn pollH2fRspOnce(self: *Channel, timers: *timer.DefaultQueue) IpcError!bool {
        const rsp_base = @as(u64, @intCast(self.h2f_rsp_tail)) * slot_size;
        if (try self.h2f_rsp.readU32(rsp_base + slot_owner) != owner_ready) {
            return false;
        }

        const ring_seq = try self.h2f_rsp.readU32(rsp_base + slot_ring_seq);
        const corr_id = try self.h2f_rsp.readU32(rsp_base + slot_corr_id);
        const op_kind = try self.h2f_rsp.readU32(rsp_base + slot_op_kind);
        const status_len = try self.h2f_rsp.readU32(rsp_base + slot_status_len);

        const kind: u8 = @truncate(op_kind >> 16);
        const status: u16 = @truncate(status_len);
        const payload_len: u16 = @truncate(status_len >> 16);

        self.h2f_rsp_tail = (self.h2f_rsp_tail + 1) % @as(usize, @intCast(slot_count));

        if (ring_seq != self.h2f_rsp_expected_seq) {
            self.kernel_err_count +%= 1;
            try self.syncCounters();
            try self.h2f_rsp.writeU32(rsp_base + slot_owner, owner_free);
            return true;
        }

        self.h2f_rsp_expected_seq +%= 1;

        if (kind != kind_response or corr_id == 0 or payload_len > max_payload_len) {
            self.kernel_err_count +%= 1;
            try self.syncCounters();
            try self.h2f_rsp.writeU32(rsp_base + slot_owner, owner_free);
            return true;
        }

        var matched: ?*PendingRequest = null;
        for (&self.pending) |*entry| {
            if (entry.active and entry.corr_id == corr_id) {
                matched = entry;
                break;
            }
        }

        if (matched == null) {
            self.late_rsp_count +%= 1;
            try self.syncCounters();
            try self.h2f_rsp.writeU32(rsp_base + slot_owner, owner_free);
            return true;
        }

        var payload_buf: [max_payload_len]u8 = undefined;
        const payload_slice = payload_buf[0..payload_len];
        if (payload_len > 0) {
            try self.h2f_rsp.readBytes(rsp_base + slot_payload, payload_slice);
        }

        const entry = matched.?;
        _ = timers.cancel(entry.timer_handle);
        entry.active = false;
        entry.owner_channel = null;

        self.kernel_rx_count +%= 1;
        try self.syncCounters();

        // Release h2f_rsp slot LAST after all reads completed.
        try self.h2f_rsp.writeU32(rsp_base + slot_owner, owner_free);

        const outcome: u16 = if (status == status_ok) host_call_ok else host_call_remote_err;
        self.emitHostCallDone(corr_id, outcome, status, payload_slice);
        return true;
    }

    fn pollH2fReqOnce(
        self: *Channel,
        now_ticks: u64,
        tick_hz: u64,
        stats: Stats,
        timers: *timer.DefaultQueue,
    ) IpcError!bool {
        const req_base = @as(u64, @intCast(self.h2f_req_tail)) * slot_size;
        if (try self.h2f_req.readU32(req_base + slot_owner) != owner_ready) {
            self.backpressure_stalled = false;
            return false;
        }

        const ring_seq = try self.h2f_req.readU32(req_base + slot_ring_seq);
        const corr_id = try self.h2f_req.readU32(req_base + slot_corr_id);
        const op_kind = try self.h2f_req.readU32(req_base + slot_op_kind);
        const status_len = try self.h2f_req.readU32(req_base + slot_status_len);

        const opcode: u16 = @truncate(op_kind);
        const kind: u8 = @truncate(op_kind >> 16);
        const payload_len: u16 = @truncate(status_len >> 16);

        // Non-request message on h2f_req: never reply, free slot and count error.
        if (kind != kind_request) {
            if (ring_seq == self.h2f_req_expected_seq) {
                self.h2f_req_expected_seq +%= 1;
            }
            self.kernel_err_count +%= 1;
            self.h2f_req_tail = (self.h2f_req_tail + 1) % @as(usize, @intCast(slot_count));
            try self.syncCounters();
            try self.h2f_req.writeU32(req_base + slot_owner, owner_free);
            return true;
        }

        // Backpressure: if HPS has not freed the next f2h_rsp slot, leave the
        // request untouched until reply space is available.
        const rsp_base = @as(u64, @intCast(self.f2h_rsp_head)) * slot_size;
        if (try self.f2h_rsp.readU32(rsp_base + slot_owner) != owner_free) {
            self.backpressure_stalled = true;
            return false;
        }
        self.backpressure_stalled = false;

        var reply_status: u16 = status_ok;
        var reply_len: u16 = 0;

        if (ring_seq != self.h2f_req_expected_seq) {
            reply_status = status_bad_seq;
            self.kernel_err_count +%= 1;
        } else if (corr_id == 0) {
            reply_status = status_bad_kind;
            self.kernel_err_count +%= 1;
            self.h2f_req_expected_seq +%= 1;
        } else if (payload_len > max_payload_len) {
            reply_status = status_bad_len;
            self.kernel_err_count +%= 1;
            self.h2f_req_expected_seq +%= 1;
        } else {
            self.h2f_req_expected_seq +%= 1;
            switch (opcode) {
                op_ping => {
                    if (payload_len != 0) {
                        reply_status = status_bad_len;
                        self.kernel_err_count +%= 1;
                    } else {
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload, stats.uptime_ticks);
                        reply_len = 8;
                        self.kernel_rx_count +%= 1;
                    }
                },
                op_echo => {
                    var copy_buf: [max_payload_len]u8 = undefined;
                    const slice = copy_buf[0..payload_len];
                    if (payload_len > 0) {
                        try self.h2f_req.readBytes(req_base + slot_payload, slice);
                        try self.f2h_rsp.writeBytes(rsp_base + slot_payload, slice);
                    }
                    reply_len = payload_len;
                    self.kernel_rx_count +%= 1;
                },
                op_get_stats => {
                    if (payload_len != 0) {
                        reply_status = status_bad_len;
                        self.kernel_err_count +%= 1;
                    } else {
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload + 0, stats.uptime_ticks);
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload + 8, stats.heartbeat_count);
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload + 16, stats.heap_used);
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload + 24, stats.heap_remaining);
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload + 32, stats.wfi_wakes);
                        try self.f2h_rsp.writeU64(rsp_base + slot_payload + 40, stats.uart_rx_total);
                        reply_len = 48;
                        self.kernel_rx_count +%= 1;
                    }
                },
                op_test_call_hps => {
                    if (payload_len < 4) {
                        reply_status = status_bad_payload;
                        self.kernel_err_count +%= 1;
                    } else {
                        var req_buf: [max_payload_len]u8 = undefined;
                        const slice = req_buf[0..payload_len];
                        try self.h2f_req.readBytes(req_base + slot_payload, slice);
                        const timeout_ms = std.mem.readInt(u32, slice[0..4], .little);
                        const tag = slice[4..payload_len];
                        const timeout_ticks = timer.msToTicks(timeout_ms, tick_hz);
                        if (self.sendRequest(op_host_echo, tag, timeout_ticks, now_ticks, timers)) |assigned_id| {
                            try self.f2h_rsp.writeU32(rsp_base + slot_payload, assigned_id);
                            reply_len = 4;
                            self.kernel_rx_count +%= 1;
                        } else |err| switch (err) {
                            error.TooManyInFlight, error.QueueFull => {
                                reply_status = status_busy;
                                self.kernel_err_count +%= 1;
                            },
                            else => return err,
                        }
                    }
                },
                else => {
                    reply_status = status_bad_op;
                    self.kernel_err_count +%= 1;
                },
            }
        }

        const rsp_seq = self.f2h_rsp_next_seq;
        self.f2h_rsp_next_seq +%= 1;
        self.h2f_req_tail = (self.h2f_req_tail + 1) % @as(usize, @intCast(slot_count));
        self.f2h_rsp_head = (self.f2h_rsp_head + 1) % @as(usize, @intCast(slot_count));
        self.kernel_tx_count +%= 1;

        try self.syncCounters();

        try self.f2h_rsp.writeU32(rsp_base + slot_flags, 0);
        try self.f2h_rsp.writeU32(rsp_base + slot_ring_seq, rsp_seq);
        try self.f2h_rsp.writeU32(rsp_base + slot_corr_id, corr_id);
        try self.f2h_rsp.writeU32(rsp_base + slot_op_kind, packOpKind(opcode, kind_response));
        try self.f2h_rsp.writeU32(rsp_base + slot_status_len, packStatusLen(reply_status, reply_len));
        try self.f2h_rsp.writeU64(rsp_base + slot_reserved1, 0);
        try self.f2h_rsp.writeU32(rsp_base + slot_owner, owner_ready);

        // Release request slot LAST after all reads and reply publication complete.
        try self.h2f_req.writeU32(req_base + slot_owner, owner_free);
        self.notify_pending = true;
        return true;
    }

    /// Drain inbound `h2f_rsp` first (matching pending `corr_id`s, canceling
    /// CLINT timeouts, emitting `EVT_HOST_CALL_DONE`), then drain `h2f_req`
    /// (dispatching `PING`, `ECHO`, `GET_STATS`, `TEST_CALL_HPS`, honoring
    /// `f2h_rsp` backpressure and Option A error recovery).
    /// Returns `true` if `mailbox.notifyHps()` should be pulsed.
    pub fn poll(
        self: *Channel,
        now_ticks: u64,
        tick_hz: u64,
        stats: Stats,
        timers: *timer.DefaultQueue,
    ) IpcError!bool {
        var rsp_drained: u32 = 0;
        while (rsp_drained < slot_count) : (rsp_drained += 1) {
            if (!try self.pollH2fRspOnce(timers)) break;
        }
        var req_drained: u32 = 0;
        while (req_drained < slot_count) : (req_drained += 1) {
            if (!try self.pollH2fReqOnce(now_ticks, tick_hz, stats, timers)) break;
        }
        return self.takeNotifyPending();
    }

    /// Emit an unsolicited `Event` (`kind = Event`, `corr_id = 0`) onto `f2h_req`.
    /// Enforces the 2-slot request reservation: if fewer than 3 slots are FREE,
    /// increments `dropped_events`, updates the header, and returns `false`.
    pub fn sendEvent(self: *Channel, opcode: u16, payload: []const u8) IpcError!bool {
        if (payload.len > max_payload_len) return error.PayloadTooLarge;

        const free_slots = try self.countFreeF2hReqSlots();
        const base = @as(u64, @intCast(self.f2h_req_head)) * slot_size;
        if (free_slots < event_min_free_slots or
            try self.f2h_req.readU32(base + slot_owner) != owner_free)
        {
            self.dropped_events +%= 1;
            try self.syncCounters();
            return false;
        }

        const seq = self.f2h_req_next_seq;
        self.f2h_req_next_seq +%= 1;
        self.f2h_req_head = (self.f2h_req_head + 1) % @as(usize, @intCast(slot_count));
        self.kernel_tx_count +%= 1;

        if (payload.len > 0) {
            try self.f2h_req.writeBytes(base + slot_payload, payload);
        }
        try self.f2h_req.writeU32(base + slot_flags, 0);
        try self.f2h_req.writeU32(base + slot_ring_seq, seq);
        try self.f2h_req.writeU32(base + slot_corr_id, 0);
        try self.f2h_req.writeU32(base + slot_op_kind, packOpKind(opcode, kind_event));
        try self.f2h_req.writeU32(base + slot_status_len, packStatusLen(status_ok, @intCast(payload.len)));
        try self.f2h_req.writeU64(base + slot_reserved1, 0);
        try self.syncCounters();
        try self.f2h_req.writeU32(base + slot_owner, owner_ready);

        self.notify_pending = true;
        return true;
    }

    /// Emit `OP_EVT_USB_TX_DONE` (`0x8003`) on `f2h_req` with exact 32-byte
    /// little-endian completion payload for an M-monitor `USB_TX_DATA` event:
    ///   [0..4]   event_seq: u32
    ///   [4..8]   mbox_seq: u32
    ///   [8..16]  transfer_cookie: u64
    ///   [16..24] len: u64
    ///   [24..32] checksum: u64 (FNV-1a 64-bit)
    pub fn sendUsbTxDone(
        self: *Channel,
        event_seq: u32,
        mbox_seq: u32,
        transfer_cookie: u64,
        len: u64,
        checksum: u64,
    ) IpcError!bool {
        var payload: [32]u8 = undefined;
        std.mem.writeInt(u32, payload[0..4], event_seq, .little);
        std.mem.writeInt(u32, payload[4..8], mbox_seq, .little);
        std.mem.writeInt(u64, payload[8..16], transfer_cookie, .little);
        std.mem.writeInt(u64, payload[16..24], len, .little);
        std.mem.writeInt(u64, payload[24..32], checksum, .little);
        return self.sendEvent(op_evt_usb_tx_done, &payload);
    }

    /// Originate a `Kernel -> HPS` `Request` on `f2h_req`.
    /// Claims 1 of 4 static pending slots, allocates a non-zero `corr_id`,
    /// arms a one-shot timeout in `timers`, publishes the slot, and returns
    /// the assigned `corr_id`.
    pub fn sendRequest(
        self: *Channel,
        opcode: u16,
        payload: []const u8,
        timeout_ticks: u64,
        now_ticks: u64,
        timers: *timer.DefaultQueue,
    ) IpcError!u32 {
        if (payload.len > max_payload_len) return error.PayloadTooLarge;

        var pending_slot: ?*PendingRequest = null;
        for (&self.pending) |*entry| {
            if (!entry.active) {
                pending_slot = entry;
                break;
            }
        }
        const entry = pending_slot orelse return error.TooManyInFlight;

        const base = @as(u64, @intCast(self.f2h_req_head)) * slot_size;
        if (try self.f2h_req.readU32(base + slot_owner) != owner_free) {
            return error.QueueFull;
        }

        const handle = try timers.scheduleAfter(
            now_ticks,
            timeout_ticks,
            &onTimeoutCallback,
            @intFromPtr(entry),
        );
        errdefer _ = timers.cancel(handle);

        const corr_id = self.allocCorrId();
        entry.* = .{
            .active = true,
            .corr_id = corr_id,
            .opcode = opcode,
            .timer_handle = handle,
            .owner_channel = self,
        };
        errdefer {
            entry.active = false;
            entry.owner_channel = null;
        }

        if (payload.len > 0) {
            try self.f2h_req.writeBytes(base + slot_payload, payload);
        }
        const seq = self.f2h_req_next_seq;
        try self.f2h_req.writeU32(base + slot_flags, 0);
        try self.f2h_req.writeU32(base + slot_ring_seq, seq);
        try self.f2h_req.writeU32(base + slot_corr_id, corr_id);
        try self.f2h_req.writeU32(base + slot_op_kind, packOpKind(opcode, kind_request));
        try self.f2h_req.writeU32(base + slot_status_len, packStatusLen(status_ok, @intCast(payload.len)));
        try self.f2h_req.writeU64(base + slot_reserved1, 0);

        self.f2h_req_next_seq +%= 1;
        self.f2h_req_head = (self.f2h_req_head + 1) % @as(usize, @intCast(slot_count));
        self.kernel_tx_count +%= 1;
        try self.syncCounters();
        try self.f2h_req.writeU32(base + slot_owner, owner_ready);

        self.notify_pending = true;
        return corr_id;
    }
};

// ---------------------------------------------------------------------------
// Basic host unit tests (`ninja -f build/build.ninja test-kernel-host`)
//
// These helpers read/write the raw BRAM backing buffer directly (the same
// byte-level wire contract the Rust HPS side uses) so every field offset,
// endianness, and 32-bit `owner` handoff is verified independently.
// ---------------------------------------------------------------------------

const RawSlot = struct {
    owner: u32,
    flags: u32,
    ring_seq: u32,
    corr_id: u32,
    opcode: u16,
    kind: u8,
    reserved0: u8,
    status: u16,
    payload_len: u16,
    reserved1: u64,
};

fn readU64At(buf: []const u8, off: usize) u64 {
    return std.mem.readInt(u64, buf[off..][0..8], .little);
}

fn readU32At(buf: []const u8, off: usize) u32 {
    return std.mem.readInt(u32, buf[off..][0..4], .little);
}

fn writeU32At(buf: []u8, off: usize, val: u32) void {
    std.mem.writeInt(u32, buf[off..][0..4], val, .little);
}

fn writeU64At(buf: []u8, off: usize, val: u64) void {
    std.mem.writeInt(u64, buf[off..][0..8], val, .little);
}

fn packOpKind(opcode: u16, kind: u8) u32 {
    return @as(u32, opcode) | (@as(u32, kind) << 16);
}

fn packStatusLen(status: u16, payload_len: u16) u32 {
    return @as(u32, status) | (@as(u32, payload_len) << 16);
}

fn submitRawSlot(
    backing: []u8,
    ring_offset: u64,
    slot_idx: usize,
    ring_seq: u32,
    corr_id: u32,
    opcode: u16,
    kind: u8,
    status: u16,
    payload: []const u8,
) !void {
    const base: usize = @intCast(ring_offset + @as(u64, @intCast(slot_idx)) * slot_size);
    try std.testing.expectEqual(owner_free, readU32At(backing, base + slot_owner));
    writeU32At(backing, base + slot_flags, 0);
    writeU32At(backing, base + slot_ring_seq, ring_seq);
    writeU32At(backing, base + slot_corr_id, corr_id);
    writeU32At(backing, base + slot_op_kind, packOpKind(opcode, kind));
    writeU32At(backing, base + slot_status_len, packStatusLen(status, @intCast(payload.len)));
    writeU64At(backing, base + slot_reserved1, 0);
    @memcpy(backing[base + slot_payload ..][0..payload.len], payload);
    // Publish 32-bit owner LAST.
    writeU32At(backing, base + slot_owner, owner_ready);
}

fn takeRawSlot(
    backing: []u8,
    ring_offset: u64,
    slot_idx: usize,
    out_payload: []u8,
) !RawSlot {
    const base: usize = @intCast(ring_offset + @as(u64, @intCast(slot_idx)) * slot_size);
    const owner = readU32At(backing, base + slot_owner);
    try std.testing.expectEqual(owner_ready, owner);
    const op_kind = readU32At(backing, base + slot_op_kind);
    const st_len = readU32At(backing, base + slot_status_len);
    const payload_len: u16 = @truncate(st_len >> 16);
    try std.testing.expect(payload_len <= max_payload_len);
    @memcpy(out_payload[0..payload_len], backing[base + slot_payload ..][0..payload_len]);
    const hdr = RawSlot{
        .owner = owner,
        .flags = readU32At(backing, base + slot_flags),
        .ring_seq = readU32At(backing, base + slot_ring_seq),
        .corr_id = readU32At(backing, base + slot_corr_id),
        .opcode = @truncate(op_kind),
        .kind = @truncate(op_kind >> 16),
        .reserved0 = @truncate(op_kind >> 24),
        .status = @truncate(st_len),
        .payload_len = payload_len,
        .reserved1 = readU64At(backing, base + slot_reserved1),
    };
    // Release 32-bit owner LAST.
    writeU32At(backing, base + slot_owner, owner_free);
    return hdr;
}

fn sampleStats() Stats {
    return .{
        .uptime_ticks = 0x1234_5678,
        .heartbeat_count = 42,
        .heap_used = 128,
        .heap_remaining = 70_000,
        .wfi_wakes = 99,
        .uart_rx_total = 7,
    };
}

test "ipc_v2 init carves 128 B header + 4 rings and publishes v2 metadata" {
    var backing: [12288]u8 align(8) = @splat(0xAA);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };

    const ch = try Channel.init(&ipc_reg);
    _ = ch;

    try std.testing.expectEqual(magic, readU64At(&backing, hdr_magic));
    try std.testing.expectEqual(version, readU64At(&backing, hdr_version));
    try std.testing.expectEqual(slot_count | (slot_size << 32), readU64At(&backing, hdr_ring_spec));
    try std.testing.expectEqual(h2f_req_offset, readU64At(&backing, hdr_h2f_req_offset));
    try std.testing.expectEqual(f2h_rsp_offset, readU64At(&backing, hdr_f2h_rsp_offset));
    try std.testing.expectEqual(f2h_req_offset, readU64At(&backing, hdr_f2h_req_offset));
    try std.testing.expectEqual(h2f_rsp_offset, readU64At(&backing, hdr_h2f_rsp_offset));
    try std.testing.expectEqual(@as(u64, 0), readU64At(&backing, hdr_kernel_rx_count));
    try std.testing.expectEqual(@as(u64, 0), readU64At(&backing, hdr_kernel_tx_count));
    try std.testing.expectEqual(@as(u64, 0), readU64At(&backing, hdr_kernel_err_count));
    try std.testing.expectEqual(@as(u64, 0), readU64At(&backing, hdr_dropped_events));
    try std.testing.expectEqual(@as(u64, 0), readU64At(&backing, hdr_late_rsp_count));

    // Remaining unallocated tail must be exactly 12288 - 128 - 4*2048 = 3968 B.
    try std.testing.expectEqual(@as(u64, 3968), ipc_reg.size());

    // Every slot across all 4 rings must start FREE.
    for ([_]u64{ h2f_req_offset, f2h_rsp_offset, f2h_req_offset, h2f_rsp_offset }) |ring_off| {
        for (0..slot_count) |idx| {
            const off: usize = @intCast(ring_off + @as(u64, @intCast(idx)) * slot_size + slot_owner);
            try std.testing.expectEqual(owner_free, readU32At(&backing, off));
        }
    }
}

test "ipc_v2 Flow 1: HPS->Kernel PING, ECHO, GET_STATS and f2h_rsp backpressure" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    var timers = timer.DefaultQueue.init();
    const stats = sampleStats();
    var out: [max_payload_len]u8 = undefined;

    // 1. PING (ring_seq=1, corr_id=101)
    try submitRawSlot(&backing, h2f_req_offset, 0, 1, 101, op_ping, kind_request, 0, "");
    try std.testing.expect(try ch.poll(1000, 50_000_000, stats, &timers));
    const r1 = try takeRawSlot(&backing, f2h_rsp_offset, 0, &out);
    try std.testing.expectEqual(@as(u32, 1), r1.ring_seq);
    try std.testing.expectEqual(@as(u32, 101), r1.corr_id);
    try std.testing.expectEqual(op_ping, r1.opcode);
    try std.testing.expectEqual(kind_response, r1.kind);
    try std.testing.expectEqual(status_ok, r1.status);
    try std.testing.expectEqual(@as(u16, 8), r1.payload_len);
    try std.testing.expectEqual(stats.uptime_ticks, std.mem.readInt(u64, out[0..8], .little));

    // 2. ECHO (ring_seq=2, corr_id=202)
    try submitRawSlot(&backing, h2f_req_offset, 1, 2, 202, op_echo, kind_request, 0, "hello-v2");
    try std.testing.expect(try ch.poll(2000, 50_000_000, stats, &timers));
    const r2 = try takeRawSlot(&backing, f2h_rsp_offset, 1, &out);
    try std.testing.expectEqual(@as(u32, 2), r2.ring_seq);
    try std.testing.expectEqual(@as(u32, 202), r2.corr_id);
    try std.testing.expectEqual(status_ok, r2.status);
    try std.testing.expectEqualStrings("hello-v2", out[0..r2.payload_len]);

    // 3. GET_STATS (ring_seq=3, corr_id=303)
    try submitRawSlot(&backing, h2f_req_offset, 2, 3, 303, op_get_stats, kind_request, 0, "");
    try std.testing.expect(try ch.poll(3000, 50_000_000, stats, &timers));
    const r3 = try takeRawSlot(&backing, f2h_rsp_offset, 2, &out);
    try std.testing.expectEqual(@as(u32, 3), r3.ring_seq);
    try std.testing.expectEqual(@as(u32, 303), r3.corr_id);
    try std.testing.expectEqual(@as(u16, 48), r3.payload_len);
    try std.testing.expectEqual(stats.heartbeat_count, std.mem.readInt(u64, out[8..16], .little));

    // 4. Backpressure: mark next f2h_rsp slot (3) READY; submit h2f_req slot 3.
    // Request must stay READY until HPS frees f2h_rsp slot 3.
    const rsp3_owner: usize = @intCast(f2h_rsp_offset + 3 * slot_size + slot_owner);
    const req3_owner: usize = @intCast(h2f_req_offset + 3 * slot_size + slot_owner);
    writeU32At(&backing, rsp3_owner, owner_ready);
    try submitRawSlot(&backing, h2f_req_offset, 3, 4, 404, op_ping, kind_request, 0, "");
    try std.testing.expect(!(try ch.poll(4000, 50_000_000, stats, &timers)));
    try std.testing.expect(ch.isBackpressureStalled());
    try std.testing.expectEqual(owner_ready, readU32At(&backing, req3_owner));

    // Free f2h_rsp slot 3; now poll drains request 4 cleanly.
    writeU32At(&backing, rsp3_owner, owner_free);
    try std.testing.expect(try ch.poll(5000, 50_000_000, stats, &timers));
    try std.testing.expect(!ch.isBackpressureStalled());
    const r4 = try takeRawSlot(&backing, f2h_rsp_offset, 3, &out);
    try std.testing.expectEqual(@as(u32, 4), r4.ring_seq);
    try std.testing.expectEqual(@as(u32, 404), r4.corr_id);
    try std.testing.expectEqual(status_ok, r4.status);
}

test "ipc_v2 Flow 2: Kernel->HPS events enforce 2-slot reservation for requests" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    var timers = timer.DefaultQueue.init();
    var out: [max_payload_len]u8 = undefined;

    // 6 events fit (leaving 2 slots reserved for Kernel->HPS requests).
    for (0..6) |i| {
        var payload: [8]u8 = undefined;
        std.mem.writeInt(u64, &payload, @intCast(i + 10), .little);
        try std.testing.expect(try ch.sendEvent(op_evt_boot_ready, &payload));
    }

    // 7th event must drop cleanly and increment dropped_events without erroring.
    try std.testing.expect(!(try ch.sendEvent(op_evt_boot_ready, "12345678")));
    try std.testing.expectEqual(@as(u64, 1), readU64At(&backing, hdr_dropped_events));

    // Reserved 2 slots must still be usable by Kernel->HPS requests.
    const c1 = try ch.sendRequest(op_host_echo, "req-a", 50_000, 1000, &timers);
    const c2 = try ch.sendRequest(op_host_echo, "req-b", 50_000, 1000, &timers);
    try std.testing.expect(c1 != 0 and c2 != 0 and c1 != c2);

    // Verify first event's wire encoding (`kind = Event`, `corr_id = 0`, `ring_seq = 1`).
    const ev0 = try takeRawSlot(&backing, f2h_req_offset, 0, &out);
    try std.testing.expectEqual(@as(u32, 1), ev0.ring_seq);
    try std.testing.expectEqual(@as(u32, 0), ev0.corr_id);
    try std.testing.expectEqual(op_evt_boot_ready, ev0.opcode);
    try std.testing.expectEqual(kind_event, ev0.kind);
    try std.testing.expectEqual(status_ok, ev0.status);
    try std.testing.expectEqual(@as(u16, 8), ev0.payload_len);
}

test "ipc_v2 Flow 3: Kernel->HPS multi-flight out-of-order replies, timeouts, and late drop" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    var timers = timer.DefaultQueue.init();
    const stats = sampleStats();
    var out: [max_payload_len]u8 = undefined;

    // Issue 4 concurrent requests (fills static pending table); 5th fails TooManyInFlight.
    const c1 = try ch.sendRequest(op_host_echo, "one", 1_000, 100, &timers);
    const c2 = try ch.sendRequest(op_host_echo, "two", 2_000, 100, &timers);
    const c3 = try ch.sendRequest(op_host_echo, "three", 500, 100, &timers);
    const c4 = try ch.sendRequest(op_host_get_time, "", 3_000, 100, &timers);
    try std.testing.expectError(
        error.TooManyInFlight,
        ch.sendRequest(op_host_echo, "five", 1_000, 100, &timers),
    );
    try std.testing.expectEqual(@as(usize, 4), timers.activeCount());

    // Drain the 4 outbound requests from f2h_req as HPS would.
    for (0..4) |i| {
        const req = try takeRawSlot(&backing, f2h_req_offset, i, &out);
        try std.testing.expectEqual(@as(u32, @intCast(i + 1)), req.ring_seq);
        try std.testing.expectEqual(kind_request, req.kind);
    }

    // HPS replies OUT OF ORDER: c2 first (ring_seq=1), then c1 (ring_seq=2).
    try submitRawSlot(&backing, h2f_rsp_offset, 0, 1, c2, op_host_echo, kind_response, status_ok, "two");
    try submitRawSlot(&backing, h2f_rsp_offset, 1, 2, c1, op_host_echo, kind_response, status_ok, "one");
    try std.testing.expect(try ch.poll(200, 50_000_000, stats, &timers));
    try std.testing.expectEqual(@as(usize, 2), timers.activeCount());

    // Expect EVT_HOST_CALL_DONE for c2, then c1 on f2h_req (slots 4 and 5).
    const done2 = try takeRawSlot(&backing, f2h_req_offset, 4, &out);
    try std.testing.expectEqual(op_evt_host_call_done, done2.opcode);
    try std.testing.expectEqual(kind_event, done2.kind);
    try std.testing.expectEqual(c2, std.mem.readInt(u32, out[0..4], .little));
    try std.testing.expectEqual(host_call_ok, std.mem.readInt(u16, out[4..6], .little));
    try std.testing.expectEqualStrings("two", out[12..15]);

    const done1 = try takeRawSlot(&backing, f2h_req_offset, 5, &out);
    try std.testing.expectEqual(op_evt_host_call_done, done1.opcode);
    try std.testing.expectEqual(kind_event, done1.kind);
    try std.testing.expectEqual(c1, std.mem.readInt(u32, out[0..4], .little));
    try std.testing.expectEqual(host_call_ok, std.mem.readInt(u16, out[4..6], .little));
    try std.testing.expectEqualStrings("one", out[12..15]);

    // Advance time to 700 -> c3 (deadline 600) times out via TimerQueue!
    _ = timers.fireDue(700);
    try std.testing.expect(ch.takeNotifyPending());
    try std.testing.expectEqual(@as(usize, 1), timers.activeCount());

    const done3 = try takeRawSlot(&backing, f2h_req_offset, 6, &out);
    try std.testing.expectEqual(op_evt_host_call_done, done3.opcode);
    try std.testing.expectEqual(c3, std.mem.readInt(u32, out[0..4], .little));
    try std.testing.expectEqual(host_call_timeout, std.mem.readInt(u16, out[4..6], .little));

    // A LATE reply for expired c3 (ring_seq=3) must advance h2f_rsp cleanly,
    // increment late_rsp_count, and NOT fault the channel (c4 still works next).
    try submitRawSlot(&backing, h2f_rsp_offset, 2, 3, c3, op_host_echo, kind_response, status_ok, "late");
    _ = try ch.poll(750, 50_000_000, stats, &timers);
    try std.testing.expectEqual(@as(u64, 1), readU64At(&backing, hdr_late_rsp_count));

    // Now reply to c4 (ring_seq=4); channel is completely healthy.
    var time_bytes: [8]u8 = undefined;
    std.mem.writeInt(u64, &time_bytes, 9_999_999, .little);
    try submitRawSlot(&backing, h2f_rsp_offset, 3, 4, c4, op_host_get_time, kind_response, status_ok, &time_bytes);
    try std.testing.expect(try ch.poll(800, 50_000_000, stats, &timers));
    try std.testing.expectEqual(@as(usize, 0), timers.activeCount());

    const done4 = try takeRawSlot(&backing, f2h_req_offset, 7, &out);
    try std.testing.expectEqual(op_evt_host_call_done, done4.opcode);
    try std.testing.expectEqual(kind_event, done4.kind);
    try std.testing.expectEqual(c4, std.mem.readInt(u32, out[0..4], .little));
    try std.testing.expectEqual(host_call_ok, std.mem.readInt(u16, out[4..6], .little));
}

test "ipc_v2 Option A error recovery: BAD_SEQ, BAD_LEN, BAD_OP, and BAD_KIND" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    var timers = timer.DefaultQueue.init();
    const stats = sampleStats();
    var out: [max_payload_len]u8 = undefined;

    // 1. Out-of-order ring_seq=99 -> BAD_SEQ, expected_seq stays 1.
    try submitRawSlot(&backing, h2f_req_offset, 0, 99, 10, op_ping, kind_request, 0, "");
    try std.testing.expect(try ch.poll(100, 50_000_000, stats, &timers));
    const r_seq = try takeRawSlot(&backing, f2h_rsp_offset, 0, &out);
    try std.testing.expectEqual(@as(u32, 10), r_seq.corr_id);
    try std.testing.expectEqual(status_bad_seq, r_seq.status);

    // 2. Oversized payload_len=225 with valid ring_seq=1 -> BAD_LEN, expected_seq -> 2.
    const slot1_base: usize = @intCast(h2f_req_offset + 1 * slot_size);
    writeU32At(&backing, slot1_base + slot_flags, 0);
    writeU32At(&backing, slot1_base + slot_ring_seq, 1);
    writeU32At(&backing, slot1_base + slot_corr_id, 11);
    writeU32At(&backing, slot1_base + slot_op_kind, packOpKind(op_echo, kind_request));
    writeU32At(&backing, slot1_base + slot_status_len, packStatusLen(0, 225));
    writeU64At(&backing, slot1_base + slot_reserved1, 0);
    writeU32At(&backing, slot1_base + slot_owner, owner_ready);
    try std.testing.expect(try ch.poll(200, 50_000_000, stats, &timers));
    const r_len = try takeRawSlot(&backing, f2h_rsp_offset, 1, &out);
    try std.testing.expectEqual(@as(u32, 11), r_len.corr_id);
    try std.testing.expectEqual(status_bad_len, r_len.status);

    // 3. Unknown opcode 0x00FF with ring_seq=2 -> BAD_OP, expected_seq -> 3.
    try submitRawSlot(&backing, h2f_req_offset, 2, 2, 12, 0x00FF, kind_request, 0, "");
    try std.testing.expect(try ch.poll(300, 50_000_000, stats, &timers));
    const r_op = try takeRawSlot(&backing, f2h_rsp_offset, 2, &out);
    try std.testing.expectEqual(@as(u32, 12), r_op.corr_id);
    try std.testing.expectEqual(status_bad_op, r_op.status);

    // 4. Request with corr_id=0 (invalid) with ring_seq=3 -> BAD_KIND, expected_seq -> 4.
    try submitRawSlot(&backing, h2f_req_offset, 3, 3, 0, op_ping, kind_request, 0, "");
    try std.testing.expect(try ch.poll(400, 50_000_000, stats, &timers));
    const r_kind = try takeRawSlot(&backing, f2h_rsp_offset, 3, &out);
    try std.testing.expectEqual(status_bad_kind, r_kind.status);

    // 5. Stray Response on h2f_req (ring_seq=4) -> must NOT reply, just count error + free slot.
    try submitRawSlot(&backing, h2f_req_offset, 4, 4, 13, op_ping, kind_response, 0, "");
    try std.testing.expect(!(try ch.poll(500, 50_000_000, stats, &timers)));
    const req4_owner: usize = @intCast(h2f_req_offset + 4 * slot_size + slot_owner);
    try std.testing.expectEqual(owner_free, readU32At(&backing, req4_owner));
    try std.testing.expectEqual(@as(u64, 5), readU64At(&backing, hdr_kernel_err_count));

    // 6. Valid PING at ring_seq=5 recovers cleanly.
    try submitRawSlot(&backing, h2f_req_offset, 5, 5, 14, op_ping, kind_request, 0, "");
    try std.testing.expect(try ch.poll(600, 50_000_000, stats, &timers));
    const r_ok = try takeRawSlot(&backing, f2h_rsp_offset, 4, &out);
    try std.testing.expectEqual(@as(u32, 14), r_ok.corr_id);
    try std.testing.expectEqual(status_ok, r_ok.status);
}

test "ipc_v2 TEST_CALL_HPS triggers HOST_ECHO, reports REMOTE_ERR/BUSY, and wraps 8 slots" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    var timers = timer.DefaultQueue.init();
    const stats = sampleStats();
    var out: [max_payload_len]u8 = undefined;

    // 1. Wrap h2f_req / f2h_rsp cleanly past 8 slots (10 PINGs).
    for (0..10) |i| {
        const slot = i % @as(usize, @intCast(slot_count));
        const seq: u32 = @intCast(i + 1);
        const cid: u32 = @intCast(100 + i);
        try submitRawSlot(&backing, h2f_req_offset, slot, seq, cid, op_ping, kind_request, 0, "");
        try std.testing.expect(try ch.poll(1000 + i, 50_000_000, stats, &timers));
        const rsp = try takeRawSlot(&backing, f2h_rsp_offset, slot, &out);
        try std.testing.expectEqual(seq, rsp.ring_seq);
        try std.testing.expectEqual(cid, rsp.corr_id);
        try std.testing.expectEqual(status_ok, rsp.status);
    }

    // 2. TEST_CALL_HPS with timeout_ms=5 + tag="from-hps" -> assigns corr_id and enqueues HOST_ECHO.
    var trigger_payload: [12]u8 = undefined;
    std.mem.writeInt(u32, trigger_payload[0..4], 5, .little);
    @memcpy(trigger_payload[4..12], "from-hps");
    try submitRawSlot(&backing, h2f_req_offset, 2, 11, 501, op_test_call_hps, kind_request, 0, &trigger_payload);
    try std.testing.expect(try ch.poll(2000, 50_000_000, stats, &timers));

    const tr_rsp = try takeRawSlot(&backing, f2h_rsp_offset, 2, &out);
    try std.testing.expectEqual(@as(u32, 501), tr_rsp.corr_id);
    try std.testing.expectEqual(status_ok, tr_rsp.status);
    try std.testing.expectEqual(@as(u16, 4), tr_rsp.payload_len);
    const assigned_cid = std.mem.readInt(u32, out[0..4], .little);
    try std.testing.expect(assigned_cid != 0);

    // Kernel emitted HOST_ECHO("from-hps") on f2h_req slot 0.
    const host_req = try takeRawSlot(&backing, f2h_req_offset, 0, &out);
    try std.testing.expectEqual(kind_request, host_req.kind);
    try std.testing.expectEqual(op_host_echo, host_req.opcode);
    try std.testing.expectEqual(assigned_cid, host_req.corr_id);
    try std.testing.expectEqualStrings("from-hps", out[0..host_req.payload_len]);

    // HPS replies with REMOTE_ERR (status_internal) -> EVT_HOST_CALL_DONE reports host_call_remote_err.
    try submitRawSlot(&backing, h2f_rsp_offset, 0, 1, assigned_cid, op_host_echo, kind_response, status_internal, "");
    try std.testing.expect(try ch.poll(2100, 50_000_000, stats, &timers));
    const done = try takeRawSlot(&backing, f2h_req_offset, 1, &out);
    try std.testing.expectEqual(op_evt_host_call_done, done.opcode);
    try std.testing.expectEqual(assigned_cid, std.mem.readInt(u32, out[0..4], .little));
    try std.testing.expectEqual(host_call_remote_err, std.mem.readInt(u16, out[4..6], .little));
    try std.testing.expectEqual(status_internal, std.mem.readInt(u16, out[6..8], .little));
}

test "ipc_v2 sendUsbTxDone encodes exact 32-byte LE OP_EVT_USB_TX_DONE payload" {
    var backing: [12288]u8 align(8) = @splat(0);
    var ipc_reg = mem.SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };
    var ch = try Channel.init(&ipc_reg);
    var out: [max_payload_len]u8 = undefined;

    try std.testing.expect(try ch.sendUsbTxDone(
        7,
        42,
        0x1122_3344_5566_7788,
        256,
        0x8594_4171_F739_67E8,
    ));
    try std.testing.expect(ch.takeNotifyPending());

    const ev = try takeRawSlot(&backing, f2h_req_offset, 0, &out);
    try std.testing.expectEqual(op_evt_usb_tx_done, ev.opcode);
    try std.testing.expectEqual(kind_event, ev.kind);
    try std.testing.expectEqual(@as(u32, 0), ev.corr_id);
    try std.testing.expectEqual(@as(u16, 32), ev.payload_len);
    try std.testing.expectEqual(@as(u32, 7), std.mem.readInt(u32, out[0..4], .little));
    try std.testing.expectEqual(@as(u32, 42), std.mem.readInt(u32, out[4..8], .little));
    try std.testing.expectEqual(@as(u64, 0x1122_3344_5566_7788), std.mem.readInt(u64, out[8..16], .little));
    try std.testing.expectEqual(@as(u64, 256), std.mem.readInt(u64, out[16..24], .little));
    try std.testing.expectEqual(@as(u64, 0x8594_4171_F739_67E8), std.mem.readInt(u64, out[24..32], .little));
}
