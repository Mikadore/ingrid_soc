//! Ingrid RV64IM Zig kernel — Milestone 2 entry point
//! (verified boot, console, explicit stack/guard/heap, and shared-BRAM ownership).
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

const kernel = @import("kernel");
const arch = kernel.arch;
const fmt = kernel.fmt;
const handoff = kernel.handoff;
const mem = kernel.mem;
const platform = kernel.platform;
const uart = kernel.uart;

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

    const probe_val: u64 = 0x494E_4752_4950_4332; // "INGRIPC2"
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

    var handles = mem.init() catch {
        uart.writeBytes("INGRID KERNEL M2\r\nmem=invalid\r\n");
        handoff.publishResultMagic(handoff.panic_magic);
        while (true) {}
    };

    const rec_opt: ?handoff.Record = if (handoff_base == handles.layout.handoff.base and
        mbox_base == platform.mbox.base)
        handles.handoff.readValidated() catch null
    else
        null;

    var banner_buf: [128]u8 = undefined;
    const banner = fmt.formatBootBanner(
        &banner_buf,
        rec_opt,
        platform.core_clock_hz,
    );
    uart.writeBytes(banner);

    const self_test_ok = verifyHeapAndIpc(&handles.heap, handles.ipc);
    const guard_ok = handles.stack_guard.isIntact();

    var mem_buf: [160]u8 = undefined;
    const mem_line = fmt.formatMemorySummary(&mem_buf, handles.layout, guard_ok);
    uart.writeBytes(mem_line);

    if (rec_opt == null or !self_test_ok or !guard_ok) {
        handles.result.writePanic();
        while (true) {}
    }

    handles.result.writeOk();
    while (true) {
        if (!handles.stack_guard.isIntact()) {
            handles.result.writePanic();
            while (true) {}
        }
        const next = heartbeat_ptr.* +% 1;
        heartbeat_ptr.* = next;
        handles.result.writeCounter(next);
    }
}
