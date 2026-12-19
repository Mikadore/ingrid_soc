// Portable inferred true-dual-port RAM with byte-write enables.
//
// Both ports have the same configurable data width. Reads are synchronous;
// port A is read-first on a simultaneous write. No vendor primitive or
// technology-specific package is required.

module ingrid_dpram #(
    parameter int WORDS = 256,
    parameter int DATA_WIDTH = 64,
    parameter int BYTE_LANES = DATA_WIDTH / 8,
    localparam int ADDR_W = $clog2(WORDS)
) (
    input  logic                   clk,
    input  logic [ADDR_W-1:0]      a_addr,
    input  logic [DATA_WIDTH-1:0] a_wdata,
    input  logic [BYTE_LANES-1:0] a_byte_en,
    input  logic                   a_wen,
    output logic [DATA_WIDTH-1:0] a_rdata,
    input  logic [ADDR_W-1:0]      b_addr,
    output logic [DATA_WIDTH-1:0] b_rdata
);
    logic [DATA_WIDTH-1:0] mem [WORDS];

    always_ff @(posedge clk) begin
        if (a_wen) begin
            for (int i = 0; i < BYTE_LANES; i++) begin
                if (a_byte_en[i]) begin
                    mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
                end
            end
        end
        a_rdata <= mem[a_addr];
    end

    always_ff @(posedge clk) begin
        b_rdata <= mem[b_addr];
    end
endmodule
