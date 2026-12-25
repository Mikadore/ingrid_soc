// sw/bootloader/bootloader.S -- freestanding RV64 bootloader (docs/19 §6).
//
// Sequence: publish CORE_READY, enable machine external interrupts, sleep in
// WFI, trap on the mailbox doorbell, validate the staged BOOT request, write
// the HANDOFF record and the mailbox result, ACK the doorbell, then either
// jump to the validated payload entry (accepted; no return path exists) or
// return to the wait loop (rejected).
//
// Memory contract (constants from build/generated/ingrid_platform.h; the
// image is linked at 0 and runs at its linked address, so absolute constants
// and label addresses are used directly):
//   [0x0000, 0x4000)  boot region: this image, _start at byte address 0
//   0x4000            HANDOFF record (8 x u64), sp = 0x4000 (BOOT_STACK_TOP)
//   0x4040            RESULT area (example-payload convention)
//   0x20000           mailbox core view (64-bit registers)
//
// No caches, no FENCE.I, no stack use during a request; sp is set once and
// never touched again so the payload inherits the boot stack top.

#include "ingrid_platform.h"

    .option norvc
    .option norelax

    .section .text.entry, "ax"
    .globl _start

// ---- reset entry, at INGRID_BOOT_BASE (byte address 0), first instruction
//      of the raw image. ----
_start:
    // 1. Boot context: linked stack top (grows down) and the direct-mode
    //    trap vector. The handler lives in this image, inside the boot region.
    li      sp, INGRID_BOOT_STACK_TOP
    la      t0, trap_handler
    csrw    mtvec, t0

    // 2. Publish CORE_STATUS = CORE_READY (full-register replace: result
    //    none, reason none, seq 0, busy clear). Core-side 64-bit store.
    li      t0, INGRID_MAILBOX_BASE
    li      t1, (1 << INGRID_MBOX_CORE_STATUS_READY_BIT)
    sd      t1, INGRID_MBOX_CORE_STATUS(t0)

    // 3. Enable machine external interrupts (mie.MEIE, bit 11).
    li      t1, (1 << 11)
    csrs    mie, t1

// ---- wait loop: a genuine WFI wait state. MIE is re-enabled every pass so
//      the MRET path (rejected request) and the accept path share this loop
//      (docs/19 §6.1). ----
wait_loop:
    csrs    mstatus, 8              // mstatus.MIE <- 1
    wfi
    j       wait_loop

// ---- trap handler (direct-mode mtvec target, 4-byte aligned). Register use
//      while handling a request: t0 = mailbox base, a3 = ENTRY_PC,
//      a4 = IMG_BASE, a5 = IMG_LEN, a6 = REQ_META, t3 = result (1 accepted /
//      2 rejected), t2 = reason, t1/t4 = scratch. sp is never touched. On an
//      accepted request this context never returns (docs/19 §6.4).
//
//      irq_external is the reduced OR of the mailbox doorbell and the UART
//      level sender (docs/23). Firmware identifies the source(s) from the
//      mailbox PENDING bit and the UART IRQ_PENDING/IRQ_ENABLE registers and
//      services pending sources until none remain before returning via MRET.
//      The bootloader leaves UART IRQ_ENABLE=0, so its UART path normally
//      finds no active source; it drains RX / clears sticky errors if a
//      payload/handler enabled them and remains robust if both sources fire
//      together. ----
    .balign 4
trap_handler:
    csrr    t0, mcause
    li      t1, 0x800000000000000B  // machine external interrupt (cause 11)
    bne     t0, t1, unexpected_trap

