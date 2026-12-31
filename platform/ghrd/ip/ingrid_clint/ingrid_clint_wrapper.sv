// Platform Designer wrapper for the generated Spade CLINT entity
// (mtime, mtimecmp, and msip software interrupt in the core clock domain,
// 50 MHz default `core_pll`).
//
// The generated entity `ingrid_clint` is emitted by Swim into the shared
// Spade HDL compiled in the Platform Designer system. This wrapper adapts
// Platform Designer's reset and 8-bit local byte address conventions.
`default_nettype none

module ingrid_clint_wrapper (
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

    // Synchronous active-high level interrupts in the core clock domain.
    output logic             irq_software,
    output logic             irq_timer,
    // Live 64-bit mtime counter exported to ingrid_spade_core for Zicntr `time` CSR.
    output logic [63:0]      mtime_value
);

    ingrid_clint u_ingrid_clint (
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
        .irq_software    (irq_software),
        .irq_timer       (irq_timer),
        .mtime_value     (mtime_value)
    );
endmodule

// Reset default_nettype after the Swim-generated spade.sv (see core wrapper).
`default_nettype wire
