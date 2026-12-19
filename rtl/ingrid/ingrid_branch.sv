// XLEN-wide RV64I branch-condition comparator.

import ingrid_pkg::*;

module ingrid_branch #(
    parameter int XLEN = 64
) (
    input  logic [XLEN-1:0] rs1,
    input  logic [XLEN-1:0] rs2,
    input  branch_op_t     op,
    output logic           taken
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
