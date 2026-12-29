`default_nettype none
import ingrid_svc_pkg::*;
// Skeleton placeholder; full implementation follows in milestone 3.
module ingrid_svc_csr (
    input  logic        clk,
    input  logic        rst,
    input  logic        csr_check,
    input  logic        csr_commit,
    input  sys_op_e     csr_op,
    input  logic [11:0] csr_address,
    input  logic [63:0] csr_source,
    input  logic [4:0]  csr_source_field,
    input  logic [4:0]  csr_rd,
    input  logic        trap_valid,
    input  logic [63:0] trap_cause,
    input  logic [63:0] trap_pc,
    input  logic [63:0] trap_tval,
    input  logic        mret_valid,
    input  logic        irq_software,
    input  logic        irq_timer,
    input  logic        irq_external,
    output logic [63:0] csr_read_value,
    output logic        csr_illegal,
    output logic        interrupt_pending,
    output logic [63:0] interrupt_cause,
    output logic [63:0] trap_target,
    output logic [63:0] mret_target,
    output logic [63:0] mstatus,
    output logic [63:0] mtvec,
    output logic [63:0] mepc,
    output logic [63:0] mcause,
    output logic [63:0] mtval,
    output logic [63:0] mie,
    output logic [63:0] mip,
    output logic [63:0] mscratch
);
    assign csr_illegal = 1'b0;
    assign interrupt_pending = 1'b0;
    assign csr_read_value = 64'b0;
    assign interrupt_cause = 64'b0;
    assign trap_target = 64'b0;
    assign mret_target = 64'b0;
    assign mstatus = 64'h1800;
    assign mtvec = 64'b0;
    assign mepc = 64'b0;
    assign mcause = 64'b0;
    assign mtval = 64'b0;
    assign mie = 64'b0;
    assign mip = 64'b0;
    assign mscratch = 64'b0;
endmodule
`default_nettype wire
