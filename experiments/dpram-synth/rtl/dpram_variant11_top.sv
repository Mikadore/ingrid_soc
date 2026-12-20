// Inference variant 11: production shape (byte enables, port enables) with
// write-first same-port RDW expressed as a separate muxed read process.

module dpram_variant11_top (
    input  logic        clk,
    input  logic        a_en,
    input  logic [7:0]  a_addr,
    input  logic        a_wen,
    input  logic [63:0] a_wdata,
    input  logic [7:0]  a_byte_en,
    input  logic        b_en,
    input  logic [7:0]  b_addr,
    input  logic        b_wen,
    input  logic [63:0] b_wdata,
    input  logic [7:0]  b_byte_en,
    output reg  [63:0]  a_rdata,
    output reg  [63:0]  b_rdata
);
    reg [63:0] mem [0:255];

    always @(posedge clk) begin
        if (a_en && a_wen) begin
            for (int i = 0; i < 8; i++) begin
                if (a_byte_en[i]) mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
            end
        end
        if (b_en && b_wen) begin
            for (int i = 0; i < 8; i++) begin
                if (b_byte_en[i]) mem[b_addr][8*i +: 8] <= b_wdata[8*i +: 8];
            end
        end
    end

    always @(posedge clk) begin
        if (a_en) a_rdata <= a_wen ? a_wdata : mem[a_addr];
    end

    always @(posedge clk) begin
        if (b_en) b_rdata <= b_wen ? b_wdata : mem[b_addr];
    end
endmodule
