//! Core-Local Interruptor (CLINT) timebase helpers for the Ingrid kernel.
//!
//! Reads the 64-bit `MTIME` counter (`platform.clint.base + platform.clint.mtime`)
//! ticking at `platform.clint.tick_hz` (50 MHz default) and converts ticks to
//! `{ sec, ms }` for log timestamps using RV64M hardware division.

const std = @import("std");
const mmio = @import("mmio.zig");
const platform = @import("platform");

pub const SecMillis = struct {
    sec: u64,
    ms: u16,
};

pub inline fn readMtime() u64 {
    return mmio.read64(platform.clint.base + platform.clint.mtime);
}

pub inline fn readMsip() bool {
    return (mmio.read64(platform.clint.base + platform.clint.msip) & platform.clint.msip_pending_mask) != 0;
}

pub inline fn writeMsip(pending: bool) void {
    mmio.write64(
        platform.clint.base + platform.clint.msip,
        if (pending) platform.clint.msip_pending_mask else 0,
    );
}

pub inline fn readMtimecmp() u64 {
    return mmio.read64(platform.clint.base + platform.clint.mtimecmp);
}

pub inline fn writeMtimecmp(deadline: u64) void {
    mmio.write64(platform.clint.base + platform.clint.mtimecmp, deadline);
}

pub inline fn disarmTimer() void {
    writeMtimecmp(std.math.maxInt(u64));
}

/// Convert raw CLINT `MTIME` ticks into whole seconds and milliseconds
/// (`0..999`) without intermediate `u64` overflow for any realistic `tick_hz`.
pub fn ticksToSecMillis(ticks: u64, tick_hz: u64) SecMillis {
    if (tick_hz == 0) return .{ .sec = 0, .ms = 0 };
    const sec = ticks / tick_hz;
    const rem = ticks % tick_hz;
    const ms: u16 = @intCast((rem * 1000) / tick_hz);
    return .{ .sec = sec, .ms = ms };
}

test "ticksToSecMillis converts boundary and multi-second CLINT counts" {
    const hz: u64 = 50_000_000;
    try std.testing.expectEqual(SecMillis{ .sec = 0, .ms = 0 }, ticksToSecMillis(0, hz));
    try std.testing.expectEqual(SecMillis{ .sec = 0, .ms = 1 }, ticksToSecMillis(50_000, hz));
    try std.testing.expectEqual(SecMillis{ .sec = 0, .ms = 999 }, ticksToSecMillis(49_999_999, hz));
    try std.testing.expectEqual(SecMillis{ .sec = 1, .ms = 0 }, ticksToSecMillis(50_000_000, hz));
    try std.testing.expectEqual(SecMillis{ .sec = 123, .ms = 456 }, ticksToSecMillis(123 * hz + 456 * 50_000, hz));
    try std.testing.expectEqual(SecMillis{ .sec = 0, .ms = 0 }, ticksToSecMillis(999, 0));
}
