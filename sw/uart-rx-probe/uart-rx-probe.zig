// sw/uart-rx-probe/uart-rx-probe.zig -- minimal polled UART RX hardware probe.
//
// Purely polled (no interrupts, no line editing). Verifies fabric UART RX in
// two phases:
//   1. Loopback self-test: transmits "U5RX" one byte at a time, polling
//      STATUS.RX_READY after each byte up to a bounded CLINT.MTIME timeout past
//      TX_IDLE. Publishes verdict/counts/bytes to RESULT BRAM (0x4040..0x405F)
//      for headless D0<->D1 jumper checks AND prints a status line over TX.
//   2. Polled RX monitor: loops forever polling STATUS.RX_READY / RX_OVERRUN /
//      FRAME_ERROR, updating RESULT BRAM and printing each received byte/count
//      and sticky error count over TX.

const std = @import("std");
const firmware = @import("firmware");
const clint = firmware.clint;
const evidence = firmware.evidence;
const mmio = firmware.mmio;
const platform = firmware.platform;
const uart = firmware.uart;

const pattern = "U5RX";
// ~3.8 UART byte periods @ 50 MHz (115200 baud = 4320 ticks/byte) past TX_IDLE.
const rx_timeout_ticks: u64 = 16_384;

const verdict_pass: u64 = 1;
const verdict_no_rx: u64 = 2;
const verdict_mismatch: u64 = 3;

const result_verdict_addr: u64 = platform.result.base + 0x10;
const result_rx_bytes_addr: u64 = platform.result.base + 0x18;

const uart_base: u64 = platform.uart.base;

const startup_asm = std.fmt.comptimePrint(
    "li sp, {d}\n"
        ++ "la t0, __bss_start\n"
        ++ "la t1, __bss_end\n"
        ++ "1:\n"
        ++ "bgeu t0, t1, 2f\n"
        ++ "sd zero, 0(t0)\n"
        ++ "addi t0, t0, 8\n"
        ++ "j 1b\n"
        ++ "2:\n"
        ++ "call probeMain",
    .{@as(u64, platform.boot_stack_top)},
);

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (startup_asm);
}

inline fn disableAllInterrupts() void {
    asm volatile (
        \\csrci mstatus, 8
        \\csrw mie, zero
        ::: .{ .memory = true }
    );
}

inline fn readUartStatus() u64 {
    return mmio.read64(uart_base + platform.uart.status);
}

inline fn readUartByte() u8 {
    return @truncate(mmio.read64(uart_base + platform.uart.data));
}

inline fn clearStickyErrors(status: u64, ovr_count: *u64, fe_count: *u64) bool {
    var clear_mask: u64 = 0;
    if ((status & platform.uart.status_rx_overrun_mask) != 0) {
        ovr_count.* +%= 1;
        clear_mask |= platform.uart.irq_clear_rx_overrun_mask;
    }
    if ((status & platform.uart.status_frame_error_mask) != 0) {
        fe_count.* +%= 1;
        clear_mask |= platform.uart.irq_clear_frame_error_mask;
    }
    if (clear_mask != 0) {
        mmio.write64(uart_base + platform.uart.irq_clear, clear_mask);
        return true;
    }
    return false;
}

fn writeHexU64(value: u64) void {
    const digits = "0123456789abcdef";
    uart.writeBytes("0x");
    var started = false;
    var shift: u6 = 60;
    while (true) {
        const nibble: usize = @intCast((value >> shift) & 0xF);
        if (nibble != 0 or started or shift == 0) {
            started = true;
            uart.writeByte(digits[nibble]);
        }
        if (shift == 0) break;
        shift -= 4;
    }
}

fn writeHexByte(byte: u8) void {
    const digits = "0123456789abcdef";
    uart.writeBytes("0x");
    uart.writeByte(digits[byte >> 4]);
    uart.writeByte(digits[byte & 0xF]);
}

fn packVerdict(verdict: u64, matched: u64, ovr_count: u64, fe_count: u64) u64 {
    return (verdict & 0xFF)
        | ((matched & 0xFF) << 8)
        | ((ovr_count & 0xFFFF) << 32)
        | ((fe_count & 0xFFFF) << 48);
}

