// ingrid_decode.sv -- RV32I instruction decoder (pure combinational).
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance -- assembled from two old iterations:
//   - Structure (field slicing, per-format immediate signals, per-opcode
//     case blocks): old-stuff/ingrid-new/src/rtl/pipeline/riscv_decode.sv.
//     That file never compiled (3 syntax errors: `SUBW,;`, `ADD,;`,
//     `endmodul,e`) and only covered ~40% of RV32I (no branches, loads or
//     stores). Its immediate formulas and OP/OP-IMM/LUI/AUIPC/JAL/JALR
//     cases are correct and were kept (RV32 flavors).
//   - Control semantics (what each opcode must do): old ingrid/mdl.sv, the
//     only complete RV32I control unit in old-stuff. Branch/LOAD/STORE/PC
//     select/writeback selection logic comes from there.
//   - Hardening done here (new, neither old file had it):
//       * illegal encodings decode to a clean NOP instead of half-decoded
//         garbage (e.g. M-extension 0000001 funct7 would have decoded as
//         ADD/SUB under mdl.sv's {funct7[5],funct3} scheme -- now checked
//         against the full funct7).
//       * JALR with funct3 != 0, LOAD/STORE with illegal funct3,
//         branches with funct3 010/011: all NOP.
//       * FENCE decodes as an explicit NOP; SYSTEM (ECALL/EBREAK/CSR) is
//         flagged on is_system/is_ebreak but has no behavior (no trap/CSR
//         unit exists -- see README caveats).
//
// Output contract: every output is assigned a "legal NOP" default at the top
// of the always_comb, each opcode block then only sets what differs. rf_we /
// mem_op / is_branch / is_jump are only asserted for fully legal encodings.

import ingrid_pkg::*;

