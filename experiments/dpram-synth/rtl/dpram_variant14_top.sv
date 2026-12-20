// Inference variant 14: byte-enable SDP written exactly like the
// documented template shape (bare `if (we)`, ungated read, 32-bit).

module dpram_variant14_top (
    input  logic        clk,
    input  logic [8:0]  a_addr,
    input  logic        a_wen,
    input  logic [31:0] a_wdata,
    input  logic [3:0]  a_byte_en,
    input  logic [8:0]  b_addr,
    output reg  [31:0]  b_rdata
);
    reg [31:0] mem [0:511];

    always @(posedge clk) begin
        if (a_wen) begin
            for (int i = 0; i < 4; i = i + 1) begin
                if (a_byte_en[i]) mem[a_addr][i*8 +: 8] <= a_wdata[i*8 +: 8];
            end
        end
    end

    always @(posedge clk) b_rdata <= mem[b_addr];
endmodule
