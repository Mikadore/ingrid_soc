// sw/payload/payload.S -- example raw payload (docs/19 §3, §6.4).
//
// Handoff from the bootloader: pc = validated ENTRY_PC, sp = BOOT_STACK_TOP,
// a0 = INGRID_HANDOFF_BASE, a1 = INGRID_MAILBOX_BASE, mstatus.MIE = 0. Only
// a0/a1/sp are guaranteed; this payload ignores the mailbox and produces
// liveness evidence in the RESULT area convention: the magic, then a counter
// it keeps incrementing. (The handoff seq is readable at a0 +
// INGRID_HANDOFF_SEQ_OFFSET for payloads that want to echo it.)
//
// Hard rules: never return, never enable interrupts, never expect a resume
// path -- the bootloader keeps no context to return to.

#include "ingrid_platform.h"

    .option norvc
    .option norelax

    .section .text.entry, "ax"
    .globl _start

_start:
    // Publish the result magic, then spin writing 1, 2, 3, ... forever.
    li      t0, INGRID_RESULT_BASE
    li      t1, INGRID_RESULT_MAGIC
    sd      t1, INGRID_RESULT_MAGIC_OFFSET(t0)

    li      t2, 0
counter_loop:
    addi    t2, t2, 1
    sd      t2, INGRID_RESULT_COUNTER_OFFSET(t0)
    j       counter_loop            // infinite liveness loop, no return

    .section .note.GNU-stack,"",@progbits
