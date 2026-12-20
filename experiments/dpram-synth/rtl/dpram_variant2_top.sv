// Inference variant 2: absolute minimal true dual port (no byte enables,
// no port enables) -- the reference point for bisecting the inference gap.

module dpram_variant2_top (
    input  logic        clk,
    input  logic [7:0]  a_addr,
    input  logic        a_wen,
    input  logic [63:0] a_wdata,
    input  logic [7:0]  b_addr,
    input  logic        b_wen,
    input  logic [63:0] b_wdata,
    output logic [63:0] a_rdata,
    output logic [63:0] b_rdata
);
    logic [63:0] mem [0:255];

    always_ff @(posedge clk) begin
        if (a_wen) mem[a_addr] <= a_wdata;
        if (b_wen) mem[b_addr] <= b_wdata;
    end

    always_ff @(posedge clk) a_rdata <= mem[a_addr];
    always_ff @(posedge clk) b_rdata <= mem[b_addr];
endmodule
