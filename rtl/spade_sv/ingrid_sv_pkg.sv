// Hand-written SystemVerilog twin of the Swim/Spade core workspace.
//
// This package mirrors `src/common.spade` (the control enums) and
// `src/decode.spade` (the `DecodedInstruction::decode` function) of the
// Spade implementation. It is a faithful translation, not a redesign: the
// enum encodings are the declaration-order variant indices the Spade
// compiler emits on its ports (documented in sim/ref/reference.py and
// asserted by the Spade benches), and the decoder reproduces every branch
// of the Spade match statements, including the neutral/default values for
// unsupported encodings.
//
// dead variant of the Spade enum that the decoder never produces; kept for
// identical port encodings. The unused-bit warnings from Verilator -Wall
// (the passthrough fields of the packed struct and the immediate helpers'
// unused input bits) are expected for a literal translation and are waived
// here.
/* verilator lint_off UNUSEDSIGNAL */
/* verilator lint_off UNUSEDPARAM */
package ingrid_sv_pkg;

// --- src/common.spade: AluOp -------------------------------------------------
localparam logic [3:0] ALU_OP_ADD    = 4'd0;
localparam logic [3:0] ALU_OP_SUB    = 4'd1;
localparam logic [3:0] ALU_OP_SLL    = 4'd2;
localparam logic [3:0] ALU_OP_SLT    = 4'd3;
localparam logic [3:0] ALU_OP_SLTU   = 4'd4;
localparam logic [3:0] ALU_OP_XOR    = 4'd5;
localparam logic [3:0] ALU_OP_SRL    = 4'd6;
localparam logic [3:0] ALU_OP_SRA    = 4'd7;
localparam logic [3:0] ALU_OP_OR     = 4'd8;
localparam logic [3:0] ALU_OP_AND    = 4'd9;
localparam logic [3:0] ALU_OP_ADDW   = 4'd10;
localparam logic [3:0] ALU_OP_SUBW   = 4'd11;
localparam logic [3:0] ALU_OP_SLLW   = 4'd12;
localparam logic [3:0] ALU_OP_SRLW   = 4'd13;
localparam logic [3:0] ALU_OP_SRAW   = 4'd14;

// --- src/common.spade: AluASource / AluBSource -------------------------------
localparam logic ALU_A_RS1 = 1'b0;
localparam logic ALU_A_PC  = 1'b1;
localparam logic ALU_B_RS2 = 1'b0;
localparam logic ALU_B_IMM = 1'b1;

// --- src/common.spade: MemoryOp ---------------------------------------------
localparam logic [3:0] MOP_NONE = 4'd0;
localparam logic [3:0] MOP_LB   = 4'd1;
localparam logic [3:0] MOP_LBU  = 4'd2;
localparam logic [3:0] MOP_LH   = 4'd3;
localparam logic [3:0] MOP_LHU  = 4'd4;
localparam logic [3:0] MOP_LW   = 4'd5;
localparam logic [3:0] MOP_LWU  = 4'd6;
localparam logic [3:0] MOP_LD   = 4'd7;
localparam logic [3:0] MOP_SB   = 4'd8;
localparam logic [3:0] MOP_SH   = 4'd9;
localparam logic [3:0] MOP_SW   = 4'd10;
localparam logic [3:0] MOP_SD   = 4'd11;

// --- src/common.spade: BranchOp ---------------------------------------------
localparam logic [2:0] BOP_NONE                    = 3'd0;
localparam logic [2:0] BOP_EQUAL                   = 3'd1;
localparam logic [2:0] BOP_NOT_EQUAL               = 3'd2;
localparam logic [2:0] BOP_LESS_THAN_SIGNED        = 3'd3;
localparam logic [2:0] BOP_GREATER_OR_EQUAL_SIGNED = 3'd4;
localparam logic [2:0] BOP_LESS_THAN_UNSIGNED      = 3'd5;
localparam logic [2:0] BOP_GREATER_OR_EQUAL_UNSIGNED = 3'd6;

