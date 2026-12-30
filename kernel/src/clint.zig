//! Core-Local Interruptor (CLINT) timebase helpers for the S-mode Ingrid kernel.
//!
//! Because `ingrid_clint` (`0x20200`) is M-mode-only via PMP, S-mode reads
//! `MTIME` and programs `MTIMECMP` through the resident M-mode monitor's
//! `SBI_GET_TIME` / `SBI_SET_TIMER` `ecall` ABI (`sbi.zig`).

const std = @import("std");
const sbi = @import("sbi.zig");

pub const SecMillis = struct {
    sec: u64,
    ms: u16,
};

pub inline fn readMtime() u64 {
    return sbi.getTime();
}

pub inline fn writeMtimecmp(deadline: u64) void {
    sbi.setTimer(deadline);
}

pub inline fn disarmTimer() void {
    sbi.setTimer(std.math.maxInt(u64));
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
