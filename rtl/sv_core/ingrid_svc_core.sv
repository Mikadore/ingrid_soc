`default_nettype none
import ingrid_svc_pkg::*;

// Milestone-2 skeleton of the drop-in SV core boundary. Safe idle outputs and
// reset state; full FSM/bus sequencer implementation follows in milestone 3.
module ingrid_svc_core (
    input  logic        clk,
    input  logic        rst,
    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,
    input  logic        irq_software,
    input  logic        irq_timer,
    input  logic        irq_external,
    input  logic [4:0]  dbg_addr,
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

    logic [63:0] pc_q;
    logic [31:0] instruction_q;
    uop_t        decoded_q;
    logic [63:0] reg_dbg;
    logic [63:0] rs1_data_unused;
    logic [63:0] rs2_data_unused;

    ingrid_svc_decode u_decode (
        .instr   (instruction_q),
        .decoded (decoded_q)
    );

    ingrid_svc_regfile #(.REGFILE_STYLE("flops")) u_regfile (
        .clk      (clk),
        .rst      (rst),
        .rs1      (decoded_q.rs1),
        .rs2      (decoded_q.rs2),
        .dbg_addr (dbg_addr),
        .wr_valid (1'b0),
        .wr_rd    (5'd0),
        .wr_data  (64'd0),
        .rs1_data (rs1_data_unused),
        .rs2_data (rs2_data_unused),
        .dbg_data (reg_dbg)
    );

    always_ff @(posedge clk) begin
        if (rst) begin
            pc_q <= 64'd0;
            instruction_q <= 32'd0;
        end else begin
            pc_q <= pc_q;
            instruction_q <= instruction_q;
        end
    end

    assign avm_address = 32'd0;
    assign avm_read = 1'b0;
    assign avm_write = 1'b0;
    assign avm_writedata = 64'd0;
    assign avm_byteenable = 8'd0;
    assign halt = 1'b0;
    assign halt_reason = 3'd0;
    assign halt_pc = 64'd0;
    assign dbg_value = reg_dbg;
endmodule

`default_nettype wire
