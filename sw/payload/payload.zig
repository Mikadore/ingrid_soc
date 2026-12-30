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
const mmio = firmware.mmio;
const platform = firmware.platform;

// DDR-resident scratch word verifying DDR read/write and byte-lane mutation.
var ddr_scratch: u64 align(8) = 0;

// Reset/entry in .text.entry at byte address 0 of the raw payload image
// (linked at INGRID_PAYLOAD_BASE = 0x8000_0000). sp is already the boot handoff stack top.
export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile ("call payloadMain");
}

export fn payloadMain() callconv(.c) noreturn {
    // Capture live architectural PC in DDR (0x8000_xxxx) and exercise a DDR
    // word + byte-lane store/load before publishing RESULT evidence in BRAM.
    const live_pc = arch.currentPc();
    const scratch_ptr: *volatile u64 = @ptrCast(&ddr_scratch);
    const scratch_byte1: *volatile u8 = @ptrFromInt(@intFromPtr(&ddr_scratch) + 1);
    scratch_ptr.* = 0x1122_3344_5566_7788;
    scratch_byte1.* = 0xAA;
    const verified_word = scratch_ptr.*;

    // Publish live DDR PC at RESULT+0x10 and verified DDR scratch word at
    // RESULT+0x18 before publishing the RESULT magic, then keep the inherited
    // boot stack pointer exact and spin writing 1, 2, 3, ... forever.
    mmio.write64(platform.result.base + 0x10, live_pc);
    mmio.write64(platform.result.base + 0x18, verified_word);
    if (verified_word != 0x1122_3344_5566_AA88) {
        evidence.writeResultMagic(evidence.PANIC_MAGIC);
        arch.sleepForever();
    }
    evidence.writeResultMagicDefault();
    arch.resetSp();

    var counter: u64 = 0;
    while (true) {
        counter +%= 1;
        evidence.writeResultCounter(counter);
    }
}
