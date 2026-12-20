// Inference variant 10: like the production shape (byte enables, port
// enables, hold-while-disabled) but with write-first same-port RDW, to
// record whether the M10K path is viable if the RDW contract is ever
// changed.

module dpram_variant10_top (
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
        if (a_en) begin
            if (a_wen) begin
                for (int i = 0; i < 8; i++) begin
                    if (a_byte_en[i]) mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
                end
                a_rdata <= a_wdata;
            end else begin
                a_rdata <= mem[a_addr];
            end
        end
    end

    always @(posedge clk) begin
        if (b_en) begin
            if (b_wen) begin
                for (int i = 0; i < 8; i++) begin
                    if (b_byte_en[i]) mem[b_addr][8*i +: 8] <= b_wdata[8*i +: 8];
                end
                b_rdata <= b_wdata;
            end else begin
                b_rdata <= mem[b_addr];
            end
        end
    end
endmodule
