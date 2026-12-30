//! M-mode comparison physical-board performance baseline payload.
//!
//! Runs directly in M-mode (`ingrid-hps core reboot --mode m`, zero core or
//! bootloader changes) across a representative subset of the exact same
//! kernels as the S-mode suite, PLUS direct M-mode CLINT `MTIP` + `WFI`
//! (bypassing SBI `ecall` and M-monitor `MTI->STIP` forwarding) to quantify
//! both PMP-vs-unconfined execution parity and resident M-monitor overhead.

const std = @import("std");
const platform = @import("platform");
const layout = @import("layout.zig");
const suite = @import("suite.zig");

const mie_mtie_mask: u64 = 1 << 7;
const machine_timer_cause: u64 = (1 << 63) | 7;

export var m_trap_entry_time: u64 align(8) = 0;
export var m_trap_entry_cycle: u64 align(8) = 0;
export var m_trap_entry_instret: u64 align(8) = 0;
var m_timer_fired: bool = false;

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (
        \\.option push
        \\.option norvc
        \\la sp, _stack_top
        \\la t0, __bss_start
        \\la t1, __bss_end
        \\1:
        \\bgeu t0, t1, 2f
        \\sd zero, 0(t0)
        \\addi t0, t0, 8
        \\j 1b
        \\2:
        \\call mmodeBenchMain
        \\.option pop
    );
}

fn clintWriteMtimecmp(val: u64) void {
    @as(*volatile u64, @ptrFromInt(platform.clint.base + platform.clint.mtimecmp)).* = val;
}

fn mboxNotifyHps() void {
    @as(*volatile u64, @ptrFromInt(platform.mbox.base + platform.mbox.hps_notify)).* = 1;
}

// ---------------------------------------------------------------------------
// Direct M-mode trap handler (stamps time/cycle/instret on entry!)
// ---------------------------------------------------------------------------

export fn mmodeTrapEntry() align(4) callconv(.naked) noreturn {
    asm volatile (
        \\.option push
        \\.option norvc
        \\addi sp, sp, -256
        \\sd x5,   40(sp)
        \\sd x6,   48(sp)
        \\csrr x5, time
        \\la   x6, m_trap_entry_time
        \\sd   x5, 0(x6)
        \\csrr x5, cycle
        \\la   x6, m_trap_entry_cycle
        \\sd   x5, 0(x6)
        \\csrr x5, instret
        \\la   x6, m_trap_entry_instret
        \\sd   x5, 0(x6)
        \\sd x1,   8(sp)
        \\sd x7,   56(sp)
        \\sd x10,  80(sp)
        \\sd x11,  88(sp)
        \\sd x12,  96(sp)
        \\sd x13,  104(sp)
        \\sd x14,  112(sp)
        \\sd x15,  120(sp)
        \\sd x16,  128(sp)
        \\sd x17,  136(sp)
        \\sd x28,  224(sp)
        \\sd x29,  232(sp)
        \\sd x30,  240(sp)
        \\sd x31,  248(sp)
        \\csrr a0, mcause
        \\csrr a1, mepc
        \\csrr a2, mtval
        \\call mmodeTrapDispatch
        \\ld x1,   8(sp)
        \\ld x5,   40(sp)
        \\ld x6,   48(sp)
        \\ld x7,   56(sp)
        \\ld x10,  80(sp)
        \\ld x11,  88(sp)
        \\ld x12,  96(sp)
        \\ld x13,  104(sp)
        \\ld x14,  112(sp)
        \\ld x15,  120(sp)
        \\ld x16,  128(sp)
        \\ld x17,  136(sp)
        \\ld x28,  224(sp)
        \\ld x29,  232(sp)
        \\ld x30,  240(sp)
        \\ld x31,  248(sp)
        \\addi sp, sp, 256
        \\mret
        \\.option pop
    );
}

export fn mmodeTrapDispatch(mcause: u64, mepc: u64, mtval: u64) callconv(.c) void {
    if (mcause == machine_timer_cause) {
        clintWriteMtimecmp(std.math.maxInt(u64));
        @as(*volatile bool, @ptrCast(&m_timer_fired)).* = true;
        return;
    }
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x10)).* = mcause;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x18)).* = mepc;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x20)).* = mtval;
    @as(*volatile u64, @ptrFromInt(platform.result.base + platform.result.magic_offset)).* = layout.fail_magic;
    mboxNotifyHps();
    asm volatile ("csrci mstatus, 8" ::: .{ .memory = true });
    while (true) {
        asm volatile ("wfi" ::: .{ .memory = true });
    }
}

// ---------------------------------------------------------------------------
// Direct M-mode CLINT Timer + WFI Wake-up benchmark (no SBI, no M-monitor!)
// ---------------------------------------------------------------------------

noinline fn runMmodeTimerWfi(delay_ticks: u64) suite.TimerWakeResult {
    const fired_ptr: *volatile bool = @ptrCast(&m_timer_fired);
    fired_ptr.* = false;
    suite.fullFence();

    asm volatile ("csrw mie, %[m]" : : [m] "r" (mie_mtie_mask) : .{ .memory = true });
    asm volatile ("csrci mstatus, 8" ::: .{ .memory = true });

    const start = suite.readCounters();
    const deadline = start.time +% delay_ticks;
    clintWriteMtimecmp(deadline);
    const pre_wfi_time = suite.readTime();
    const entered_before_deadline = @as(i64, @bitCast(deadline -% pre_wfi_time)) > 0;

    asm volatile (
        \\.option push
        \\.option norvc
        \\wfi
        \\csrsi mstatus, 8
        \\.option pop
        ::: .{ .memory = true }
    );
    while (!fired_ptr.*) {}
    asm volatile ("csrci mstatus, 8" ::: .{ .memory = true });
    asm volatile ("csrw mie, zero" ::: .{ .memory = true });
    const end = suite.readCounters();

    const t_entry = @as(*const volatile u64, @ptrCast(&m_trap_entry_time)).*;
    const wake_lat = t_entry -% deadline;
    const after_deadline = @as(i64, @bitCast(t_entry -% deadline)) >= 0;
    const ok: u64 = if (entered_before_deadline and after_deadline) 1 else 0;
    return .{
        .cycles = end.cycle -% start.cycle,
        .instret = end.instret -% start.instret,
        .time_ticks = end.time -% start.time,
        .wake_latency_ticks = wake_lat,
        .checksum = ok,
    };
}

export fn mmodeBenchMain() callconv(.c) noreturn {
    // Disable interrupts, disarm CLINT timer, enable counters, install Direct mtvec.
    asm volatile (
        \\csrci mstatus, 8
        \\csrw mie, zero
        \\csrw mcountinhibit, zero
        ::: .{ .memory = true }
    );
    clintWriteMtimecmp(std.math.maxInt(u64));
    const mtvec_addr: u64 = @intFromPtr(&mmodeTrapEntry) & ~@as(u64, 0x3);
    asm volatile ("csrw mtvec, %[v]" : : [v] "r" (mtvec_addr) : .{ .memory = true });

    // Disable fabric UART interrupts.
    @as(*volatile u64, @ptrFromInt(platform.uart.base + platform.uart.irq_enable)).* = 0;

    _ = suite.runAll(.{
        .mode = layout.mode_mmode,
        .full_suite = false,
        .runTimerWfi = &runMmodeTimerWfi,
        .runSbiPing = null,
        .runUmodeEcall = null,
        .notifyHps = &mboxNotifyHps,
    });

    while (true) {
        asm volatile ("wfi" ::: .{ .memory = true });
    }
}
