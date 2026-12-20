// Portable RV64 data/instruction RAM wrapper with synchronous reads.
//
// The RAM datapath follows XLEN; instruction encoding remains INSTR_WIDTH
// bits and external byte addresses remain ADDR_WIDTH bits. For RV64, each
// RAM word contains two adjacent 32-bit instructions.

import ingrid_pkg::*;

module ingrid_memory #(
    parameter int XLEN = 64,
    parameter int INSTR_WIDTH = 32,
    parameter int ADDR_WIDTH = 32,
    parameter int WORDS = 256,
    localparam int LANES = XLEN / 8,
    localparam int BYTE_OFFSET_WIDTH = $clog2(LANES),
    localparam int RAM_ADDR_WIDTH = $clog2(WORDS)
) (
    input  logic                    clk,
    input  mem_op_t                 mem_op,
    input  logic [ADDR_WIDTH-1:0]  mem_addr,
    input  logic [XLEN-1:0]        mem_wdata,
    output logic [XLEN-1:0]        mem_rdata,
    input  logic [ADDR_WIDTH-1:0]  instr_addr,
    output logic [INSTR_WIDTH-1:0] instr
);
    logic [RAM_ADDR_WIDTH-1:0] a_addr;
    logic [RAM_ADDR_WIDTH-1:0] b_addr;
    logic [LANES-1:0] byte_en;
    logic [XLEN-1:0] wdata_aligned;
    logic [XLEN-1:0] ram_rdata;
    logic is_store;
    mem_op_t mem_op_q;
    logic [BYTE_OFFSET_WIDTH-1:0] mem_offset_q;

    assign a_addr = mem_addr[BYTE_OFFSET_WIDTH +: RAM_ADDR_WIDTH];
    assign b_addr = instr_addr[BYTE_OFFSET_WIDTH +: RAM_ADDR_WIDTH];

    function automatic logic [LANES-1:0] byte_en_for(
        input mem_op_t op,
        input logic [BYTE_OFFSET_WIDTH-1:0] offset
    );
        int access_bytes;
        int offset_int;
        begin
            offset_int = int'(offset);
            case (op)
                MEM_SB, MEM_LB, MEM_LBU: access_bytes = 1;
                MEM_SH, MEM_LH, MEM_LHU: access_bytes = 2;
                MEM_SW, MEM_LW, MEM_LWU: access_bytes = 4;
                MEM_SD, MEM_LD: access_bytes = 8;
                default: access_bytes = 0;
            endcase
            for (int lane = 0; lane < LANES; lane++) begin
                byte_en_for[lane] = (lane >= offset_int) &&
                                    (lane < (offset_int + access_bytes));
            end
        end
    endfunction

    function automatic logic [XLEN-1:0] store_data_align(
        input logic [XLEN-1:0] data,
        input logic [BYTE_OFFSET_WIDTH-1:0] offset
    );
        store_data_align = data << (offset * 8);
    endfunction

    function automatic logic [XLEN-1:0] load_data_extend(
        input mem_op_t op,
        input logic [XLEN-1:0] data,
        input logic [BYTE_OFFSET_WIDTH-1:0] offset
    );
        logic [XLEN-1:0] shifted;
        begin
            shifted = data >> (offset * 8);
            case (op)
                MEM_LB:  load_data_extend = {{(XLEN-8){shifted[7]}}, shifted[7:0]};
                MEM_LBU: load_data_extend = {{(XLEN-8){1'b0}}, shifted[7:0]};
                MEM_LH:  load_data_extend = {{(XLEN-16){shifted[15]}}, shifted[15:0]};
                MEM_LHU: load_data_extend = {{(XLEN-16){1'b0}}, shifted[15:0]};
                MEM_LW:  load_data_extend = {{(XLEN-32){shifted[31]}}, shifted[31:0]};
                MEM_LWU: load_data_extend = {{(XLEN-32){1'b0}}, shifted[31:0]};
                MEM_LD:  load_data_extend = shifted;
                default: load_data_extend = '0;
            endcase
        end
    endfunction

    function automatic logic mem_op_is_store(input mem_op_t op);
        mem_op_is_store = (op == MEM_SB) || (op == MEM_SH) ||
                          (op == MEM_SW) || (op == MEM_SD);
    endfunction

    assign byte_en = byte_en_for(mem_op, mem_addr[BYTE_OFFSET_WIDTH-1:0]);
    assign wdata_aligned = store_data_align(mem_wdata, mem_addr[BYTE_OFFSET_WIDTH-1:0]);
    assign is_store = mem_op_is_store(mem_op);

    // Port A is the data port: enabled whenever the core presents a data
    // operation (MEM_NOP is the idle case), so reads are only re-sampled on
    // real accesses and hold otherwise; a store commit follows the existing
    // single-cycle store convention.  Port B is the instruction port,
    // enabled every cycle for the continuous fetch stream; its write
    // inputs are tied off with named connections (instruction memory is
    // read-only through this wrapper).
    logic [XLEN-1:0] ram_instr_data;
    ingrid_dpram #(
        .WORDS(WORDS),
        .DATA_WIDTH(XLEN),
        .BYTE_LANES(LANES)
    ) u_ram (
        .clk      (clk),
        .a_en     (mem_op != MEM_NOP),
        .a_addr   (a_addr),
        .a_wdata  (wdata_aligned),
        .a_byte_en(byte_en),
        .a_wen    (is_store),
        .a_rdata  (ram_rdata),
        .b_en     (1'b1),
        .b_addr   (b_addr),
        .b_wdata  ('0),
        .b_byte_en('0),
        .b_wen    (1'b0),
        .b_rdata  (ram_instr_data)
    );

    always_ff @(posedge clk) begin
        mem_op_q <= mem_op;
        mem_offset_q <= mem_addr[BYTE_OFFSET_WIDTH-1:0];
    end

    assign mem_rdata = load_data_extend(mem_op_q, ram_rdata, mem_offset_q);

    generate
        if (XLEN >= 64) begin : gen_rv64_fetch
            assign instr = instr_addr[2] ? ram_instr_data[63:32]
                                         : ram_instr_data[31:0];
        end else begin : gen_rv32_fetch
            assign instr = ram_instr_data[INSTR_WIDTH-1:0];
        end
    endgenerate
endmodule
