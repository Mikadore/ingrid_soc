// sw/rust-payload/src/main.rs -- minimal bare-metal RV64I Rust payload.
//
// Handoff (docs/19 section 6.4): pc = validated ENTRY_PC (0x8000 here),
// sp = BOOT_STACK_TOP (0x4000), a0 = HANDOFF_BASE, a1 = MAILBOX_BASE,
// mstatus.MIE = 0. The Rust entry receives a0/a1 as its first two C-ABI
// arguments; this demo initializes the fabric UART via generated map
// constants, prints a short boot message over the polled console, writes
// liveness evidence in the example RESULT area convention (magic at +0 and
// an advancing 64-bit counter at +8), then installs its own UART IRQ handler.
//
// Hard rules (docs/19): never return to the bootloader; replace the bootloader
// trap handler before enabling interrupts; reject later mailbox boot requests
// explicitly; and never exceed the payload region.

#![no_std]
#![no_main]

mod console;
#[path = "../../../build/generated/ingrid_platform.rs"]
mod platform;
mod panic;
mod startup;
mod uart_irq;

use core::ptr::{addr_of_mut, read_volatile, write_volatile};

// Kept in .bss so startup's .bss clear is part of the runtime contract:
// the first increment must start from zero, not from stale RAM contents.
static mut COUNTER: u64 = 0;

/// Called by the assembly startup after SP/.bss initialization. The two
/// arguments are the bootloader handoff record and core mailbox pointers.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn rust_entry(
    _handoff: *const u8,
    _mailbox: *const u8,
) -> ! {
    let result_magic =
        (platform::RESULT_BASE + platform::RESULT_MAGIC_OFFSET) as *mut u64;
    let result_counter =
        (platform::RESULT_BASE + platform::RESULT_COUNTER_OFFSET) as *mut u64;
    let bss_counter = addr_of_mut!(COUNTER);

    // Polled fabric-UART boot console (fixed 8N1, register map from the
    // generated platform view). MIE remains clear until the banner and result
    // magic are published and the payload handler is installed.
    console::init();
    console::write_str("INGRID\r\n");

    unsafe {
        write_volatile(result_magic, platform::RESULT_MAGIC);
    }
    // RX-not-empty echo demo runs under a payload-installed M-mode handler
    // after the polled boot message and result magic are published.
    uart_irq::enable_rx_irq();

    unsafe {
        let mut counter = read_volatile(bss_counter);
        loop {
            counter = counter.wrapping_add(1);
            write_volatile(bss_counter, counter);
            write_volatile(result_counter, counter);
        }
    }
}
