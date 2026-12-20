// Inference variant 5: simple dual port (write A, read B) and variant 6:
// single port.  Bisects whether TDP shape itself is the problem.

module dpram_variant5_top (
    input  logic        clk,
    input  logic [7:0]  a_addr,
    input  logic        a_wen,
    input  logic [63:0] a_wdata,
    input  logic [7:0]  b_addr,
    output reg  [63:0]  b_rdata
);
    reg [63:0] mem [0:255];

    always @(posedge clk) if (a_wen) mem[a_addr] <= a_wdata;
    always @(posedge clk) b_rdata <= mem[b_addr];
endmodule

module dpram_variant6_top (
    input  logic        clk,
    input  logic [7:0]  a_addr,
    input  logic        a_wen,
    input  logic [63:0] a_wdata,
    output reg  [63:0]  a_rdata
);
    reg [63:0] mem [0:255];

    always @(posedge clk) begin
        if (a_wen) mem[a_addr] <= a_wdata;
        a_rdata <= mem[a_addr];
    end
endmodule
