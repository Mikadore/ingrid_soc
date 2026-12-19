// ingrid_memory.sv -- data + instruction memory unit (1-cycle read latency).
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance: structure from old-stuff/ingsoc/src/ingrid/rtl/ingrid_memory.sv
// (address slicing, byte-enable generation, wren generation, one data port +
// one instruction port around a dual-port RAM), with the vendor `bram` IP
// replaced by the inferred ingrid_dpram, and upgraded to close the two gaps
// that old mdl.sv documented but never implemented:
//   NEW  store data alignment (store_data_align, ingrid_pkg) -- mdl.sv:
//        "Need store data alignment logic!"
//   NEW  load sign/zero extension (load_data_extend, ingrid_pkg) -- mdl.sv:
//        "Need load data extension logic!"
//   -    ingsoc's mem_ctrl_t (RDONLY/WB/WH/WW) conflated read and write;
//        replaced by mem_op_t which carries load width+signedness and store
//        width in one control.
//
// Contract (important, see README): this unit has ONE CYCLE of read latency.
// mem_rdata for a load presented in cycle N is valid in cycle N+1, already
// lane-selected and extended. The op/addr are registered alongside the RAM
// read so the extension uses the address of the access that produced the
// data. instr is the raw word read from the instruction port for `pc`.
//
// There is deliberately no glue here yet: connecting this directly to the
// single-cycle ingrid_core will NOT work functionally (the core expects
// same-cycle returns). A fetch/execute pipeline register pair or a
// combinational-memory simulation model is required -- that is the main
// open item in the README.

import ingrid_pkg::*;

module ingrid_memory #(
    parameter WORDS = 256,
    localparam ADDR_W = $clog2(WORDS)
) (
    input logic clk,

    // data port (core LSU side)
    input  mem_op_t     mem_op,
    input  logic [31:0] mem_addr,   // byte address
    input  logic [31:0] mem_wdata,  // raw rs2 data, unaligned
    output logic [31:0] mem_rdata,  // lane-selected + sign/zero-extended

    // instruction port
    input  logic [31:0] pc,         // byte address
    output logic [31:0] instr
);
    logic [ADDR_W-1:0] a_addr;
    logic [ADDR_W-1:0] b_addr;

    assign a_addr = mem_addr[ADDR_W+1:2];
    assign b_addr = pc[ADDR_W+1:2];

    // write-side: enables + lane alignment
    logic [3:0]  byte_en;
    logic [31:0] wdata_aligned;
    logic        is_store;

    assign byte_en       = byte_en_for(mem_op, mem_addr[1:0]);
    assign wdata_aligned = store_data_align(mem_op, mem_wdata, mem_addr[1:0]);
    assign is_store      = mem_op_is_store(mem_op);

    // RAM
    logic [31:0] ram_rdata;

    ingrid_dpram #(
        .WORDS(WORDS)
    ) u_ram (
        .clk(clk),
        .a_addr(a_addr),
        .a_wdata(wdata_aligned),
        .a_byte_en(byte_en),
        .a_wen(is_store),
        .a_rdata(ram_rdata),
        .b_addr(b_addr),
        .b_rdata(instr)
    );

    // read-side: register op/addr with the RAM read so the extension
    // follows the access that produced the data
    mem_op_t     mem_op_q;
    logic [31:0] mem_addr_q;

    always_ff @(posedge clk) begin
        mem_op_q   <= mem_op;
        mem_addr_q <= mem_addr;
    end

    assign mem_rdata = load_data_extend(mem_op_q, ram_rdata, mem_addr_q[1:0]);

endmodule
