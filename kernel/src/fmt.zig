//! Freestanding fixed-buffer formatting for early console output.
//!
//! Decimal formatting intentionally uses 64-bit unsigned division/remainder so
//! the RV64IM hardware divider is exercised from Milestone 1 without pulling
//! in `compiler-rt`.

const std = @import("std");
const handoff = @import("handoff.zig");
const mem = @import("mem.zig");
const platform = @import("platform");

pub const FixedWriter = struct {
    buf: []u8,
    len: usize = 0,

    pub fn init(buf: []u8) FixedWriter {
        return .{ .buf = buf, .len = 0 };
    }

    pub fn slice(self: *const FixedWriter) []const u8 {
        return self.buf[0..self.len];
    }

    pub fn writeByte(self: *FixedWriter, b: u8) void {
        if (self.len < self.buf.len) {
            self.buf[self.len] = b;
            self.len += 1;
        }
    }

    pub fn writeStr(self: *FixedWriter, s: []const u8) void {
        for (s) |b| self.writeByte(b);
    }

    pub fn writeDecU64(self: *FixedWriter, value: u64) void {
        var digits: [20]u8 = undefined;
        var count: usize = 0;
        var v = value;
        while (true) {
            digits[count] = '0' + @as(u8, @intCast(v % 10));
            count += 1;
            v /= 10;
            if (v == 0) break;
        }
        while (count > 0) {
            count -= 1;
            self.writeByte(digits[count]);
        }
    }

    pub fn writeHexU64(self: *FixedWriter, value: u64) void {
        const hex_digits = "0123456789abcdef";
        self.writeStr("0x");
        var started = false;
        var shift: u6 = 60;
        while (true) {
            const nibble: usize = @intCast((value >> shift) & 0xF);
            if (nibble != 0 or started or shift == 0) {
                started = true;
                self.writeByte(hex_digits[nibble]);
            }
            if (shift == 0) break;
            shift -= 4;
        }
    }
};

pub fn formatBootBanner(buf: []u8, rec: ?handoff.Record, clock_hz: u64) []const u8 {
    var w = FixedWriter.init(buf);
    w.writeStr("INGRID KERNEL M2\r\n");
    if (rec) |r| {
        w.writeStr("seq=");
        w.writeDecU64(r.seq);
        w.writeStr(" entry=");
        w.writeHexU64(r.entry_pc);
        w.writeStr(" len=");
        w.writeDecU64(r.img_len);
        w.writeStr(" clk=");
        w.writeDecU64(clock_hz);
        w.writeStr("\r\n");
    } else {
        w.writeStr("handoff=invalid\r\n");
    }
    return w.slice();
}

pub fn formatMemorySummary(buf: []u8, layout: mem.Layout, guard_ok: bool) []const u8 {
    var w = FixedWriter.init(buf);
    w.writeStr("heap=");
    w.writeHexU64(layout.heap.base);
    w.writeStr("..");
    w.writeHexU64(layout.heap.end());
    w.writeStr(" stack=");
    w.writeHexU64(layout.stack.base);
    w.writeStr("..");
    w.writeHexU64(layout.stack.end());
    w.writeStr(" ipc=");
    w.writeHexU64(layout.ipc.base);
    w.writeStr("..");
    w.writeHexU64(layout.ipc.end());
    w.writeStr(" guard=");
    w.writeStr(if (guard_ok) "ok" else "BAD");
    w.writeStr("\r\n");
    return w.slice();
}

test "FixedWriter formats decimal and hex boundary values" {
    var buf: [64]u8 = undefined;

    var w = FixedWriter.init(&buf);
    w.writeDecU64(0);
    w.writeByte(' ');
    w.writeDecU64(50_000_000);
    w.writeByte(' ');
    w.writeDecU64(std.math.maxInt(u64));
    try std.testing.expectEqualStrings("0 50000000 18446744073709551615", w.slice());

    w = FixedWriter.init(&buf);
    w.writeHexU64(0);
    w.writeByte(' ');
    w.writeHexU64(0x8000);
    w.writeByte(' ');
    w.writeHexU64(0xdeadbeef_01234567);
    try std.testing.expectEqualStrings("0x0 0x8000 0xdeadbeef01234567", w.slice());
}

test "formatBootBanner renders expected valid and invalid banners" {
    var buf: [128]u8 = undefined;
    const rec = handoff.Record{
        .magic = platform.handoff.magic,
        .seq = 1,
        .state = platform.mbox.result_accepted,
        .reason = platform.boot_reason.none,
        .entry_pc = platform.payload_base,
        .img_base = platform.payload_base,
        .img_len = 1234,
        .mailbox_base = platform.mbox.base,
    };
    const valid = formatBootBanner(&buf, rec, 50_000_000);
    try std.testing.expectEqualStrings(
        "INGRID KERNEL M2\r\nseq=1 entry=0x80000000 len=1234 clk=50000000\r\n",
        valid,
    );

    const invalid = formatBootBanner(&buf, null, 50_000_000);
    try std.testing.expectEqualStrings(
        "INGRID KERNEL M2\r\nhandoff=invalid\r\n",
        invalid,
    );
}

test "formatMemorySummary renders heap, stack, ipc, and guard status" {
    var buf: [160]u8 = undefined;
    const layout = mem.Layout{
        .boot = .{ .base = platform.boot_base, .size = platform.boot_size },
        .handoff = .{ .base = platform.handoff.base, .size = platform.handoff.size },
        .result = .{ .base = platform.result.base, .size = platform.result.size },
        .m2s_events = .{ .base = platform.m2s_events.base, .size = platform.m2s_events.size },
        .ipc = .{ .base = platform.ipc.base, .size = platform.ipc.size },
        .image = .{ .base = platform.payload_base, .size = 0x8000 },
        .heap = .{ .base = 0x8000_8000, .size = 0x03FF_5FC0 },
        .stack_guard = .{ .base = 0x83FF_DFC0, .size = 64 },
        .stack = .{ .base = 0x83FF_E000, .size = 8192 },
    };
    const line = formatMemorySummary(&buf, layout, true);
    try std.testing.expectEqualStrings(
        "heap=0x80008000..0x83ffdfc0 stack=0x83ffe000..0x84000000 ipc=0x5000..0x8000 guard=ok\r\n",
        line,
    );
}
