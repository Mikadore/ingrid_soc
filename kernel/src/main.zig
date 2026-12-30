//! Ingrid RV64IM Zig kernel — Milestone 6 entry point
//! (complete minimal kernel baseline: verified boot, explicit BRAM ownership,
//! structured `std.log` + root panic, full 31-GPR `TrapFrame` + interrupt
//! dispatch, tickless CLINT timer queue + race-free `WFI` idle, and ordered
//! ownership-based HPS<->kernel mailbox IPC).
//!
//! Bootloader handoff contract (docs/19 §6.4):
//!   pc = INGRID_PAYLOAD_BASE (0x8000)
//!   sp = INGRID_BOOT_STACK_TOP (0x4000)
//!   a0 = INGRID_HANDOFF_BASE (0x4000)
//!   a1 = INGRID_MAILBOX_BASE (0x20000)
//!   mstatus.MIE = 0, mie.MEIE = 1, mtvec = bootloader trap handler
//!
//! `_start` immediately switches `sp` to `_kernel_stack_top` (0x20000, top of
//! the 96 KiB kernel-private payload region), clears `.bss`, and enters
//! `kernelMain` with `a0` and `a1` preserved.

const std = @import("std");
const kernel = @import("kernel");
const arch = kernel.arch;
const clint = kernel.clint;
const ipc = kernel.ipc_v2;
const mailbox = kernel.mailbox;
const mem = kernel.mem;
const platform = kernel.platform;
const timer = kernel.timer;
const trap = kernel.trap;
const uart = kernel.uart;

pub const std_options: std.Options = .{
    .log_level = .debug,
    .logFn = kernel.log.logFn,
};

pub const panic = std.debug.FullPanic(kernel.panic.handle);

const boot_log = std.log.scoped(.boot);
const mem_log = std.log.scoped(.mem);
const trap_log = std.log.scoped(.trap);
const timer_log = std.log.scoped(.timer);
const ipc_log = std.log.scoped(.ipc);
const irq_log = std.log.scoped(.irq);

// BSS-backed liveness counter driven by the 1 ms periodic CLINT timer so
// startup's .bss clear and periodic timer wakeups are observable in RESULT.
export var heartbeat_counter: u64 align(8) = 0;
const heartbeat_ptr: *volatile u64 = @ptrCast(&heartbeat_counter);

// Runtime state: trap counters, timer queue, WFI stats, IPC wake flag, UART RX ring.
var ecall_count: u64 = 0;
var msi_count: u64 = 0;
var timer_irq_due: bool = false;
var ipc_rx_due: bool = false;
var heartbeat_evt_due: bool = false;
var oneshot_fired: bool = false;
var wfi_wake_count: u64 = 0;
var timer_queue: timer.DefaultQueue = timer.DefaultQueue.init();
var result_writer: ?mem.ResultWriter = null;

var uart_rx_ring: [32]u8 = @splat(0);
var uart_rx_head: usize = 0;
var uart_rx_tail: usize = 0;
var uart_rx_total: u64 = 0;

const ecall_count_ptr: *volatile u64 = @ptrCast(&ecall_count);
const msi_count_ptr: *volatile u64 = @ptrCast(&msi_count);
const timer_irq_due_ptr: *volatile bool = @ptrCast(&timer_irq_due);
const ipc_rx_due_ptr: *volatile bool = @ptrCast(&ipc_rx_due);
const heartbeat_evt_due_ptr: *volatile bool = @ptrCast(&heartbeat_evt_due);
const oneshot_fired_ptr: *volatile bool = @ptrCast(&oneshot_fired);
const wfi_wake_count_ptr: *volatile u64 = @ptrCast(&wfi_wake_count);
const uart_rx_head_ptr: *volatile usize = @ptrCast(&uart_rx_head);
const uart_rx_tail_ptr: *volatile usize = @ptrCast(&uart_rx_tail);
const uart_rx_total_ptr: *volatile u64 = @ptrCast(&uart_rx_total);

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (
        \\la sp, _kernel_stack_top
        \\la t0, __bss_start
        \\la t1, __bss_end
        \\1:
        \\bgeu t0, t1, 2f
        \\sd zero, 0(t0)
        \\addi t0, t0, 8
        \\j 1b
        \\2:
        \\call kernelMain
    );
}

