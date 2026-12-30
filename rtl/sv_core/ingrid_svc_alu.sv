`default_nettype none
import ingrid_svc_pkg::ALU_OP_ADD;
import ingrid_svc_pkg::ALU_OP_ADDW;
import ingrid_svc_pkg::ALU_OP_AND;
import ingrid_svc_pkg::ALU_OP_OR;
import ingrid_svc_pkg::ALU_OP_SLL;
import ingrid_svc_pkg::ALU_OP_SLLW;
import ingrid_svc_pkg::ALU_OP_SLT;
import ingrid_svc_pkg::ALU_OP_SLTU;
import ingrid_svc_pkg::ALU_OP_SRA;
import ingrid_svc_pkg::ALU_OP_SRAW;
import ingrid_svc_pkg::ALU_OP_SRL;
import ingrid_svc_pkg::ALU_OP_SRLW;
import ingrid_svc_pkg::ALU_OP_SUB;
import ingrid_svc_pkg::ALU_OP_SUBW;
import ingrid_svc_pkg::ALU_OP_XOR;
import ingrid_svc_pkg::BR_EQUAL;
import ingrid_svc_pkg::BR_GREATER_OR_EQUAL_SIGNED;
import ingrid_svc_pkg::BR_GREATER_OR_EQUAL_UNSIGNED;
import ingrid_svc_pkg::BR_LESS_SIGNED;
import ingrid_svc_pkg::BR_LESS_UNSIGNED;
import ingrid_svc_pkg::BR_NOT_EQUAL;
import ingrid_svc_pkg::alu_op_e;
import ingrid_svc_pkg::branch_op_e;

// Combinational RV64I ALU plus deliberately separate datapaths:
// - one shared 65-bit adder/subtractor for ADD/SUB/ADDW/SUBW and SLT/SLTU;
// - one barrel shifter (W forms are preconditioned and sign-extended);
// - logic operations;
// - a separate branch comparator;
// - separate PC+imm and 65-bit PC+4 adders outside the ALU result path.
module ingrid_svc_alu (
    input  wire alu_op_e    op,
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
    logic [64:0] add_a;
    logic [64:0] add_b;
    logic [64:0] add_b_inverted;
    logic        add_sub;
    logic [64:0] add_result;

    logic [63:0] shift_in;
    logic signed [63:0] shift_in_signed;
    logic [63:0] shift_out;
    logic [5:0]  shift_amount;
    logic        signed_less_v;

    function automatic logic [63:0] sext32(input logic [31:0] value);
        sext32 = {{32{value[31]}}, value};
    endfunction

    function automatic logic signed_less(
        input logic [63:0] x, input logic [63:0] y
    );
        if (x[63] != y[63]) begin
            signed_less = x[63];
        end else begin
            signed_less = (x[62:0] < y[62:0]);
        end
    endfunction

    // Shared adder/subtractor preconditioning.
    always_comb begin
        add_a = 65'b0;
        add_b = 65'b0;
        add_sub = 1'b0;
        priority case (op)
            ALU_OP_ADD: begin
                add_a = {1'b0, a};
                add_b = {1'b0, b};
                add_sub = 1'b0;
            end
            ALU_OP_SUB: begin
                add_a = {1'b0, a};
                add_b = {1'b0, b};
                add_sub = 1'b1;
            end
            ALU_OP_ADDW: begin
                add_a = {{33{a[31]}}, a[31:0]};
                add_b = {{33{b[31]}}, b[31:0]};
                add_sub = 1'b0;
            end
            ALU_OP_SUBW: begin
                add_a = {{33{a[31]}}, a[31:0]};
                add_b = {{33{b[31]}}, b[31:0]};
                add_sub = 1'b1;
            end
            ALU_OP_SLT: begin
                add_a = {a[63], a};
                add_b = {b[63], b};
                add_sub = 1'b1;
            end
            ALU_OP_SLTU: begin
                add_a = {1'b0, a};
                add_b = {1'b0, b};
                add_sub = 1'b1;
            end
            default: begin
                add_a = {1'b0, a};
                add_b = {1'b0, b};
                add_sub = 1'b0;
            end
        endcase
    end

    always_comb begin
        add_b_inverted = add_sub ? ~add_b : add_b;
        add_result = add_a + add_b_inverted + (add_sub ? 65'd1 : 65'd0);
    end

    // Single barrel shifter; W forms precondition operands.
    always_comb begin
        shift_in = 64'b0;
        shift_amount = 6'b0;
        priority case (op)
            ALU_OP_SLL, ALU_OP_SRL, ALU_OP_SRA: begin
                shift_in = a;
                shift_amount = b[5:0];
            end
            ALU_OP_SLLW: begin
                shift_in = {32'b0, a[31:0]};
                shift_amount = {1'b0, b[4:0]};
            end
            ALU_OP_SRLW: begin
                shift_in = {32'b0, a[31:0]};
                shift_amount = {1'b0, b[4:0]};
            end
            ALU_OP_SRAW: begin
                shift_in = sext32(a[31:0]);
                shift_amount = {1'b0, b[4:0]};
            end
            default: begin
                shift_in = 64'b0;
                shift_amount = 6'b0;
            end
        endcase
        shift_in_signed = shift_in;
        if ((op == ALU_OP_SLL) || (op == ALU_OP_SLLW)) begin
            shift_out = shift_in << shift_amount;
        end else if ((op == ALU_OP_SRA) || (op == ALU_OP_SRAW)) begin
            shift_out = shift_in_signed >>> shift_amount;
        end else begin
            shift_out = shift_in >> shift_amount;
        end
    end

    // ALU result path: mux over shared adder/subtractor, shifter and logic.
    always_comb begin
        result = 64'b0;
        priority case (op)
            ALU_OP_ADD, ALU_OP_SUB: result = add_result[63:0];
            ALU_OP_ADDW, ALU_OP_SUBW: result = sext32(add_result[31:0]);
            ALU_OP_SLT, ALU_OP_SLTU: result = {63'b0, add_result[64]};
            ALU_OP_SLL, ALU_OP_SRL, ALU_OP_SRA: result = shift_out;
            ALU_OP_SLLW, ALU_OP_SRLW, ALU_OP_SRAW: result = sext32(shift_out[31:0]);
            ALU_OP_XOR: result = a ^ b;
            ALU_OP_OR: result = a | b;
            ALU_OP_AND: result = a & b;
            default: result = 64'b0;
        endcase
    end

    // Separate branch comparator datapath.
    always_comb begin
        signed_less_v = signed_less(cmp_a, cmp_b);
        branch_taken = 1'b0;
        priority case (branch_op)
            BR_EQUAL: branch_taken = (cmp_a == cmp_b);
            BR_NOT_EQUAL: branch_taken = (cmp_a != cmp_b);
            BR_LESS_SIGNED: branch_taken = signed_less_v;
            BR_GREATER_OR_EQUAL_SIGNED: branch_taken = !signed_less_v;
            BR_LESS_UNSIGNED: branch_taken = (cmp_a < cmp_b);
            BR_GREATER_OR_EQUAL_UNSIGNED: branch_taken = !(cmp_a < cmp_b);
            default: branch_taken = 1'b0;
        endcase
    end

    assign pc_plus_imm = pc + pc_imm;
    assign pc_plus_four_wide = {1'b0, pc} + 65'd4;
endmodule

`default_nettype wire
