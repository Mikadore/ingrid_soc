// ingrid_pkg.sv -- shared types and helper functions for the ingrid core.
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance: reworked from old-stuff/ingsoc/src/ingrid/rtl/common.sv
// (alu_op_t / alu_input_t / mem_ctrl_t), extended with the control types the
// assembled RV32I core needs:
//   - alu_a_sel_t / alu_b_sel_t replace ingsoc's combined alu_input_t (the
//     core needs independent A/B muxes, like old mdl.sv's alu_src_a/b)
//   - branch_op_t comes from old ingrid-new's AluCmpOp (32-bit this time)
//   - wb_src_t / pc_sel_t replace mdl.sv's flat wb_src/pc_src vectors
//   - mem_op_t supersedes ingsoc's mem_ctrl_t (adds load width + signedness)
// The three helper functions implement the sub-word load/store handling that
// NO previous iteration actually had -- old mdl.sv carried literal TODOs for
// exactly this ("Need load data extension logic!", "Need store data
// alignment logic!").
//
// Toolchain note: conservative SystemVerilog only -- packages, enums, plain
// `automatic` functions, $clog2, indexed part selects. No structs in ports,
// no unique/priority qualifiers, no interfaces: this stays inside the
// synthesis subset documented for Quartus Prime Standard as well as the
// simulator of record. See rtl/ingrid/README.md for the full caveats list.

package ingrid_pkg;

    // ---------------------------------------------------------------------------
    // ALU (operations from ingsoc's ingrid_alu, order matches RISC-V funct3-ish)
    // ---------------------------------------------------------------------------
    typedef enum logic [3:0] {
        ALU_ADD,
        ALU_SUB,
        ALU_SLL,
        ALU_SLT,
        ALU_SLTU,
        ALU_XOR,
        ALU_SRL,
        ALU_SRA,
        ALU_OR,
        ALU_AND
    } alu_op_t;

    typedef enum logic {
        ALU_A_REG,  // operand A from rs1
        ALU_A_PC    // operand A from PC (AUIPC, branch/JAL target computation)
    } alu_a_sel_t;

    typedef enum logic {
        ALU_B_REG,  // operand B from rs2
        ALU_B_IMM   // operand B from the immediate
    } alu_b_sel_t;

    // ---------------------------------------------------------------------------
    // Branches (rs1-vs-rs2 comparison kind; resolution lives in ingrid_branch)
    // ---------------------------------------------------------------------------
    typedef enum logic [2:0] {
        BR_EQ,
        BR_NE,
        BR_LT,
        BR_GE,
        BR_LTU,
        BR_GEU
    } branch_op_t;

    // ---------------------------------------------------------------------------
    // Writeback source / next-PC select
    // ---------------------------------------------------------------------------
    typedef enum logic [1:0] {
        WB_ALU,  // ALU result
        WB_MEM,  // load data (sign/zero-extended by the memory side)
        WB_PC4   // return address for JAL / JALR
    } wb_src_t;

    typedef enum logic {
        PC_PLUS4,
        PC_TARGET  // ALU result is the branch/jump target (LSB cleared in fetch)
    } pc_sel_t;

    // ---------------------------------------------------------------------------
    // Loads / stores (width + signedness carried in one enum)
    // ---------------------------------------------------------------------------
    typedef enum logic [3:0] {
        MEM_NOP,
        MEM_LB,  MEM_LBU,  MEM_LH,  MEM_LHU,  MEM_LW,  // loads
        MEM_SB,  MEM_SH,  MEM_SW               // stores
    } mem_op_t;

    // Byte enables for one 32-bit little-endian memory word.
    // addr_lo = byte offset of the access inside the word (i.e. addr[1:0]).
    // Formula assembled from the control unit of old mdl.sv.
    function automatic logic [3:0] byte_en_for(mem_op_t op, logic [1:0] addr_lo);
        case (op)
            MEM_LB,  MEM_LBU, MEM_SB: byte_en_for = 4'b0001 << addr_lo;
            MEM_LH,  MEM_LHU, MEM_SH: byte_en_for = 4'b0011 << {addr_lo[1], 1'b0};
            MEM_LW,  MEM_SW:         byte_en_for = 4'b1111;
            default:                 byte_en_for = 4'b0000;
        endcase
    endfunction

    // True for the three store encodings.
    function automatic logic mem_op_is_store(mem_op_t op);
        mem_op_is_store = (op == MEM_SB) || (op == MEM_SH) || (op == MEM_SW);
    endfunction

    // Repositions sub-word store data into the byte lanes selected by addr_lo,
    // for byte-enabled memories (ingrid_dpram and, later, AXI STRB generation).
    // This is one half of what old mdl.sv was missing.
    function automatic logic [31:0] store_data_align(
        mem_op_t     op,
        logic [31:0] data,
        logic [1:0]  addr_lo
    );
        logic [1:0] lane;
        case (op)
            MEM_SB:    lane = addr_lo;
            MEM_SH:    lane = {addr_lo[1], 1'b0};
            default:   lane = 2'b00;  // MEM_SW: byte enables place the word
        endcase
        store_data_align = data << {lane, 3'b000};
    endfunction

    // Lane-selects and sign/zero-extends a word read from a 32-bit
    // little-endian memory into the load result.
    // The other half of what old mdl.sv was missing.
    function automatic logic [31:0] load_data_extend(
        mem_op_t     op,
        logic [31:0] data,
        logic [1:0]  addr_lo
    );
        logic [7:0]  b;
        logic [15:0] h;
        b = data[{addr_lo, 3'b000}       +: 8];   // byte at addr[1:0]
        h = data[{addr_lo[1], 4'b0000}   +: 16];  // half at addr[1]
        case (op)
            MEM_LB:   load_data_extend = {{24{b[7]}},  b};
            MEM_LBU:  load_data_extend = {24'b0,       b};
            MEM_LH:   load_data_extend = {{16{h[15]}}, h};
            MEM_LHU:  load_data_extend = {16'b0,       h};
            default:  load_data_extend = data;  // MEM_LW
        endcase
    endfunction

endpackage
