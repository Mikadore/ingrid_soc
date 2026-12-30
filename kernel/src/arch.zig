//! RV64IM + Zicsr machine-mode architecture primitives for the Ingrid core.

const builtin = @import("builtin");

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
