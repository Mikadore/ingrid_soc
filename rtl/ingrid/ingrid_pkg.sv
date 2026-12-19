// Shared RV64I control and memory-operation types for Ingrid.
//
// XLEN is a datapath parameter on the consuming modules. Instruction width is
// 32 bits and physical address width is configured independently at the core
// boundary. The package deliberately contains no board-specific map values.

package ingrid_pkg;

    typedef enum logic [4:0] {
        ALU_ADD,
        ALU_SUB,
        ALU_SLL,
        ALU_SLT,
        ALU_SLTU,
        ALU_XOR,
        ALU_SRL,
        ALU_SRA,
        ALU_OR,
        ALU_AND,
        ALU_ADDW,
        ALU_SUBW,
        ALU_SLLW,
        ALU_SRLW,
        ALU_SRAW
    } alu_op_t;

    typedef enum logic {
        ALU_A_REG,
        ALU_A_PC
    } alu_a_sel_t;

    typedef enum logic {
        ALU_B_REG,
        ALU_B_IMM
    } alu_b_sel_t;

    typedef enum logic [2:0] {
        BR_EQ,
        BR_NE,
        BR_LT,
        BR_GE,
        BR_LTU,
        BR_GEU
    } branch_op_t;

    typedef enum logic [1:0] {
        WB_ALU,
        WB_MEM,
        WB_PC4
    } wb_src_t;

    typedef enum logic {
        PC_PLUS4,
        PC_TARGET
    } pc_sel_t;

    // RV64I loads and stores. MEM_LW sign-extends; MEM_LWU zero-extends.
    typedef enum logic [3:0] {
        MEM_NOP,
        MEM_LB,
        MEM_LBU,
        MEM_LH,
        MEM_LHU,
        MEM_LW,
        MEM_LWU,
        MEM_LD,
        MEM_SB,
        MEM_SH,
        MEM_SW,
        MEM_SD
    } mem_op_t;

endpackage