fn onEcall(frame: *trap.TrapFrame) void {
    if (frame.causeCode() != trap.exc_ecall_m) {
        @panic("unexpected ecall privilege");
    }
    frame.regs[10] = frame.regs[10] +% frame.regs[11];
    frame.mepc += 4;
    ecall_count_ptr.* = ecall_count_ptr.* +% 1;
}

fn onSoftware(_: *trap.TrapFrame) void {
    clint.writeMsip(false);
    msi_count_ptr.* = msi_count_ptr.* +% 1;
}

fn onTimer(_: *trap.TrapFrame) void {
    clint.disarmTimer();
    timer_irq_due_ptr.* = true;
}

fn onUart(_: *trap.TrapFrame) void {
    while (uart.readByteIfReady()) |byte| {
        const head = uart_rx_head_ptr.*;
        const next_head = (head + 1) & (uart_rx_ring.len - 1);
        if (next_head != uart_rx_tail_ptr.*) {
            @as(*volatile u8, @ptrCast(&uart_rx_ring[head])).* = byte;
            uart_rx_head_ptr.* = next_head;
        }
        uart_rx_total_ptr.* = uart_rx_total_ptr.* +% 1;
    }
    uart.clearIrqErrors(
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
}

fn onMailbox(_: *trap.TrapFrame) void {
    const raw_irq = mailbox.readIrqStatus();
    if (!mailbox.isPending(raw_irq)) return;
    const seq = mailbox.pendingSeq(raw_irq);
    const cmd = mailbox.reqCmd(mailbox.readReqMeta());
    if (cmd == mailbox.cmd_ipc) {
        mailbox.ack(seq);
        ipc_rx_due_ptr.* = true;
    } else if (cmd == mailbox.cmd_boot) {
        mailbox.rejectPayloadActive(seq);
    } else {
        mailbox.ack(seq);
    }
}

fn popUartRxByte() ?u8 {
    const tail = uart_rx_tail_ptr.*;
    if (tail == uart_rx_head_ptr.*) return null;
    const byte = @as(*volatile u8, @ptrCast(&uart_rx_ring[tail])).*;
    uart_rx_tail_ptr.* = (tail + 1) & (uart_rx_ring.len - 1);
    return byte;
}

inline fn hasPendingWork() bool {
    return timer_irq_due_ptr.* or
        ipc_rx_due_ptr.* or
        heartbeat_evt_due_ptr.* or
        (uart_rx_tail_ptr.* != uart_rx_head_ptr.*);
}

/// Race-free WFI sleep: mask `mstatus.MIE` before checking pending work so an
/// interrupt arriving between the check and `wfi` leaves `mip` set and wakes
/// `CoreState::Wait` immediately, then `enableGlobalInterrupts()` takes it.
fn waitForWork() void {
    arch.disableGlobalInterrupts();
    if (!hasPendingWork()) {
        wfi_wake_count_ptr.* = wfi_wake_count_ptr.* +% 1;
        arch.wfi();
    }
    arch.enableGlobalInterrupts();
}

fn processDueTimers() void {
    if (!timer_irq_due_ptr.*) return;
    timer_irq_due_ptr.* = false;
    _ = timer_queue.fireDue(clint.readMtime());
    timer.syncHardware(&timer_queue);
}

fn onOneshotSelfTest(_: u64, _: usize) void {
    oneshot_fired_ptr.* = true;
}

fn onHeartbeatTimer(_: u64, _: usize) void {
    const next = heartbeat_ptr.* +% 1;
    heartbeat_ptr.* = next;
    if (result_writer) |writer| {
        writer.writeCounter(next);
    }
    heartbeat_evt_due_ptr.* = true;
}

noinline fn invokeSelfTestEcall(a: u64, b: u64) u64 {
    return asm volatile ("ecall"
        : [ret] "={x10}" (-> u64),
        : [arg0] "{x10}" (a),
          [arg1] "{x11}" (b),
        : .{ .memory = true }
    );
}

fn verifyHeap(heap: *mem.KernelHeap) bool {
    const alloc = heap.allocator();
    const scratch = alloc.alloc(u64, 4) catch return false;
    for (scratch, 0..) |*slot, i| {
        slot.* = 0x5A00_0000_0000_0000 | @as(u64, @intCast(i));
    }
    var ok = heap.used() >= 32;
    for (scratch, 0..) |slot, i| {
        if (slot != (0x5A00_0000_0000_0000 | @as(u64, @intCast(i)))) ok = false;
    }
    heap.reset();
    if (heap.used() != 0) ok = false;
    return ok;
}

export fn kernelMain(handoff_base: u64, mbox_base: u64) callconv(.c) noreturn {
    arch.disableInterrupts();
    clint.disarmTimer();
    clint.writeMsip(false);
    uart.initPolled();

    var handles = mem.init() catch @panic("mem init failed");
    kernel.panic.registerStackGuard(handles.stack_guard);
    result_writer = handles.result;

    if (handoff_base != handles.layout.handoff.base or mbox_base != platform.mbox.base) {
        @panic("invalid boot registers");
    }
    const rec = handles.handoff.readValidated() catch @panic("invalid handoff record");

    boot_log.info(
        "INGRID KERNEL M6 seq={d} entry=0x{x} len={d} clk={d}",
        .{ rec.seq, rec.entry_pc, rec.img_len, platform.core_clock_hz },
    );

    const heap_ok = verifyHeap(&handles.heap);
    const guard_ok = handles.stack_guard.isIntact();

    mem_log.info(
        "heap=0x{x}..0x{x} stack=0x{x}..0x{x} ipc=0x{x}..0x{x} guard={s}",
        .{
            handles.layout.heap.base,
            handles.layout.heap.end(),
            handles.layout.stack.base,
            handles.layout.stack.end(),
            handles.layout.ipc.base,
            handles.layout.ipc.end(),
            if (guard_ok) "ok" else "BAD",
        },
    );

    if (!guard_ok) @panic("stack guard corrupted");
    if (!heap_ok) @panic("heap self-test failed");

    // Initialize bidirectional 4-ring IPC v2 channel by carving handles.ipc exclusively.
    var ipc_channel = ipc.Channel.init(&handles.ipc) catch @panic("ipc init failed");

    // Install Direct-mode M-mode trap vector and register all handlers.
    trap.setHandlers(.{
        .on_timer = &onTimer,
        .on_software = &onSoftware,
        .on_uart = &onUart,
        .on_mailbox = &onMailbox,
        .on_ecall = &onEcall,
    });
    const mtvec = trap.install();

    // 1. Synchronous M-mode ecall self-test.
    const ecall_res = invokeSelfTestEcall(40, 2);
    if (ecall_res != 42 or ecall_count_ptr.* != 1) {
        @panic("ecall trap self-test failed");
    }

    // 2. Asynchronous CLINT MSI self-test.
    arch.setMieBits(arch.mie_msie_mask);
    arch.enableGlobalInterrupts();
    clint.writeMsip(true);
    var spin: u32 = 0;
    while (msi_count_ptr.* == 0) : (spin += 1) {
        if (spin >= 10_000) @panic("msi trap self-test timed out");
    }
    if (clint.readMsip()) @panic("msi level not cleared");

    trap_log.info(
        "mtvec=0x{x} ecall=ok msi={d}",
        .{ mtvec, msi_count_ptr.* },
    );

    // 3. Tickless CLINT one-shot timer + WFI wake self-test (200 us).
    timer_queue = timer.DefaultQueue.init();
    arch.setMieBits(arch.mie_mtie_mask);
    const oneshot_delay = timer.usToTicks(200, platform.clint.tick_hz);
    _ = timer_queue.scheduleAfter(clint.readMtime(), oneshot_delay, &onOneshotSelfTest, 0) catch {
        @panic("oneshot timer schedule failed");
    };
    timer.syncHardware(&timer_queue);
    while (!oneshot_fired_ptr.*) {
        waitForWork();
        processDueTimers();
    }
    timer_log.info(
        "oneshot=ok wfi_wakes={d}",
        .{wfi_wake_count_ptr.*},
    );

    ipc_log.info(
        "magic=INGRIPC1 ver={d} slots={d} slot_bytes={d} h2f_req=0x{x} f2h_rsp=0x{x} f2h_req=0x{x} h2f_rsp=0x{x}",
        .{
            ipc.version,
            ipc.slot_count,
            ipc.slot_size,
            ipc_channel.h2f_req.base(),
            ipc_channel.f2h_rsp.base(),
            ipc_channel.f2h_req.base(),
            ipc_channel.h2f_rsp.base(),
        },
    );

    // Enable UART RX + mailbox external interrupts (MEI).
    while (uart.readByteIfReady() != null) {}
    uart.clearIrqErrors(
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
    uart.setIrqEnable(platform.uart.irq_enable_rx_ready_mask);
    arch.setMieBits(arch.mie_meie_mask);

    // Arm the 1 ms periodic heartbeat timer (1,000 Hz) and enter WFI idle loop.
    const heartbeat_period = timer.msToTicks(1, platform.clint.tick_hz);
    _ = timer_queue.schedulePeriodic(clint.readMtime(), heartbeat_period, &onHeartbeatTimer, 0) catch {
        @panic("heartbeat timer schedule failed");
    };
    timer.syncHardware(&timer_queue);

    handles.result.writeOk();
    var boot_evt: [8]u8 = undefined;
    std.mem.writeInt(u64, &boot_evt, clint.readMtime(), .little);
    _ = ipc_channel.sendEvent(ipc.op_evt_boot_ready, &boot_evt) catch @panic("ipc boot event fault");
    if (ipc_channel.takeNotifyPending()) {
        mailbox.notifyHps();
    }

    var logged_rx: u64 = 0;
    while (true) {
        if (!handles.stack_guard.isIntact()) {
            @panic("stack guard corrupted");
        }
        processDueTimers();
        var heartbeat_ticked = false;
        if (heartbeat_evt_due_ptr.*) {
            heartbeat_evt_due_ptr.* = false;
            heartbeat_ticked = true;
            var hb_evt: [16]u8 = undefined;
            std.mem.writeInt(u64, hb_evt[0..8], clint.readMtime(), .little);
            std.mem.writeInt(u64, hb_evt[8..16], heartbeat_ptr.*, .little);
            _ = ipc_channel.sendEvent(ipc.op_evt_heartbeat, &hb_evt) catch @panic("ipc hb event fault");
        }
        if (ipc_rx_due_ptr.* or (heartbeat_ticked and ipc_channel.isBackpressureStalled())) {
            ipc_rx_due_ptr.* = false;
            const now = clint.readMtime();
            const notify_from_poll = ipc_channel.poll(
                now,
                platform.clint.tick_hz,
                .{
                    .uptime_ticks = now,
                    .heartbeat_count = heartbeat_ptr.*,
                    .heap_used = handles.heap.used(),
                    .heap_remaining = handles.heap.remaining(),
                    .wfi_wakes = wfi_wake_count_ptr.*,
                    .uart_rx_total = uart_rx_total_ptr.*,
                },
                &timer_queue,
            ) catch @panic("ipc channel fault");
            timer.syncHardware(&timer_queue);
            if (notify_from_poll) {
                mailbox.notifyHps();
            }
        }
        if (ipc_channel.takeNotifyPending()) {
            mailbox.notifyHps();
        }
        while (popUartRxByte()) |byte| {
            logged_rx +%= 1;
            irq_log.info("uart rx=0x{x} count={d}", .{ byte, logged_rx });
        }
        waitForWork();
    }
}
