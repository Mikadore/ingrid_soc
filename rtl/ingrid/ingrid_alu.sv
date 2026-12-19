// XLEN-wide RV64I ALU, including the RV64I 32-bit word operations.

import ingrid_pkg::*;

module ingrid_alu #(
    parameter int XLEN = 64
) (
    input  alu_op_t             op,
    input  logic [XLEN-1:0]     a,
    input  logic [XLEN-1:0]     b,
    output logic [XLEN-1:0]    result,
    output logic                a_eq_b,
    output logic                a_lt_b,
    output logic                a_ltu_b
);
    logic [31:0] word_result;
    localparam int SHAMT_BITS = $clog2(XLEN);
    logic [SHAMT_BITS-1:0] shamt;

    assign shamt = b[SHAMT_BITS-1:0];
    assign a_eq_b  = (a == b);
    assign a_lt_b  = ($signed(a) < $signed(b));
    assign a_ltu_b = (a < b);

    always_comb begin
        result = '0;
        word_result = '0;
        case (op)
            ALU_ADD:  result = a + b;
            ALU_SUB:  result = a - b;
            ALU_SLL:  result = a << shamt;
            ALU_SLT:  result = ($signed(a) < $signed(b)) ? {{(XLEN-1){1'b0}}, 1'b1} : '0;
            ALU_SLTU: result = (a < b) ? {{(XLEN-1){1'b0}}, 1'b1} : '0;
            ALU_XOR:  result = a ^ b;
            ALU_SRL:  result = a >> shamt;
            ALU_SRA:  result = $signed(a) >>> shamt;
            ALU_OR:   result = a | b;
            ALU_AND:  result = a & b;

            // RV64I *W instructions operate on the low 32 bits and sign-
            // extend that 32-bit result to XLEN, including logical shifts.
            ALU_ADDW: begin
                word_result = a[31:0] + b[31:0];
                result = {{(XLEN-32){word_result[31]}}, word_result};
            end
            ALU_SUBW: begin
                word_result = a[31:0] - b[31:0];
                result = {{(XLEN-32){word_result[31]}}, word_result};
            end
            ALU_SLLW: begin
                word_result = a[31:0] << b[4:0];
                result = {{(XLEN-32){word_result[31]}}, word_result};
            end
            ALU_SRLW: begin
                word_result = a[31:0] >> b[4:0];
                result = {{(XLEN-32){word_result[31]}}, word_result};
            end
            ALU_SRAW: begin
                word_result = $signed(a[31:0]) >>> b[4:0];
                result = {{(XLEN-32){word_result[31]}}, word_result};
            end
            default: result = '0;
        endcase
    end
endmodule
