// Synthesis-inference experiment top for the portable dual-port RAM
// (experiments/dpram-synth/, docs/11-dpram.md).  NOT part of any Bender
// source set or build flow: this exists only to give Quartus a top whose
// every ingrid_dpram port is externally reachable, so synthesis cannot
// optimize the RAM away and the mapping report shows what it inferred.
//
// Scratch project output goes to build/synth-dpram/ (generated, ignored).

module dpram_synth_top (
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

    ingrid_dpram #(
        .WORDS      (256),
        .DATA_WIDTH (64)
    ) u_dpram (
        .clk      (clk),
        .a_en     (a_en),
        .a_addr   (a_addr),
        .a_wen    (a_wen),
        .a_wdata  (a_wdata),
        .a_byte_en(a_byte_en),
        .a_rdata  (a_rdata),
        .b_en     (b_en),
        .b_addr   (b_addr),
        .b_wen    (b_wen),
        .b_wdata  (b_wdata),
        .b_byte_en(b_byte_en),
        .b_rdata  (b_rdata)
    );

endmodule
