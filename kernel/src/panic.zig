//! Kernel panic handler with re-entrancy protection, headless `RESULT` BRAM
//! crash evidence, and polled UART diagnostic reporting (Milestone 3).
//!
//! `RESULT` BRAM crash layout (`0x4040..0x407F`):
//!   +0x00 MAGIC       = 0x494E475249444552 ("INGRIDER")
//!   +0x08 COUNTER     = last heartbeat counter before panic (preserved)
//!   +0x10 PANIC_PC    = caller return address (`ret_addr orelse @returnAddress()`)
//!   +0x18 PANIC_FLAGS = bit 0: stack_guard_bad, bit 1: double_panic,
//!                       bits [63:32]: low 32 bits of `sp`

const std = @import("std");
const arch = @import("arch.zig");
const fmt = @import("fmt.zig");
const handoff = @import("handoff.zig");
const mem = @import("mem.zig");
const mmio = @import("mmio.zig");
const platform = @import("platform");
const uart = @import("uart.zig");

pub const panic_magic: u64 = handoff.panic_magic; // "INGRIDER"
pub const result_panic_pc_offset: u64 = 0x10;
pub const result_panic_flags_offset: u64 = 0x18;

pub const flag_stack_guard_bad: u64 = 1 << 0;
pub const flag_double_panic: u64 = 1 << 1;

pub const GuardState = enum {
    uninit,
    ok,
    bad,

    pub fn label(self: GuardState) []const u8 {
        return switch (self) {
            .uninit => "uninit",
            .ok => "ok",
            .bad => "BAD",
        };
    }
};

var panicking: bool = false;
var registered_guard: ?mem.StackGuard = null;

pub fn registerStackGuard(guard: mem.StackGuard) void {
    registered_guard = guard;
}

pub fn checkRegisteredGuard() GuardState {
    const guard = registered_guard orelse return .uninit;
    return if (guard.isIntact()) .ok else .bad;
}

pub fn packFlags(guard_state: GuardState, double_panic: bool, sp: u64) u64 {
    var flags: u64 = (sp & 0xFFFF_FFFF) << 32;
    if (guard_state == .bad) flags |= flag_stack_guard_bad;
    if (double_panic) flags |= flag_double_panic;
    return flags;
}

/// Format a compact single-line panic report using `fmt.FixedWriter` (zero
/// heap allocation, minimal stack usage).
pub fn formatReport(
    buf: []u8,
    msg: []const u8,
    ra: u64,
    sp: u64,
    guard_state: GuardState,
) []const u8 {
    var w = fmt.FixedWriter.init(buf);
    w.writeStr("PANIC: ");
    w.writeStr(msg);
    w.writeStr(" ra=");
    w.writeHexU64(ra);
    w.writeStr(" sp=");
    w.writeHexU64(sp);
    w.writeStr(" guard=");
    w.writeStr(guard_state.label());
    w.writeStr("\r\n");
    return w.slice();
}

fn writeCrashEvidence(ra: u64, flags: u64) void {
    const base = platform.result.base;
    mmio.write64(base + result_panic_pc_offset, ra);
    mmio.write64(base + result_panic_flags_offset, flags);
    mmio.write64(base + platform.result.magic_offset, panic_magic);
}

/// Root panic callback bound via `pub const panic = std.debug.FullPanic(kernel.panic.handle)`.
pub fn handle(msg: []const u8, ret_addr: ?usize) noreturn {
    @branchHint(.cold);
    arch.disableInterrupts();

    const sp = arch.readSp();
    const ra: u64 = @intCast(ret_addr orelse @returnAddress());

    if (panicking) {
        // Re-entrant panic: skip UART formatting and park immediately so a
        // corrupted stack cannot recurse forever.
        writeCrashEvidence(ra, packFlags(.bad, true, sp));
        while (true) {}
    }
    panicking = true;

    const guard_state = checkRegisteredGuard();
    // Publish BRAM crash evidence BEFORE UART output so headless HPS always
    // observes the panic record even if UART formatting/output stalls.
    writeCrashEvidence(ra, packFlags(guard_state, false, sp));

    var buf: [160]u8 = undefined;
    const report = formatReport(&buf, msg, ra, sp, guard_state);
    uart.writeBytes(report);

    while (true) {}
}

test "packFlags encodes stack guard state, double panic, and low 32-bit sp" {
    try std.testing.expectEqual(
        @as(u64, 0x0001_ff80_0000_0000),
        packFlags(.ok, false, 0x1ff80),
    );
    try std.testing.expectEqual(
        @as(u64, 0x0001_dfc0_0000_0001),
        packFlags(.bad, false, 0x1dfc0),
    );
    try std.testing.expectEqual(
        @as(u64, 0x0001_e000_0000_0003),
        packFlags(.bad, true, 0x1e000),
    );
    try std.testing.expectEqual(
        @as(u64, 0x83ff_ff80_0000_0000),
        packFlags(.ok, false, 0x83ff_ff80),
    );
}

test "formatReport renders concise panic diagnostics for all guard states" {
    var buf: [160]u8 = undefined;

    const bad = formatReport(&buf, "stack guard corrupted", 0x8124, 0x1ff40, .bad);
    try std.testing.expectEqualStrings(
        "PANIC: stack guard corrupted ra=0x8124 sp=0x1ff40 guard=BAD\r\n",
        bad,
    );

    const ok = formatReport(&buf, "bad handoff", 0x8040, 0x1ff80, .ok);
    try std.testing.expectEqualStrings(
        "PANIC: bad handoff ra=0x8040 sp=0x1ff80 guard=ok\r\n",
        ok,
    );

    const uninit = formatReport(&buf, "mem init failed", 0x8010, 0x1ffc0, .uninit);
    try std.testing.expectEqualStrings(
        "PANIC: mem init failed ra=0x8010 sp=0x1ffc0 guard=uninit\r\n",
        uninit,
    );
}
