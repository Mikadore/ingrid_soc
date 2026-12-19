// ingrid_branch.sv -- branch condition resolution (rs1 vs rs2).
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance: the branch always_comb block of old mdl.sv, extracted into its
// own module so the ALU is free to compute the pc+imm target in parallel
// (ingsoc's ALU flag outputs exist for the same purpose, but during a branch
// its operands are pc/imm, not rs1/rs2 -- so a dedicated comparator is the
// honest structure).
//
// Illegal/unknown branch_op values decode to not-taken (matches mdl.sv's
// default). funct3 010/011 branches are illegal encodings; the decoder never
// asserts is_branch for them, so this default is belt-and-braces.

import ingrid_pkg::*;

module ingrid_branch (
    input  logic [31:0] rs1,
    input  logic [31:0] rs2,
    input  branch_op_t  op,
    output logic        taken
);
    always_comb begin
        case (op)
            BR_EQ:  taken = (rs1 == rs2);
            BR_NE:  taken = (rs1 != rs2);
            BR_LT:  taken = ($signed(rs1) < $signed(rs2));
            BR_GE:  taken = ($signed(rs1) >= $signed(rs2));
            BR_LTU: taken = (rs1 < rs2);
            BR_GEU: taken = (rs1 >= rs2);
            default: taken = 1'b0;
        endcase
    end

endmodule
