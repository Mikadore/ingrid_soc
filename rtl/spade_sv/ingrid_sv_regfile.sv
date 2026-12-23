// Hand-written SystemVerilog twin of src/regfile.spade (regfile<XLEN=64>).
//
// Synchronous write, asynchronous dual read (architectural), plus one extra
// asynchronous debug read. x0 reads as zero and ignores writes, exactly like
// the Spade register file (write suppressed when rd == 0). The whole array
// resets to zero synchronously on rst, like `reg(...) reset(rst: [0; 32])`.
module ingrid_sv_regfile (
    input  logic        clk,
    input  logic        rst,
    input  logic [4:0]  rs1,
    input  logic [4:0]  rs2,
    input  logic [4:0]  dbg,
    input  logic        wr_valid,
    input  logic [4:0]  wr_rd,
    input  logic [63:0] wr_data,
    output logic [63:0] rs1_data,
    output logic [63:0] rs2_data,
    output logic [63:0] dbg_data
);
    logic [63:0] regs [0:31];

    integer i;

    always_ff @(posedge clk) begin
        if (rst) begin
            for (i = 0; i < 32; i = i + 1) begin
                regs[i] <= 64'b0;
            end
        end else if (wr_valid && wr_rd != 5'b0) begin
            regs[wr_rd] <= wr_data;
        end
    end

    assign rs1_data = regs[rs1];
    assign rs2_data = regs[rs2];
    assign dbg_data = regs[dbg];

endmodule
