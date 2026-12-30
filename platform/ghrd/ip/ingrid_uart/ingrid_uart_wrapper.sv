// Platform Designer wrapper for the generated Spade UART entity.
//
// The generated entity `ingrid_uart` is emitted by Swim into the shared
// Spade HDL compiled in the Platform Designer system.  This wrapper adapts
// Platform Designer's port names (`reset`, `irq_sender` -> RTL `rst`,
// `irq_uart`) and binds the build-generated baud divisor from
// `ingrid_uart_map_pkg` so `src/uart.spade` stays frequency-agnostic.
`default_nettype none

import ingrid_uart_map_pkg::*;

module ingrid_uart_wrapper #(
    parameter logic [15:0] BAUD_DIVISOR = INGRID_UART_BAUD_DIVISOR
) (
    input  wire logic        clk,
    input  wire logic        reset,
    // Synchronous warm-restart clear from ingrid_spade_core_wrapper (same clock).
    input  wire logic        soft_reset,

    // Core-side Avalon-MM slave: 64-bit data, 8-bit byte address within the
    // 256-byte window (QSys addressUnits SYMBOLS, span 0x100), 8 byte lanes.
    input  wire logic [7:0]  s_address,
    input  wire logic        s_read,
    input  wire logic        s_write,
    input  wire logic [63:0] s_writedata,
    input  wire logic [7:0]  s_byteenable,
    output logic [63:0]      s_readdata,
    output logic             s_waitrequest,
    output logic             s_readdatavalid,

    // Serial pins.
    output logic             tx,
    input  wire logic        rx,

    // Active-high level interrupt to the core interrupt receiver vector.
    output logic             irq
);

    ingrid_uart u_ingrid_uart (
        .clk             (clk),
        .rst             (reset | soft_reset),
        .s_address       ({24'b0, s_address}),
        .s_read          (s_read),
        .s_write         (s_write),
        .s_writedata     (s_writedata),
        .s_byteenable    (s_byteenable),
        .s_waitrequest   (s_waitrequest),
        .s_readdata      (s_readdata),
        .s_readdatavalid (s_readdatavalid),
        .baud_divisor    (BAUD_DIVISOR),
        .tx              (tx),
        .rx              (rx),
        .irq_uart        (irq)
    );
endmodule

// The Swim-generated spade.sv ends with an active `default_nettype none;
// reset it after this component wrapper as well (see the core wrapper).
`default_nettype wire
