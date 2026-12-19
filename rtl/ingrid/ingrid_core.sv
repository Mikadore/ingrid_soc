// ingrid_core.sv -- single-cycle RV32I datapath (combinational-return memory).
// STATUS: Verilator 5.054 lint-checked; datapath unverified; not integration-ready.
//
// Provenance: old-stuff/ingrid/ingrid/ingrid_core.sv was an EMPTY module
// shell with exactly the port set this implements (instr/instr_addr +
// mem_addr/mem_w_data/mem_we/mem_byte_en/mem_r_data); the datapath logic is
// old ingrid/mdl.sv's (the only complete RV32I control+datapath in
// old-stuff), restructured into ingsoc's module style:
//   ingrid_fetch   PC register + next-PC select
//   ingrid_decode  instruction decoder
//   ingrid_regfile 32 x 32b, x0 = 0
//   ingrid_alu     ALU (also computes branch/jump/load/store targets)
//   ingrid_branch  branch condition resolution (rs1 vs rs2)
//
// Differences from the old shell contract, deliberately:
//   - `instr_addr` is named `pc` (it is the PC; AUIPC and writeback need it).
//   - The old shell exposed mem_we/mem_byte_en and expected aligned store
//     data + raw word loads (mdl.sv's contract, which left sub-word
//     handling homeless). This core instead exports `mem_op` and raw
//     address/data; the memory side does enables/alignment/extension with
//     the ingrid_pkg helper functions. One place owns sub-word handling.
//   - JAL/JALR return address is computed in the writeback mux (WB_PC4),
//     not by feeding the constant 4 through the ALU like mdl.sv did.
//
// ARCHITECTURAL CONTRACT (read before wiring): the core is a *single-cycle*
// datapath -- it assumes `instr` and `mem_rdata` are valid for the current
// `pc` / current memory access, i.e. combinational-address memories with
// same-cycle return. That matches mdl.sv's ideal-memory assumption and is
// fine against a combinational memory model in simulation, but NOT against
// the synchronous-read ingrid_memory/ingrid_dpram. Closing that gap
// (fetch/execute pipeline registers or a small cache/bridge) is the main
// open item -- see README. This module passes the recorded lint checks but
// is functionally unverified, and is not a bootable core until that latency
// gap is closed.

import ingrid_pkg::*;

module ingrid_core #(
    parameter logic [31:0] RESET_ADDR = 32'h0000_0000
) (
    input  logic        clk,
    input  logic        rst_n,

    // instruction stream
    output logic [31:0] pc,
    input  logic [31:0] instr,

    // data memory interface (raw address/data; sub-word handling is done
    // memory-side from mem_op -- see ingrid_pkg and ingrid_memory)
    output logic [31:0] mem_addr,
    output logic [31:0] mem_wdata,
    output mem_op_t     mem_op,
    input  logic [31:0] mem_rdata,

    // system flags (ECALL/EBREAK/CSR decoded but not acted on; a trap unit
    // does not exist yet -- see README)
    output logic        is_system,
    output logic        is_ebreak
);
    // ------------------------------------------------------------------
    // decode
    // ------------------------------------------------------------------
    logic [4:0]   rs1_addr, rs2_addr, rd_addr;
    logic         rf_we;
    alu_op_t      alu_op;
    alu_a_sel_t   alu_a_sel;
    alu_b_sel_t   alu_b_sel;
    logic [31:0]  imm;
    branch_op_t   branch_op;
    logic         is_branch, is_jump;
    wb_src_t      wb_src;

    ingrid_decode u_decode (
        .instr     (instr),
        .rs1_addr  (rs1_addr),
        .rs2_addr  (rs2_addr),
        .rd_addr   (rd_addr),
        .rf_we     (rf_we),
        .alu_op    (alu_op),
        .alu_a_sel (alu_a_sel),
        .alu_b_sel (alu_b_sel),
        .imm       (imm),
        .branch_op (branch_op),
        .is_branch (is_branch),
        .is_jump   (is_jump),
        .wb_src    (wb_src),
        .mem_op    (mem_op),
        .is_system (is_system),
        .is_ebreak (is_ebreak)
    );

    // ------------------------------------------------------------------
    // register file
    // ------------------------------------------------------------------
    logic [31:0] rs1_data, rs2_data, wb_data;

    ingrid_regfile u_regfile (
        .clk   (clk),
        .rst_n (rst_n),
        .a_addr(rs1_addr),
        .b_addr(rs2_addr),
        .a_data(rs1_data),
        .b_data(rs2_data),
        .w_addr(rd_addr),
        .w_data(wb_data),
        .w_en  (rf_we)
    );

    // ------------------------------------------------------------------
    // ALU -- data results AND branch/jump/load/store target computation
    // ------------------------------------------------------------------
    logic [31:0] alu_a, alu_b, alu_result;
    // compare flags exported by the ALU; unused here (branch resolution uses
    // rs1/rs2 directly, see ingrid_branch) -- spare parts for a pipeline
    logic alu_a_eq_b, alu_a_lt_b, alu_a_ltu_b;

    assign alu_a = (alu_a_sel == ALU_A_PC) ? pc : rs1_data;
    assign alu_b = (alu_b_sel == ALU_B_IMM) ? imm : rs2_data;

    ingrid_alu u_alu (
        .op     (alu_op),
        .a      (alu_a),
        .b      (alu_b),
        .result (alu_result),
        .a_eq_b (alu_a_eq_b),
        .a_lt_b (alu_a_lt_b),
        .a_ltu_b(alu_a_ltu_b)
    );

    // ------------------------------------------------------------------
    // branch resolution
    // ------------------------------------------------------------------
    logic branch_take;

    ingrid_branch u_branch (
        .rs1  (rs1_data),
        .rs2  (rs2_data),
        .op   (branch_op),
        .taken(branch_take)
    );

    // ------------------------------------------------------------------
    // PC
    // ------------------------------------------------------------------
    pc_sel_t pc_sel;

    assign pc_sel = (is_jump || (is_branch && branch_take)) ? PC_TARGET
                                                            : PC_PLUS4;

    ingrid_fetch #(
        .RESET_ADDR(RESET_ADDR)
    ) u_fetch (
        .clk   (clk),
        .rst_n (rst_n),
        .pc_sel(pc_sel),
        .target(alu_result),  // branch/jump target (LSB cleared inside)
        .pc    (pc)
    );

    // ------------------------------------------------------------------
    // writeback
    // ------------------------------------------------------------------
    always_comb begin
        case (wb_src)
            WB_MEM:   wb_data = mem_rdata;
            WB_PC4:   wb_data = pc + 32'd4;
            default:  wb_data = alu_result;  // WB_ALU
        endcase
    end

    // ------------------------------------------------------------------
    // data memory outputs
    // ------------------------------------------------------------------
    assign mem_addr  = alu_result;  // rs1 + imm for loads/stores (ALU_ADD)
    assign mem_wdata = rs2_data;

endmodule
