//! Ingrid RV64IM Zig kernel — Milestone 4 entry point
//! (verified boot, memory ownership, structured `std.log` + root panic, and
//! full 31-GPR `TrapFrame` + Direct-mode M-mode interrupt handling).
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
const mem = kernel.mem;
const platform = kernel.platform;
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
const irq_log = std.log.scoped(.irq);

// BSS-backed liveness counter so startup's .bss clear is directly observable
// via RESULT.COUNTER even when BRAM contains stale non-zero bytes.
export var heartbeat_counter: u64 align(8) = 0;
const heartbeat_ptr: *volatile u64 = @ptrCast(&heartbeat_counter);

// M4 trap self-test counters and ISR-to-main-loop UART RX SPSC ring.
var ecall_count: u64 = 0;
var msi_count: u64 = 0;
var uart_rx_ring: [32]u8 = @splat(0);
var uart_rx_head: usize = 0;
var uart_rx_tail: usize = 0;
var uart_rx_total: u64 = 0;

const ecall_count_ptr: *volatile u64 = @ptrCast(&ecall_count);
const msi_count_ptr: *volatile u64 = @ptrCast(&msi_count);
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

fn onUart(_: *trap.TrapFrame) void {
    // Drain the entire RX FIFO and clear sticky errors so the level-triggered
    // MEI line drops before mret (formatting/logging stays out of ISR context).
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

fn popUartRxByte() ?u8 {
    const tail = uart_rx_tail_ptr.*;
    if (tail == uart_rx_head_ptr.*) return null;
    const byte = @as(*volatile u8, @ptrCast(&uart_rx_ring[tail])).*;
    uart_rx_tail_ptr.* = (tail + 1) & (uart_rx_ring.len - 1);
    return byte;
}

noinline fn invokeSelfTestEcall(a: u64, b: u64) u64 {
    return asm volatile ("ecall"
        : [ret] "={x10}" (-> u64),
        : [arg0] "{x10}" (a),
          [arg1] "{x11}" (b),
        : .{ .memory = true }
    );
}

fn verifyHeapAndIpc(heap: *mem.KernelHeap, ipc: mem.SharedRegion) bool {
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

    const probe_val: u64 = 0x494E_4752_4950_4334; // "INGRIPC4"
    ipc.writeU64(0, probe_val) catch return false;
    const readback = ipc.readU64(0) catch return false;
    ipc.writeU64(0, 0) catch return false;
    if (readback != probe_val) ok = false;

    return ok;
}

export fn kernelMain(handoff_base: u64, mbox_base: u64) callconv(.c) noreturn {
    // Mask all interrupts before doing anything else so leftover bootloader
    // mie.MEIE / mtvec cannot fire before we install our own trap vector.
    arch.disableInterrupts();
    clint.disarmTimer();
    clint.writeMsip(false);
    uart.initPolled();

    var handles = mem.init() catch @panic("mem init failed");
    kernel.panic.registerStackGuard(handles.stack_guard);

    if (handoff_base != handles.layout.handoff.base or mbox_base != platform.mbox.base) {
        @panic("invalid boot registers");
    }
    const rec = handles.handoff.readValidated() catch @panic("invalid handoff record");

    boot_log.info(
        "INGRID KERNEL M4 seq={d} entry=0x{x} len={d} clk={d}",
        .{ rec.seq, rec.entry_pc, rec.img_len, platform.core_clock_hz },
    );

    const self_test_ok = verifyHeapAndIpc(&handles.heap, handles.ipc);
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
    if (!self_test_ok) @panic("memory self-test failed");

    // Install Direct-mode M-mode trap vector and register M4 handlers.
    trap.setHandlers(.{
        .on_software = &onSoftware,
        .on_uart = &onUart,
        .on_ecall = &onEcall,
    });
    const mtvec = trap.install();

    // 1. Synchronous M-mode ecall self-test (verifies full TrapFrame + mepc+=4).
    const ecall_res = invokeSelfTestEcall(40, 2);
    if (ecall_res != 42 or ecall_count_ptr.* != 1) {
        @panic("ecall trap self-test failed");
    }

    // 2. Asynchronous CLINT MSI self-test (verifies IRQ entry, level clear, mret).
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

    // Enable UART RX external interrupts (MEI) after draining any stale bytes.
    while (uart.readByteIfReady() != null) {}
    uart.clearIrqErrors(
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
    uart.setIrqEnable(platform.uart.irq_enable_rx_ready_mask);
    arch.setMieBits(arch.mie_meie_mask);

    handles.result.writeOk();
    var logged_rx: u64 = 0;
    while (true) {
        if (!handles.stack_guard.isIntact()) {
            @panic("stack guard corrupted");
        }
        while (popUartRxByte()) |byte| {
            logged_rx +%= 1;
            irq_log.info("uart rx=0x{x} count={d}", .{ byte, logged_rx });
        }
        const next = heartbeat_ptr.* +% 1;
        heartbeat_ptr.* = next;
        handles.result.writeCounter(next);
    }
}