// --- src/common.spade: SystemOp ---------------------------------------------
localparam logic [3:0] SOP_NONE                    = 4'd0;
localparam logic [3:0] SOP_ECALL                   = 4'd1;
localparam logic [3:0] SOP_EBREAK                  = 4'd2;
localparam logic [3:0] SOP_MRET                    = 4'd3;
localparam logic [3:0] SOP_CSR_READ_WRITE          = 4'd4;
localparam logic [3:0] SOP_CSR_READ_SET            = 4'd5;
localparam logic [3:0] SOP_CSR_READ_CLEAR          = 4'd6;
localparam logic [3:0] SOP_CSR_READ_WRITE_IMM      = 4'd7;
localparam logic [3:0] SOP_CSR_READ_SET_IMM        = 4'd8;
localparam logic [3:0] SOP_CSR_READ_CLEAR_IMM      = 4'd9;

// --- src/common.spade: HaltReason -------------------------------------------
localparam logic [2:0] HR_NONE                = 3'd0;
localparam logic [2:0] HR_ILLEGAL_INSTRUCTION = 3'd1;
localparam logic [2:0] HR_ECALL               = 3'd2;
localparam logic [2:0] HR_EBREAK              = 3'd3;
localparam logic [2:0] HR_TARGET_FAULT        = 3'd4;
localparam logic [2:0] HR_NEXT_PC_FAULT       = 3'd5;
localparam logic [2:0] HR_ADDRESS_FAULT       = 3'd6;
localparam logic [2:0] HR_FETCH_FAULT         = 3'd7;

// --- src/decode.spade: InstructionKind --------------------------------------
// Variant 0 is the dead "InstructionKind" variant of the Spade enum.
localparam logic [3:0] KIND_DEAD     = 4'd0;
localparam logic [3:0] KIND_ILLEGAL  = 4'd1;
localparam logic [3:0] KIND_ALU      = 4'd2;
localparam logic [3:0] KIND_LOAD     = 4'd3;
localparam logic [3:0] KIND_STORE    = 4'd4;
localparam logic [3:0] KIND_BRANCH   = 4'd5;
localparam logic [3:0] KIND_JUMP     = 4'd6;
localparam logic [3:0] KIND_JUMP_REG = 4'd7;
localparam logic [3:0] KIND_FENCE    = 4'd8;
localparam logic [3:0] KIND_SYSTEM   = 4'd9;

// --- src/decode.spade: DecodedInstruction (field order = struct order) -------
typedef struct packed {
    logic [3:0]  kind;
    logic [4:0]  rs1;
    logic [4:0]  rs2;
    logic [4:0]  rd;
    logic        uses_rs1;
    logic        uses_rs2;
    logic        writes_rd;
    logic [63:0] immediate;
    logic [3:0]  alu_op;
    logic        alu_a;
    logic        alu_b;
    logic [3:0]  memory_op;
    logic [2:0]  branch_op;
    logic [3:0]  system_op;
    logic [11:0] csr_address;
} sv_decoded_t;

// --- src/decode.spade: RawInstruction helpers --------------------------------
function automatic logic [63:0] sv_i_imm(input logic [31:0] raw);
    logic [11:0] imm;
    imm = raw[31:20];
    return {{52{imm[11]}}, imm};
endfunction

function automatic logic [63:0] sv_s_imm(input logic [31:0] raw);
    logic [11:0] imm;
    imm = {raw[31:25], raw[11:7]};
    return {{52{imm[11]}}, imm};
endfunction