fn drainRxFifo() void {
    while ((readUartStatus() & platform.uart.status_rx_ready_mask) != 0) {
        _ = readUartByte();
    }
}

export fn probeMain() callconv(.c) noreturn {
    disableAllInterrupts();
    uart.initPolled();
    drainRxFifo();
    // Clear any error that occurred before we started draining.
    mmio.write64(
        uart_base + platform.uart.irq_clear,
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );

    var total_rx: u64 = 0;
    var matched: u64 = 0;
    var ovr_count: u64 = 0;
    var fe_count: u64 = 0;
    var packed_rx: u64 = 0;

    // Phase 1: polled physical loopback check (D0 TX -> D1 RX).
    for (pattern, 0..) |expected, idx| {
        uart.writeByte(expected);

        var tx_idle_seen = false;
        var idle_since: u64 = 0;
        var got_byte = false;
        var rx_byte: u8 = 0;

        while (true) {
            const st = readUartStatus();
            _ = clearStickyErrors(st, &ovr_count, &fe_count);

            if ((st & platform.uart.status_rx_ready_mask) != 0) {
                rx_byte = readUartByte();
                got_byte = true;
                break;
            }
            if ((st & platform.uart.status_tx_idle_mask) != 0) {
                const now = clint.readMtime();
                if (!tx_idle_seen) {
                    tx_idle_seen = true;
                    idle_since = now;
                } else if ((now -% idle_since) >= rx_timeout_ticks) {
                    break;
                }
            }
        }

        if (got_byte) {
            if (idx < 8) {
                const shift: u6 = @intCast(idx * 8);
                packed_rx |= @as(u64, rx_byte) << shift;
            }
            total_rx +%= 1;
            if (rx_byte == expected) {
                matched +%= 1;
            }
        }
    }

    const verdict: u64 = if (total_rx == 0)
        verdict_no_rx
    else if (total_rx == pattern.len and matched == pattern.len and ovr_count == 0 and fe_count == 0)
        verdict_pass
    else
        verdict_mismatch;

    // Publish loopback result to shared BRAM RESULT window (0x4040..0x405F).
    mmio.write64(result_verdict_addr, packVerdict(verdict, matched, ovr_count, fe_count));
    mmio.write64(result_rx_bytes_addr, packed_rx);
    evidence.writeResultCounter(total_rx);
    evidence.writeResultMagicDefault();

    // Report loopback summary over the working TX path.
    uart.writeBytes("\r\nRXPROBE LOOP=");
    if (verdict == verdict_pass) {
        uart.writeBytes("PASS");
    } else if (verdict == verdict_no_rx) {
        uart.writeBytes("NO_RX");
    } else {
        uart.writeBytes("MISMATCH");
    }
    uart.writeBytes(" rx=");
    writeHexU64(total_rx);
    uart.writeBytes(" got=");
    writeHexU64(packed_rx);
    uart.writeBytes(" ovr=");
    writeHexU64(ovr_count);
    uart.writeBytes(" fe=");
    writeHexU64(fe_count);
    uart.writeBytes("\r\n");

    // Drain any bytes that arrived from our own report while D0<->D1 is still
    // jumpered, then enter continuous polled external RX watch.
    while ((readUartStatus() & platform.uart.status_tx_idle_mask) == 0) {}
    drainRxFifo();
    mmio.write64(
        uart_base + platform.uart.irq_clear,
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );

    // Phase 2: continuous polled RX monitor (external 3.3V USB-UART / Pi TX).
    while (true) {
        const st = readUartStatus();
        if (clearStickyErrors(st, &ovr_count, &fe_count)) {
            mmio.write64(result_verdict_addr, packVerdict(verdict, matched, ovr_count, fe_count));
            uart.writeBytes("RX ERR ovr=");
            writeHexU64(ovr_count);
            uart.writeBytes(" fe=");
            writeHexU64(fe_count);
            uart.writeBytes("\r\n");
        }
        if ((st & platform.uart.status_rx_ready_mask) != 0) {
            const b = readUartByte();
            total_rx +%= 1;
            evidence.writeResultCounter(total_rx);
            uart.writeBytes("RX n=");
            writeHexU64(total_rx);
            uart.writeBytes(" b=");
            writeHexByte(b);
            uart.writeBytes("\r\n");
        }
    }
}
