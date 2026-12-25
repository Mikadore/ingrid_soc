// sw/rust-payload/src/uart_irq.rs -- small polled-console RX interrupt echo.
//
// Boot output stays polled (mstatus.MIE=0 until the boot banner and result
// magic are published). Afterwards this demo installs its own M-mode trap
// handler (replacing the bootloader's mtvec), enables UART RX-not-empty IRQ,
// and enables machine external interrupts. The handler:
//   * saves/restores t0-t6 on the inherited boot stack (sp is unchanged on
//     return to the main loop);
//   * identifies pending sources from the mailbox IRQ_STATUS and UART
//     IRQ_PENDING/IRQ_ENABLE registers (docs/23);
//   * drains and echoes RX bytes while waiting for TX_SPACE and clears sticky
//     UART error bits via IRQ_CLEAR;
//   * rejects any later mailbox request as PAYLOAD_ACTIVE, publishes the
//     handoff and CORE_STATUS result before ACK, then services until clear.
//
// Register-map bases and mailbox rejection values come from generated
// platform constants via the read-only `IRQ_CONTEXT` table.

use core::arch::global_asm;
use core::ptr::write_volatile;

use crate::platform;

/// [UART_BASE, MAILBOX_BASE, HANDOFF_BASE, HANDOFF_MAGIC,
///  CORE_STATUS_BUSY_BASE, CORE_STATUS_PAYLOAD_ACTIVE_BASE,
///  BOOT_REASON_PAYLOAD_ACTIVE] read by the assembly handler via `la`.
#[unsafe(no_mangle)]
#[used]
static IRQ_CONTEXT: [u64; 7] = [
    platform::UART_BASE,
    platform::MAILBOX_BASE,
    platform::HANDOFF_BASE,
    platform::HANDOFF_MAGIC,
    (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
        | (1u64 << platform::MBOX_CORE_STATUS_BUSY_BIT),
    (1u64 << platform::MBOX_CORE_STATUS_READY_BIT)
        | (platform::MBOX_RESULT_REJECTED << platform::MBOX_CORE_STATUS_RESULT_SHIFT)
        | (platform::BOOT_REASON_PAYLOAD_ACTIVE << platform::MBOX_CORE_STATUS_REASON_SHIFT),
    platform::BOOT_REASON_PAYLOAD_ACTIVE,
];

unsafe extern "C" {
    fn ingrid_uart_irq_handler();
}

/// Enable UART RX-not-empty and machine external interrupts. Kept inline so
/// the entry function does not allocate a stack frame (the inherited sp stays
/// at BOOT_STACK_TOP in the result loop).
#[inline(always)]
pub fn enable_rx_irq() {
    unsafe {
        write_volatile(
            (platform::UART_BASE + platform::UART_IRQ_ENABLE) as *mut u64,
            platform::UART_IRQ_ENABLE_RX_READY_MASK,
        );
        let handler = ingrid_uart_irq_handler as *const () as usize;
        core::arch::asm!(
            "csrw mtvec, {handler}",
            "li {tmp}, 0x800",       // mie.MEIE (bit 11)
            "csrs mie, {tmp}",
            "csrsi mstatus, 8",      // mstatus.MIE (bit 3)
            handler = in(reg) handler,
            tmp = out(reg) _,
            options(nostack, preserves_flags)
        );
    }
}

global_asm!(
    ".section .text.uart_irq, \"ax\"",
    ".option norvc",
    ".option norelax",
    ".balign 4",
    ".global ingrid_uart_irq_handler",
    ".type ingrid_uart_irq_handler, @function",
    "ingrid_uart_irq_handler:",
    "    addi sp, sp, -64",
    "    sd t0, 0(sp)",
    "    sd t1, 8(sp)",
    "    sd t2, 16(sp)",
    "    sd t3, 24(sp)",
    "    sd t4, 32(sp)",
    "    sd t5, 40(sp)",
    "    sd t6, 48(sp)",
    "    csrr t0, mcause",
    "    li t1, 0x800000000000000B",
    "    bne t0, t1, .Luart_irq_done",
    "    la t0, IRQ_CONTEXT",
    "    ld t0, 0(t0)",             // t0 = UART base
    ".Luart_irq_loop:",
    "    ld t1, 0x18(t0)",          // IRQ_PENDING
    "    ld t2, 0x10(t0)",          // IRQ_ENABLE
    "    and t1, t1, t2",
    "    beqz t1, .Luart_irq_mbox",
    "    andi t2, t1, 6",           // sticky overrun/frame-error bits
    "    beqz t2, .Luart_irq_drain",
    "    sd t2, 0x20(t0)",          // IRQ_CLEAR W1C
    ".Luart_irq_drain:",
    "    ld t3, 0x08(t0)",          // STATUS
    "    andi t3, t3, 1",           // RX_READY
    "    beqz t3, .Luart_irq_loop",
    "    ld t4, 0x00(t0)",          // DATA lane 0: pop RX byte
    ".Luart_irq_wait_tx:",
    "    ld t3, 0x08(t0)",
    "    andi t3, t3, 2",           // TX_SPACE
    "    beqz t3, .Luart_irq_wait_tx",
    "    sb t4, 0x00(t0)",          // DATA lane 0: echo byte
    "    j .Luart_irq_drain",
    ".Luart_irq_mbox:",
    "    la t5, IRQ_CONTEXT",
    "    ld t5, 8(t5)",             // t5 = mailbox base
    "    ld t6, 0x38(t5)",          // IRQ_STATUS
    "    andi t3, t6, 1",           // PENDING
    "    beqz t3, .Luart_irq_done",
    "    srli t6, t6, 32",
    // Publish BUSY for this sequence while the rejection record is written.
    "    la t3, IRQ_CONTEXT",
    "    ld t3, 32(t3)",            // CORE_STATUS ready | busy
    "    slli t4, t6, 32",
    "    or t3, t3, t4",
    "    sd t3, 0x48(t5)",          // CORE_STATUS
    // A later BOOT request cannot re-enter the bootloader from this payload.
    // Publish a complete rejection record before CORE_STATUS and ACK.
    "    la t3, IRQ_CONTEXT",
    "    ld t4, 16(t3)",            // t4 = HANDOFF_BASE
    "    ld t3, 24(t3)",            // generated HANDOFF_MAGIC
    "    sd t3, 0(t4)",
    "    sd t6, 8(t4)",             // seq
    "    li t3, 2",
    "    sd t3, 16(t4)",            // HANDOFF state = rejected
    "    la t3, IRQ_CONTEXT",
    "    ld t3, 48(t3)",            // generated PAYLOAD_ACTIVE reason
    "    sd t3, 24(t4)",
    "    ld t3, 0x10(t5)",
    "    sd t3, 0x20(t4)",          // requested ENTRY_PC
    "    ld t3, 0x18(t5)",
    "    sd t3, 0x28(t4)",          // requested IMG_BASE
    "    ld t3, 0x20(t5)",
    "    sd t3, 0x30(t4)",          // requested IMG_LEN
    "    sd t5, 0x38(t4)",          // MAILBOX_BASE
    // Final result makes the matching HPS waitResult() observable.
    "    la t3, IRQ_CONTEXT",
    "    ld t4, 40(t3)",            // CORE_STATUS ready | rejected | reason
    "    slli t6, t6, 32",
    "    or t4, t4, t6",
    "    sd t4, 0x48(t5)",          // CORE_STATUS
    "    sd t6, 0x40(t5)",          // ACK only after result publication
    "    j .Luart_irq_loop",
    ".Luart_irq_done:",
    "    ld t0, 0(sp)",
    "    ld t1, 8(sp)",
    "    ld t2, 16(sp)",
    "    ld t3, 24(sp)",
    "    ld t4, 32(sp)",
    "    ld t5, 40(sp)",
    "    ld t6, 48(sp)",
    "    addi sp, sp, 64",
    "    mret",
    ".size ingrid_uart_irq_handler, . - ingrid_uart_irq_handler",
);