function automatic logic [63:0] sv_b_imm(input logic [31:0] raw);
    logic [12:0] imm;
    imm = {raw[31], raw[7], raw[30:25], raw[11:8], 1'b0};
    return {{51{imm[12]}}, imm};
endfunction

function automatic logic [63:0] sv_u_imm(input logic [31:0] raw);
    logic [31:0] imm;
    imm = {raw[31:12], 12'b0};
    return {{32{imm[31]}}, imm};
endfunction

function automatic logic [63:0] sv_j_imm(input logic [31:0] raw);
    logic [20:0] imm;
    imm = {raw[31], raw[19:12], raw[20], raw[30:21], 1'b0};
    return {{43{imm[20]}}, imm};
endfunction

// --- src/decode.spade: DecodedInstruction::decode ----------------------------
// One branch per Spade match arm, same priority, same neutral values for
// unsupported/reserved encodings (AluOp::ADD / MemoryOp::None / BranchOp::None
// / SystemOp::None on the Illegal kind, immediate 0).
function automatic sv_decoded_t sv_decode(input logic [31:0] raw);
    sv_decoded_t d;
    logic [6:0]  opcode;
    logic [2:0]  funct3;
    logic [6:0]  funct7;
    logic [5:0]  funct6;
    logic [3:0]  kind;
    logic [3:0]  alu_op;
    logic [3:0]  memory_op;
    logic [2:0]  branch_op;
    logic [3:0]  system_op;
    logic        valid;
    logic        is_csr;
    logic        csr_immediate;

    opcode  = raw[6:0];
    funct3  = raw[14:12];
    funct7  = raw[31:25];
    funct6  = raw[31:26];

    // Defaults per the Illegal arm of every Spade match.
    kind      = KIND_ILLEGAL;
    alu_op    = ALU_OP_ADD;
    memory_op = MOP_NONE;
    branch_op = BOP_NONE;
    system_op = SOP_NONE;

    case (opcode)
        7'b0110011: begin  // OP
            case ({funct7, funct3})
                {7'b0000000, 3'b000}: begin kind = KIND_ALU; alu_op = ALU_OP_ADD;  end
                {7'b0100000, 3'b000}: begin kind = KIND_ALU; alu_op = ALU_OP_SUB;  end
                {7'b0000000, 3'b001}: begin kind = KIND_ALU; alu_op = ALU_OP_SLL;  end
                {7'b0000000, 3'b010}: begin kind = KIND_ALU; alu_op = ALU_OP_SLT;  end
                {7'b0000000, 3'b011}: begin kind = KIND_ALU; alu_op = ALU_OP_SLTU; end
                {7'b0000000, 3'b100}: begin kind = KIND_ALU; alu_op = ALU_OP_XOR;  end
                {7'b0000000, 3'b101}: begin kind = KIND_ALU; alu_op = ALU_OP_SRL;  end
                {7'b0100000, 3'b101}: begin kind = KIND_ALU; alu_op = ALU_OP_SRA;  end
                {7'b0000000, 3'b110}: begin kind = KIND_ALU; alu_op = ALU_OP_OR;   end
                {7'b0000000, 3'b111}: begin kind = KIND_ALU; alu_op = ALU_OP_AND;  end
                default: begin /* Illegal (defaults above) */ end
            endcase
        end
        7'b0111011: begin  // OP-32
            case ({funct7, funct3})
                {7'b0000000, 3'b000}: begin kind = KIND_ALU; alu_op = ALU_OP_ADDW; end
                {7'b0100000, 3'b000}: begin kind = KIND_ALU; alu_op = ALU_OP_SUBW; end
                {7'b0000000, 3'b001}: begin kind = KIND_ALU; alu_op = ALU_OP_SLLW; end
                {7'b0000000, 3'b101}: begin kind = KIND_ALU; alu_op = ALU_OP_SRLW; end
                {7'b0100000, 3'b101}: begin kind = KIND_ALU; alu_op = ALU_OP_SRAW; end
                default: begin /* Illegal */ end
            endcase
        end
        7'b0010011: begin  // OP-IMM (Spade matches on (funct3, funct6))
            if      (funct3 == 3'b000) begin kind = KIND_ALU; alu_op = ALU_OP_ADD;  end
            else if (funct3 == 3'b010) begin kind = KIND_ALU; alu_op = ALU_OP_SLT;  end
            else if (funct3 == 3'b011) begin kind = KIND_ALU; alu_op = ALU_OP_SLTU; end
            else if (funct3 == 3'b100) begin kind = KIND_ALU; alu_op = ALU_OP_XOR;  end
            else if (funct3 == 3'b110) begin kind = KIND_ALU; alu_op = ALU_OP_OR;   end
            else if (funct3 == 3'b111) begin kind = KIND_ALU; alu_op = ALU_OP_AND;  end
            else if (funct3 == 3'b001 && funct6 == 6'b000000) begin kind = KIND_ALU; alu_op = ALU_OP_SLL; end
            else if (funct3 == 3'b101 && funct6 == 6'b000000) begin kind = KIND_ALU; alu_op = ALU_OP_SRL; end
            else if (funct3 == 3'b101 && funct6 == 6'b010000) begin kind = KIND_ALU; alu_op = ALU_OP_SRA; end
            else begin /* Illegal */ end
        end
        7'b0011011: begin  // OP-IMM-32 (Spade matches on (funct3, funct7) here)
            if      (funct3 == 3'b000) begin kind = KIND_ALU; alu_op = ALU_OP_ADDW; end
            else if (funct3 == 3'b001 && funct7 == 7'b0000000) begin kind = KIND_ALU; alu_op = ALU_OP_SLLW; end
            else if (funct3 == 3'b101 && funct7 == 7'b0000000) begin kind = KIND_ALU; alu_op = ALU_OP_SRLW; end
            else if (funct3 == 3'b101 && funct7 == 7'b0100000) begin kind = KIND_ALU; alu_op = ALU_OP_SRAW; end
            else begin /* Illegal */ end
        end
        7'b0000011: begin  // LOAD
            case (funct3)
                3'b000: begin kind = KIND_LOAD; memory_op = MOP_LB;  end
                3'b001: begin kind = KIND_LOAD; memory_op = MOP_LH;  end
                3'b010: begin kind = KIND_LOAD; memory_op = MOP_LW;  end
                3'b011: begin kind = KIND_LOAD; memory_op = MOP_LD;  end
                3'b100: begin kind = KIND_LOAD; memory_op = MOP_LBU; end
                3'b101: begin kind = KIND_LOAD; memory_op = MOP_LHU; end
                3'b110: begin kind = KIND_LOAD; memory_op = MOP_LWU; end
                default: begin /* Illegal */ end
            endcase
        end
        7'b0100011: begin  // STORE
            case (funct3)
                3'b000: begin kind = KIND_STORE; memory_op = MOP_SB; end
                3'b001: begin kind = KIND_STORE; memory_op = MOP_SH; end
                3'b010: begin kind = KIND_STORE; memory_op = MOP_SW; end
                3'b011: begin kind = KIND_STORE; memory_op = MOP_SD; end
                default: begin /* Illegal */ end
            endcase
        end
        7'b1100011: begin  // BRANCH
            case (funct3)
                3'b000: begin kind = KIND_BRANCH; branch_op = BOP_EQUAL;                    end
                3'b001: begin kind = KIND_BRANCH; branch_op = BOP_NOT_EQUAL;                end
                3'b100: begin kind = KIND_BRANCH; branch_op = BOP_LESS_THAN_SIGNED;         end
                3'b101: begin kind = KIND_BRANCH; branch_op = BOP_GREATER_OR_EQUAL_SIGNED;  end
                3'b110: begin kind = KIND_BRANCH; branch_op = BOP_LESS_THAN_UNSIGNED;       end
                3'b111: begin kind = KIND_BRANCH; branch_op = BOP_GREATER_OR_EQUAL_UNSIGNED; end
                default: begin /* Illegal */ end
            endcase
        end
        7'b1101111: begin  // JAL
            kind = KIND_JUMP;
        end
        7'b1100111: begin  // JALR
            if (funct3 == 3'b000) begin
                kind = KIND_JUMP_REG;
            end
        end
        7'b0110111: begin  // LUI
            kind = KIND_ALU;
        end
        7'b0010111: begin  // AUIPC
            kind = KIND_ALU;
        end
        7'b0001111: begin  // MISC-MEM (FENCE.I and other encodings unimplemented)
            if (funct3 == 3'b000) begin
                kind = KIND_FENCE;
            end
        end
        7'b1110011: begin  // SYSTEM
            case (funct3)
                3'b000: begin
                    case (raw)
                        32'b000000000000_00000_000_00000_1110011: system_op = SOP_ECALL;
                        32'b000000000001_00000_000_00000_1110011: system_op = SOP_EBREAK;
                        32'b001100000010_00000_000_00000_1110011: system_op = SOP_MRET;
                        default: system_op = SOP_NONE;
                    endcase
                    if (system_op != SOP_NONE) begin
                        kind = KIND_SYSTEM;
                    end
                end
                3'b001: begin system_op = SOP_CSR_READ_WRITE;     kind = KIND_SYSTEM; end
                3'b010: begin system_op = SOP_CSR_READ_SET;      kind = KIND_SYSTEM; end
                3'b011: begin system_op = SOP_CSR_READ_CLEAR;    kind = KIND_SYSTEM; end
                3'b101: begin system_op = SOP_CSR_READ_WRITE_IMM; kind = KIND_SYSTEM; end
                3'b110: begin system_op = SOP_CSR_READ_SET_IMM;  kind = KIND_SYSTEM; end
                3'b111: begin system_op = SOP_CSR_READ_CLEAR_IMM; kind = KIND_SYSTEM; end
                default: begin /* Illegal (funct3=100) */ end
            endcase
        end
        default: begin /* Illegal */ end
    endcase

    valid = (kind != KIND_ILLEGAL);
    is_csr = (opcode == 7'b1110011) && (funct3 != 3'b000) && (funct3 != 3'b100);
    csr_immediate = is_csr && (funct3 >= 3'b101);

    case (opcode)
        7'b0110011, 7'b0111011, 7'b0010011, 7'b0011011,
        7'b0000011, 7'b0100011, 7'b1100011, 7'b1100111:
            d.uses_rs1 = valid;
        7'b1110011: d.uses_rs1 = valid && is_csr && !csr_immediate;
        default: d.uses_rs1 = 1'b0;
    endcase

    d.uses_rs2 = valid && (opcode == 7'b0110011 || opcode == 7'b0111011 ||
                           opcode == 7'b0100011 || opcode == 7'b1100011);

    case (opcode)
        7'b0110011, 7'b0111011, 7'b0010011, 7'b0011011, 7'b0000011,
        7'b1101111, 7'b1100111, 7'b0110111, 7'b0010111:
            d.writes_rd = valid;
        7'b1110011: d.writes_rd = valid && is_csr;
        default: d.writes_rd = 1'b0;
    endcase

    // Immediate: same priority and cases as the Spade match.
    if (!valid) begin
        d.immediate = 64'b0;
    end else begin
        case (opcode)
            7'b0010011: d.immediate = (funct3 == 3'b001 || funct3 == 3'b101)
                ? {58'b0, raw[25:20]} : sv_i_imm(raw);
            7'b0011011: d.immediate = (funct3 == 3'b001 || funct3 == 3'b101)
                ? {59'b0, raw[24:20]} : sv_i_imm(raw);
            7'b0000011: d.immediate = sv_i_imm(raw);
            7'b1100111: d.immediate = sv_i_imm(raw);
            7'b0100011: d.immediate = sv_s_imm(raw);
            7'b1100011: d.immediate = sv_b_imm(raw);
            7'b0110111: d.immediate = sv_u_imm(raw);
            7'b0010111: d.immediate = sv_u_imm(raw);
            7'b1101111: d.immediate = sv_j_imm(raw);
            7'b1110011: d.immediate = csr_immediate ? {59'b0, raw[19:15]} : 64'b0;
            default: d.immediate = 64'b0;
        endcase
    end

    d.alu_a = (valid && (opcode == 7'b0010111 || opcode == 7'b1100011 ||
                         opcode == 7'b1101111)) ? ALU_A_PC : ALU_A_RS1;
    d.alu_b = (valid && (opcode == 7'b0010011 || opcode == 7'b0011011 ||
                         opcode == 7'b0000011 || opcode == 7'b0100011 ||
                         opcode == 7'b1100011 || opcode == 7'b1101111 ||
                         opcode == 7'b1100111 || opcode == 7'b0110111 ||
                         opcode == 7'b0010111)) ? ALU_B_IMM : ALU_B_RS2;

    d.csr_address = (valid && is_csr) ? raw[31:20] : 12'b0;

    d.kind = kind;
    d.alu_op = alu_op;
    d.memory_op = memory_op;
    d.branch_op = branch_op;
    d.system_op = system_op;
    d.rs1 = (valid && opcode == 7'b0110111) ? 5'b0 : raw[19:15];
    d.rs2 = raw[24:20];
    d.rd = raw[11:7];

    return d;
endfunction

/* verilator lint_on UNUSEDPARAM */
/* verilator lint_on UNUSEDSIGNAL */

endpackage
