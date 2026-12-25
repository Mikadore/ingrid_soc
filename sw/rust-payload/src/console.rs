// sw/rust-payload/src/console.rs -- minimal polled UART console for bring-up.
//
// This is compiled only with the `uart-console` feature (the `rust-console`
// payload target). It talks to the Ingrid Avalon UART at platform::UART_BASE:
// 16550-style byte registers at offsets 0 (THR/RBR/DLL), 1 (IER/DLH),
// 3 (LCR), 5 (LSR). No interrupts, FIFO assumptions, or heap are used: TX
// is polled on LSR.THRE (bit 5) before each byte and the core writes a
// single byte lane per Avalon transaction.

use core::ptr::{read_volatile, write_volatile};

use crate::platform;

const THR: u64 = 0x00;
const DLL: u64 = 0x00;
const DLH: u64 = 0x01;
const LCR: u64 = 0x03;
const LSR: u64 = 0x05;

const LSR_THRE: u8 = 0x20;
const LCR_8N1: u8 = 0x03;
const LCR_DLAB: u8 = 0x80;

// 40 MHz / (16 * 6) = ~416.7 kbaud. Kept small so simulation bring-up runs
// quickly; a real console can pick any divisor via the DLAB aliases.
pub const DIVISOR: u16 = 6;
pub const BRINGUP_LINE: &[u8] = b"RUST UART\n";

#[inline]
fn reg(offset: u64) -> *mut u8 {
    (platform::UART_BASE + offset) as *mut u8
}

pub fn init() {
    unsafe {
        write_volatile(reg(LCR), LCR_DLAB | LCR_8N1);
        write_volatile(reg(DLL), (DIVISOR & 0x00ff) as u8);
        write_volatile(reg(DLH), ((DIVISOR >> 8) & 0x00ff) as u8);
        write_volatile(reg(LCR), LCR_8N1);
    }
}

pub fn putc(byte: u8) {
    unsafe {
        while (read_volatile(reg(LSR)) & LSR_THRE) == 0 {}
        write_volatile(reg(THR), byte);
    }
}

pub fn puts(bytes: &[u8]) {
    for &byte in bytes {
        putc(byte);
    }
}
