// sw/uart-payload/uart-payload.zig -- Zig fabric-UART demo payload for Ingrid.
//
// Migrates the old Rust UART demo (docs/22, docs/23) into the Zig firmware tree.
// Behavior contract preserved:
//   * entry at ENTRY_PC / PAYLOAD_BASE with sp = BOOT_STACK_TOP, a0 = HANDOFF,
//     a1 = MAILBOX, mstatus.MIE = 0;
//   * _start clears .bss before payloadMain runs (the counter lives in stale
//     RAM otherwise), preserving the inherited stack and handoff registers;
//   * polled fabric-UART boot banner "INGRID\r\n" using generated constants;
//   * RESULT magic INGRIDOK at 0x4040 and an advancing counter at 0x4048,
//     counter increments start from cleared .bss (stale RAM sentinel is cleared);
//   * payload-installed direct-mode M-mode handler replaces the bootloader
//     handler, enables UART RX-not-empty IRQ, echoes received bytes through TX;
//   * a later mailbox doorbell rejects as PAYLOAD_ACTIVE (never re-enters the
//     bootloader), publishes HANDOFF + CORE_STATUS before ACK, and restores the
//     inherited stack pointer/sp and interrupted register context on MRET.
//
// Hard rules: never return to the bootloader; never exceed payload region.

const std = @import("std");
const firmware = @import("firmware");
const arch = firmware.arch;
const evidence = firmware.evidence;
const mailbox = firmware.mailbox;
const mmio = firmware.mmio;
const platform = firmware.platform;
const uart = firmware.uart;

const banner = "INGRID\r\n";

// Counter lives in .bss so startup's clear is part of the observable contract.
// The volatile pointer prevents the optimizer from folding stale reads away.
export var counter_storage: u64 align(8) = 0;
const counter_ptr: *volatile u64 = @ptrCast(&counter_storage);

const startup_asm = std.fmt.comptimePrint(
    "li sp, {d}\n"
        ++ "la t0, __bss_start\n"
        ++ "la t1, __bss_end\n"
        ++ "1:\n"
        ++ "bgeu t0, t1, 2f\n"
        ++ "sd zero, 0(t0)\n"
        ++ "addi t0, t0, 8\n"
        ++ "j 1b\n"
        ++ "2:\n"
        ++ "call payloadMain",
    .{@as(u64, platform.boot_stack_top)},
);

// Reset/entry in .text.entry at byte address 0 of the payload image. Restates
// sp from the linker symbol, clears [__bss_start, __bss_end), and calls Zig
// payloadMain while leaving a0/a1 untouched.
export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (startup_asm);
}

// Payload-owned direct-mode M-mode trap handler. Runs on the inherited boot
// stack from 0x4000: saves caller-saved integer registers plus ra, calls the
// Zig dispatcher, restores every saved register and sp, then MRETs with the
// interrupted payload context intact. Any non-external trap is also returned
// via MRET unchanged (the dispatcher does nothing for it).
export fn payload_trap_handler() linksection(".text.handler") callconv(.naked) noreturn {
    asm volatile (
        "addi sp, sp, -128\n"
        ++ "sd ra, 0(sp)\n"
        ++ "sd t0, 8(sp)\n"
        ++ "sd t1, 16(sp)\n"
        ++ "sd t2, 24(sp)\n"
        ++ "sd t3, 32(sp)\n"
        ++ "sd t4, 40(sp)\n"
        ++ "sd t5, 48(sp)\n"
        ++ "sd t6, 56(sp)\n"
        ++ "sd a0, 64(sp)\n"
        ++ "sd a1, 72(sp)\n"
        ++ "sd a2, 80(sp)\n"
        ++ "sd a3, 88(sp)\n"
        ++ "sd a4, 96(sp)\n"
        ++ "sd a5, 104(sp)\n"
        ++ "sd a6, 112(sp)\n"
        ++ "sd a7, 120(sp)\n"
        ++ "call payload_trap_dispatch\n"
        ++ "ld ra, 0(sp)\n"
        ++ "ld t0, 8(sp)\n"
        ++ "ld t1, 16(sp)\n"
        ++ "ld t2, 24(sp)\n"
        ++ "ld t3, 32(sp)\n"
        ++ "ld t4, 40(sp)\n"
        ++ "ld t5, 48(sp)\n"
        ++ "ld t6, 56(sp)\n"
        ++ "ld a0, 64(sp)\n"
        ++ "ld a1, 72(sp)\n"
        ++ "ld a2, 80(sp)\n"
        ++ "ld a3, 88(sp)\n"
        ++ "ld a4, 96(sp)\n"
        ++ "ld a5, 104(sp)\n"
        ++ "ld a6, 112(sp)\n"
        ++ "ld a7, 120(sp)\n"
        ++ "addi sp, sp, 128\n"
        ++ "mret\n"
    );
}

// Zig-visible dispatcher called by the naked handler. Order matches the Rust
// demo: UART pending sources first; when UART is clear, mailbox PENDING means a
// later boot request is rejected as PAYLOAD_ACTIVE and ACKed (never jumps).
export fn payload_trap_dispatch() callconv(.c) void {
    if (arch.readMcause() != arch.machine_external_cause) return;

    while (true) {
        if (uart.hasActive()) {
            _ = uart.serviceActive(true);
            continue;
        }
        const irq_status = mailbox.readIrqStatus();
        if (mailbox.pending(irq_status)) {
            mailbox.rejectPayloadActive();
            continue;
        }
        break;
    }
}

inline fn enableRxIrq() void {
    mmio.write64(
        @as(u64, platform.uart.base) + @as(u64, platform.uart.irq_enable),
        platform.uart.irq_enable_rx_ready_mask,
    );
    arch.setTrapVector(@intFromPtr(&payload_trap_handler));
    arch.enableMieMeie();
    arch.enableMstatusMie();
}

export fn payloadMain() callconv(.c) noreturn {
    // Polled boot banner and result magic (MIE still clear); all helpers inline
    // so the inherited stack stays at BOOT_STACK_TOP on the result loop.
    uart.initPolled();
    uart.writeBytes(banner);
    evidence.writeResultMagicDefault();

    // Payload-installed handler, RX-not-empty IRQ enable, combined external IRQ.
    enableRxIrq();

    // sp is restored to the inherited boot stack top (docs/19 section 6.4)
    // before the main loop: no stack remains below the interrupted loop path.
    arch.resetSp();

    while (true) {
        // Read/advance the .bss counter through a volatile access so the loop
        // cannot fold stale state and the stale-RAM BSS-clear contract remains
        // directly observable from RESULT.Counter.
        const current = counter_ptr.*;
        const next = current +% 1;
        counter_ptr.* = next;
        evidence.writeResultCounter(next);
    }
}
