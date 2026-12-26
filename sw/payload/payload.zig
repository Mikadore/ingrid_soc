// sw/payload/payload.zig -- example raw Zig payload (docs/19 §3, §6.4).
//
// Handoff from the bootloader: pc = validated ENTRY_PC, sp = BOOT_STACK_TOP,
// a0 = INGRID_HANDOFF_BASE, a1 = INGRID_MAILBOX_BASE, mstatus.MIE = 0. Only
// a0/a1/sp are guaranteed; this payload ignores the mailbox and produces
// liveness evidence in the RESULT area convention: the magic, then a counter it
// keeps incrementing forever.
//
// Hard rules: never return, never enable interrupts, never expect a resume
// path -- the bootloader keeps no context to return to.

const firmware = @import("firmware");
const arch = firmware.arch;
const evidence = firmware.evidence;

// Reset/entry in .text.entry at byte address 0 of the raw payload image
// (linked at INGRID_PAYLOAD_BASE). sp is already the boot handoff stack top.
export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile ("call payloadMain");
}

export fn payloadMain() callconv(.c) noreturn {
    // Publish the result magic, keep the inherited boot stack pointer exact
    // (docs/19 section 6.4), then spin writing 1, 2, 3, ... forever.
    evidence.writeResultMagicDefault();
    arch.resetSp();

    var counter: u64 = 0;
    while (true) {
        counter +%= 1;
        evidence.writeResultCounter(counter);
    }
}
