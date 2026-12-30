// sw/zig/arch.zig -- RV64I/Zicsr machine-mode trap and handoff primitives.
//
// The Ingrid core implements RV64I 32-bit instructions plus the documented
// Zicsr/MRET/WFI subset (docs/18, docs/19 section 5). No M/A/F/D/C extension.
// These small inline-assembly helpers keep the Zig apps in that subset.

const std = @import("std");
const platform = @import("platform");

/// `mcause` values for machine interrupts (software=3, timer=7, external=11).
pub const machine_software_cause: u64 = 0x8000000000000003;
pub const machine_timer_cause: u64 = 0x8000000000000007;
pub const machine_external_cause: u64 = 0x800000000000000B;

/// Synchronous exception cause codes implemented by the core.
pub const cause_instruction_access_fault: u64 = 1;
pub const cause_illegal_instruction: u64 = 2;
pub const cause_load_access_fault: u64 = 5;
pub const cause_store_access_fault: u64 = 7;
pub const cause_ecall_from_u_mode: u64 = 8;
pub const cause_ecall_from_m_mode: u64 = 11;

/// Privilege encodings used in mstatus.MPP (M=3, U=0).
pub const privilege_mode_u: u64 = 0;
pub const privilege_mode_m: u64 = 3;

/// mstatus bit positions/masks for the implemented fields.
pub const mstatus_mie_shift: u6 = 3;
pub const mstatus_mpie_shift: u6 = 7;
pub const mstatus_mpp_shift: u6 = 11;
pub const mstatus_mie_mask: u64 = 1 << 3;
pub const mstatus_mpie_mask: u64 = 1 << 7;
pub const mstatus_mpp_mask: u64 = 3 << 11;

/// Bit masks for `mie` / `mip` machine interrupt sources.
pub const mie_msie_mask: u64 = 1 << 3;
pub const mie_mtie_mask: u64 = 1 << 7;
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

pub inline fn readMip() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mip" : [out] "=r" (out));
    return out;
}

pub inline fn readMstatus() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mstatus" : [out] "=r" (out));
    return out;
}

pub inline fn writeMstatus(value: u64) void {
    asm volatile ("csrw mstatus, %[value]" : : [value] "r" (value));
}

pub inline fn readMie() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mie" : [out] "=r" (out));
    return out;
}

pub inline fn writeMie(value: u64) void {
    asm volatile ("csrw mie, %[value]" : : [value] "r" (value));
}

pub inline fn readMepc() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mepc" : [out] "=r" (out));
    return out;
}

pub inline fn writeMepc(value: u64) void {
    asm volatile ("csrw mepc, %[value]" : : [value] "r" (value));
}

pub inline fn readMtval() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mtval" : [out] "=r" (out));
    return out;
}

pub inline fn readMscratch() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mscratch" : [out] "=r" (out));
    return out;
}

pub inline fn writeMscratch(value: u64) void {
    asm volatile ("csrw mscratch, %[value]" : : [value] "r" (value));
}

pub inline fn setTrapVector(address: u64) void {
    asm volatile ("csrw mtvec, %[addr]" : : [addr] "r" (address));
}

pub inline fn enableMieMsie() void {
    const mask: u64 = mie_msie_mask;
    asm volatile ("csrs mie, %[mask]" : : [mask] "r" (mask));
}

pub inline fn disableMieMsie() void {
    const mask: u64 = mie_msie_mask;
    asm volatile ("csrc mie, %[mask]" : : [mask] "r" (mask));
}

pub inline fn enableMieMtie() void {
    const mask: u64 = mie_mtie_mask;
    asm volatile ("csrs mie, %[mask]" : : [mask] "r" (mask));
}

pub inline fn disableMieMtie() void {
    const mask: u64 = mie_mtie_mask;
    asm volatile ("csrc mie, %[mask]" : : [mask] "r" (mask));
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

/// Enter U-mode at `entry`: clears mstatus.MPP to U and clears MIE, then
/// executes MRET (which sets privilege from MPP=U, MPP<=U, MIE<=MPIE,
/// MPIE<=1). Never returns to the caller.
pub inline fn enterUserMode(entry: u64) noreturn {
    asm volatile (
        "csrw mepc, %[entry]\n"
        ++ "csrc mstatus, %[mpp_mask]\n"
        ++ "csrci mstatus, 8\n"
        ++ "mret"
        :
        : [entry] "r" (entry),
          [mpp_mask] "r" (@as(u64, mstatus_mpp_mask))
        : .{ .memory = true }
    );
    unreachable;
}

/// Mask all interrupts and sleep in WFI forever (no bus traffic in Wait).
pub inline fn sleepForever() noreturn {
    asm volatile (
        "csrw mie, zero\n"
        ++ "csrw mstatus, zero\n"
        ++ "wfi\n"
        ++ "1:\n"
        ++ "j 1b"
        :
        :
        : .{ .memory = true }
    );
    unreachable;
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
