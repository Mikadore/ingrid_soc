//! Ingrid RV64IM Zig kernel — Milestone 3 entry point
//! (verified boot, structured `std.log` with CLINT timestamps, custom root
//! panic handler with UART + `RESULT` BRAM crash evidence, and explicit
//! stack/guard/heap/shared-BRAM ownership).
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
const mem = kernel.mem;
const platform = kernel.platform;
const uart = kernel.uart;

pub const std_options: std.Options = .{
    .log_level = .debug,
    .logFn = kernel.log.logFn,
};

pub const panic = std.debug.FullPanic(kernel.panic.handle);

const boot_log = std.log.scoped(.boot);
const mem_log = std.log.scoped(.mem);

// BSS-backed liveness counter so startup's .bss clear is directly observable
// via RESULT.COUNTER even when BRAM contains stale non-zero bytes.
export var heartbeat_counter: u64 align(8) = 0;
const heartbeat_ptr: *volatile u64 = @ptrCast(&heartbeat_counter);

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

    const probe_val: u64 = 0x494E_4752_4950_4333; // "INGRIPC3"
    ipc.writeU64(0, probe_val) catch return false;
    const readback = ipc.readU64(0) catch return false;
    ipc.writeU64(0, 0) catch return false;
    if (readback != probe_val) ok = false;

    return ok;
}

export fn kernelMain(handoff_base: u64, mbox_base: u64) callconv(.c) noreturn {
    // Mask all interrupts before doing anything else so leftover bootloader
    // mie.MEIE / mtvec cannot fire before M4 installs the kernel trap vector.
    arch.disableInterrupts();
    uart.initPolled();

    var handles = mem.init() catch @panic("mem init failed");
    kernel.panic.registerStackGuard(handles.stack_guard);

    if (handoff_base != handles.layout.handoff.base or mbox_base != platform.mbox.base) {
        @panic("invalid boot registers");
    }
    const rec = handles.handoff.readValidated() catch @panic("invalid handoff record");

    boot_log.info(
        "INGRID KERNEL M3 seq={d} entry=0x{x} len={d} clk={d}",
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

    handles.result.writeOk();
    while (true) {
        if (!handles.stack_guard.isIntact()) {
            @panic("stack guard corrupted");
        }
        const next = heartbeat_ptr.* +% 1;
        heartbeat_ptr.* = next;
        handles.result.writeCounter(next);
    }
}
