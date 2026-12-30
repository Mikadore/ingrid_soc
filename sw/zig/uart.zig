// sw/zig/uart.zig -- fabric Avalon-MM UART helpers (docs/23).
//
// Register offsets and bitfield masks come from the generated platform module.
// Control/status registers are 64-bit volatile accesses; DATA lane 0 byte
// writes use an 8-bit volatile store and reads pop one RX byte. The combined
// IRQ source is `IRQ_PENDING & IRQ_ENABLE`; sticky error bits are W1C through
// IRQ_CLEAR, RX-not-empty is a FIFO level cleared by draining DATA.

const mmio = @import("mmio.zig");
const platform = @import("platform");

const uart_base: u64 = @as(u64, platform.uart.base);

pub inline fn initPolled() void {
    mmio.write64(uart_base + @as(u64, platform.uart.irq_enable), 0);
    mmio.write64(
        uart_base + @as(u64, platform.uart.irq_clear),
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
}

pub inline fn hasActive() bool {
    const pending = mmio.read64(uart_base + @as(u64, platform.uart.irq_pending));
    const enabled = mmio.read64(uart_base + @as(u64, platform.uart.irq_enable));
    return (pending & enabled) != 0;
}

pub inline fn readStatus() u64 {
    return mmio.read64(uart_base + @as(u64, platform.uart.status));
}

pub inline fn readIrqPending() u64 {
    return mmio.read64(uart_base + @as(u64, platform.uart.irq_pending));
}

pub inline fn readByte() u8 {
    return @truncate(mmio.read64(uart_base + @as(u64, platform.uart.data)));
}

pub inline fn clearErrors(mask: u64) void {
    mmio.write64(uart_base + @as(u64, platform.uart.irq_clear), mask);
}

pub inline fn waitTxSpace() void {
    while ((mmio.read64(uart_base + @as(u64, platform.uart.status))
        & platform.uart.status_tx_space_mask) == 0)
    {
        // Polled backpressure; TX_SPACE is a FIFO level bit.
    }
}

pub inline fn writeByte(byte: u8) void {
    waitTxSpace();
    mmio.write8(uart_base + @as(u64, platform.uart.data), byte);
}

pub inline fn writeBytes(bytes: []const u8) void {
    var index: usize = 0;
    while (index < bytes.len) {
        writeByte(bytes[index]);
        index += 1;
    }
}

/// Service every currently active UART source, draining RX bytes and clearing
/// sticky error bits. `echo` re-enqueues each popped byte when TX has space
/// (the UART-payload RX echo demo); bootloader drains without echoing
/// (docs/19 section 4.4, docs/23). Bounded by hardware levels: RX FIFO drains
/// until RX_READY clears, sticky bits clear via IRQ_CLEAR. TX full stalls only
/// echo writes through TX_SPACE. Returns true when at least one source was
/// active; caller re-checks combined sources until none remain.
pub noinline fn serviceActive(echo: bool) bool {
    const pending = mmio.read64(uart_base + @as(u64, platform.uart.irq_pending));
    const enabled = mmio.read64(uart_base + @as(u64, platform.uart.irq_enable));
    const active = pending & enabled;
    if (active == 0) return false;

    // W1C active sticky error bits (bits 1/2); bit 0 is a FIFO level.
    const sticky_mask = platform.uart.irq_pending_rx_overrun_mask
        | platform.uart.irq_pending_frame_error_mask;
    const sticky_active = active & sticky_mask;
    if (sticky_active != 0) {
        mmio.write64(uart_base + @as(u64, platform.uart.irq_clear), sticky_active);
    }

    // Drain RX FIFO while RX_READY is set; reading DATA lane 0 pops one byte.
    while ((mmio.read64(uart_base + @as(u64, platform.uart.status))
        & platform.uart.status_rx_ready_mask) != 0)
    {
        const byte: u64 = mmio.read64(uart_base + @as(u64, platform.uart.data));
        if (echo) {
            writeByte(@truncate(byte));
        }
    }

    return true;
}
