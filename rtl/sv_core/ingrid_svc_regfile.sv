`default_nettype none
// Skeleton placeholder; full implementation follows in milestone 3.
module ingrid_svc_regfile #(
    parameter string REGFILE_STYLE = "flops"
) (
    input  logic        clk,
    input  logic        rst,
    input  logic [4:0]  rs1,
    input  logic [4:0]  rs2,
    input  logic [4:0]  dbg_addr,
    input  logic        wr_valid,
    input  logic [4:0]  wr_rd,
    input  logic [63:0] wr_data,
    output logic [63:0] rs1_data,
    output logic [63:0] rs2_data,
    output logic [63:0] dbg_data
);
    assign rs1_data = 64'b0;
    assign rs2_data = 64'b0;
    assign dbg_data = 64'b0;
endmodule
`default_nettype wire
