// Inference variant 3: the exact Intel true-dual-port inference template
// shape -- reg array, plain always @(posedge clk), one process per port
// carrying that port's write and registered read together.

module dpram_variant3_top (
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

    // Port A
    always @(posedge clk) begin
        if (a_wen) mem[a_addr] <= a_wdata;
        a_rdata <= mem[a_addr];
    end

    // Port B
    always @(posedge clk) begin
        if (b_wen) mem[b_addr] <= b_wdata;
        b_rdata <= mem[b_addr];
    end
endmodule
