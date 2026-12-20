// Convert one local Avalon-MM slave interface to one flat RAM port.
// The default 32-bit bus selects a half of the 64-bit RAM word. A 64-bit
// bus uses all eight lanes directly. See docs/11-dpram.md for timing.
module ingrid_dpram_avalon_adapter #(
    parameter int WORDS = 256,
    // Derived from WORDS; overriding it is not supported.  Plain parameter
    // for the Quartus SV front end (see header).
    parameter int ADDR_W = $clog2(WORDS),
    parameter int DATA_WIDTH = 32
) (
    input  logic                  clk,
    input  logic                  rst,      // synchronous, active-high

    // External arbitration can stall this port before command acceptance.
    input  logic                  stall,

    // Avalon-MM slave, single-beat with one-cycle read responses.
    input  logic [ADDR_W+2:0]     address,  // byte address in this window
    input  logic                  read,
    input  logic                  write,
    input  logic [DATA_WIDTH-1:0] writedata,
    input  logic [DATA_WIDTH/8-1:0] byteenable,
    output logic                  waitrequest,
    output logic [DATA_WIDTH-1:0] readdata,
    output logic                  readdatavalid,

    // ingrid_dpram port B flat interface (the RAM is external).
    output logic                  b_en,
    output logic [ADDR_W-1:0]     b_addr,
    output logic                  b_wen,
    output logic [63:0]           b_wdata,
    output logic [7:0]            b_byte_en,
    input  logic [63:0]           b_rdata,

    // Quiescence observation: a read has been accepted but its
    // readdatavalid beat has not been delivered yet.
    output logic                  load_active
);

    // Elaboration-time parameter checks (same idiom as ingrid_dpram).
    initial begin
        if (WORDS < 2 || (WORDS & (WORDS - 1)) != 0)
            $fatal(1, "ingrid_dpram_avalon_adapter requires WORDS >= 2 and a power of two");
        if (ADDR_W != $clog2(WORDS))
            $fatal(1, "ingrid_dpram_avalon_adapter requires ADDR_W == $clog2(WORDS)");
        if (DATA_WIDTH != 32 && DATA_WIDTH != 64)
            $fatal(1, "ingrid_dpram_avalon_adapter requires DATA_WIDTH of 32 or 64");
    end

    logic accept_read;
    logic accept_write;
    logic pending_rd;

    assign waitrequest = rst || stall;
    assign accept_read = read && !waitrequest;
    assign accept_write = write && !waitrequest;

    assign b_en   = accept_read || accept_write;
    assign b_addr = address[ADDR_W+2:3];
    assign b_wen  = accept_write;

    // The RAM registers its result at acceptance. The matching valid bit
    // and half select let the master sample that result on the next edge.
    always_ff @(posedge clk) begin
        if (rst)
            pending_rd <= 1'b0;
        else
            pending_rd <= accept_read;
    end

    assign readdatavalid = !rst && pending_rd;
    assign load_active   = readdatavalid;

    if (DATA_WIDTH == 32) begin : gen_half_word
        logic rd_half;
        always_ff @(posedge clk) begin
            if (rst)
                rd_half <= 1'b0;
            else if (accept_read)
                rd_half <= address[2];
        end

        assign b_wdata   = {2{writedata}};
        assign b_byte_en = address[2] ? {byteenable, 4'b0} : {4'b0, byteenable};
        assign readdata  = rd_half ? b_rdata[63:32] : b_rdata[31:0];
    end else begin : gen_full_word
        assign b_wdata   = writedata;
        assign b_byte_en = byteenable;
        assign readdata  = b_rdata;
    end

`ifndef SYNTHESIS
    // pragma translate_off
    // Simulation-only boundary check for the unsupported input condition
    // of simultaneous read and write (the master contract requires them
    // to be mutually exclusive; the bridge never violates this).  Same
    // checked-contract idiom as the ingrid_dpram collision check: a plain
    // procedural $error so the project's Verilator flow handles it without
    // immediate-assertion compilation.
    always_ff @(posedge clk) begin
        if (!rst && read && write) begin
            $error(
                "INGRID_DPRAM_AVALON_RW: unsupported simultaneous read and write on the Avalon slave (address=0x%0h); the master contract requires read/write mutual exclusion",
                address
            );
        end
    end
    // pragma translate_on
`endif

endmodule

// Standalone adapter test top. Port A is a raw RAM port, so callers of this
// top must avoid cross-port collisions. See ingrid_shared_ram for arbitration.
module ingrid_dpram_avalon #(
    parameter int WORDS = 256,
    parameter int ADDR_W = $clog2(WORDS)
) (
    input  logic                  clk,
    input  logic                  rst,      // synchronous, active-high

    // Avalon-MM slave (32-bit, byte-addressed, single-beat, fixed
    // 1-cycle pipelined read latency).
    input  logic [ADDR_W+2:0]     address,
    input  logic                  read,
    input  logic                  write,
    input  logic [31:0]           writedata,
    input  logic [3:0]            byteenable,
    output logic                  waitrequest,
    output logic [31:0]           readdata,
    output logic                  readdatavalid,

    // RAM port A passthrough (core side of the future wrapper).
    input  logic                  a_en,
    input  logic [ADDR_W-1:0]     a_addr,
    input  logic                  a_wen,
    input  logic [63:0]           a_wdata,
    input  logic [7:0]            a_byte_en,
    output logic [63:0]           a_rdata,

    // Quiescence observation (see adapter header).
    output logic                  load_active
);

    logic              b_en;
    logic              b_wen;
    logic [ADDR_W-1:0] b_addr;
    logic [63:0]       b_wdata;
    logic [7:0]        b_byte_en;
    logic [63:0]       b_rdata;

    ingrid_dpram #(
        .WORDS   (WORDS),
        .ADDR_W  (ADDR_W)
    ) u_dpram (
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

    ingrid_dpram_avalon_adapter #(
        .WORDS  (WORDS),
        .ADDR_W (ADDR_W)
    ) u_adapter (
        .clk           (clk),
        .rst           (rst),
        .stall         (1'b0),
        .address       (address),
        .read          (read),
        .write         (write),
        .writedata     (writedata),
        .byteenable    (byteenable),
        .waitrequest   (waitrequest),
        .readdata      (readdata),
        .readdatavalid (readdatavalid),
        .b_en          (b_en),
        .b_addr        (b_addr),
        .b_wen         (b_wen),
        .b_wdata       (b_wdata),
        .b_byte_en     (b_byte_en),
        .b_rdata       (b_rdata),
        .load_active   (load_active)
    );

endmodule
