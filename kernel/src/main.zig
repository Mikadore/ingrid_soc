//! Ingrid RV64IM Zig kernel — Milestone 1 entry point (verified boot & console).
//!
//! Bootloader handoff contract (docs/19 §6.4):
//!   pc = INGRID_PAYLOAD_BASE (0x8000)
//!   sp = INGRID_BOOT_STACK_TOP (0x4000)
//!   a0 = INGRID_HANDOFF_BASE (0x4000)
//!   a1 = INGRID_MAILBOX_BASE (0x20000)
//!   mstatus.MIE = 0, mie.MEIE = 1, mtvec = bootloader trap handler
//!
//! `_start` immediately switches `sp` to `_kernel_stack_top` inside the payload
//! region (keeping [0x0000, 0x4000) untouched for warm restart), clears `.bss`,
//! and enters `kernelMain` with `a0` and `a1` preserved.

const kernel = @import("kernel");
const arch = kernel.arch;
const fmt = kernel.fmt;
const handoff = kernel.handoff;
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

export fn kernelMain(handoff_base: u64, mbox_base: u64) callconv(.c) noreturn {
    // Mask all interrupts before doing anything else so leftover bootloader
    // mie.MEIE / mtvec cannot fire before M4 installs the kernel trap vector.
    arch.disableInterrupts();
    uart.initPolled();

    const rec = handoff.readFrom(handoff_base);
    const handoff_valid = if (mbox_base == platform.mbox.base) blk: {
        handoff.validate(rec) catch break :blk false;
        break :blk true;
    } else false;

    var banner_buf: [128]u8 = undefined;
    const banner = fmt.formatBootBanner(
        &banner_buf,
        if (handoff_valid) rec else null,
        platform.core_clock_hz,
    );
    uart.writeBytes(banner);

    if (!handoff_valid) {
        handoff.publishResultMagic(handoff.panic_magic);
        while (true) {}
    }

    handoff.publishResultOk();
    while (true) {
        const next = heartbeat_ptr.* +% 1;
        heartbeat_ptr.* = next;
        handoff.publishResultCounter(next);
    }
}
