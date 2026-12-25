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
//   * drains and echoes RX bytes while waiting for TX_SPACE, clears sticky
//     UART error bits via IRQ_CLEAR, and acknowledges any pending mailbox
//     sequence so the shared irq_external level drops before MRET;
//   * services pending sources until both are clear.
//
// Register-map bases come from the generated platform constants via the
// read-only `UART_IRQ_BASES` table, not duplicated in assembly.

use core::arch::global_asm;
use core::ptr::write_volatile;

use crate::platform;

/// [UART_BASE, MAILBOX_BASE] read by the assembly handler via `la`.
#[unsafe(no_mangle)]
#[used]
static UART_IRQ_BASES: [u64; 2] = [platform::UART_BASE, platform::MAILBOX_BASE];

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
    "    la t0, UART_IRQ_BASES",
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
    "    la t5, UART_IRQ_BASES",
    "    ld t5, 8(t5)",             // t5 = mailbox base
    "    ld t6, 0x38(t5)",          // IRQ_STATUS
    "    andi t6, t6, 1",           // PENDING
    "    beqz t6, .Luart_irq_done",
    "    ld t6, 0x28(t5)",          // REQ_META; sequence in [63:32]
    "    srli t6, t6, 32",
    "    slli t6, t6, 32",
    "    sd t6, 0x40(t5)",          // ACK clears PENDING on seq match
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
