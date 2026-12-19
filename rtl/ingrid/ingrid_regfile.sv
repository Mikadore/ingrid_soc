// ingrid_regfile.sv -- 32 x 32-bit register file, x0 hardwired to zero.
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance: old-stuff/ingsoc/src/ingrid/rtl/ingrid_regfile.sv, with two
// bugs fixed:
//   FIX  Reset polarity: the original gated the *write* path with
//        `if (!resetn)` and cleared the array in the else branch -- i.e. it
//        cleared all 32 registers on every clock in normal operation and
//        allowed writes only while reset was asserted. It was never
//        exercised (only the ALU was tested in ingsoc).
//   FIX  x0 reads: the original returned `registers[0]` (never written, so X
//        in simulation). Reads now force zero for address 0 (same as the
//        read muxes in old mdl.sv / ingrid-new).
//        (The old ingrid/ingrid/ingrid_regfile.sv variant used a
//        `registers[addr-1]` packing hack to save one entry -- dropped in
//        favor of ingsoc's plain 32-entry array.)
//
// Style: synchronous active-low reset (rst_n), synchronous write. The
// full-array synchronous clear may cost ~1024 FFs and prevent MLAB/LUTRAM
// inference -- synthesis has not been checked; revisit if area matters
// (see README caveats).

module ingrid_regfile (
    input  logic        clk,
    input  logic        rst_n,

    // two combinational read ports
    input  logic [4:0]  a_addr,
    input  logic [4:0]  b_addr,
    output logic [31:0] a_data,
    output logic [31:0] b_data,

    // one synchronous write port
    input  logic [4:0]  w_addr,
    input  logic [31:0] w_data,
    input  logic        w_en
);
    logic [31:0] registers [32];

    // x0 is hardwired to zero on both read ports
    assign a_data = (a_addr == 5'd0) ? 32'b0 : registers[a_addr];
    assign b_data = (b_addr == 5'd0) ? 32'b0 : registers[b_addr];

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            for (int i = 0; i < 32; i++) begin
                registers[i] <= 32'b0;
            end
        end else if (w_en && (w_addr != 5'd0)) begin
            registers[w_addr] <= w_data;
        end
    end

endmodule
