`default_nettype none
/* verilator lint_off DECLFILENAME */

// Logic-free alias module for SV-core variant bundles only. It supplies the
// component-boundary module name `ingrid_spade_core` consumed by the GHRD
// wrapper without colliding with the generated Spade core definition.
module ingrid_spade_core (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic        avm_waitrequest,
    input  wire logic [63:0] avm_readdata,
    input  wire logic        avm_readdatavalid,
    input  wire logic        irq_software,
    input  wire logic        irq_timer,
    input  wire logic        irq_external,
    input  wire logic [4:0]  dbg_addr,
    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,
    output logic        halt,
    output logic [2:0]  halt_reason,
    output logic [63:0] halt_pc,
    output logic [63:0] dbg_value
);
    ingrid_svc_core u_core (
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

`default_nettype wire
