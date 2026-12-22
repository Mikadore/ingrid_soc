// Platform Designer wrapper for the sequential Spade core MVP.
// The core fetches from address zero and can issue writes after reset.
// The shell's `rst` input is active-high, matching clk_0.clk_reset.
//
// The core now also exposes its halt-on-fault status (halt, halt_reason,
// halt_pc) and a debug register-read port (dbg_addr -> dbg_value); see
// docs/12-spade-workspace.md for the execution-environment contract. The
// status/debug conduits may remain unconnected in Platform Designer.
module ingrid_spade_core_wrapper (
    input  logic        clk,
    input  logic        rst,

    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,

    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,

    // Halt-on-fault status (high while the core is stopped).
    output logic        halt,
    output logic [2:0]  halt_reason,
    output logic [63:0] halt_pc,
    // Debug observation of the architectural register file.
    input  logic [4:0]  dbg_addr,
    output logic [63:0] dbg_value
);
    ingrid_spade_core u_ingrid_spade_core (
        .clk               (clk),
        .rst               (rst),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .irq_software      (1'b0),
        .irq_timer         (1'b0),
        .irq_external      (1'b0),
        .dbg_addr          (dbg_addr),
        .avm_address       (avm_address),
        .avm_read          (avm_read),
        .avm_write         (avm_write),
        .avm_writedata     (avm_writedata),
        .avm_byteenable    (avm_byteenable),
        .halt              (halt),
        .halt_reason       (halt_reason),
        .halt_pc           (halt_pc),
        .dbg_value         (dbg_value)
    );
endmodule

// The Swim-generated spade.sv ends with an active `default_nettype none
// and never resets it. Platform Designer copies that file into the
// system's submodule list ahead of other components (for example
// hps_sdram_pll.sv), so the directive would leak into files that rely on
// implicit nets and fail Quartus Analysis & Synthesis with Error 10162.
// Reset it here: this wrapper sits directly after spade.sv in both the
// QUARTUS_SYNTH and SIM_VERILOG component filesets.
`default_nettype wire
