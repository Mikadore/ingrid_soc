//! S-mode (`satp=Bare`) physical-board performance baseline payload.
//!
//! Strictly S-mode (`--privilege s` audited by `sw/tools/check_rv64i.py`):
//!   - Runs the full benchmark suite (`00..90`) across Categories 0..6.
//!   - Measures CLINT timer interrupt + `WFI` wake-up via SBI `SET_TIMER` +
//!     M-monitor `MTI->STIP` injection + S-mode `stvec` trap entry (stamping
//!     `rdtime` immediately upon entering the S-mode trap vector).
//!   - After publishing `INGRIDOK` + `INGPERF1` + `HPS_NOTIFY`, enters an
//!     interactive S-mode `m2s_events` (`USB_TX_DATA`) server supporting:
//!       * Clock-frequency calibration pulses (`cookie == 0xCA11_xxxx`):
//!         pulses `HPS_NOTIFY`, waits `len` ticks on `time` (`50_000_000` = 1s),
//!         records exact `d_cycle`, `d_time`, `d_instret`, pulses `HPS_NOTIFY`.
//!       * HPS/mailbox round-trip latency (`cookie >= 0xE000_0000`):
//!         reads `USB_TX_BUF[offset..offset+len]`, computes FNV-1a, publishes
//!         core-side `m_timestamp`, `t_wake`, `c_wake`, `i_wake`, `t_done`,
//!         `c_done`, `i_done` in BRAM `0x4680`, and pulses `HPS_NOTIFY`.

const std = @import("std");
const platform = @import("platform");
const layout = @import("layout.zig");
const suite = @import("suite.zig");

const sstatus_sie_mask: u64 = 1 << 1;
const sstatus_spie_mask: u64 = 1 << 5;
const sstatus_spp_mask: u64 = 1 << 8;
const sie_ssie_mask: u64 = 1 << 1;
const sie_stie_mask: u64 = 1 << 5;

const exc_ecall_u: u64 = 8;
const irq_software: u64 = 1;
const irq_timer: u64 = 5;
const interrupt_bit: u64 = 1 << 63;

// Shared trap-entry timestamp & status variables (.bss, zero-initialized).
export var trap_entry_time: u64 align(8) = 0;
export var trap_entry_cycle: u64 align(8) = 0;
export var trap_entry_instret: u64 align(8) = 0;
var timer_fired: bool = false;
var umode_calls: u64 = 0;

const TrapFrame = extern struct {
    regs: [32]u64,
    sepc: u64,
    sstatus: u64,
    scause: u64,
    stval: u64,
};

comptime {
    if (@sizeOf(TrapFrame) != 288) @compileError("TrapFrame size mismatch");
}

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
        \\call smodeBenchMain
        \\.option pop
    );
}

// ---------------------------------------------------------------------------
// SBI calls (S -> M ecall handled by resident bootloader M-monitor)
// ---------------------------------------------------------------------------

inline fn sbiCall(fid: u64, arg0: u64, arg1: u64) u64 {
    var out0: u64 = undefined;
    asm volatile ("ecall"
        : [r0] "={x10}" (out0),
        : [a0] "{x10}" (arg0),
          [a1] "{x11}" (arg1),
          [a7] "{x17}" (fid),
        : .{ .x11 = true, .memory = true }
    );
    return out0;
}

fn sbiSetTimer(deadline: u64) void {
    _ = sbiCall(platform.sbi.fid_set_timer, deadline, 0);
}

fn sbiNotifyHps() void {
    _ = sbiCall(platform.sbi.fid_notify_hps, 0, 0);
}

noinline fn benchSbiPing(seed: u64, iters: u64) u64 {
    var acc: u64 = seed;
    var i: u64 = 0;
    while (i < iters) : (i += 1) {
        acc = sbiCall(platform.sbi.fid_ping, acc, i +% 1);
    }
    return acc;
}

// ---------------------------------------------------------------------------
// Delegated U-mode ECALL stub & benchmark
// ---------------------------------------------------------------------------

export fn umodeEcallStub() align(4) callconv(.naked) noreturn {
    asm volatile (
        \\.option push
        \\.option norvc
        \\ecall
        \\1:
        \\j 1b
        \\.option pop
    );
}

