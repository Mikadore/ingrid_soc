// RV64I decoder for 32-bit instruction encodings.
// Unsupported extensions and privileged operations produce a no-op plus the
// existing system flags; this module does not implement traps or CSRs.

import ingrid_pkg::*;

module ingrid_decode #(
    parameter int XLEN = 64,
    parameter int INSTR_WIDTH = 32
) (
    input  logic [INSTR_WIDTH-1:0] instr,
    output logic [4:0]             rs1_addr,
    output logic [4:0]             rs2_addr,
    output logic [4:0]             rd_addr,
    output logic                   rf_we,
    output alu_op_t                alu_op,
    output alu_a_sel_t             alu_a_sel,
    output alu_b_sel_t             alu_b_sel,
    output logic [XLEN-1:0]        imm,
    output branch_op_t             branch_op,
    output logic                   is_branch,
    output logic                   is_jump,
    output wb_src_t                wb_src,
    output mem_op_t                mem_op,
    output logic                   is_system,
    output logic                   is_ebreak
);
    logic [6:0] opcode;
    logic [2:0] funct3;
    logic [6:0] funct7;
    logic [XLEN-1:0] i_imm, s_imm, b_imm, u_imm, j_imm;

    assign opcode  = instr[6:0];
    assign funct3  = instr[14:12];
    assign funct7  = instr[31:25];
    assign rd_addr = instr[11:7];
    assign rs2_addr = instr[24:20];

    always_comb begin
        i_imm = {{(XLEN-12){instr[31]}}, instr[31:20]};
        s_imm = {{(XLEN-12){instr[31]}}, instr[31:25], instr[11:7]};
        b_imm = {{(XLEN-13){instr[31]}}, instr[31], instr[7],
                 instr[30:25], instr[11:8], 1'b0};
        // RV64I sign-extends the 32-bit U-immediate result to XLEN.
        u_imm = {{(XLEN-32){instr[31]}}, instr[31:12], 12'b0};
        j_imm = {{(XLEN-21){instr[31]}}, instr[31], instr[19:12],
                 instr[20], instr[30:21], 1'b0};
    end

    always_comb begin
        rs1_addr  = instr[19:15];
        rf_we     = 1'b0;
        alu_op    = ALU_ADD;
        alu_a_sel = ALU_A_REG;
        alu_b_sel = ALU_B_REG;
        imm       = '0;
        branch_op = BR_NE;
        is_branch = 1'b0;
        is_jump   = 1'b0;
        wb_src    = WB_ALU;
        mem_op    = MEM_NOP;
        is_system = 1'b0;
        is_ebreak = 1'b0;

        case (opcode)
            // RV64I OP: register-register integer operations.
            7'b0110011: begin
                case ({funct7, funct3})
                    {7'b0000000, 3'b000}: begin alu_op = ALU_ADD;  rf_we = 1'b1; end
                    {7'b0100000, 3'b000}: begin alu_op = ALU_SUB;  rf_we = 1'b1; end
                    {7'b0000000, 3'b001}: begin alu_op = ALU_SLL;  rf_we = 1'b1; end
                    {7'b0000000, 3'b010}: begin alu_op = ALU_SLT;  rf_we = 1'b1; end
                    {7'b0000000, 3'b011}: begin alu_op = ALU_SLTU; rf_we = 1'b1; end
                    {7'b0000000, 3'b100}: begin alu_op = ALU_XOR;  rf_we = 1'b1; end
                    {7'b0000000, 3'b101}: begin alu_op = ALU_SRL;  rf_we = 1'b1; end
                    {7'b0100000, 3'b101}: begin alu_op = ALU_SRA;  rf_we = 1'b1; end
                    {7'b0000000, 3'b110}: begin alu_op = ALU_OR;   rf_we = 1'b1; end
                    {7'b0000000, 3'b111}: begin alu_op = ALU_AND;  rf_we = 1'b1; end
                    default: ;
                endcase
            end

            // RV64I OP-IMM. Shift amounts are six bits on XLEN operations.
            7'b0010011: begin
                alu_b_sel = ALU_B_IMM;
                case (funct3)
                    3'b000: begin alu_op = ALU_ADD;  imm = i_imm; rf_we = 1'b1; end
                    3'b010: begin alu_op = ALU_SLT;  imm = i_imm; rf_we = 1'b1; end
                    3'b011: begin alu_op = ALU_SLTU; imm = i_imm; rf_we = 1'b1; end
                    3'b100: begin alu_op = ALU_XOR;  imm = i_imm; rf_we = 1'b1; end
                    3'b110: begin alu_op = ALU_OR;   imm = i_imm; rf_we = 1'b1; end
                    3'b111: begin alu_op = ALU_AND;  imm = i_imm; rf_we = 1'b1; end
                    3'b001: begin
                        if (instr[31:26] == 6'b000000) begin
                            alu_op = ALU_SLL;
                            imm = {{(XLEN-6){1'b0}}, instr[25:20]};
                            rf_we = 1'b1;
                        end
                    end
                    3'b101: begin
                        if (instr[31:26] == 6'b000000) begin
                            alu_op = ALU_SRL;
                            imm = {{(XLEN-6){1'b0}}, instr[25:20]};
                            rf_we = 1'b1;
                        end else if (instr[31:26] == 6'b010000) begin
                            alu_op = ALU_SRA;
                            imm = {{(XLEN-6){1'b0}}, instr[25:20]};
                            rf_we = 1'b1;
                        end
                    end
                    default: ;
                endcase
            end

            // RV64I word operations: result is sign-extended by the ALU.
            7'b0111011: begin
                case ({funct7, funct3})
                    {7'b0000000, 3'b000}: begin alu_op = ALU_ADDW; rf_we = 1'b1; end
                    {7'b0100000, 3'b000}: begin alu_op = ALU_SUBW; rf_we = 1'b1; end
                    {7'b0000000, 3'b001}: begin alu_op = ALU_SLLW; rf_we = 1'b1; end
                    {7'b0000000, 3'b101}: begin alu_op = ALU_SRLW; rf_we = 1'b1; end
                    {7'b0100000, 3'b101}: begin alu_op = ALU_SRAW; rf_we = 1'b1; end
                    default: ;
                endcase
            end

            7'b0011011: begin
                alu_b_sel = ALU_B_IMM;
                case (funct3)
                    3'b000: begin alu_op = ALU_ADDW; imm = i_imm; rf_we = 1'b1; end
                    3'b001: begin
                        if (funct7 == 7'b0000000) begin
                            alu_op = ALU_SLLW;
                            imm = {{(XLEN-5){1'b0}}, instr[24:20]};
                            rf_we = 1'b1;
                        end
                    end
                    3'b101: begin
                        if (funct7 == 7'b0000000) begin
                            alu_op = ALU_SRLW;
                            imm = {{(XLEN-5){1'b0}}, instr[24:20]};
                            rf_we = 1'b1;
                        end else if (funct7 == 7'b0100000) begin
                            alu_op = ALU_SRAW;
                            imm = {{(XLEN-5){1'b0}}, instr[24:20]};
                            rf_we = 1'b1;
                        end
                    end
                    default: ;
                endcase
            end

            // RV64I loads. LW sign-extends; LWU zero-extends.
            7'b0000011: begin
                alu_b_sel = ALU_B_IMM;
                imm = i_imm;
                wb_src = WB_MEM;
                case (funct3)
                    3'b000: begin mem_op = MEM_LB;  rf_we = 1'b1; end
                    3'b001: begin mem_op = MEM_LH;  rf_we = 1'b1; end
                    3'b010: begin mem_op = MEM_LW;  rf_we = 1'b1; end
                    3'b011: begin mem_op = MEM_LD;  rf_we = 1'b1; end
                    3'b100: begin mem_op = MEM_LBU; rf_we = 1'b1; end
                    3'b101: begin mem_op = MEM_LHU; rf_we = 1'b1; end
                    3'b110: begin mem_op = MEM_LWU; rf_we = 1'b1; end
                    default: ;
                endcase
            end

            // RV64I stores.
            7'b0100011: begin
                alu_b_sel = ALU_B_IMM;
                imm = s_imm;
                case (funct3)
                    3'b000: mem_op = MEM_SB;
                    3'b001: mem_op = MEM_SH;
                    3'b010: mem_op = MEM_SW;
                    3'b011: mem_op = MEM_SD;
                    default: ;
                endcase
            end

            7'b1100011: begin
                alu_a_sel = ALU_A_PC;
                alu_b_sel = ALU_B_IMM;
                imm = b_imm;
                case (funct3)
                    3'b000: begin branch_op = BR_EQ;  is_branch = 1'b1; end
                    3'b001: begin branch_op = BR_NE;  is_branch = 1'b1; end
                    3'b100: begin branch_op = BR_LT;  is_branch = 1'b1; end
                    3'b101: begin branch_op = BR_GE;  is_branch = 1'b1; end
                    3'b110: begin branch_op = BR_LTU; is_branch = 1'b1; end
                    3'b111: begin branch_op = BR_GEU; is_branch = 1'b1; end
                    default: ;
                endcase
            end

            7'b1101111: begin
                alu_a_sel = ALU_A_PC;
                alu_b_sel = ALU_B_IMM;
                imm = j_imm;
                wb_src = WB_PC4;
                rf_we = 1'b1;
                is_jump = 1'b1;
            end

            7'b1100111: begin
                if (funct3 == 3'b000) begin
                    alu_b_sel = ALU_B_IMM;
                    imm = i_imm;
                    wb_src = WB_PC4;
                    rf_we = 1'b1;
                    is_jump = 1'b1;
                end
            end

            7'b0110111: begin
                rs1_addr = 5'd0;
                alu_a_sel = ALU_A_REG;
                alu_b_sel = ALU_B_IMM;
                imm = u_imm;
                rf_we = 1'b1;
            end

            7'b0010111: begin
                alu_a_sel = ALU_A_PC;
                alu_b_sel = ALU_B_IMM;
                imm = u_imm;
                rf_we = 1'b1;
            end

            7'b0001111: ; // FENCE is a no-op while the core has no cache.

            7'b1110011: begin
                is_system = 1'b1;
                is_ebreak = (instr[31:20] == 12'h001);
            end

            default: ; // Illegal/unsupported encodings have no side effects.
        endcase
    end
endmodule
