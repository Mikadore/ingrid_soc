// Inference variant 13: 32-bit simple dual port with byte enables --
// probes whether the 64-bit word width is what blocks byte-enable
// inference (M10K is at most 36 bits wide).

module dpram_variant13_top (
    input  logic        clk,
    input  logic        a_en,
    input  logic [8:0]  a_addr,
    input  logic        a_wen,
    input  logic [31:0] a_wdata,
    input  logic [3:0]  a_byte_en,
    input  logic        b_en,
    input  logic [8:0]  b_addr,
    output reg  [31:0]  b_rdata
);
    reg [31:0] mem [0:511];

    always @(posedge clk) begin
        if (a_en && a_wen) begin
            for (int i = 0; i < 4; i++) begin
                if (a_byte_en[i]) mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
            end
        end
    end

    always @(posedge clk) begin
        if (b_en) b_rdata <= mem[b_addr];
    end
endmodule
