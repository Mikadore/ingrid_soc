`default_nettype none
import ingrid_svc_pkg::ALU_OP_ADD;
import ingrid_svc_pkg::ALU_OP_ADDW;
import ingrid_svc_pkg::ALU_OP_AND;
import ingrid_svc_pkg::ALU_OP_OR;
import ingrid_svc_pkg::ALU_OP_SLL;
import ingrid_svc_pkg::ALU_OP_SLLW;
import ingrid_svc_pkg::ALU_OP_SLT;
import ingrid_svc_pkg::ALU_OP_SLTU;
import ingrid_svc_pkg::ALU_OP_SRA;
import ingrid_svc_pkg::ALU_OP_SRAW;
import ingrid_svc_pkg::ALU_OP_SRL;
import ingrid_svc_pkg::ALU_OP_SRLW;
import ingrid_svc_pkg::ALU_OP_SUB;
import ingrid_svc_pkg::ALU_OP_SUBW;
import ingrid_svc_pkg::ALU_OP_XOR;
import ingrid_svc_pkg::ASRC_PC;
import ingrid_svc_pkg::ASRC_RS1;
import ingrid_svc_pkg::BR_EQUAL;
import ingrid_svc_pkg::BR_GREATER_OR_EQUAL_SIGNED;
import ingrid_svc_pkg::BR_GREATER_OR_EQUAL_UNSIGNED;
import ingrid_svc_pkg::BR_LESS_SIGNED;
import ingrid_svc_pkg::BR_LESS_UNSIGNED;
import ingrid_svc_pkg::BR_NONE;
import ingrid_svc_pkg::BR_NOT_EQUAL;
import ingrid_svc_pkg::BSRC_IMM;
import ingrid_svc_pkg::BSRC_RS2;
import ingrid_svc_pkg::DIV_OP_DIV;
import ingrid_svc_pkg::DIV_OP_DIVU;
import ingrid_svc_pkg::DIV_OP_DIVUW;
import ingrid_svc_pkg::DIV_OP_DIVW;
import ingrid_svc_pkg::DIV_OP_NONE;
import ingrid_svc_pkg::DIV_OP_REM;
import ingrid_svc_pkg::DIV_OP_REMU;
import ingrid_svc_pkg::DIV_OP_REMUW;
import ingrid_svc_pkg::DIV_OP_REMW;
import ingrid_svc_pkg::KIND_ALU;
import ingrid_svc_pkg::KIND_BRANCH;
import ingrid_svc_pkg::KIND_DIVIDE;
import ingrid_svc_pkg::KIND_FENCE;
import ingrid_svc_pkg::KIND_ILLEGAL;
import ingrid_svc_pkg::KIND_JUMP;
import ingrid_svc_pkg::KIND_JUMP_REGISTER;
import ingrid_svc_pkg::KIND_LOAD;
import ingrid_svc_pkg::KIND_MULTIPLY;
import ingrid_svc_pkg::KIND_STORE;
import ingrid_svc_pkg::KIND_SYSTEM;
import ingrid_svc_pkg::MEM_OP_LB;
import ingrid_svc_pkg::MEM_OP_LBU;
import ingrid_svc_pkg::MEM_OP_LD;
import ingrid_svc_pkg::MEM_OP_LH;
import ingrid_svc_pkg::MEM_OP_LHU;
import ingrid_svc_pkg::MEM_OP_LW;
import ingrid_svc_pkg::MEM_OP_LWU;
import ingrid_svc_pkg::MEM_OP_NONE;
import ingrid_svc_pkg::MEM_OP_SB;
import ingrid_svc_pkg::MEM_OP_SD;
import ingrid_svc_pkg::MEM_OP_SH;
import ingrid_svc_pkg::MEM_OP_SW;
import ingrid_svc_pkg::MUL_OP_MUL;
import ingrid_svc_pkg::MUL_OP_MULH;
import ingrid_svc_pkg::MUL_OP_MULHSU;
import ingrid_svc_pkg::MUL_OP_MULHU;
import ingrid_svc_pkg::MUL_OP_MULW;
import ingrid_svc_pkg::MUL_OP_NONE;
import ingrid_svc_pkg::SYS_CSRRC;
import ingrid_svc_pkg::SYS_CSRRCI;
import ingrid_svc_pkg::SYS_CSRRS;
import ingrid_svc_pkg::SYS_CSRRSI;
import ingrid_svc_pkg::SYS_CSRRW;
import ingrid_svc_pkg::SYS_CSRRWI;
import ingrid_svc_pkg::SYS_EBREAK;
import ingrid_svc_pkg::SYS_ECALL;
import ingrid_svc_pkg::SYS_MRET;
import ingrid_svc_pkg::SYS_NONE;
import ingrid_svc_pkg::SYS_WFI;
import ingrid_svc_pkg::alu_op_e;
import ingrid_svc_pkg::branch_op_e;
import ingrid_svc_pkg::div_op_e;
import ingrid_svc_pkg::imm_b;
import ingrid_svc_pkg::imm_i;
import ingrid_svc_pkg::imm_j;
import ingrid_svc_pkg::imm_s;
import ingrid_svc_pkg::imm_u;
import ingrid_svc_pkg::kind_e;
import ingrid_svc_pkg::mem_op_e;
import ingrid_svc_pkg::mul_op_e;
import ingrid_svc_pkg::sys_op_e;
import ingrid_svc_pkg::uop_t;
import ingrid_svc_pkg::zext5;
import ingrid_svc_pkg::zext6;

// Purely combinational RV64I+RV64M+Zicsr/system/MRET/WFI decoder.
// Legality edges mirror src/decode.spade: whitelist decode by opcode/funct
// with exact SYSTEM funct3=000 encodings, FENCE funct3=0 only, OP/OP-32
// funct7=0000001 M operations, and reserved OP-32 M-space funct3 illegal.
module ingrid_svc_decode (
    input  wire logic [31:0] instr,
    output uop_t       decoded
);

    logic [6:0] opcode;
    logic [2:0] funct3;
    logic [6:0] funct7;
    logic [5:0] funct6;

    logic valid_v;
    kind_e kind_v;
    alu_op_e alu_op_v;
    mul_op_e mul_op_v;
    div_op_e div_op_v;
    mem_op_e mem_op_v;
    branch_op_e branch_op_v;
    sys_op_e sys_op_v;
    logic [63:0] imm_v;
    logic is_csr_v;

    always_comb begin
        opcode = instr[6:0];
        funct3 = instr[14:12];
        funct7 = instr[31:25];
        funct6 = instr[31:26];

        valid_v = 1'b0;
        kind_v = KIND_ILLEGAL;
        alu_op_v = ALU_OP_ADD;
        mul_op_v = MUL_OP_NONE;
        div_op_v = DIV_OP_NONE;
        mem_op_v = MEM_OP_NONE;
        branch_op_v = BR_NONE;
        sys_op_v = SYS_NONE;
        imm_v = 64'd0;

        priority case (opcode)
            7'b0110011: begin // OP (register-register, RV64I + RV64M)
                if (funct7 == 7'b0000001) begin
                    priority case (funct3)
                        3'b000: begin valid_v = 1'b1; kind_v = KIND_MULTIPLY; mul_op_v = MUL_OP_MUL; end
                        3'b001: begin valid_v = 1'b1; kind_v = KIND_MULTIPLY; mul_op_v = MUL_OP_MULH; end
                        3'b010: begin valid_v = 1'b1; kind_v = KIND_MULTIPLY; mul_op_v = MUL_OP_MULHSU; end
                        3'b011: begin valid_v = 1'b1; kind_v = KIND_MULTIPLY; mul_op_v = MUL_OP_MULHU; end
                        3'b100: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_DIV; end
                        3'b101: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_DIVU; end
                        3'b110: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_REM; end
                        3'b111: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_REMU; end
                        default: valid_v = 1'b0;
                    endcase
                end else begin
                    priority case ({funct7, funct3})
                        {7'b0000000, 3'b000}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_ADD; end
                        {7'b0100000, 3'b000}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SUB; end
                        {7'b0000000, 3'b001}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLL; end
                        {7'b0000000, 3'b010}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLT; end
                        {7'b0000000, 3'b011}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLTU; end
                        {7'b0000000, 3'b100}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_XOR; end
                        {7'b0000000, 3'b101}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRL; end
                        {7'b0100000, 3'b101}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRA; end
                        {7'b0000000, 3'b110}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_OR; end
                        {7'b0000000, 3'b111}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_AND; end
                        default: valid_v = 1'b0;
                    endcase
                end
            end

            7'b0111011: begin // OP-32 (RV64 word ops + RV64M word ops)
                if (funct7 == 7'b0000001) begin
                    priority case (funct3)
                        3'b000: begin valid_v = 1'b1; kind_v = KIND_MULTIPLY; mul_op_v = MUL_OP_MULW; end
                        3'b100: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_DIVW; end
                        3'b101: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_DIVUW; end
                        3'b110: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_REMW; end
                        3'b111: begin valid_v = 1'b1; kind_v = KIND_DIVIDE; div_op_v = DIV_OP_REMUW; end
                        default: valid_v = 1'b0;
                    endcase
                end else begin
                    priority case ({funct7, funct3})
                        {7'b0000000, 3'b000}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_ADDW; end
                        {7'b0100000, 3'b000}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SUBW; end
                        {7'b0000000, 3'b001}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLLW; end
                        {7'b0000000, 3'b101}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRLW; end
                        {7'b0100000, 3'b101}: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRAW; end
                        default: valid_v = 1'b0;
                    endcase
                end
            end

            7'b0010011: begin // OP-IMM (RV64I)
                priority case (funct3)
                    3'b000: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_ADD; imm_v = imm_i(instr[31:20]); end
                    3'b010: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLT; imm_v = imm_i(instr[31:20]); end
                    3'b011: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLTU; imm_v = imm_i(instr[31:20]); end
                    3'b100: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_XOR; imm_v = imm_i(instr[31:20]); end
                    3'b110: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_OR; imm_v = imm_i(instr[31:20]); end
                    3'b111: begin valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_AND; imm_v = imm_i(instr[31:20]); end
                    3'b001: if (funct6 == 6'b000000) begin
                        valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLL;
                        imm_v = zext6(instr[25:20]);
                    end
                    3'b101: if (funct6 == 6'b000000) begin
                        valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRL;
                        imm_v = zext6(instr[25:20]);
                    end else if (funct6 == 6'b010000) begin
                        valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRA;
                        imm_v = zext6(instr[25:20]);
                    end
                    default: valid_v = 1'b0;
                endcase
            end

            7'b0011011: begin // OP-IMM-32 (ADDIW + shifts; no SUBIW/M ops)
                // Source decoder matches (funct3=000, any funct7) as ADDIW;
                // slliw/srliw require funct7=0000000; sraiw funct7=0100000.
                // OP-IMM-32 shift immediates are the zext low 5 bits.
                if (funct3 == 3'b000) begin
                    valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_ADDW;
                    imm_v = imm_i(instr[31:20]);
                end else if (funct3 == 3'b001 && funct7 == 7'b0000000) begin
                    valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SLLW;
                    imm_v = zext5(instr[24:20]);
                end else if (funct3 == 3'b101 && funct7 == 7'b0000000) begin
                    valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRLW;
                    imm_v = zext5(instr[24:20]);
                end else if (funct3 == 3'b101 && funct7 == 7'b0100000) begin
                    valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_SRAW;
                    imm_v = zext5(instr[24:20]);
                end
            end

            7'b0000011: begin // LOAD
                priority case (funct3)
                    3'b000: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LB; end
                    3'b001: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LH; end
                    3'b010: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LW; end
                    3'b011: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LD; end
                    3'b100: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LBU; end
                    3'b101: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LHU; end
                    3'b110: begin valid_v = 1'b1; kind_v = KIND_LOAD; mem_op_v = MEM_OP_LWU; end
                    default: valid_v = 1'b0;
                endcase
                if (valid_v) begin alu_op_v = ALU_OP_ADD; imm_v = imm_i(instr[31:20]); end
            end

            7'b0100011: begin // STORE
                priority case (funct3)
                    3'b000: begin valid_v = 1'b1; kind_v = KIND_STORE; mem_op_v = MEM_OP_SB; end
                    3'b001: begin valid_v = 1'b1; kind_v = KIND_STORE; mem_op_v = MEM_OP_SH; end
                    3'b010: begin valid_v = 1'b1; kind_v = KIND_STORE; mem_op_v = MEM_OP_SW; end
                    3'b011: begin valid_v = 1'b1; kind_v = KIND_STORE; mem_op_v = MEM_OP_SD; end
                    default: valid_v = 1'b0;
                endcase
                if (valid_v) begin alu_op_v = ALU_OP_ADD; imm_v = imm_s({instr[31:25], instr[11:7]}); end
            end

            7'b1100011: begin // BRANCH
                priority case (funct3)
                    3'b000: begin valid_v = 1'b1; kind_v = KIND_BRANCH; branch_op_v = BR_EQUAL; end
                    3'b001: begin valid_v = 1'b1; kind_v = KIND_BRANCH; branch_op_v = BR_NOT_EQUAL; end
                    3'b100: begin valid_v = 1'b1; kind_v = KIND_BRANCH; branch_op_v = BR_LESS_SIGNED; end
                    3'b101: begin valid_v = 1'b1; kind_v = KIND_BRANCH; branch_op_v = BR_GREATER_OR_EQUAL_SIGNED; end
                    3'b110: begin valid_v = 1'b1; kind_v = KIND_BRANCH; branch_op_v = BR_LESS_UNSIGNED; end
                    3'b111: begin valid_v = 1'b1; kind_v = KIND_BRANCH; branch_op_v = BR_GREATER_OR_EQUAL_UNSIGNED; end
                    default: valid_v = 1'b0;
                endcase
                if (valid_v) begin alu_op_v = ALU_OP_ADD; imm_v = imm_b({instr[31], instr[7], instr[30:25], instr[11:8], 1'b0}); end
            end

            7'b1101111: begin // JAL
                valid_v = 1'b1; kind_v = KIND_JUMP; alu_op_v = ALU_OP_ADD; imm_v = imm_j({instr[31], instr[19:12], instr[20], instr[30:21], 1'b0});
            end

            7'b1100111: begin // JALR (funct3 must be 000)
                if (funct3 == 3'b000) begin
                    valid_v = 1'b1; kind_v = KIND_JUMP_REGISTER; alu_op_v = ALU_OP_ADD;
                    imm_v = imm_i(instr[31:20]);
                end
            end

            7'b0110111: begin // LUI
                valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_ADD; imm_v = imm_u(instr[31:12]);
            end

            7'b0010111: begin // AUIPC
                valid_v = 1'b1; kind_v = KIND_ALU; alu_op_v = ALU_OP_ADD; imm_v = imm_u(instr[31:12]);
            end

            7'b0001111: begin // FENCE (funct3=0 only); FENCE.I illegal
                if (funct3 == 3'b000) begin
                    valid_v = 1'b1; kind_v = KIND_FENCE; alu_op_v = ALU_OP_ADD;
                end
            end

            7'b1110011: begin // SYSTEM
                if (funct3 == 3'b000) begin
                    priority case (instr)
                        32'h00000073: begin valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_ECALL; end
                        32'h00100073: begin valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_EBREAK; end
                        32'h30200073: begin valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_MRET; end
                        32'h10500073: begin valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_WFI; end
                        default: valid_v = 1'b0;
                    endcase
                end else if (funct3 == 3'b001) begin
                    valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_CSRRW;
                end else if (funct3 == 3'b010) begin
                    valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_CSRRS;
                end else if (funct3 == 3'b011) begin
                    valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_CSRRC;
                end else if (funct3 == 3'b101) begin
                    valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_CSRRWI;
                end else if (funct3 == 3'b110) begin
                    valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_CSRRSI;
                end else if (funct3 == 3'b111) begin
                    valid_v = 1'b1; kind_v = KIND_SYSTEM; sys_op_v = SYS_CSRRCI;
                end else begin
                    valid_v = 1'b0; // funct3=100 reserved
                end
                if (valid_v) alu_op_v = ALU_OP_ADD;
            end

            default: valid_v = 1'b0;
        endcase

        // CSR immediate forms carry zimm zero-extended in `immediate`.
        is_csr_v = (opcode == 7'b1110011) && (funct3 != 3'b000) && (funct3 != 3'b100);
        if (valid_v && is_csr_v && (funct3 >= 3'b101)) begin
            imm_v = zext5(instr[19:15]);
        end

        decoded.illegal = !valid_v;
        decoded.kind = valid_v ? kind_v : KIND_ILLEGAL;
        decoded.alu_op = alu_op_v;
        decoded.mul_op = valid_v ? mul_op_v : MUL_OP_NONE;
        decoded.div_op = valid_v ? div_op_v : DIV_OP_NONE;
        decoded.mem_op = valid_v ? mem_op_v : MEM_OP_NONE;
        decoded.branch_op = valid_v ? branch_op_v : BR_NONE;
        decoded.sys_op = valid_v ? sys_op_v : SYS_NONE;
        decoded.immediate = valid_v ? imm_v : 64'd0;
        decoded.csr_address = (valid_v && is_csr_v) ? instr[31:20] : 12'd0;

        decoded.alu_a = (valid_v && (opcode == 7'b0010111 || opcode == 7'b1100011
                                  || opcode == 7'b1101111)) ? ASRC_PC : ASRC_RS1;
        decoded.alu_b = (valid_v && (opcode == 7'b0010011 || opcode == 7'b0011011
                                  || opcode == 7'b0000011 || opcode == 7'b0100011
                                  || opcode == 7'b1100011 || opcode == 7'b1101111
                                  || opcode == 7'b1100111 || opcode == 7'b0110111
                                  || opcode == 7'b0010111)) ? BSRC_IMM : BSRC_RS2;

        decoded.uses_rs1 = valid_v && (opcode == 7'b0110011 || opcode == 7'b0111011
                               || opcode == 7'b0010011 || opcode == 7'b0011011
                               || opcode == 7'b0000011 || opcode == 7'b0100011
                               || opcode == 7'b1100011 || opcode == 7'b1100111
                               || (opcode == 7'b1110011 && is_csr_v && funct3 <= 3'b011));
        decoded.uses_rs2 = valid_v && (opcode == 7'b0110011 || opcode == 7'b0111011
                               || opcode == 7'b0100011 || opcode == 7'b1100011);
        decoded.writes_rd = valid_v && (opcode == 7'b0110011 || opcode == 7'b0111011
                               || opcode == 7'b0010011 || opcode == 7'b0011011
                               || opcode == 7'b0000011 || opcode == 7'b1101111
                               || opcode == 7'b1100111 || opcode == 7'b0110111
                               || opcode == 7'b0010111
                               || (opcode == 7'b1110011 && is_csr_v));

        // LUI's unused rs1 field is zeroed; CSR immediate forms carry zimm in
        // rs1 port; otherwise raw encoded fields pass through.
        decoded.rs1 = (valid_v && opcode == 7'b0110111) ? 5'd0 : instr[19:15];
        decoded.rs2 = instr[24:20];
        decoded.rd = instr[11:7];
    end
endmodule

`default_nettype wire
