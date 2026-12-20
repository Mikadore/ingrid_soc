// Inference variant 8: one write process per port, one read process per
// port (four processes; reads only read the array).

module dpram_variant8_top (
    input  logic        clk,
    input  logic [7:0]  a_addr,
    input  logic        a_wen,
    input  logic [63:0] a_wdata,
    input  logic [7:0]  b_addr,
    input  logic        b_wen,
    input  logic [63:0] b_wdata,
    output reg  [63:0]  a_rdata,
    output reg  [63:0]  b_rdata
);
    reg [63:0] mem [0:255];

    always @(posedge clk) if (a_wen) mem[a_addr] <= a_wdata;
    always @(posedge clk) if (b_wen) mem[b_addr] <= b_wdata;

    always @(posedge clk) a_rdata <= mem[a_addr];
    always @(posedge clk) b_rdata <= mem[b_addr];
endmodule