noinline fn invokeUmodeEcallOnce(a: u64, b: u64) u64 {
    const stub_addr: u64 = @intFromPtr(&umodeEcallStub);
    var res: u64 = undefined;
    asm volatile (
        \\.option push
        \\.option norvc
        \\csrw sscratch, sp
        \\csrw sepc, %[stub]
        \\csrc sstatus, %[spp_sie]
        \\la x12, 1f
        \\mv x13, sp
        \\sret
        \\1:
        \\.option pop
        : [ret] "={x10}" (res),
        : [arg0] "{x10}" (a),
          [arg1] "{x11}" (b),
          [stub] "r" (stub_addr),
          [spp_sie] "r" (@as(u64, sstatus_spp_mask | sstatus_sie_mask | sstatus_spie_mask)),
        : .{ .x12 = true, .x13 = true, .memory = true }
    );
    return res;
}

noinline fn benchUmodeEcall(seed: u64, iters: u64) u64 {
    var acc: u64 = seed;
    var i: u64 = 0;
    while (i < iters) : (i += 1) {
        acc = invokeUmodeEcallOnce(acc, i +% 3);
    }
    return acc;
}

// ---------------------------------------------------------------------------
// S-mode trap entry (stamps cycle/instret/time immediately on entry!)
// ---------------------------------------------------------------------------

export fn smodeTrapEntry() align(4) callconv(.naked) noreturn {
    asm volatile (
        \\.option push
        \\.option norvc
        \\csrrw sp, sscratch, sp
        \\bnez sp, 1f
        \\csrrw sp, sscratch, sp
        \\1:
        \\addi sp, sp, -288
        \\sd x5,   40(sp)
        \\sd x6,   48(sp)
        \\csrr x5, time
        \\la   x6, trap_entry_time
        \\sd   x5, 0(x6)
        \\csrr x5, cycle
        \\la   x6, trap_entry_cycle
        \\sd   x5, 0(x6)
        \\csrr x5, instret
        \\la   x6, trap_entry_instret
        \\sd   x5, 0(x6)
        \\sd zero, 0(sp)
        \\sd x1,   8(sp)
        \\sd x3,   24(sp)
        \\sd x4,   32(sp)
        \\sd x7,   56(sp)
        \\sd x8,   64(sp)
        \\sd x9,   72(sp)
        \\sd x10,  80(sp)
        \\sd x11,  88(sp)
        \\sd x12,  96(sp)
        \\sd x13,  104(sp)
        \\sd x14,  112(sp)
        \\sd x15,  120(sp)
        \\sd x16,  128(sp)
        \\sd x17,  136(sp)
        \\sd x18,  144(sp)
        \\sd x19,  152(sp)
        \\sd x20,  160(sp)
        \\sd x21,  168(sp)
        \\sd x22,  176(sp)
        \\sd x23,  184(sp)
        \\sd x24,  192(sp)
        \\sd x25,  200(sp)
        \\sd x26,  208(sp)
        \\sd x27,  216(sp)
        \\sd x28,  224(sp)
        \\sd x29,  232(sp)
        \\sd x30,  240(sp)
        \\sd x31,  248(sp)
        \\csrr t0, sstatus
        \\andi t1, t0, 256
        \\bnez t1, 2f
        \\csrrw t1, sscratch, zero
        \\sd t1,   16(sp)
        \\j 3f
        \\2:
        \\addi t1, sp, 288
        \\sd t1,   16(sp)
        \\3:
        \\csrr t1, sepc
        \\sd t1,   256(sp)
        \\sd t0,   264(sp)
        \\csrr t1, scause
        \\sd t1,   272(sp)
        \\csrr t1, stval
        \\sd t1,   280(sp)
        \\mv a0, sp
        \\call smodeTrapDispatch
        \\ld t0,   264(sp)
        \\andi t1, t0, 256
        \\bnez t1, 4f
        \\addi t1, sp, 288
        \\csrw sscratch, t1
        \\4:
        \\ld t1,   256(sp)
        \\csrw sepc, t1
        \\csrw sstatus, t0
        \\ld x1,   8(sp)
        \\ld x3,   24(sp)
        \\ld x4,   32(sp)
        \\ld x5,   40(sp)
        \\ld x6,   48(sp)
        \\ld x7,   56(sp)
        \\ld x8,   64(sp)
        \\ld x9,   72(sp)
        \\ld x10,  80(sp)
        \\ld x11,  88(sp)
        \\ld x12,  96(sp)
        \\ld x13,  104(sp)
        \\ld x14,  112(sp)
        \\ld x15,  120(sp)
        \\ld x16,  128(sp)
        \\ld x17,  136(sp)
        \\ld x18,  144(sp)
        \\ld x19,  152(sp)
        \\ld x20,  160(sp)
        \\ld x21,  168(sp)
        \\ld x22,  176(sp)
        \\ld x23,  184(sp)
        \\ld x24,  192(sp)
        \\ld x25,  200(sp)
        \\ld x26,  208(sp)
        \\ld x27,  216(sp)
        \\ld x28,  224(sp)
        \\ld x29,  232(sp)
        \\ld x30,  240(sp)
        \\ld x31,  248(sp)
        \\ld sp,   16(sp)
        \\sret
        \\.option pop
    );
}

