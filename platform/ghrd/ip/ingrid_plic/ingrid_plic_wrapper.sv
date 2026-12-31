// Platform Designer wrapper for the generated Spade PLIC entity
// (`sifive,plic-1.0.0` / `riscv,plic0`, 4 sources, 2 contexts in `core_pll`).
//
// The generated entity `ingrid_plic` is emitted by Swim into the shared
// Spade HDL compiled in the Platform Designer system. This wrapper adapts
// Platform Designer's reset, 22-bit local byte address (4 MiB span), interrupt
// receiver vector, and M/S external interrupt conduits.
`default_nettype none

module ingrid_plic_wrapper (
    input  wire logic        clk,
    input  wire logic        reset,
    // Synchronous warm-restart clear from ingrid_spade_core_wrapper (same clock).
    input  wire logic        soft_reset,

    // Core-side Avalon-MM slave: 64-bit data, 22-bit byte address within the
    // 4 MiB NAPOT window (QSys addressUnits SYMBOLS, span 0x40_0000), 8 byte lanes.
    input  wire logic [21:0] s_address,
    input  wire logic        s_read,
    input  wire logic        s_write,
    input  wire logic [63:0] s_writedata,
    input  wire logic [7:0]  s_byteenable,
    output logic [63:0]      s_readdata,
    output logic             s_waitrequest,
    output logic             s_readdatavalid,

    // Active-high level-triggered interrupt sources in core_pll:
    //   irq_sources[0] = Source 1 (ingrid_mailbox)
    //   irq_sources[1] = Source 2 (ingrid_uart)
    //   irq_sources[2] = Source 3 (spare)
    //   irq_sources[3] = Source 4 (spare)
    input  wire logic [3:0]  irq_sources,

    // Synchronous active-high level external interrupts to ingrid_spade_core.
    output logic             irq_m_external,
    output logic             irq_s_external
);

    ingrid_plic u_ingrid_plic (
        .clk             (clk),
        .rst             (reset),
        .soft_rst        (soft_reset),
        .s_address       (s_address),
        .s_read          (s_read),
        .s_write         (s_write),
        .s_writedata     (s_writedata),
        .s_byteenable    (s_byteenable),
        .s_waitrequest   (s_waitrequest),
        .s_readdata      (s_readdata),
        .s_readdatavalid (s_readdatavalid),
        .irq_in          (irq_sources),
        .irq_m_external  (irq_m_external),
        .irq_s_external  (irq_s_external)
    );
endmodule

// Reset default_nettype after the Swim-generated spade.sv (see core wrapper).
`default_nettype wire
