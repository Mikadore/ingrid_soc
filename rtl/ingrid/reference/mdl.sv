// ============================================================================
// REFERENCE ONLY -- do not instantiate in the new design.
//
// ingrid_core_mdl (mdl.sv): the old single-cycle RV32I reference model from
// old-stuff/ingrid/mdl.sv (originally AI-assisted, per project history). Kept
// logic unchanged as a golden model for cocotb scoreboards. The edits are this
// header, the module rename (mdl.sv's module was also called `ingrid_core`,
// which now collides with ../ingrid_core.sv), and trailing-whitespace cleanup.
//
// KNOWN GAPS (acknowledged in the original's own comments):
//   - "Need load data extension logic!"  (line ~267): sub-word loads return
//     the raw memory word, LB/LBU/LH/LHU are broken.
//   - "Need store data alignment logic!"  (line ~277): SB/SH write rs2
//     unrotated into the wrong byte lanes (only byte_en is right).
//   - Assumes an ideal combinational memory (same-cycle instr/mem return).
//   - funct7 not fully checked on OP (an M-extension encoding would alias
//     ADD/SUB); the structural ingrid_decode.sv fixes this.
//
// The structural core splits this module's logic into ingrid_decode /
// ingrid_branch / ingrid_alu / ingrid_fetch + the datapath in ingrid_core.sv,
// and closes both sub-word gaps in ingrid_pkg's helper functions.
// ============================================================================
module ingrid_core_mdl(
    input logic clk,
    input logic rst,

    input   logic[31:0] instr,
    output  logic[31:0] instr_addr,

    output  logic[31:0] mem_addr,
    output  logic[31:0] mem_w_data,
    output  logic       mem_we,
    output  logic[3:0]  mem_byte_en,
    input   logic[31:0] mem_r_data
);

    // ========== Major Components ==========

    // 1. Program Counter
    logic [31:0] pc;
    logic [31:0] pc_next;

    // 2. Register File (32 x 32-bit registers)
    logic [31:0] regfile [31:0];
    logic [4:0]  rs1_addr, rs2_addr, rd_addr;
    logic [31:0] rs1_data, rs2_data;
    logic        reg_we;
    logic [31:0] rd_data;

    // 3. Decoder (extracts fields and generates control signals)
    logic [6:0]  opcode;
    logic [2:0]  funct3;
    logic [6:0]  funct7;
    logic [31:0] imm;

    // 4. ALU
    logic [31:0] alu_a, alu_b;
    logic [3:0]  alu_op;
    logic [31:0] alu_result;
    logic        alu_zero;  // for branch conditions

    // 5. Control signals
    logic [1:0]  alu_src_a;  // 0=rs1, 1=pc
    logic [1:0]  alu_src_b;  // 0=rs2, 1=imm, 2=4
    logic [1:0]  pc_src;     // 0=pc+4, 1=branch, 2=jump
    logic [1:0]  wb_src;     // 0=alu, 1=mem, 2=pc+4
    logic        branch_taken;

    // ========== Instruction Decode ==========

    assign opcode = instr[6:0];
    assign rd_addr = instr[11:7];
    assign funct3 = instr[14:12];
    assign rs1_addr = instr[19:15];
    assign rs2_addr = instr[24:20];
    assign funct7 = instr[31:25];

    // Immediate generation (I, S, B, U, J types)
    always_comb begin
        case (opcode)
            7'b0010011, 7'b0000011, 7'b1100111: // I-type (ALU-imm, load, jalr)
                imm = {{20{instr[31]}}, instr[31:20]};
            7'b0100011: // S-type (store)
                imm = {{20{instr[31]}}, instr[31:25], instr[11:7]};
            7'b1100011: // B-type (branch)
                imm = {{19{instr[31]}}, instr[31], instr[7], instr[30:25], instr[11:8], 1'b0};
            7'b0110111, 7'b0010111: // U-type (lui, auipc)
                imm = {instr[31:12], 12'b0};
            7'b1101111: // J-type (jal)
                imm = {{11{instr[31]}}, instr[31], instr[19:12], instr[20], instr[30:21], 1'b0};
            default:
                imm = 32'b0;
        endcase
    end

    // ========== Control Unit ==========

    always_comb begin
        // Defaults
        alu_src_a = 2'b00;
        alu_src_b = 2'b00;
        reg_we = 1'b0;
        mem_we = 1'b0;
        pc_src = 2'b00;
        wb_src = 2'b00;
        alu_op = 4'b0000;
        mem_byte_en = 4'b1111;

        case (opcode)
            7'b0110011: begin // R-type (ADD, SUB, AND, OR, XOR, SLL, SRL, SRA, SLT, SLTU)
                alu_src_a = 2'b00;  // rs1
                alu_src_b = 2'b00;  // rs2
                reg_we = 1'b1;
                wb_src = 2'b00;     // alu result
                alu_op = {funct7[5], funct3}; // Encode operation
            end

            7'b0010011: begin // I-type ALU (ADDI, SLTI, SLTIU, XORI, ORI, ANDI, SLLI, SRLI, SRAI)
                alu_src_a = 2'b00;  // rs1
                alu_src_b = 2'b01;  // imm
                reg_we = 1'b1;
                wb_src = 2'b00;
                alu_op = {1'b0, funct3}; // Most I-type don't use funct7[5]
                if (funct3 == 3'b101) // SRLI/SRAI
                    alu_op = {funct7[5], funct3};
            end

            7'b0000011: begin // Load (LB, LH, LW, LBU, LHU)
                alu_src_a = 2'b00;  // rs1
                alu_src_b = 2'b01;  // imm (offset)
                reg_we = 1'b1;
                wb_src = 2'b01;     // mem data
                alu_op = 4'b0000;   // ADD for address calculation
                // Byte enable based on funct3 and address
                case (funct3[1:0])
                    2'b00: mem_byte_en = 4'b0001 << alu_result[1:0]; // LB/LBU
                    2'b01: mem_byte_en = 4'b0011 << {alu_result[1], 1'b0}; // LH/LHU
                    2'b10: mem_byte_en = 4'b1111; // LW
                    default: mem_byte_en = 4'b1111;
                endcase
            end

            7'b0100011: begin // Store (SB, SH, SW)
                alu_src_a = 2'b00;  // rs1
                alu_src_b = 2'b01;  // imm (offset)
                mem_we = 1'b1;
                alu_op = 4'b0000;   // ADD for address calculation
                case (funct3[1:0])
                    2'b00: mem_byte_en = 4'b0001 << alu_result[1:0]; // SB
                    2'b01: mem_byte_en = 4'b0011 << {alu_result[1], 1'b0}; // SH
                    2'b10: mem_byte_en = 4'b1111; // SW
                    default: mem_byte_en = 4'b1111;
                endcase
            end

            7'b1100011: begin // Branch (BEQ, BNE, BLT, BGE, BLTU, BGEU)
                alu_src_a = 2'b00;  // rs1
                alu_src_b = 2'b00;  // rs2
                pc_src = branch_taken ? 2'b01 : 2'b00;
                alu_op = {1'b0, funct3}; // Comparison operation
            end

            7'b1101111: begin // JAL
                alu_src_a = 2'b01;  // pc
                alu_src_b = 2'b10;  // 4
                reg_we = 1'b1;
                wb_src = 2'b10;     // pc+4
                pc_src = 2'b10;     // jump
                alu_op = 4'b0000;   // ADD (for pc+4)
            end

            7'b1100111: begin // JALR
                alu_src_a = 2'b01;  // pc
                alu_src_b = 2'b10;  // 4
                reg_we = 1'b1;
                wb_src = 2'b10;     // pc+4
                pc_src = 2'b10;     // jump (calculated from rs1+imm)
                alu_op = 4'b0000;
            end

            7'b0110111: begin // LUI
                reg_we = 1'b1;
                wb_src = 2'b00;
                alu_src_a = 2'b00;  // Don't care
                alu_src_b = 2'b01;  // imm
                alu_op = 4'b1111;   // PASS_B (just pass through imm)
            end

            7'b0010111: begin // AUIPC
                alu_src_a = 2'b01;  // pc
                alu_src_b = 2'b01;  // imm
                reg_we = 1'b1;
                wb_src = 2'b00;     // alu result
                alu_op = 4'b0000;   // ADD
            end
        endcase
    end

    // ========== Register File ==========

    assign rs1_data = (rs1_addr == 5'b0) ? 32'b0 : regfile[rs1_addr];
    assign rs2_data = (rs2_addr == 5'b0) ? 32'b0 : regfile[rs2_addr];

    always_ff @(posedge clk) begin
        if (reg_we && rd_addr != 5'b0)
            regfile[rd_addr] <= rd_data;
    end

    // ========== ALU ==========

    // ALU input muxing
    always_comb begin
        case (alu_src_a)
            2'b00: alu_a = rs1_data;
            2'b01: alu_a = pc;
            default: alu_a = 32'b0;
        endcase

        case (alu_src_b)
            2'b00: alu_b = rs2_data;
            2'b01: alu_b = imm;
            2'b10: alu_b = 32'd4;
            default: alu_b = 32'b0;
        endcase
    end

    // ALU operations
    always_comb begin
        case (alu_op)
            4'b0000: alu_result = alu_a + alu_b;                    // ADD/ADDI
            4'b1000: alu_result = alu_a - alu_b;                    // SUB
            4'b0001: alu_result = alu_a << alu_b[4:0];              // SLL/SLLI
            4'b0010: alu_result = $signed(alu_a) < $signed(alu_b);  // SLT/SLTI
            4'b0011: alu_result = alu_a < alu_b;                    // SLTU/SLTIU
            4'b0100: alu_result = alu_a ^ alu_b;                    // XOR/XORI
            4'b0101: alu_result = alu_a >> alu_b[4:0];              // SRL/SRLI
            4'b1101: alu_result = $signed(alu_a) >>> alu_b[4:0];    // SRA/SRAI
            4'b0110: alu_result = alu_a | alu_b;                    // OR/ORI
            4'b0111: alu_result = alu_a & alu_b;                    // AND/ANDI
            4'b1111: alu_result = alu_b;                            // PASS_B (for LUI)
            default: alu_result = 32'b0;
        endcase

        alu_zero = (alu_result == 32'b0);
    end

    // ========== Branch Logic ==========

    always_comb begin
        case (funct3)
            3'b000: branch_taken = (rs1_data == rs2_data);           // BEQ
            3'b001: branch_taken = (rs1_data != rs2_data);           // BNE
            3'b100: branch_taken = ($signed(rs1_data) < $signed(rs2_data)); // BLT
            3'b101: branch_taken = ($signed(rs1_data) >= $signed(rs2_data)); // BGE
            3'b110: branch_taken = (rs1_data < rs2_data);            // BLTU
            3'b111: branch_taken = (rs1_data >= rs2_data);           // BGEU
            default: branch_taken = 1'b0;
        endcase
    end

    // ========== PC Logic ==========

    always_comb begin
        case (pc_src)
            2'b00: pc_next = pc + 4;                    // Normal increment
            2'b01: pc_next = pc + imm;                  // Branch
            2'b10: begin                                // Jump
                if (opcode == 7'b1100111)               // JALR
                    pc_next = (rs1_data + imm) & ~32'b1; // Clear LSB
                else                                    // JAL
                    pc_next = pc + imm;
            end
            default: pc_next = pc + 4;
        endcase
    end

    always_ff @(posedge clk) begin
        if (rst)
            pc <= 32'b0;
        else
            pc <= pc_next;
    end

    // ========== Writeback Mux ==========

    always_comb begin
        case (wb_src)
            2'b00: rd_data = alu_result;
            2'b01: rd_data = mem_r_data;  // Need load data extension logic!
            2'b10: rd_data = pc + 4;
            default: rd_data = 32'b0;
        endcase
    end

    // ========== Memory Interface ==========

    assign instr_addr = pc;
    assign mem_addr = alu_result;
    assign mem_w_data = rs2_data;  // Need store data alignment logic!

endmodule
