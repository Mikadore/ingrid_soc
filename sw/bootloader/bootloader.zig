// sw/bootloader/bootloader.zig -- freestanding Zig RV64 bootloader (docs/19 §6).
//
// Sequence: publish CORE_READY, enable machine external interrupts, sleep in
// WFI, trap on the mailbox doorbell, validate the staged BOOT request, write
// the HANDOFF record and the mailbox result, ACK the doorbell, then either
// jump to the validated payload entry (accepted; no return path exists) or
// return to the wait loop (rejected/spurious/other traps).
//
// Memory contract (constants from build/generated/ingrid_platform.zig; the
// image is linked at 0 and runs at its linked address):
//   [0x0000, 0x4000)  boot region: this image, _start at byte address 0
//   0x4000            HANDOFF record (8 x u64), sp = 0x4000 (BOOT_STACK_TOP)
//   0x4040            RESULT area (example-payload convention)
//   0x20000           mailbox core view (64-bit registers)
//
// No caches, no FENCE.I. sp is restored to BOOT_STACK_TOP before MRET/jump so
// the payload inherits the boot stack top exactly.

const std = @import("std");
const firmware = @import("firmware");
const platform = firmware.platform;
const arch = firmware.arch;
const mailbox = firmware.mailbox;
const uart = firmware.uart;

const startup_asm = std.fmt.comptimePrint(
    "li sp, {d}\nla t0, trap_handler\ncsrw mtvec, t0\ncall bootMain",
    .{@as(u64, platform.boot_stack_top)},
);

// Reset entry in .text.entry, byte address 0 of the raw image. The naked body
// initializes sp/mtvec before calling the regular Zig boot routine.
export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (startup_asm);
}

// Publish CORE_STATUS = CORE_READY (LAST_RESULT none, seq 0, busy clear),
// enable mie.MEIE, then wait in WFI with mstatus.MIE re-enabled each pass.
export fn bootMain() callconv(.c) noreturn {
    mailbox.publishReady();
    arch.enableMieMeie();
    while (true) {
        arch.enableMstatusMie();
        arch.wfi();
    }
}

// Direct-mode trap handler (4-byte aligned .text.handler). The handler lives
// in this image inside the boot region. Normal C calling convention gives it a
// stack frame on the boot stack; sp is restored to BOOT_STACK_TOP before MRET
// or handoff jump. It preserves the bootloader's no-resume-context contract for
// payloads; rejected requests return to the wait loop only.
export fn trap_handler() linksection(".text.handler") callconv(.c) noreturn {
    if (arch.readMcause() == arch.machine_external_cause) {
        while (true) {
            const irq_status = mailbox.readIrqStatus();
            if (mailbox.pending(irq_status)) {
                mailbox.markBootBusy();
                const req = mailbox.readRequest();
                const reason = mailbox.validateRequest(req);
                const accepted = reason == @as(u64, platform.boot_reason.none);
                mailbox.publishBootResult(req, accepted, reason);
                if (accepted) {
                    arch.handoffTo(req.entry_pc);
                }
                // Rejected/spurious: ACK has already cleared PENDING; re-check
                // the combined UART/mailbox sources before returning.
                continue;
            }
            // UART external source shares irq_external; the bootloader leaves
            // IRQ_ENABLE=0 but services enabled pending sources (drain RX and
            // clear sticky errors) if a payload/handler enabled them.
            if (uart.hasActive()) {
                _ = uart.serviceActive(false);
                continue;
            }
            break;
        }
        arch.mretBoot();
    } else {
        // Any non-mailbox trap: publish rejected/UNEXPECTED with seq 0 (READY
        // kept) and return. Nothing consumed, so no handoff record/ACK.
        mailbox.publishUnexpectedTrap();
        arch.mretBoot();
    }
}
