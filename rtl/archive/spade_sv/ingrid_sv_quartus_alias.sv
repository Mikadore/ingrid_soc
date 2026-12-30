// Quartus-only alias for the hand-written SystemVerilog core twin.
//
// The DE10-Nano GHRD Platform Designer component wrapper
// (platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv) is shared
// byte-identically by the Spade baseline build and the SystemVerilog-twin
// build; it instantiates `ingrid_spade_core`. In simulation the generated
// Spade HDL (build/spade.sv) also defines that module, so the twin keeps its
// distinct name `archive_spade_sv_core`. This file is therefore ONLY used in the
// SystemVerilog-twin GHRD build, where it supplies the boundary-named module
// that instantiates the twin. It carries no logic of its own; Quartus
// flattens the extra level during synthesis.
module ingrid_spade_core (
    input  logic        clk,
    input  logic        rst,
    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,
    input  logic        irq_software,
    input  logic        irq_timer,
    input  logic        irq_external,
    input  logic [63:0] mtime_value,
    input  logic        amo_allowed,
    input  logic        order_ack,
    input  logic        cbo_ack,
    input  logic [4:0]  dbg_addr,
    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,
    output logic [31:0] amo_addr,
    output logic        order_req,
    output logic        cbo_req,
    output logic [1:0]  cbo_op,
    output logic        fence_i_req,
    output logic        halt,
    output logic [2:0]  halt_reason,
    output logic [63:0] halt_pc,
    output logic [63:0] dbg_value
);
    logic _unused_step2;
    assign _unused_step2 = (&mtime_value) ^ amo_allowed ^ order_ack ^ cbo_ack;
    assign amo_addr = 32'd0;
    // The archived reference predates the platform ordering & Zicbom handshakes.
    assign order_req = 1'b0;
    assign cbo_req = 1'b0;
    assign cbo_op = 2'd0;
    assign fence_i_req = 1'b0;
    archive_spade_sv_core u_archive_spade_sv_core (
        .clk               (clk),
        .rst               (rst),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .irq_software      (irq_software),
        .irq_timer         (irq_timer),
        .irq_external      (irq_external),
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
