// Hand-written SystemVerilog twin of src/alu.spade (ingrid_alu).
//
// Faithful translation: the same RV64 operations, the same RV64 word
// sign-extension, and the same three flags (a_eq_b / a_lt_b / a_ltu_b) as
// the Spade entity. Combinational, exactly like the generated HDL.
module ingrid_sv_alu (
    input  logic [3:0]  op,
    input  logic [63:0] a,
    input  logic [63:0] b,
    output logic [63:0] result,
    output logic        a_eq_b,
    output logic        a_lt_b,
    output logic        a_ltu_b
);
    import ingrid_sv_pkg::*;

    logic [5:0]  shamt;
    logic [31:0] a_w;
    logic [31:0] b_w;
    logic [4:0]  shamt_w;

    assign shamt   = b[5:0];
    assign a_w     = a[31:0];
    assign b_w     = b[31:0];
    assign shamt_w = b[4:0];

    // Sign-extend a 32-bit value to 64 bits (Spade's sext_w helper).
    function automatic logic [63:0] sext_w(input logic [31:0] x);
        return {{32{x[31]}}, x};
    endfunction

    always_comb begin
        case (op)
            ALU_OP_ADD:  result = a + b;                                  // uint<64> wrap
            ALU_OP_SUB:  result = a - b;                                  // uint<64> wrap
            ALU_OP_SLL:  result = a << shamt;
            ALU_OP_SLT:  result = {63'b0, $signed(a) < $signed(b)};
            ALU_OP_SRL:  result = a >> shamt;
            ALU_OP_SLTU: result = {63'b0, a < b};
            ALU_OP_XOR:  result = a ^ b;
            // Spade sign-extends to int<128>, shifts right, truncates to 64:
            // equivalent to an arithmetic shift right of the 64-bit value.
            ALU_OP_SRA:  result = $signed(a) >>> shamt;
            ALU_OP_OR:   result = a | b;
            ALU_OP_AND:  result = a & b;
            ALU_OP_ADDW: result = sext_w(a_w + b_w);
            ALU_OP_SUBW: result = sext_w(a_w - b_w);
            ALU_OP_SLLW: result = sext_w(a_w << shamt_w);
            ALU_OP_SRLW: result = sext_w(a_w >> shamt_w);
            // Spade: sext32(trunc(sext32(a_w) >> shamt_w)) -- logical shift of
            // the sign-extended word, truncated back, then re-extended; the
            // same as an arithmetic shift of the 32-bit word.
            ALU_OP_SRAW: result = sext_w($signed(a_w) >>> shamt_w);
            default:     result = 64'b0;
        endcase
    end

    assign a_eq_b  = (a == b);
    assign a_lt_b  = ($signed(a) < $signed(b));
    assign a_ltu_b = (a < b);

endmodule
