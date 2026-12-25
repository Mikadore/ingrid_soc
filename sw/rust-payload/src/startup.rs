// sw/rust-payload/src/startup.rs -- reset-to-handoff entry and memory init.
//
// The bootloader jumps to ENTRY_PC with a0 = HANDOFF_BASE, a1 = MAILBOX_BASE
// and sp = BOOT_STACK_TOP. _start restates sp from the generated linker
// symbol (same value), clears .bss, and calls rust_entry while preserving
// a0/a1. The linker script places .text.entry first so _start is at byte 0
// of the raw payload image (INGRID_PAYLOAD_BASE).
//
// .data is file-backed and linked contiguously at its runtime VMA, so the
// HPS-staged raw binary already contains it at the right address and no
// copy is needed. .bss is NOBITS in the ELF and is cleared here.

use core::arch::global_asm;

global_asm!(
    ".option norvc",
    ".option norelax",
    ".section .text.entry, \"ax\"",
    ".global _start",
    ".type _start, @function",
    "_start:",
    "    la sp, _stack_top",
    "    la t0, __bss_start",
    "    la t1, __bss_end",
    "1:",
    "    bgeu t0, t1, 2f",
    "    sd zero, 0(t0)",
    "    addi t0, t0, 8",
    "    j 1b",
    "2:",
    "    call rust_entry",
    "3:",
    "    j 3b",
    ".size _start, . - _start",
    // Panic park loop: explicit RV64I JAL self-branch. core::hint::spin_loop()
    // emits the Zihintpause `pause` instruction on RISC-V, which Ingrid does
    // not implement; keep the handler's terminal loop in this explicit form.
    ".section .text.park, \"ax\"",
    ".global ingrid_panic_park",
    ".type ingrid_panic_park, @function",
    "ingrid_panic_park:",
    "ingrid_panic_park_loop:",
    "    j ingrid_panic_park_loop",
    ".size ingrid_panic_park, . - ingrid_panic_park",
);
