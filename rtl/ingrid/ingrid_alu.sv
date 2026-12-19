// ingrid_alu.sv -- RV32I ALU with branch-comparison flags.
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance: old-stuff/ingsoc/src/ingrid/rtl/ingrid_alu.sv, with one real bug
// fixed and cosmetic hardening:
//   FIX  SRA: the original computed `a >>> b[4:0]` on an *unsigned* `a`,
//        which SystemVerilog evaluates as a plain logical shift -- SRA
//        silently behaved like SRL. Now `$signed(a) >>> b[4:0]`. The old ALU
//        test never caught this (it crashed in the `fixedpoint` library
//        before reaching SRA cases).
//   FIX  default result 32'h0 instead of 32'hBEEF (keep X/garbage out of the
//        datapath for unmapped encodings).
// The separate a_eq_b / a_lt_b / a_ltu_b flag outputs are kept from ingsoc;
// the assembled core currently resolves branches in ingrid_branch (rs1 vs
// rs2, while the ALU computes pc+imm targets), so the flags are spare parts
// for a future pipeline -- see README.

import ingrid_pkg::*;

module ingrid_alu (
    input  alu_op_t     op,
    input  logic [31:0] a,
    input  logic [31:0] b,
    output logic [31:0] result,

    // flag outputs (currently unused by ingrid_core, kept from ingsoc)
    output logic        a_eq_b,
    output logic        a_lt_b,   // signed compare
    output logic        a_ltu_b   // unsigned compare
);
    assign a_eq_b  = (a == b);
    assign a_lt_b  = ($signed(a) < $signed(b));
    assign a_ltu_b = (a < b);

    always_comb begin
        case (op)
            ALU_ADD:  result = a + b;
            ALU_SUB:  result = a - b;
            ALU_SLL:  result = a << b[4:0];
            ALU_SLT:  result = ($signed(a) < $signed(b)) ? 32'h1 : 32'h0;
            ALU_SLTU: result = (a < b) ? 32'h1 : 32'h0;
            ALU_XOR:  result = a ^ b;
            ALU_SRL:  result = a >> b[4:0];
            ALU_SRA:  result = $signed(a) >>> b[4:0];
            ALU_OR:   result = a | b;
            ALU_AND:  result = a & b;
            default:  result = 32'h0;
        endcase
    end

endmodule