export fn smodeTrapDispatch(frame: *TrapFrame) callconv(.c) void {
    const is_irq = (frame.scause & interrupt_bit) != 0;
    const code = frame.scause & ~interrupt_bit;
    if (is_irq) {
        if (code == irq_timer) {
            sbiSetTimer(std.math.maxInt(u64));
            @as(*volatile bool, @ptrCast(&timer_fired)).* = true;
            return;
        }
        if (code == irq_software) {
            asm volatile ("csrci sip, 2" ::: .{ .memory = true });
            return;
        }
    } else if (code == exc_ecall_u) {
        frame.regs[10] = frame.regs[10] +% frame.regs[11];
        frame.sepc = frame.regs[12];
        frame.regs[2] = frame.regs[13];
        frame.sstatus = (frame.sstatus | sstatus_spp_mask) & ~sstatus_spie_mask;
        umode_calls +%= 1;
        return;
    }
    // Unexpected trap: publish diagnostic to BRAM RESULT and halt in WFI.
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x10)).* = frame.scause;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x18)).* = frame.sepc;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x20)).* = frame.stval;
    @as(*volatile u64, @ptrFromInt(platform.result.base + platform.result.magic_offset)).* = layout.fail_magic;
    sbiNotifyHps();
    asm volatile ("csrci sstatus, 2" ::: .{ .memory = true });
    while (true) {
        asm volatile ("wfi" ::: .{ .memory = true });
    }
}

// ---------------------------------------------------------------------------
// S-mode CLINT Timer + WFI Wake-up benchmark
// ---------------------------------------------------------------------------

