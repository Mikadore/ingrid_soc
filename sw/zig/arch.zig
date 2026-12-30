// sw/zig/arch.zig -- RV64I/Zicsr machine-mode trap and handoff primitives.
//
// The Ingrid core implements RV64I 32-bit instructions plus the documented
// Zicsr/MRET/WFI subset (docs/18, docs/19 section 5). No M/A/F/D/C extension.
// These small inline-assembly helpers keep the Zig apps in that subset.

const std = @import("std");
const mmio = @import("mmio.zig");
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
pub const cause_ecall_from_s_mode: u64 = 9;
pub const cause_ecall_from_m_mode: u64 = 11;

/// Privilege encodings used in mstatus.MPP (M=3, S=1, U=0).
pub const privilege_mode_u: u64 = 0;
pub const privilege_mode_s: u64 = 1;
pub const privilege_mode_m: u64 = 3;

/// mstatus bit positions/masks for the implemented fields.
pub const mstatus_sie_mask: u64 = 1 << 1;
pub const mstatus_mie_shift: u6 = 3;
pub const mstatus_spie_mask: u64 = 1 << 5;
pub const mstatus_mpie_shift: u6 = 7;
pub const mstatus_spp_mask: u64 = 1 << 8;
pub const mstatus_mpp_shift: u6 = 11;
pub const mstatus_mie_mask: u64 = 1 << 3;
pub const mstatus_mpie_mask: u64 = 1 << 7;
pub const mstatus_mpp_mask: u64 = 3 << 11;
pub const mstatus_mpp_s: u64 = privilege_mode_s << 11;

/// Bit masks for `mie` / `mip` machine and supervisor interrupt sources.
pub const mip_ssip_mask: u64 = 1 << 1;
pub const mie_msie_mask: u64 = 1 << 3;
pub const mip_stip_mask: u64 = 1 << 5;
pub const mie_mtie_mask: u64 = 1 << 7;
pub const mip_seip_mask: u64 = 1 << 9;
pub const mie_meie_mask: u64 = 1 << 11;

/// Zicntr counter enable mask (`CY=bit 0 | TM=bit 1 | IR=bit 2`).
pub const counteren_cy_tm_ir_mask: u64 = 0x7;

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

pub inline fn writeMedeleg(value: u64) void {
    asm volatile ("csrw medeleg, %[value]" : : [value] "r" (value));
}

pub inline fn writeMideleg(value: u64) void {
    asm volatile ("csrw mideleg, %[value]" : : [value] "r" (value));
}

pub inline fn writeMip(value: u64) void {
    asm volatile ("csrw mip, %[value]" : : [value] "r" (value));
}

pub inline fn setMipSsip() void {
    asm volatile ("csrsi mip, 2" ::: .{ .memory = true });
}

pub inline fn setMipStip() void {
    const mask: u64 = mip_stip_mask;
    asm volatile ("csrs mip, %[mask]" : : [mask] "r" (mask) : .{ .memory = true });
}

pub inline fn clearMipStip() void {
    const mask: u64 = mip_stip_mask;
    asm volatile ("csrc mip, %[mask]" : : [mask] "r" (mask) : .{ .memory = true });
}

pub inline fn writeStvec(value: u64) void {
    asm volatile ("csrw stvec, %[value]" : : [value] "r" (value));
}

pub inline fn writeSscratch(value: u64) void {
    asm volatile ("csrw sscratch, %[value]" : : [value] "r" (value));
}

pub inline fn writeSepc(value: u64) void {
    asm volatile ("csrw sepc, %[value]" : : [value] "r" (value));
}

pub inline fn writeScause(value: u64) void {
    asm volatile ("csrw scause, %[value]" : : [value] "r" (value));
}

pub inline fn writeStval(value: u64) void {
    asm volatile ("csrw stval, %[value]" : : [value] "r" (value));
}

pub inline fn writeSie(value: u64) void {
    asm volatile ("csrw sie, %[value]" : : [value] "r" (value));
}

pub inline fn writeSatp(value: u64) void {
    asm volatile ("csrw satp, %[value]" : : [value] "r" (value));
}

pub inline fn readMcounteren() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mcounteren" : [out] "=r" (out));
    return out;
}

pub inline fn writeMcounteren(value: u64) void {
    asm volatile ("csrw mcounteren, %[value]" : : [value] "r" (value) : .{ .memory = true });
}

