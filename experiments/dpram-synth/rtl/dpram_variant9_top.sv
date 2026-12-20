// Inference variant 9: true dual port with WRITE-FIRST same-port
// read-during-write (the read returns the new data on the writing port's
// own same-word write; the other port still sees old data).

module dpram_variant9_top (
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
        if (a_wen) begin
            mem[a_addr] <= a_wdata;
            a_rdata     <= a_wdata;      // write-through
        end else begin
            a_rdata <= mem[a_addr];
        end
    end

    always @(posedge clk) begin
        if (b_wen) begin
            mem[b_addr] <= b_wdata;
            b_rdata     <= b_wdata;      // write-through
        end else begin
            b_rdata <= mem[b_addr];
        end
    end
endmodule
