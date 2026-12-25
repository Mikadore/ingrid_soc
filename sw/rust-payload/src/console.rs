// sw/rust-payload/src/console.rs -- polled fabric-UART boot console.
//
// Register addresses and bit masks come from the generated platform module
// (build/generated/ingrid_platform.rs, rendered from build.py). The UART
// contract is docs/23-uart.md:
//   * control writes use 64-bit volatile accesses to IRQ_ENABLE/IRQ_CLEAR;
//   * status polling uses 64-bit volatile reads of STATUS (lane 0);
//   * each data byte is a volatile byte write to DATA lane 0.
//
// Interrupts stay disabled (mstatus.MIE=0 from handoff and UART IRQ_ENABLE=0
// here); the console is strictly polled. All helpers are inline so the entry
// path needs no stack frame and the inherited sp stays at BOOT_STACK_TOP.

use core::ptr::{read_volatile, write_volatile};

use crate::platform;

#[inline(always)]
fn reg(offset: u64) -> u64 {
    platform::UART_BASE + offset
}

/// Initialize the UART for polled boot output: mask interrupts and clear any
/// sticky error state left by a previous run/reset.
#[inline(always)]
pub fn init() {
    unsafe {
        write_volatile(reg(platform::UART_IRQ_ENABLE) as *mut u64, 0);
        write_volatile(
            reg(platform::UART_IRQ_CLEAR) as *mut u64,
            platform::UART_IRQ_CLEAR_RX_OVERRUN_MASK
                | platform::UART_IRQ_CLEAR_FRAME_ERROR_MASK,
        );
    }
}

/// Wait until the TX FIFO has room; backpressure is a polled status bit.
#[inline(always)]
pub fn wait_tx_space() {
    loop {
        let status = unsafe { read_volatile(reg(platform::UART_STATUS) as *const u64) };
        if status & platform::UART_STATUS_TX_SPACE_MASK != 0 {
            return;
        }
    }
}

/// Enqueue one byte through DATA byte lane 0 (volatile byte write).
#[inline(always)]
pub fn write_byte(byte: u8) {
    wait_tx_space();
    unsafe {
        write_volatile(reg(platform::UART_DATA) as *mut u8, byte);
    }
}

/// Print a short ASCII boot message (the payload links no formatter).
#[inline(always)]
pub fn write_str(s: &str) {
    let mut index = 0;
    let bytes = s.as_bytes();
    while index < bytes.len() {
        write_byte(bytes[index]);
        index += 1;
    }
}
