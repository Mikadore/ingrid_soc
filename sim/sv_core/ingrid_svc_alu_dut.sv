`default_nettype none
import ingrid_svc_pkg::alu_op_e;
import ingrid_svc_pkg::branch_op_e;

// Thin flat-port DUT for the internal ALU/PC/branch unit suite.
module ingrid_svc_alu_dut (
    input  wire alu_op_e     op,
    input  wire logic [63:0] a,
    input  wire logic [63:0] b,
    output logic [63:0] result,
    input  wire logic [63:0] pc,
    input  wire logic [63:0] pc_imm,
    output logic [63:0] pc_plus_imm,
    output logic [64:0] pc_plus_four_wide,
    input  wire branch_op_e  branch_op,
    input  wire logic [63:0] cmp_a,
    input  wire logic [63:0] cmp_b,
    output logic        branch_taken
);
    ingrid_svc_alu u_alu (
        .op             (op),
        .a              (a),
        .b              (b),
        .result         (result),
        .pc             (pc),
        .pc_imm         (pc_imm),
        .pc_plus_imm    (pc_plus_imm),
        .pc_plus_four_wide (pc_plus_four_wide),
        .branch_op      (branch_op),
        .cmp_a          (cmp_a),
        .cmp_b          (cmp_b),
        .branch_taken   (branch_taken)
    );
endmodule

`default_nettype wire