noinline fn runSmodeTimerWfi(delay_ticks: u64) suite.TimerWakeResult {
    const fired_ptr: *volatile bool = @ptrCast(&timer_fired);
    fired_ptr.* = false;
    // Drain DDR bank dirtied by `fired_ptr.* = false` so `sbiSetTimer`'s
    // M-monitor BRAM stack push does not trigger a hidden DDR auto-drain
    // inside the timed interval.
    suite.fullFence();

    // Enable STIE only; keep SIE clear until right before WFI so we verify
    // time < deadline before sleeping!
    asm volatile ("csrw sie, %[m]" : : [m] "r" (sie_stie_mask) : .{ .memory = true });
    asm volatile ("csrci sstatus, 2" ::: .{ .memory = true });

    const start = suite.readCounters();
    const deadline = start.time +% delay_ticks;
    sbiSetTimer(deadline);
    const pre_wfi_time = suite.readTime();
    const entered_before_deadline = @as(i64, @bitCast(deadline -% pre_wfi_time)) > 0;

    asm volatile (
        \\.option push
        \\.option norvc
        \\wfi
        \\csrsi sstatus, 2
        \\.option pop
        ::: .{ .memory = true }
    );
    while (!fired_ptr.*) {}
    asm volatile ("csrci sstatus, 2" ::: .{ .memory = true });
    asm volatile ("csrw sie, zero" ::: .{ .memory = true });
    const end = suite.readCounters();

    const t_entry = @as(*const volatile u64, @ptrCast(&trap_entry_time)).*;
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

// ---------------------------------------------------------------------------
// Post-suite Interactive Server (Clock Calibration & HPS/Mailbox Round-Trip)
// ---------------------------------------------------------------------------

const m2s = platform.m2s_events;

fn runInteractiveServer() noreturn {
    const reply: *volatile layout.InteractiveReply = @ptrFromInt(layout.bram_interactive_reply);
    reply.seq = 0;
    reply.magic = layout.interactive_magic;

    var cons_idx: usize = 0;
    var cons_count: u64 = 0;
    var reply_seq: u64 = 0;

    // Enable SSIE for M-monitor -> S-mode `m2s_events` notifications.
    asm volatile ("csrci sip, 2" ::: .{ .memory = true });
    asm volatile ("csrw sie, %[m]" : : [m] "r" (sie_ssie_mask) : .{ .memory = true });

    while (true) {
        // Ensure dirty_bank_mask == 0 before sleeping so M-monitor's BRAM
        // stack push on incoming doorbell never triggers a hidden DDR drain.
        suite.fullFence();
        const slot_base = m2s.base + m2s.slots_offset + (@as(u64, @intCast(cons_idx)) * m2s.slot_size);
        asm volatile ("csrci sstatus, 2" ::: .{ .memory = true });
        if (@as(*const volatile u32, @ptrFromInt(slot_base + m2s.slot_owner)).* != m2s.owner_ready) {
            asm volatile ("wfi" ::: .{ .memory = true });
        }
        asm volatile ("csrsi sstatus, 2" ::: .{ .memory = true });

        if (@as(*const volatile u32, @ptrFromInt(slot_base + m2s.slot_owner)).* != m2s.owner_ready) {
            continue;
        }

        // Snapshot immediate wake counters (recorded at trap entry if woken by SSI).
        const t_wake = @as(*const volatile u64, @ptrCast(&trap_entry_time)).*;
        const c_wake = @as(*const volatile u64, @ptrCast(&trap_entry_cycle)).*;
        const i_wake = @as(*const volatile u64, @ptrCast(&trap_entry_instret)).*;

        const id_flags = @as(*const volatile u32, @ptrFromInt(slot_base + m2s.slot_event_id)).*;
        const event_id: u16 = @truncate(id_flags);
        const event_seq = @as(*const volatile u32, @ptrFromInt(slot_base + m2s.slot_event_seq)).*;
        const mbox_seq = @as(*const volatile u32, @ptrFromInt(slot_base + m2s.slot_mbox_seq)).*;
        const buf_offset = @as(*const volatile u64, @ptrFromInt(slot_base + m2s.slot_arg0)).*;
        const len = @as(*const volatile u64, @ptrFromInt(slot_base + m2s.slot_arg1)).*;
        const cookie = @as(*const volatile u64, @ptrFromInt(slot_base + m2s.slot_arg2)).*;
        const m_ts = @as(*const volatile u64, @ptrFromInt(slot_base + m2s.slot_timestamp)).*;

        if (event_id == m2s.event_usb_tx_data) {
            const cookie_hi = cookie >> 16;
            if (cookie_hi == 0xCA11) {
                // Symmetric clock-frequency calibration pulse:
                //   1. Wait 1 ms settle so HPS is cleanly blocked in UIO wait_irq().
                //   2. Drain DDR, read cal0, immediately pulse HPS_NOTIFY #1.
                //   3. Wait exact `wait_ticks` on `time`, read cal1, immediately
                //      pulse HPS_NOTIFY #2 (identical path -> ~0 ppm asymmetry!).
                //   4. Publish `reply` in BRAM (HPS spins briefly on reply.seq).
                var wait_ticks: u64 = 25_000_000;
                if (len >= 8 and buf_offset <= m2s.usb_tx_buf_size - 8) {
                    const ptr: [*]const volatile u8 = @ptrFromInt(m2s.usb_tx_buf_base + buf_offset);
                    var b: [8]u8 = undefined;
                    for (0..8) |k| b[k] = ptr[k];
                    wait_ticks = std.mem.readInt(u64, &b, .little);
                }
                @as(*volatile u32, @ptrFromInt(slot_base + m2s.slot_owner)).* = m2s.owner_free;
                cons_idx = (cons_idx + 1) & @as(usize, @intCast(m2s.slot_count - 1));
                cons_count +%= 1;
                @as(*volatile u64, @ptrFromInt(m2s.base + m2s.hdr_cons_count)).* = cons_count;

                const settle0 = suite.readTime();
                while ((suite.readTime() -% settle0) < 50_000) {}
                suite.fullFence();

                const cal0 = suite.readCounters();
                sbiNotifyHps();
                while ((suite.readTime() -% cal0.time) < wait_ticks) {}
                const cal1 = suite.readCounters();
                sbiNotifyHps();

                reply_seq +%= 1;
                reply.magic = layout.interactive_magic;
                reply.cookie = cookie;
                reply.event_seq = event_seq;
                reply.mbox_seq = mbox_seq;
                reply.len = wait_ticks;
                reply.checksum = 0;
                reply.m_timestamp = m_ts;
                reply.t_wake = t_wake;
                reply.c_wake = c_wake;
                reply.i_wake = i_wake;
                reply.t_done = cal1.time;
                reply.c_done = cal1.cycle;
                reply.i_done = cal1.instret;
                reply.aux0 = cal1.cycle -% cal0.cycle;
                reply.aux1 = cal1.time -% cal0.time;
                reply.aux2 = cal1.instret -% cal0.instret;
                reply.seq = reply_seq;
            } else {
                // HPS/mailbox round-trip latency test: hash USB_TX_BUF[offset..offset+len].
                var h: u64 = 0xcbf29ce484222325;
                if (len <= m2s.usb_tx_buf_size and buf_offset <= m2s.usb_tx_buf_size - len) {
                    const ptr: [*]const volatile u8 = @ptrFromInt(m2s.usb_tx_buf_base + buf_offset);
                    var k: usize = 0;
                    const n: usize = @intCast(len);
                    while (k < n) : (k += 1) {
                        h ^= ptr[k];
                        h *%= 0x00000100000001b3;
                    }
                }
                // Release m2s slot and write metadata before final counter stamp.
                @as(*volatile u32, @ptrFromInt(slot_base + m2s.slot_owner)).* = m2s.owner_free;
                cons_idx = (cons_idx + 1) & @as(usize, @intCast(m2s.slot_count - 1));
                cons_count +%= 1;
                @as(*volatile u64, @ptrFromInt(m2s.base + m2s.hdr_cons_count)).* = cons_count;

                reply_seq +%= 1;
                reply.magic = layout.interactive_magic;
                reply.cookie = cookie;
                reply.event_seq = event_seq;
                reply.mbox_seq = mbox_seq;
                reply.len = len;
                reply.checksum = h;
                reply.m_timestamp = m_ts;
                reply.t_wake = t_wake;
                reply.c_wake = c_wake;
                reply.i_wake = i_wake;
                reply.aux0 = 0;
                reply.aux1 = 0;
                reply.aux2 = 0;
                // Capture core-side done counters right before publishing seq & notifying HPS
                // (no post-notify writes -> zero race with HPS readback).
                const done = suite.readCounters();
                reply.t_done = done.time;
                reply.c_done = done.cycle;
                reply.i_done = done.instret;
                reply.seq = reply_seq;
                sbiNotifyHps();
            }
        } else {
            @as(*volatile u32, @ptrFromInt(slot_base + m2s.slot_owner)).* = m2s.owner_free;
            cons_idx = (cons_idx + 1) & @as(usize, @intCast(m2s.slot_count - 1));
            cons_count +%= 1;
            @as(*volatile u64, @ptrFromInt(m2s.base + m2s.hdr_cons_count)).* = cons_count;
        }
    }
}

// ---------------------------------------------------------------------------
// S-mode Main
// ---------------------------------------------------------------------------

export fn smodeBenchMain(_: u64, _: u64, _: u64) callconv(.c) noreturn {
    // Disable interrupts, disarm timer, install Direct-mode stvec.
    asm volatile (
        \\csrci sstatus, 2
        \\csrw sie, zero
        \\csrw sscratch, zero
        ::: .{ .memory = true }
    );
    sbiSetTimer(std.math.maxInt(u64));
    const stvec_addr: u64 = @intFromPtr(&smodeTrapEntry) & ~@as(u64, 0x3);
    asm volatile ("csrw stvec, %[v]" : : [v] "r" (stvec_addr) : .{ .memory = true });

    // Disable fabric UART interrupts (polled TX only during UART bench).
    @as(*volatile u64, @ptrFromInt(platform.uart.base + platform.uart.irq_enable)).* = 0;

    _ = suite.runAll(.{
        .mode = layout.mode_smode,
        .full_suite = true,
        .runTimerWfi = &runSmodeTimerWfi,
        .runSbiPing = &benchSbiPing,
        .runUmodeEcall = &benchUmodeEcall,
        .notifyHps = &sbiNotifyHps,
    });

    runInteractiveServer();
}
