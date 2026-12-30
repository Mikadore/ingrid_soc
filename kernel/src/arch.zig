//! RV64IM + Zicsr machine-mode architecture primitives for the Ingrid core.

/// Clear global `mstatus.MIE` (bit 3) and mask all local `mie` sources so
/// stale bootloader interrupt enable state cannot fire before the kernel
/// installs its own trap vector.
pub inline fn disableInterrupts() void {
    asm volatile (
        \\csrci mstatus, 8
        \\csrw mie, zero
        ::: .{ .memory = true }
    );
}