external_irq_start:
    // Mailbox source: act only while PENDING is set. If it is clear, still
    // check the UART source (both share irq_external).
    li      t0, INGRID_MAILBOX_BASE
    ld      t1, INGRID_MBOX_IRQ_STATUS(t0)
    andi    t1, t1, (1 << INGRID_MBOX_IRQ_PENDING_BIT)
    beqz    t1, service_uart_irq

    // BUSY is set only here, when a real request is being handled (READY
    // stays set); a spurious entry above leaves the published status intact.
    // The final status write below clears BUSY with a full replace.
    li      t1, (1 << INGRID_MBOX_CORE_STATUS_READY_BIT) | (1 << INGRID_MBOX_CORE_STATUS_BUSY_BIT)
    sd      t1, INGRID_MBOX_CORE_STATUS(t0)

    // Latch the shadow request fields (latched together by the doorbell).
    ld      a3, INGRID_MBOX_ENTRY_PC(t0)
    ld      a4, INGRID_MBOX_IMG_BASE(t0)
    ld      a5, INGRID_MBOX_IMG_LEN(t0)
    ld      a6, INGRID_MBOX_REQ_META(t0)

    // ---- validation, docs/19 §6.3: first failing rule wins; every check is
    //      64-bit unsigned and every subtraction is guarded by an explicit
    //      comparison, so no expression can wrap. ----

    // (1) command: REQ_META[7:0] must be BOOT (1).
    andi    t1, a6, INGRID_MBOX_REQ_META_CMD_MASK
    li      t2, INGRID_MBOX_CMD_BOOT
    bne     t1, t2, reject_bad_command

    // (2) image bounds, in contract order: nonzero length, base floor,
    //     length ceiling, base ceiling, then the base-relative extent.
    beqz    a5, reject_bad_image                // IMG_LEN == 0
    li      t1, INGRID_PAYLOAD_BASE
    bltu    a4, t1, reject_bad_image            // IMG_BASE < PAYLOAD_BASE
    li      t1, INGRID_PAYLOAD_SIZE
    bltu    t1, a5, reject_bad_image            // IMG_LEN > PAYLOAD_SIZE
    li      t1, INGRID_PAYLOAD_END
    bgeu    a4, t1, reject_bad_image            // IMG_BASE >= PAYLOAD_END
    sub     t1, t1, a4                          // END - IMG_BASE: base < END, cannot wrap
    bltu    t1, a5, reject_bad_image            // IMG_LEN > END - IMG_BASE

    // (3) entry point: 4-byte aligned and inside [IMG_BASE, IMG_BASE + IMG_LEN).
    andi    t1, a3, 3
    bnez    t1, reject_bad_entry                // ENTRY_PC & 3 != 0
    bltu    a3, a4, reject_bad_entry            // ENTRY_PC < IMG_BASE
    sub     t1, a3, a4                          // ENTRY_PC - IMG_BASE: entry >= base, cannot wrap
    bgeu    t1, a5, reject_bad_entry            // offset >= IMG_LEN: outside image

    // Accepted: state/result 1, reason 0.
    li      t2, INGRID_BOOT_REASON_NONE
    li      t3, INGRID_MBOX_RESULT_ACCEPTED
    j       publish_result

reject_bad_command:
    li      t2, INGRID_BOOT_REASON_BAD_COMMAND
    j       reject_request
reject_bad_image:
    li      t2, INGRID_BOOT_REASON_BAD_IMAGE
    j       reject_request
reject_bad_entry:
    li      t2, INGRID_BOOT_REASON_BAD_ENTRY
reject_request:
    li      t3, INGRID_MBOX_RESULT_REJECTED
    // fall through

