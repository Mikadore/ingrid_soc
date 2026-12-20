// Two Avalon-MM agents sharing one portable dual-port RAM.
// Addresses are local byte offsets in the same RAM window.
module ingrid_shared_ram #(
    parameter int WORDS = 256,
    parameter int ADDR_W = $clog2(WORDS)
) (
    input  logic              clk,
    input  logic              rst,
    input  logic              core_rst,

    input  logic [ADDR_W+2:0] core_address,
    input  logic              core_read,
    input  logic              core_write,
    input  logic [63:0]       core_writedata,
    input  logic [7:0]        core_byteenable,
    output logic              core_waitrequest,
    output logic [63:0]       core_readdata,
    output logic              core_readdatavalid,

    input  logic [ADDR_W+2:0] hps_address,
    input  logic              hps_read,
    input  logic              hps_write,
    input  logic [31:0]       hps_writedata,
    input  logic [3:0]        hps_byteenable,
    output logic              hps_waitrequest,
    output logic [31:0]       hps_readdata,
    output logic              hps_readdatavalid
);

    logic same_word;
    logic stall_core;
    logic stall_hps;

    // Compare 64-bit word indices, including when HPS addresses the
    // upper half of a word. A write wins over a read and HPS wins ties
    // between writes. The losing command remains on the bus until accepted.
    assign same_word = core_address[ADDR_W+2:3] == hps_address[ADDR_W+2:3];
    assign stall_core = same_word && hps_write && (core_read || core_write);
    assign stall_hps  = same_word && !core_rst && core_write && hps_read;

    logic              a_en, b_en;
    logic              a_wen, b_wen;
    logic [ADDR_W-1:0] a_addr, b_addr;
    logic [63:0]       a_wdata, b_wdata;
    logic [7:0]        a_byte_en, b_byte_en;
    logic [63:0]       a_rdata, b_rdata;

    ingrid_dpram_avalon_adapter #(
        .WORDS      (WORDS),
        .ADDR_W     (ADDR_W),
        .DATA_WIDTH (64)
    ) u_core (
        .clk           (clk),
        .rst           (rst || core_rst),
        .stall         (stall_core),
        .address       (core_address),
        .read          (core_read),
        .write         (core_write),
        .writedata     (core_writedata),
        .byteenable    (core_byteenable),
        .waitrequest   (core_waitrequest),
        .readdata      (core_readdata),
        .readdatavalid (core_readdatavalid),
        .b_en          (a_en),
        .b_addr        (a_addr),
        .b_wen         (a_wen),
        .b_wdata       (a_wdata),
        .b_byte_en     (a_byte_en),
        .b_rdata       (a_rdata),
        .load_active   ()
    );

    ingrid_dpram_avalon_adapter #(
        .WORDS  (WORDS),
        .ADDR_W (ADDR_W)
    ) u_hps (
        .clk           (clk),
        .rst           (rst),
        .stall         (stall_hps),
        .address       (hps_address),
        .read          (hps_read),
        .write         (hps_write),
        .writedata     (hps_writedata),
        .byteenable    (hps_byteenable),
        .waitrequest   (hps_waitrequest),
        .readdata      (hps_readdata),
        .readdatavalid (hps_readdatavalid),
        .b_en          (b_en),
        .b_addr        (b_addr),
        .b_wen         (b_wen),
        .b_wdata       (b_wdata),
        .b_byte_en     (b_byte_en),
        .b_rdata       (b_rdata),
        .load_active   ()
    );

    ingrid_dpram #(
        .WORDS  (WORDS),
        .ADDR_W (ADDR_W)
    ) u_ram (
        .clk       (clk),
        .a_en      (a_en),
        .a_addr    (a_addr),
        .a_wen     (a_wen),
        .a_wdata   (a_wdata),
        .a_byte_en (a_byte_en),
        .a_rdata   (a_rdata),
        .b_en      (b_en),
        .b_addr    (b_addr),
        .b_wen     (b_wen),
        .b_wdata   (b_wdata),
        .b_byte_en (b_byte_en),
        .b_rdata   (b_rdata)
    );

endmodule
