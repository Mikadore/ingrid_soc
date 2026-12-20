// Inference variant 4: writes and reads in separate plain-always processes
// (read processes only read the array, so no multi-driver issue).

module dpram_variant4_top (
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

    always @(posedge clk) begin
        if (a_wen) mem[a_addr] <= a_wdata;
        if (b_wen) mem[b_addr] <= b_wdata;
    end

    always @(posedge clk) a_rdata <= mem[a_addr];
    always @(posedge clk) b_rdata <= mem[b_addr];
endmodule
