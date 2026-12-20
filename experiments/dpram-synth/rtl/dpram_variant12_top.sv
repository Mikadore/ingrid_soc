// Inference variant 12: simple dual port with byte enables (write A with
// byte enables + port enable, read B with port enable) -- the HPS-load
// use case shape.

module dpram_variant12_top (
    input  logic        clk,
    input  logic        a_en,
    input  logic [7:0]  a_addr,
    input  logic        a_wen,
    input  logic [63:0] a_wdata,
    input  logic [7:0]  a_byte_en,
    input  logic        b_en,
    input  logic [7:0]  b_addr,
    output reg  [63:0]  b_rdata
);
    reg [63:0] mem [0:255];

    always @(posedge clk) begin
        if (a_en && a_wen) begin
            for (int i = 0; i < 8; i++) begin
                if (a_byte_en[i]) mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
            end
        end
    end

    always @(posedge clk) begin
        if (b_en) b_rdata <= mem[b_addr];
    end
endmodule
