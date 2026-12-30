//! RV64IM + Zicsr machine-mode architecture primitives for the Ingrid core.

const builtin = @import("builtin");

pub const mstatus_mie_mask: u64 = 1 << 3;
pub const mstatus_mpie_mask: u64 = 1 << 7;
pub const mstatus_mpp_shift: u6 = 11;
pub const mstatus_mpp_mask: u64 = 0x3 << mstatus_mpp_shift;

pub const mie_msie_mask: u64 = 1 << 3;
pub const mie_mtie_mask: u64 = 1 << 7;
pub const mie_meie_mask: u64 = 1 << 11;

/// Clear global `mstatus.MIE` (bit 3) and mask all local `mie` sources so
/// stale bootloader interrupt enable state cannot fire before the kernel
/// installs its own trap vector.
pub inline fn disableInterrupts() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile (
            \\csrci mstatus, 8
            \\csrw mie, zero
            ::: .{ .memory = true }
        );
    }
}

pub inline fn enableGlobalInterrupts() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrsi mstatus, 8" ::: .{ .memory = true });
    }
}

pub inline fn disableGlobalInterrupts() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrci mstatus, 8" ::: .{ .memory = true });
    }
}

pub inline fn writeMtvec(addr: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw mtvec, %[val]"
            :
            : [val] "r" (addr),
            : .{ .memory = true }
        );
    }
}

pub inline fn readMtvec() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], mtvec"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn readMstatus() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], mstatus"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn readMie() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], mie"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn writeMie(mask: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw mie, %[val]"
            :
            : [val] "r" (mask),
            : .{ .memory = true }
        );
    }
}

pub inline fn setMieBits(mask: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrs mie, %[val]"
            :
            : [val] "r" (mask),
            : .{ .memory = true }
        );
    }
}

pub inline fn clearMieBits(mask: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrc mie, %[val]"
            :
            : [val] "r" (mask),
            : .{ .memory = true }
        );
    }
}

/// Park the hart in `CoreState::Wait` until any enabled interrupt (`mie & mip`)
/// becomes pending. Wakes even when `mstatus.MIE == 0`, enabling the standard
/// race-free `disableGlobalInterrupts -> check -> wfi -> enableGlobalInterrupts`
/// idle sequence.
pub inline fn wfi() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("wfi" ::: .{ .memory = true });
    }
}

/// Capture the current stack pointer (`sp` / `x2`) for diagnostics and panic
/// reports. Returns 0 when compiled for non-RISC-V host unit tests.
pub inline fn readSp() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("mv %[out], sp"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

// Freestanding C-ABI memory builtins required when `-fno-compiler-rt` is set
// and `std.fmt` / `std.Io.Writer` emits bulk copies or fills. Byte loops avoid
// unaligned multi-byte accesses on Ingrid's strict-alignment RV64IM core, and
// the empty asm barrier prevents LLVM LoopIdiomRecognize from turning them
// back into recursive calls to themselves.
comptime {
    if (builtin.os.tag == .freestanding) {
        @export(&freestandingMemcpy, .{ .name = "memcpy" });
        @export(&freestandingMemmove, .{ .name = "memmove" });
        @export(&freestandingMemset, .{ .name = "memset" });
    }
}

fn freestandingMemcpy(noalias dst: [*]u8, noalias src: [*]const u8, len: usize) callconv(.c) [*]u8 {
    for (0..len) |i| {
        dst[i] = src[i];
        asm volatile ("" ::: .{ .memory = true });
    }
    return dst;
}

fn freestandingMemmove(dst: [*]u8, src: [*]const u8, len: usize) callconv(.c) [*]u8 {
    if (@intFromPtr(dst) < @intFromPtr(src)) {
        for (0..len) |i| {
            dst[i] = src[i];
            asm volatile ("" ::: .{ .memory = true });
        }
    } else if (@intFromPtr(dst) > @intFromPtr(src)) {
        var i: usize = len;
        while (i > 0) {
            i -= 1;
            dst[i] = src[i];
            asm volatile ("" ::: .{ .memory = true });
        }
    }
    return dst;
}

fn freestandingMemset(dst: [*]u8, byte: u8, len: usize) callconv(.c) [*]u8 {
    for (0..len) |i| {
        dst[i] = byte;
        asm volatile ("" ::: .{ .memory = true });
    }
    return dst;
}
