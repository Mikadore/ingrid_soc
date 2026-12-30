//! Polled fabric Avalon-MM UART console driver (`ingrid_uart`, docs/23).
//!
//! Uses only generated `platform.uart` offsets/bitmasks. Polling `STATUS.TX_SPACE`
//! before writing `DATA` lane 0 prevents stalling the core's Avalon-MM master on
//! TX FIFO backpressure.

const mmio = @import("mmio.zig");
const platform = @import("platform");

const base: u64 = platform.uart.base;

/// Mask UART interrupts and clear any sticky RX error flags.
pub fn initPolled() void {
    mmio.write64(base + platform.uart.irq_enable, 0);
    mmio.write64(
        base + platform.uart.irq_clear,
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
}

pub inline fn waitTxSpace() void {
    while ((mmio.read64(base + platform.uart.status) & platform.uart.status_tx_space_mask) == 0) {}
}

pub fn writeByte(byte: u8) void {
    waitTxSpace();
    mmio.write8(base + platform.uart.data, byte);
}

pub fn writeBytes(bytes: []const u8) void {
    for (bytes) |byte| {
        writeByte(byte);
    }
}