module ingrid_decode (
    input  logic [31:0] instr,

    // register file
    output logic [4:0]  rs1_addr,
    output logic [4:0]  rs2_addr,
    output logic [4:0]  rd_addr,
    output logic        rf_we,

    // ALU (op + operand muxes)
    output alu_op_t     alu_op,
    output alu_a_sel_t  alu_a_sel,
    output alu_b_sel_t  alu_b_sel,

    // immediate, already selected for this opcode
    output logic [31:0] imm,

    // branch / jump
    output branch_op_t  branch_op,
    output logic        is_branch,
    output logic        is_jump,

    // writeback
    output wb_src_t     wb_src,

    // data memory (sub-word handling done memory-side)
    output mem_op_t     mem_op,

    // system flags (no trap unit yet; see README)
    output logic        is_system,
    output logic        is_ebreak
);
    // ------------------------------------------------------------------
    // instruction fields
    // ------------------------------------------------------------------
    logic [6:0] opcode;
    logic [2:0] funct3;
    logic [6:0] funct7;

    assign opcode   = instr[6:0];
    assign funct3   = instr[14:12];
    assign funct7   = instr[31:25];
    assign rd_addr  = instr[11:7];
    assign rs2_addr = instr[24:20];
    // rs1_addr is driven in the always_comb below (LUI overrides it to x0)

    // ------------------------------------------------------------------
    // immediates, all five RV32I formats (formulas identical in mdl.sv and
    // ingrid-new; kept from there)
    // ------------------------------------------------------------------
    logic [31:0] i_imm, s_imm, b_imm, u_imm, j_imm;

    always_comb begin
        i_imm = {{20{instr[31]}}, instr[31:20]};
        s_imm = {{20{instr[31]}}, instr[31:25], instr[11:7]};
        b_imm = {{19{instr[31]}}, instr[31], instr[7], instr[30:25], instr[11:8], 1'b0};
        u_imm = {instr[31:12], 12'b0};
        j_imm = {{11{instr[31]}}, instr[31], instr[19:12], instr[20], instr[30:21], 1'b0};
    end

    // ------------------------------------------------------------------
    // main decode
    // ------------------------------------------------------------------
    always_comb begin
        // legal NOP defaults
        rs1_addr  = instr[19:15];
        rf_we     = 1'b0;
        alu_op    = ALU_ADD;
        alu_a_sel = ALU_A_REG;
        alu_b_sel = ALU_B_REG;
        imm       = 32'b0;
        branch_op = BR_NE;
        is_branch = 1'b0;
        is_jump   = 1'b0;
        wb_src    = WB_ALU;
        mem_op    = MEM_NOP;
        is_system = 1'b0;
        is_ebreak = 1'b0;

        case (opcode)
            // ---------------------------------------------------------
            // OP: register-register ALU
            // ---------------------------------------------------------
            7'b0110011: begin
                alu_a_sel = ALU_A_REG;
                alu_b_sel = ALU_B_REG;
                wb_src    = WB_ALU;
                case (funct7)
                    // only 0000000 / 0100000 are base RV32I; anything else
                    // (e.g. M-extension 0000001) stays a NOP
                    7'b0000000, 7'b0100000: begin
                        case ({funct7[5], funct3})
                            4'b0000: begin alu_op = ALU_ADD;  rf_we = 1'b1; end
                            4'b1000: begin alu_op = ALU_SUB;  rf_we = 1'b1; end
                            4'b0001: begin alu_op = ALU_SLL;  rf_we = 1'b1; end
                            4'b0010: begin alu_op = ALU_SLT;  rf_we = 1'b1; end
                            4'b0011: begin alu_op = ALU_SLTU; rf_we = 1'b1; end
                            4'b0100: begin alu_op = ALU_XOR;  rf_we = 1'b1; end
                            4'b0101: begin alu_op = ALU_SRL;  rf_we = 1'b1; end
                            4'b1101: begin alu_op = ALU_SRA;  rf_we = 1'b1; end
                            4'b0110: begin alu_op = ALU_OR;   rf_we = 1'b1; end
                            4'b0111: begin alu_op = ALU_AND;  rf_we = 1'b1; end
                            default: ;  // e.g. funct7=0100000 with SLL's funct3
                        endcase
                    end
                    default: ;
                endcase
            end

            // ---------------------------------------------------------
            // OP-IMM: register-immediate ALU
            // ---------------------------------------------------------
            7'b0010011: begin
                alu_a_sel = ALU_A_REG;
                alu_b_sel = ALU_B_IMM;
                wb_src    = WB_ALU;
                case (funct3)
                    3'b000: begin alu_op = ALU_ADD;  imm = i_imm; rf_we = 1'b1; end
                    3'b010: begin alu_op = ALU_SLT;  imm = i_imm; rf_we = 1'b1; end
                    3'b011: begin alu_op = ALU_SLTU; imm = i_imm; rf_we = 1'b1; end
                    3'b100: begin alu_op = ALU_XOR;  imm = i_imm; rf_we = 1'b1; end
                    3'b110: begin alu_op = ALU_OR;   imm = i_imm; rf_we = 1'b1; end
                    3'b111: begin alu_op = ALU_AND;  imm = i_imm; rf_we = 1'b1; end
                    3'b001: begin  // SLLI: RV32 shamt, funct7 must be 0
                        if (funct7 == 7'b0000000) begin
                            alu_op = ALU_SLL;
                            imm    = i_imm;  // ALU takes shamt from b[4:0]
                            rf_we  = 1'b1;
                        end
                    end
                    3'b101: begin  // SRLI / SRAI
                        if (funct7 == 7'b0000000) begin
                            alu_op = ALU_SRL;
                            imm    = i_imm;
                            rf_we  = 1'b1;
                        end else if (funct7 == 7'b0100000) begin
                            alu_op = ALU_SRA;
                            imm    = i_imm;
                            rf_we  = 1'b1;
                        end
                    end
                endcase
            end

            // ---------------------------------------------------------
            // LOAD: addr = rs1 + i_imm, result = extended memory data
            // ---------------------------------------------------------
            7'b0000011: begin
                alu_a_sel = ALU_A_REG;
                alu_b_sel = ALU_B_IMM;
                alu_op    = ALU_ADD;
                imm       = i_imm;
                wb_src    = WB_MEM;
                case (funct3)
                    3'b000: begin mem_op = MEM_LB;  rf_we = 1'b1; end
                    3'b001: begin mem_op = MEM_LH;  rf_we = 1'b1; end
                    3'b010: begin mem_op = MEM_LW;  rf_we = 1'b1; end
                    3'b100: begin mem_op = MEM_LBU; rf_we = 1'b1; end
                    3'b101: begin mem_op = MEM_LHU; rf_we = 1'b1; end
                    default: ;  // 011/110/111 illegal
                endcase
            end

            // ---------------------------------------------------------
            // STORE: addr = rs1 + s_imm, data = rs2
            // ---------------------------------------------------------
            7'b0100011: begin
                alu_a_sel = ALU_A_REG;
                alu_b_sel = ALU_B_IMM;
                alu_op    = ALU_ADD;
                imm       = s_imm;
                case (funct3)
                    3'b000: mem_op = MEM_SB;
                    3'b001: mem_op = MEM_SH;
                    3'b010: mem_op = MEM_SW;
                    default: ;
                endcase
            end

            // ---------------------------------------------------------
            // BRANCH: ALU computes pc + b_imm as target; the branch unit
            // compares rs1/rs2 (see ingrid_branch)
            // ---------------------------------------------------------
            7'b1100011: begin
                alu_a_sel = ALU_A_PC;
                alu_b_sel = ALU_B_IMM;
                alu_op    = ALU_ADD;
                imm       = b_imm;
                case (funct3)
                    3'b000: begin branch_op = BR_EQ;  is_branch = 1'b1; end
                    3'b001: begin branch_op = BR_NE;  is_branch = 1'b1; end
                    3'b100: begin branch_op = BR_LT;  is_branch = 1'b1; end
                    3'b101: begin branch_op = BR_GE;  is_branch = 1'b1; end
                    3'b110: begin branch_op = BR_LTU; is_branch = 1'b1; end
                    3'b111: begin branch_op = BR_GEU; is_branch = 1'b1; end
                    default: ;  // 010/011 illegal
                endcase
            end

            // ---------------------------------------------------------
            // JAL: target = pc + j_imm, rd = pc + 4
            // ---------------------------------------------------------
            7'b1101111: begin
                alu_a_sel = ALU_A_PC;
                alu_b_sel = ALU_B_IMM;
                alu_op    = ALU_ADD;
                imm       = j_imm;
                wb_src    = WB_PC4;
                rf_we     = 1'b1;
                is_jump   = 1'b1;
            end

            // ---------------------------------------------------------
            // JALR: target = (rs1 + i_imm) & ~1 (LSB cleared in fetch),
            // rd = pc + 4
            // ---------------------------------------------------------
            7'b1100111: begin
                if (funct3 == 3'b000) begin
                    alu_a_sel = ALU_A_REG;
                    alu_b_sel = ALU_B_IMM;
                    alu_op    = ALU_ADD;
                    imm       = i_imm;
                    wb_src    = WB_PC4;
                    rf_we     = 1'b1;
                    is_jump   = 1'b1;
                end
            end

            // ---------------------------------------------------------
            // LUI: rd = u_imm (computed as x0 + u_imm)
            // ---------------------------------------------------------
            7'b0110111: begin
                rs1_addr  = 5'd0;   // rs1 field overlaps the immediate; force x0
                alu_a_sel = ALU_A_REG;
                alu_b_sel = ALU_B_IMM;
                alu_op    = ALU_ADD;
                imm       = u_imm;
                wb_src    = WB_ALU;
                rf_we     = 1'b1;
            end

            // ---------------------------------------------------------
            // AUIPC: rd = pc + u_imm
            // ---------------------------------------------------------
            7'b0010111: begin
                alu_a_sel = ALU_A_PC;
                alu_b_sel = ALU_B_IMM;
                alu_op    = ALU_ADD;
                imm       = u_imm;
                wb_src    = WB_ALU;
                rf_we     = 1'b1;
            end

            // ---------------------------------------------------------
            // FENCE / FENCE.I: no-op (single core, no caches; MMIO ordering
            // caveat in README)
            // ---------------------------------------------------------
            7'b0001111: ;

            // ---------------------------------------------------------
            // SYSTEM: ECALL / EBREAK / CSR ops -- flagged only, no behavior
            // (no trap or CSR unit exists; see README)
            // ---------------------------------------------------------
            7'b1110011: begin
                is_system = 1'b1;
                if (instr == 32'h0010_0073) begin
                    is_ebreak = 1'b1;
                end
            end

            default: ;  // unknown opcode: legal NOP
        endcase
    end

endmodule
