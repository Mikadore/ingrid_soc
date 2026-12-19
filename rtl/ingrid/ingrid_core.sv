// Native RV64I datapath with independently-sized instruction/address ports.
//
// Architectural state and arithmetic follow XLEN (64 by default). RISC-V
// instruction encodings remain 32 bits. The external byte-address buses use
// ADDR_WIDTH and carry the low ADDR_WIDTH bits of the architectural address.
//
// This module remains a single-cycle core and expects combinational-return
// instruction/data memory. ingrid_memory has synchronous reads, so the two
// modules cannot yet be connected as a functional system. Closing that
// latency contract is required before board integration; no cache is implied.

import ingrid_pkg::*;

module ingrid_core #(
    parameter int XLEN = 64,
    parameter int INSTR_WIDTH = 32,
    parameter int ADDR_WIDTH = 32,
    parameter logic [XLEN-1:0] RESET_ADDR = '0
) (
    input  logic                    clk,
    input  logic                    rst_n,
    output logic [XLEN-1:0]        pc,
    output logic [ADDR_WIDTH-1:0]  instr_addr,
    input  logic [INSTR_WIDTH-1:0] instr,
    output logic [ADDR_WIDTH-1:0]  mem_addr,
    output logic [XLEN-1:0]        mem_wdata,
    output mem_op_t                mem_op,
    input  logic [XLEN-1:0]        mem_rdata,
    output logic                    is_system,
    output logic                    is_ebreak
);
    logic [4:0] rs1_addr, rs2_addr, rd_addr;
    logic rf_we;
    alu_op_t alu_op;
    alu_a_sel_t alu_a_sel;
    alu_b_sel_t alu_b_sel;
    logic [XLEN-1:0] imm;
    branch_op_t branch_op;
    logic is_branch, is_jump;
    wb_src_t wb_src;

    logic [XLEN-1:0] rs1_data, rs2_data, wb_data;
    logic [XLEN-1:0] alu_a, alu_b, alu_result;
    logic branch_take;
    pc_sel_t pc_sel;
    localparam int INSTR_BYTES = INSTR_WIDTH / 8;

    assign instr_addr = pc[ADDR_WIDTH-1:0];

    ingrid_decode #(
        .XLEN(XLEN),
        .INSTR_WIDTH(INSTR_WIDTH)
    ) u_decode (
        .instr(instr),
        .rs1_addr(rs1_addr),
        .rs2_addr(rs2_addr),
        .rd_addr(rd_addr),
        .rf_we(rf_we),
        .alu_op(alu_op),
        .alu_a_sel(alu_a_sel),
        .alu_b_sel(alu_b_sel),
        .imm(imm),
        .branch_op(branch_op),
        .is_branch(is_branch),
        .is_jump(is_jump),
        .wb_src(wb_src),
        .mem_op(mem_op),
        .is_system(is_system),
        .is_ebreak(is_ebreak)
    );

    ingrid_regfile #(.XLEN(XLEN)) u_regfile (
        .clk(clk),
        .rst_n(rst_n),
        .a_addr(rs1_addr),
        .b_addr(rs2_addr),
        .a_data(rs1_data),
        .b_data(rs2_data),
        .w_addr(rd_addr),
        .w_data(wb_data),
        .w_en(rf_we)
    );

    assign alu_a = (alu_a_sel == ALU_A_PC) ? pc : rs1_data;
    assign alu_b = (alu_b_sel == ALU_B_IMM) ? imm : rs2_data;

    ingrid_alu #(.XLEN(XLEN)) u_alu (
        .op(alu_op),
        .a(alu_a),
        .b(alu_b),
        .result(alu_result),
        .a_eq_b(),
        .a_lt_b(),
        .a_ltu_b()
    );

    ingrid_branch #(.XLEN(XLEN)) u_branch (
        .rs1(rs1_data),
        .rs2(rs2_data),
        .op(branch_op),
        .taken(branch_take)
    );

    assign pc_sel = (is_jump || (is_branch && branch_take))
                  ? PC_TARGET : PC_PLUS4;

    ingrid_fetch #(
        .XLEN(XLEN),
        .INSTR_WIDTH(INSTR_WIDTH),
        .RESET_ADDR(RESET_ADDR)
    ) u_fetch (
        .clk(clk),
        .rst_n(rst_n),
        .pc_sel(pc_sel),
        .target(alu_result),
        .pc(pc)
    );

    always_comb begin
        case (wb_src)
            WB_MEM: wb_data = mem_rdata;
            WB_PC4: wb_data = pc + XLEN'(INSTR_BYTES);
            default: wb_data = alu_result;
        endcase
    end

    assign mem_addr = alu_result[ADDR_WIDTH-1:0];
    assign mem_wdata = rs2_data;
endmodule
