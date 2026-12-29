`default_nettype none

// Shared declarations for the from-scratch SystemVerilog Ingrid core.
// Widths are kept separate per AGENTS.md: RV64 architectural width XLEN,
// fixed 32-bit instruction width INSTR_WIDTH, physical Avalon address width
// ADDR_WIDTH. The drop-in boundary currently requires ADDR_WIDTH == 32.
package ingrid_svc_pkg;
    parameter int unsigned XLEN = 64;
    parameter int unsigned INSTR_WIDTH = 32;
    parameter int unsigned ADDR_WIDTH = 32;

    typedef enum logic [3:0] {
        ALU_OP_ADD,
        ALU_OP_SUB,
        ALU_OP_SLL,
        ALU_OP_SLT,
        ALU_OP_SLTU,
        ALU_OP_XOR,
        ALU_OP_SRL,
        ALU_OP_SRA,
        ALU_OP_OR,
        ALU_OP_AND,
        ALU_OP_ADDW,
        ALU_OP_SUBW,
        ALU_OP_SLLW,
        ALU_OP_SRLW,
        ALU_OP_SRAW
    } alu_op_e;

    typedef enum logic [3:0] {
        MUL_OP_NONE,
        MUL_OP_MUL,
        MUL_OP_MULH,
        MUL_OP_MULHU,
        MUL_OP_MULHSU,
        MUL_OP_MULW
    } mul_op_e;

    typedef enum logic [3:0] {
        DIV_OP_NONE,
        DIV_OP_DIV,
        DIV_OP_DIVU,
        DIV_OP_REM,
        DIV_OP_REMU,
        DIV_OP_DIVW,
        DIV_OP_DIVUW,
        DIV_OP_REMW,
        DIV_OP_REMUW
    } div_op_e;

    typedef enum logic [3:0] {
        MEM_OP_NONE,
        MEM_OP_LB,
        MEM_OP_LBU,
        MEM_OP_LH,
        MEM_OP_LHU,
        MEM_OP_LW,
        MEM_OP_LWU,
        MEM_OP_LD,
        MEM_OP_SB,
        MEM_OP_SH,
        MEM_OP_SW,
        MEM_OP_SD
    } mem_op_e;

    typedef enum logic [2:0] {
        BR_NONE,
        BR_EQUAL,
        BR_NOT_EQUAL,
        BR_LESS_SIGNED,
        BR_GREATER_OR_EQUAL_SIGNED,
        BR_LESS_UNSIGNED,
        BR_GREATER_OR_EQUAL_UNSIGNED
    } branch_op_e;

    typedef enum logic [3:0] {
        SYS_NONE,
        SYS_ECALL,
        SYS_EBREAK,
        SYS_MRET,
        SYS_CSRRW,
        SYS_CSRRS,
        SYS_CSRRC,
        SYS_CSRRWI,
        SYS_CSRRSI,
        SYS_CSRRCI,
        SYS_WFI
    } sys_op_e;

    typedef enum logic [3:0] {
        KIND_DEAD,
        KIND_ILLEGAL,
        KIND_ALU,
        KIND_LOAD,
        KIND_STORE,
        KIND_BRANCH,
        KIND_JUMP,
        KIND_JUMP_REGISTER,
        KIND_FENCE,
        KIND_SYSTEM,
        KIND_MULTIPLY,
        KIND_DIVIDE
    } kind_e;

    typedef enum logic [0:0] {
        ASRC_RS1,
        ASRC_PC
    } alu_asrc_e;

    typedef enum logic [0:0] {
        BSRC_RS2,
        BSRC_IMM
    } alu_bsrc_e;

    typedef enum logic [3:0] {
        ST_BOUNDARY,
        ST_FETCH,
        ST_FETCH_WAIT,
        ST_DECODE,
        ST_EXECUTE,
        ST_MEM,
        ST_MEM_ISSUE,
        ST_MEM_WAIT,
        ST_MDU_REQ,
        ST_MDU_RESP,
        ST_WFI
    } state_e;

    // Decoded instruction bundle. `illegal` mirrors `kind == KIND_ILLEGAL`;
    // `rs1` carries the raw instr[19:15] field (zimm for immediate CSR forms),
    // `rs2`/`rd` are raw encoded fields. `immediate` is always sign-extended
    // except for shift amounts/zimm/CSR which are zero-extended as the ISA
    // and src/decode.spade specify.
    typedef struct packed {
        logic illegal;
        kind_e kind;
        alu_op_e alu_op;
        alu_asrc_e alu_a;
        alu_bsrc_e alu_b;
        mul_op_e mul_op;
        div_op_e div_op;
        mem_op_e mem_op;
        branch_op_e branch_op;
        sys_op_e sys_op;
        logic uses_rs1;
        logic uses_rs2;
        logic writes_rd;
        logic [4:0] rs1;
        logic [4:0] rs2;
        logic [4:0] rd;
        logic [11:0] csr_address;
        logic [63:0] immediate;
    } uop_t;

    // Synchronous trap causes (docs/18 section 7) and interrupt cause bit.
    localparam logic [63:0] CAUSE_INSN_MISALIGNED = 64'd0;
    localparam logic [63:0] CAUSE_INSN_ACCESS = 64'd1;
    localparam logic [63:0] CAUSE_ILLEGAL = 64'd2;
    localparam logic [63:0] CAUSE_BREAKPOINT = 64'd3;
    localparam logic [63:0] CAUSE_LOAD_MISALIGNED = 64'd4;
    localparam logic [63:0] CAUSE_LOAD_ACCESS = 64'd5;
    localparam logic [63:0] CAUSE_STORE_MISALIGNED = 64'd6;
    localparam logic [63:0] CAUSE_STORE_ACCESS = 64'd7;
    localparam logic [63:0] CAUSE_ECALL = 64'd11;

    localparam logic [63:0] IRQ_CAUSE_BIT = 64'h8000000000000000;
    localparam logic [63:0] IRQ_CAUSE_EXT = 64'h800000000000000b;
    localparam logic [63:0] IRQ_CAUSE_SW = 64'h8000000000000003;
    localparam logic [63:0] IRQ_CAUSE_TIMER = 64'h8000000000000007;

    // mip / mie implemented bit positions for the three core IRQ inputs.
    localparam logic [63:0] IRQ_PENDING_SW = 64'h0000000000000008;
    localparam logic [63:0] IRQ_PENDING_TIMER = 64'h0000000000000080;
    localparam logic [63:0] IRQ_PENDING_EXT = 64'h0000000000000800;

    // CSR address constants (docs/18 section 5).
    localparam logic [11:0] CSR_MSTATUS = 12'h300;
    localparam logic [11:0] CSR_MIE = 12'h304;
    localparam logic [11:0] CSR_MTVEC = 12'h305;
    localparam logic [11:0] CSR_MSCRATCH = 12'h340;
    localparam logic [11:0] CSR_MEPC = 12'h341;
    localparam logic [11:0] CSR_MCAUSE = 12'h342;
    localparam logic [11:0] CSR_MTVAL = 12'h343;
    localparam logic [11:0] CSR_MIP = 12'h344;

    // ---- Immediate extraction helpers (package-level, fully combinational).
    function automatic logic [63:0] imm_i(input logic [31:0] instr);
        logic [11:0] raw;
        raw = instr[31:20];
        imm_i = {{52{raw[11]}}, raw};
    endfunction

    function automatic logic [63:0] imm_s(input logic [31:0] instr);
        logic [11:0] raw;
        raw = {instr[31:25], instr[11:7]};
        imm_s = {{52{raw[11]}}, raw};
    endfunction

    function automatic logic [63:0] imm_b(input logic [31:0] instr);
        logic [12:0] raw;
        raw = {instr[31], instr[7], instr[30:25], instr[11:8], 1'b0};
        imm_b = {{51{raw[12]}}, raw};
    endfunction

    function automatic logic [31:0] imm_u32(input logic [31:0] instr);
        imm_u32 = {instr[31:12], 12'b0};
    endfunction

    function automatic logic [63:0] imm_u(input logic [31:0] instr);
        logic [31:0] raw;
        raw = imm_u32(instr);
        imm_u = {{32{raw[31]}}, raw};
    endfunction

    function automatic logic [63:0] imm_j(input logic [31:0] instr);
        logic [20:0] raw;
        raw = {instr[31], instr[19:12], instr[20], instr[30:21], 1'b0};
        imm_j = {{43{raw[20]}}, raw};
    endfunction

    function automatic logic [63:0] zext6(input logic [5:0] value);
        zext6 = {58'b0, value};
    endfunction

    function automatic logic [63:0] zext5(input logic [4:0] value);
        zext5 = {59'b0, value};
    endfunction

    function automatic logic [63:0] sign_ext32(input logic [31:0] value);
        sign_ext32 = {{32{value[31]}}, value};
    endfunction

    function automatic logic [63:0] zero_ext32(input logic [31:0] value);
        zero_ext32 = {{32{1'b0}}, value};
    endfunction

    // Fetch half selection by physical address bit 2.
    function automatic logic [31:0] fetch_instruction(
        input logic [63:0] readdata, input logic [2:0] addr_low
    );
        fetch_instruction = addr_low[2] ? readdata[63:32] : readdata[31:0];
    endfunction

    // Extract a naturally aligned little-endian data access lane and extend.
    function automatic logic [63:0] load_lane_value(
        input logic [63:0] readdata,
        input logic [2:0] addr_low,
        input mem_op_e op
    );
        logic [63:0] shifted;
        shifted = readdata >> {addr_low, 3'b000};
        case (op)
            MEM_OP_LB:  load_lane_value = {{56{shifted[7]}}, shifted[7:0]};
            MEM_OP_LBU: load_lane_value = {56'b0, shifted[7:0]};
            MEM_OP_LH:  load_lane_value = {{48{shifted[15]}}, shifted[15:0]};
            MEM_OP_LHU: load_lane_value = {48'b0, shifted[15:0]};
            MEM_OP_LW:  load_lane_value = {{32{shifted[31]}}, shifted[31:0]};
            MEM_OP_LWU: load_lane_value = {32'b0, shifted[31:0]};
            MEM_OP_LD:  load_lane_value = shifted;
            default:    load_lane_value = 64'b0;
        endcase
    endfunction

    // Place store data into its byte lanes. The memory writes enabled lanes
    // from the corresponding byte positions of this shifted value.
    function automatic logic [63:0] store_lane_data(
        input logic [63:0] data, input logic [2:0] addr_low
    );
        store_lane_data = data << {addr_low, 3'b000};
    endfunction

    function automatic logic [7:0] lane_width_mask(input mem_op_e op);
        case (op)
            MEM_OP_LB, MEM_OP_LBU, MEM_OP_SB: lane_width_mask = 8'h01;
            MEM_OP_LH, MEM_OP_LHU, MEM_OP_SH: lane_width_mask = 8'h03;
            MEM_OP_LW, MEM_OP_LWU, MEM_OP_SW: lane_width_mask = 8'h0f;
            MEM_OP_LD, MEM_OP_SD: lane_width_mask = 8'hff;
            default: lane_width_mask = 8'h00;
        endcase
    endfunction

    function automatic logic [7:0] shifted_byteenable(
        input logic [7:0] mask, input logic [2:0] addr_low
    );
        shifted_byteenable = mask << addr_low;
    endfunction

    function automatic logic [2:0] mem_alignment_mask(input mem_op_e op);
        case (op)
            MEM_OP_LB, MEM_OP_LBU, MEM_OP_SB: mem_alignment_mask = 3'b000;
            MEM_OP_LH, MEM_OP_LHU, MEM_OP_SH: mem_alignment_mask = 3'b001;
            MEM_OP_LW, MEM_OP_LWU, MEM_OP_SW: mem_alignment_mask = 3'b011;
            MEM_OP_LD, MEM_OP_SD: mem_alignment_mask = 3'b111;
            default: mem_alignment_mask = 3'b111;
        endcase
    endfunction

    function automatic logic is_store_op(input mem_op_e op);
        is_store_op = (op == MEM_OP_SB) || (op == MEM_OP_SH)
                   || (op == MEM_OP_SW) || (op == MEM_OP_SD);
    endfunction

    function automatic logic is_load_op(input mem_op_e op);
        is_load_op = (op == MEM_OP_LB) || (op == MEM_OP_LBU)
                  || (op == MEM_OP_LH) || (op == MEM_OP_LHU)
                  || (op == MEM_OP_LW) || (op == MEM_OP_LWU)
                  || (op == MEM_OP_LD);
    endfunction
endpackage

`default_nettype wire