// ---- publication for both outcomes. Order is contractual: the HANDOFF
//      record first, then CORE_STATUS, then ACK last -- a request must not
//      become observable as complete (PENDING clear) before its result is
//      written, and the ACK clears PENDING only on a seq match, so it can
//      never clear a newer doorbell (docs/19 §4.3, §7.5). ----
publish_result:
    li      t1, INGRID_HANDOFF_BASE
    li      t4, INGRID_HANDOFF_MAGIC
    sd      t4, INGRID_HANDOFF_MAGIC_OFFSET(t1)
    srli    t4, a6, INGRID_MBOX_REQ_META_SEQ_SHIFT      // seq = REQ_META[63:32]
    sd      t4, INGRID_HANDOFF_SEQ_OFFSET(t1)
    sd      t3, INGRID_HANDOFF_STATE_OFFSET(t1)         // 1 accepted / 2 rejected
    sd      t2, INGRID_HANDOFF_REASON_OFFSET(t1)        // 0 when accepted
    sd      a3, INGRID_HANDOFF_ENTRY_PC_OFFSET(t1)
    sd      a4, INGRID_HANDOFF_IMG_BASE_OFFSET(t1)
    sd      a5, INGRID_HANDOFF_IMG_LEN_OFFSET(t1)
    sd      t0, INGRID_HANDOFF_MAILBOX_BASE_OFFSET(t1)

    // CORE_STATUS full replace: READY | result<<4 | reason<<8 | seq<<32.
    li      t1, (1 << INGRID_MBOX_CORE_STATUS_READY_BIT)
    slli    t4, t3, INGRID_MBOX_CORE_STATUS_RESULT_SHIFT
    or      t1, t1, t4
    slli    t4, t2, INGRID_MBOX_CORE_STATUS_REASON_SHIFT
    or      t1, t1, t4
    srli    t4, a6, INGRID_MBOX_REQ_META_SEQ_SHIFT
    slli    t4, t4, INGRID_MBOX_CORE_STATUS_SEQ_SHIFT
    or      t1, t1, t4
    sd      t1, INGRID_MBOX_CORE_STATUS(t0)

    // ACK = seq << 32 in data[63:32]; written last, so the result (accept or
    // reject) is already visible when PENDING drops and can never be lost to
    // a subsequent request.
    srli    t4, a6, INGRID_MBOX_REQ_META_SEQ_SHIFT
    slli    t4, t4, INGRID_MBOX_CORE_STATUS_SEQ_SHIFT
    sd      t4, INGRID_MBOX_ACK(t0)

    // Accepted -> hand off and never return (docs/19 §6.4); rejected -> service
    // any other pending external source and return to the caller's loop.
    li      t1, INGRID_MBOX_RESULT_ACCEPTED
    bne     t3, t1, service_uart_irq
    mv      a1, t0                              // a1 = mailbox core base
    li      a0, INGRID_HANDOFF_BASE             // a0 = handoff record base
    jr      a3                                  // pc = validated ENTRY_PC

// ---- UART external source (shared irq_external). Active conditions are
//      IRQ_PENDING & IRQ_ENABLE. Clear sticky error bits via W1C and drain
//      RX bytes so the RX-not-empty level clears; then re-check both sources
//      and only MRET once none remain. ----
service_uart_irq:
    li      t0, INGRID_UART_BASE
    ld      t1, INGRID_UART_IRQ_PENDING(t0)
    ld      t2, INGRID_UART_IRQ_ENABLE(t0)
    and     t1, t1, t2
    beqz    t1, external_check_pending

    // W1C the active sticky error bits (bits 1/2); bit 0 is a FIFO level.
    andi    t3, t1, (INGRID_UART_IRQ_PENDING_RX_OVERRUN_MASK | INGRID_UART_IRQ_PENDING_FRAME_ERROR_MASK)
    beqz    t3, uart_drain_rx
    sd      t3, INGRID_UART_IRQ_CLEAR(t0)

uart_drain_rx:
    // Drain the RX FIFO while RX_READY is set; reading DATA pops one byte.
    ld      t4, INGRID_UART_STATUS(t0)
    andi    t4, t4, (1 << INGRID_UART_STATUS_RX_READY_BIT)
    beqz    t4, service_uart_irq
    ld      t5, INGRID_UART_DATA(t0)
    j       uart_drain_rx

external_check_pending:
    // Re-check the mailbox PENDING bit in case a new doorbell arrived while
    // servicing; otherwise no external source remains enabled/pending.
    li      t0, INGRID_MAILBOX_BASE
    ld      t1, INGRID_MBOX_IRQ_STATUS(t0)
    andi    t1, t1, (1 << INGRID_MBOX_IRQ_PENDING_BIT)
    bnez    t1, external_irq_start
    mret

// ---- any non-mailbox trap: publish rejected/UNEXPECTED with seq 0 (READY
//      kept) and return. Nothing is consumed, so no handoff record and no
//      ACK are written; all other causes/interrupts stay reserved (docs/19
//      §6.2); nothing here re-enters the payload. ----
unexpected_trap:
    li      t0, INGRID_MAILBOX_BASE
    li      t1, (1 << INGRID_MBOX_CORE_STATUS_READY_BIT)
    li      t2, (INGRID_MBOX_RESULT_REJECTED << INGRID_MBOX_CORE_STATUS_RESULT_SHIFT)
    or      t1, t1, t2
    li      t2, (INGRID_BOOT_REASON_UNEXPECTED << INGRID_MBOX_CORE_STATUS_REASON_SHIFT)
    or      t1, t1, t2
    sd      t1, INGRID_MBOX_CORE_STATUS(t0)
    mret

    .section .note.GNU-stack,"",@progbits
