// sw/zig/arch.zig -- RV64I/Zicsr machine-mode trap and handoff primitives.
//
// The Ingrid core implements RV64I 32-bit instructions plus the documented
// Zicsr/MRET/WFI subset (docs/18, docs/19 section 5). No M/A/F/D/C extension.
// These small inline-assembly helpers keep the Zig apps in that subset.

const std = @import("std");
const platform = @import("platform");

/// `mcause` value for a machine external interrupt (cause 11).
pub const machine_external_cause: u64 = 0x800000000000000B;

/// Bit mask for `mie.MEIE` (machine external interrupt enable).
pub const mie_meie_mask: u64 = 1 << 11;

/// Handoff jump assembled from generated map constants so both sides agree.
const handoff_jump_asm = std.fmt.comptimePrint(
    "li sp, {d}\nli a0, {d}\nli a1, {d}\njr %[entry]",
    .{
        @as(u64, platform.boot_stack_top),
        @as(u64, platform.handoff.base),
        @as(u64, platform.mbox.base),
    },
);

/// Return from a trap after restoring the bootstack pointer promised by
/// docs/19 section 6.4. The bootloader's handler keeps no resume context; it
/// only returns to the wait loop on rejected/spurious entries.
const mret_boot_asm = std.fmt.comptimePrint(
    "li sp, {d}\nmret",
    .{@as(u64, platform.boot_stack_top)},
);

pub inline fn readMcause() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mcause" : [out] "=r" (out));
    return out;
}

pub inline fn setTrapVector(address: u64) void {
    asm volatile ("csrw mtvec, %[addr]" : : [addr] "r" (address));
}

pub inline fn enableMieMeie() void {
    const mask: u64 = mie_meie_mask;
    asm volatile ("csrs mie, %[mask]" : : [mask] "r" (mask));
}

pub inline fn enableMstatusMie() void {
    asm volatile ("csrsi mstatus, 8");
}

pub inline fn wfi() void {
    asm volatile ("wfi");
}

pub inline fn resetSp() void {
    asm volatile (
        std.fmt.comptimePrint("li sp, {d}", .{@as(u64, platform.boot_stack_top)})
        ::: .{ .sp = true, .memory = true }
    );
}

/// Hand off to the payload and never return (docs/19 section 6.4).
pub fn handoffTo(entry: u64) noreturn {
    asm volatile (
        handoff_jump_asm
        :
        : [entry] "r" (entry),
        : .{ .memory = true, .sp = true, .a0 = true, .a1 = true }
    );
    unreachable;
}

/// MRET after restoring the bootstack pointer; never returns to caller.
pub fn mretBoot() noreturn {
    asm volatile (
        mret_boot_asm
        ::: .{ .memory = true, .sp = true }
    );
    unreachable;
}