pub inline fn readScounteren() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], scounteren" : [out] "=r" (out));
    return out;
}

pub inline fn writeScounteren(value: u64) void {
    asm volatile ("csrw scounteren, %[value]" : : [value] "r" (value) : .{ .memory = true });
}

pub inline fn readMcountinhibit() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mcountinhibit" : [out] "=r" (out));
    return out;
}

pub inline fn writeMcountinhibit(value: u64) void {
    asm volatile ("csrw mcountinhibit, %[value]" : : [value] "r" (value) : .{ .memory = true });
}

pub inline fn readCycle() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], cycle" : [out] "=r" (out));
    return out;
}

pub inline fn readTime() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], time" : [out] "=r" (out));
    return out;
}

pub inline fn readInstret() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], instret" : [out] "=r" (out));
    return out;
}

pub inline fn readMcycle() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], mcycle" : [out] "=r" (out));
    return out;
}

pub inline fn readMinstret() u64 {
    var out: u64 = undefined;
    asm volatile ("csrr %[out], minstret" : [out] "=r" (out));
    return out;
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

/// Capture the current architectural PC via PC-relative `auipc` (stays
/// zero-extended in DDR `0x0000_0000_8000_xxxx`).
pub inline fn currentPc() u64 {
    var out: u64 = undefined;
    asm volatile ("auipc %[out], 0" : [out] "=r" (out));
    return out;
}

/// Capture the current stack pointer (`sp` / `x2`).
pub inline fn readSp() u64 {
    var out: u64 = undefined;
    asm volatile ("mv %[out], sp" : [out] "=r" (out));
    return out;
}

/// Core-side MMIO helpers for `ingrid_cache_ctrl` (`0x0002_0300..0x0002_03FF`).
pub const cache_ctrl = struct {
    const base: u64 = @as(u64, platform.cache_ctrl.base);

    pub inline fn readId() u64 {
        return mmio.read64(base + @as(u64, platform.cache_ctrl.id));
    }

    pub inline fn readCaps() u64 {
        return mmio.read64(base + @as(u64, platform.cache_ctrl.caps));
    }

    pub inline fn readStatus() u64 {
        return mmio.read64(base + @as(u64, platform.cache_ctrl.status));
    }

    pub inline fn isBusy() bool {
        return (readStatus() & platform.cache_ctrl.status_busy_mask) != 0;
    }

    pub inline fn waitIdle() void {
        while (isBusy()) {}
    }

    pub inline fn drain() void {
        mmio.write64(
            base + @as(u64, platform.cache_ctrl.cmd),
            platform.cache_ctrl.cmd_drain_mask,
        );
        waitIdle();
    }

    pub inline fn drainForce() void {
        mmio.write64(
            base + @as(u64, platform.cache_ctrl.cmd),
            platform.cache_ctrl.cmd_drain_force_mask,
        );
        waitIdle();
    }

    pub inline fn invalidateAll() void {
        mmio.write64(
            base + @as(u64, platform.cache_ctrl.cmd),
            platform.cache_ctrl.cmd_inval_all_mask,
        );
        waitIdle();
    }

    pub inline fn clearErrors(mask: u64) void {
        mmio.write64(base + @as(u64, platform.cache_ctrl.err_clear), mask);
    }
};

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

/// Enter S-mode at `entry` with `a0 = HANDOFF_BASE`, `a1 = MAILBOX_BASE`,
/// `a2 = M2S_EVENTS_BASE`, `sp = 0` (kernel `_start` sets its DDR stack
/// immediately), `mstatus.MPP = S (01)`, `mstatus.MPIE = 1`, `SIE = 0`.
/// Never returns to the caller.
pub fn enterSupervisorMode(entry: u64) noreturn {
    const s_mstatus: u64 = mstatus_mpp_s | mstatus_mpie_mask;
    asm volatile (
        "csrw mepc, %[entry]\n"
        ++ "csrw mstatus, %[mstat]\n"
        ++ "li sp, 0\n"
        ++ "mret"
        :
        : [entry] "r" (entry),
          [mstat] "r" (s_mstatus),
          [_a0] "{x10}" (@as(u64, platform.handoff.base)),
          [_a1] "{x11}" (@as(u64, platform.mbox.base)),
          [_a2] "{x12}" (@as(u64, platform.m2s_events.base)),
        : .{ .memory = true }
    );
    unreachable;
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
