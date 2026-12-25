// sw/rust-payload/src/panic.rs -- aborting panic handler without formatting.
//
// The payload links only core; there is no allocator, unwinder or formatter.
// A panic publishes a distinct marker in the RESULT magic slot (breaking the
// success magic so the HPS evidence reader reports a mismatch rather than
// success) and parks forever. It does not touch the mailbox or enable IRQs.

use core::panic::PanicInfo;
use core::ptr::write_volatile;

use crate::platform;

/// "INGRIDERR": a deliberately distinct (< INGRID_RESULT_MAGIC "INGRIDOK")
/// failure magic in the payload result area.
pub const PANIC_MAGIC: u64 = 0x494E_4752_4944_4552;

unsafe extern "C" {
    /// Assembly-defined infinite self-branch in .text.park (startup.rs).
    fn ingrid_panic_park() -> !;
}

#[panic_handler]
pub fn panic(_info: &PanicInfo) -> ! {
    let result_magic = (platform::RESULT_BASE + platform::RESULT_MAGIC_OFFSET) as *mut u64;
    unsafe {
        write_volatile(result_magic, PANIC_MAGIC);
        ingrid_panic_park()
    }
}
