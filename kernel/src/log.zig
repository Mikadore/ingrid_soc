//! Structured `std.log` backend with CLINT `MTIME` timestamps over polled UART.
//!
//! Formats each log line into a stack-local fixed buffer (zero heap allocation,
//! safe before `mem.init()`) and truncates cleanly with `...\r\n` if a message
//! exceeds the line buffer capacity.

const std = @import("std");
const clint = @import("clint.zig");
const platform = @import("platform");
const uart = @import("uart.zig");

pub const line_buf_len: usize = 192;

var runtime_min_level: std.log.Level = .info;

pub fn setLevel(level: std.log.Level) void {
    runtime_min_level = level;
}

pub fn getLevel() std.log.Level {
    return runtime_min_level;
}

pub fn isEnabledRuntime(level: std.log.Level) bool {
    return @intFromEnum(level) <= @intFromEnum(runtime_min_level);
}

fn levelTag(comptime level: std.log.Level) []const u8 {
    return switch (level) {
        .err => "ERR",
        .warn => "WARN",
        .info => "INFO",
        .debug => "DEBUG",
    };
}

/// Format a timestamped CRLF log line into `buf`, truncating with `...\r\n` on
/// overflow so logging never fails or panics.
pub fn formatLine(
    buf: []u8,
    ticks: u64,
    tick_hz: u64,
    comptime level: std.log.Level,
    comptime scope: @EnumLiteral(),
    comptime format: []const u8,
    args: anytype,
) []const u8 {
    const ts = clint.ticksToSecMillis(ticks, tick_hz);
    const scope_name = @tagName(scope);
    const crlf = "\r\n";
    const trunc_suffix = "...\r\n";

    if (buf.len < trunc_suffix.len) return buf[0..0];

    const body_cap = buf.len - crlf.len;
    const prefix = std.fmt.bufPrint(
        buf[0..body_cap],
        "[{d}.{d:0>3}s] {s}({s}): ",
        .{ ts.sec, ts.ms, levelTag(level), scope_name },
    ) catch {
        const keep = buf.len - trunc_suffix.len;
        @memcpy(buf[keep..buf.len], trunc_suffix);
        return buf;
    };

    const msg_slice = std.fmt.bufPrint(buf[prefix.len..body_cap], format, args) catch {
        const keep = buf.len - trunc_suffix.len;
        @memcpy(buf[keep..buf.len], trunc_suffix);
        return buf;
    };

    const total_body = prefix.len + msg_slice.len;
    @memcpy(buf[total_body .. total_body + crlf.len], crlf);
    return buf[0 .. total_body + crlf.len];
}

/// `std.Options.logFn` implementation for the freestanding Ingrid kernel.
pub fn logFn(
    comptime level: std.log.Level,
    comptime scope: @EnumLiteral(),
    comptime format: []const u8,
    args: anytype,
) void {
    if (!isEnabledRuntime(level)) return;

    var buf: [line_buf_len]u8 = undefined;
    const line = formatLine(
        &buf,
        clint.readMtime(),
        platform.clint.tick_hz,
        level,
        scope,
        format,
        args,
    );
    uart.writeBytes(line);
}

test "formatLine renders timestamped scoped log lines" {
    var buf: [192]u8 = undefined;
    const line = formatLine(
        &buf,
        50_000 * 7, // 7 ms @ 50 MHz
        50_000_000,
        .info,
        .boot,
        "seq={d} entry=0x{x}",
        .{ @as(u64, 1), @as(u64, 0x8000) },
    );
    try std.testing.expectEqualStrings(
        "[0.007s] INFO(boot): seq=1 entry=0x8000\r\n",
        line,
    );

    const warn_line = formatLine(
        &buf,
        50_000_000 * 12 + 50_000 * 345,
        50_000_000,
        .warn,
        .mem,
        "free={d}",
        .{@as(u64, 4096)},
    );
    try std.testing.expectEqualStrings(
        "[12.345s] WARN(mem): free=4096\r\n",
        warn_line,
    );
}

test "formatLine truncates cleanly when message exceeds buffer" {
    var small: [36]u8 = undefined;
    const line = formatLine(
        &small,
        0,
        50_000_000,
        .err,
        .trap,
        "this message is far too long for thirty six bytes",
        .{},
    );
    try std.testing.expectEqual(@as(usize, 36), line.len);
    try std.testing.expect(std.mem.endsWith(u8, line, "...\r\n"));
}

test "runtime level filtering respects severity ordering" {
    const saved = getLevel();
    defer setLevel(saved);

    setLevel(.warn);
    try std.testing.expect(isEnabledRuntime(.err));
    try std.testing.expect(isEnabledRuntime(.warn));
    try std.testing.expect(!isEnabledRuntime(.info));
    try std.testing.expect(!isEnabledRuntime(.debug));

    setLevel(.debug);
    try std.testing.expect(isEnabledRuntime(.debug));
}
