// Inference variant 1: canonical Intel template shape adapted to true dual
// port -- one write process for both ports, one gated read process per port.
// Read-first on the own-port write falls out of the separate read process
// (nonblocking read samples the pre-edge array).

module dpram_variant1_top (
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
    output logic [63:0] a_rdata,
    output logic [63:0] b_rdata
);
    logic [63:0] mem [256];

    always_ff @(posedge clk) begin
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

    always_ff @(posedge clk) begin
        if (a_en) a_rdata <= mem[a_addr];
    end

    always_ff @(posedge clk) begin
        if (b_en) b_rdata <= mem[b_addr];
    end
endmodule
