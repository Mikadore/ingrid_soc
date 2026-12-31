//! RV64IM + Zicsr Supervisor-mode (`satp=Bare`, no MMU) architecture
//! primitives for the Ingrid kernel.
//!
//! Contains ZERO M-mode CSR instructions and ZERO `mret` instructions
//! (statically enforced by `sw/tools/check_rv64i.py --kind kernel`).

const builtin = @import("builtin");

pub const sstatus_sie_mask: u64 = 1 << 1;
pub const sstatus_spie_mask: u64 = 1 << 5;
pub const sstatus_spp_mask: u64 = 1 << 8;
pub const sstatus_sum_mask: u64 = 1 << 18;
pub const sstatus_mxr_mask: u64 = 1 << 19;

pub const satp_mode_bare: u64 = 0;
pub const satp_mode_sv39: u64 = 8;

pub const sie_ssie_mask: u64 = 1 << 1;
pub const sie_stie_mask: u64 = 1 << 5;
pub const sie_seie_mask: u64 = 1 << 9;

pub const sip_ssip_mask: u64 = 1 << 1;

/// Clear global `sstatus.SIE` (bit 1) and mask all local `sie` sources.
pub inline fn disableInterrupts() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile (
            \\csrci sstatus, 2
            \\csrw sie, zero
            ::: .{ .memory = true }
        );
    }
}

pub inline fn enableGlobalInterrupts() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrsi sstatus, 2" ::: .{ .memory = true });
    }
}

pub inline fn disableGlobalInterrupts() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrci sstatus, 2" ::: .{ .memory = true });
    }
}

pub inline fn writeStvec(addr: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw stvec, %[val]"
            :
            : [val] "r" (addr),
            : .{ .memory = true }
        );
    }
}

pub inline fn readStvec() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], stvec"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn readSstatus() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], sstatus"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn readSie() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], sie"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn writeSie(mask: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw sie, %[val]"
            :
            : [val] "r" (mask),
            : .{ .memory = true }
        );
    }
}

pub inline fn setSieBits(mask: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrs sie, %[val]"
            :
            : [val] "r" (mask),
            : .{ .memory = true }
        );
    }
}

pub inline fn clearSieBits(mask: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrc sie, %[val]"
            :
            : [val] "r" (mask),
            : .{ .memory = true }
        );
    }
}

pub inline fn readSip() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], sip"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn setSipSsip() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrsi sip, 2" ::: .{ .memory = true });
    }
}

pub inline fn clearSipSsip() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrci sip, 2" ::: .{ .memory = true });
    }
}

pub inline fn writeSscratch(val: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw sscratch, %[val]"
            :
            : [val] "r" (val),
            : .{ .memory = true }
        );
    }
}

pub inline fn readSatp() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], satp"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn writeSatp(val: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw satp, %[val]"
            :
            : [val] "r" (val),
            : .{ .memory = true }
        );
    }
}

/// Flush all TLB entries (global + non-global) via `sfence.vma zero, zero`.
pub inline fn sfenceVmaAll() void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("sfence.vma zero, zero" ::: .{ .memory = true });
    }
}

/// Flush TLB entries matching `vaddr` (`sfence.vma rs1, zero`).
pub inline fn sfenceVmaAddr(vaddr: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("sfence.vma %[va], zero"
            :
            : [va] "r" (vaddr),
            : .{ .memory = true }
        );
    }
}

/// Flush only non-global (`G == 0`) TLB entries (`sfence.vma zero, rs2 != x0`).
/// On Ingrid (`ASIDLEN = 0`), passing a non-zero `rs2` preserves `G == 1`
/// kernel mappings in the 16-entry TLB across user context switches.
pub inline fn sfenceVmaNonGlobal() void {
    if (builtin.cpu.arch == .riscv64) {
        const tag: u64 = 1;
        asm volatile ("sfence.vma zero, %[t]"
            :
            : [t] "r" (tag),
            : .{ .memory = true }
        );
    }
}

pub inline fn readScounteren() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], scounteren"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn writeScounteren(val: u64) void {
    if (builtin.cpu.arch == .riscv64) {
        asm volatile ("csrw scounteren, %[val]"
            :
            : [val] "r" (val),
            : .{ .memory = true }
        );
    }
}

pub inline fn readCycle() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], cycle"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn readTime() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], time"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

pub inline fn readInstret() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("csrr %[out], instret"
            : [out] "=r" (-> u64),
        );
    }
    return 0;
}

/// Park the hart in `CoreState::Wait` until any enabled interrupt (`mie & mip`,
/// including delegated `sie & sip`) becomes pending. Legal in S-mode (`TW=0`),
/// waking even when `sstatus.SIE == 0`.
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

/// Capture the current architectural PC via PC-relative `auipc` (stays
/// zero-extended in DDR `0x0000_0000_8000_xxxx`). Returns 0 on host tests.
pub inline fn currentPc() u64 {
    if (builtin.cpu.arch == .riscv64) {
        return asm volatile ("auipc %[out], 0"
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
