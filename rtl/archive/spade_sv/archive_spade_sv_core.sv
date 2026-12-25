// Hand-written SystemVerilog twin of the Swim/Spade RV64I core
// (src/main.spade, entity ingrid_spade_core).
//
// Sequential RV64I core. Halt-on-fault execution environment: the core never
// raises architectural traps; a faulting instruction is abandoned with none of
// its side effects and the core stops with halt/halt_reason/halt_pc set.
//
// Completion contract (verbatim from src/main.spade):
//
//   * the instruction must decode to an implemented, unprivileged RV64I
//     operation (no CSRs, no M-extension, no FENCE.I, no privileged code);
//   * for a taken branch or a jump, the target must be 4-byte aligned and
//     inside the 32-bit physical address space. A bad target is detected on
//     the jump/branch itself: the link register is NOT written and the PC is
//     NOT changed;
//   * the next sequential fetch address (PC + 4) must also be servable, so an
//     instruction never commits at a PC from which the core could not
//     continue;
//   * for loads and stores, the translated data address must be naturally
//     aligned for its access size and inside the physical address space.
//
// On any violation the core enters Halt with the reason latched and PC held
// at the faulting instruction. ECALL and EBREAK stop the machine the same
// way; MRET, CSR operations, FENCE.I, WFI and any other unsupported encoding
// stop with IllegalInstruction. FENCE (funct3=0) completes like a plain
// instruction with no bus traffic. The core issues at most one Avalon
// command at a time and waits for its response before anything else.
//
// Only one instruction is in flight: no speculation, pipeline, or caches.
// The state register uses the declaration-order encoding of CoreState in
// src/main.spade (FetchRequest=0 .. Halt=5).
/* verilator lint_off UNUSEDSIGNAL */
module archive_spade_sv_core (
    input  logic        clk,
    input  logic        rst,
    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,
    // Reserved for a future interrupt contract; currently ignored.
    input  logic        irq_software,
    input  logic        irq_timer,
    input  logic        irq_external,
    // Debug observation: dbg_value reads the architectural register selected
    // by dbg_addr every cycle (x0 reads as zero).
    input  logic [4:0]  dbg_addr,
    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,
    output logic        halt,
    output logic [2:0]  halt_reason,
    output logic [63:0] halt_pc,
    output logic [63:0] dbg_value
);
    import ingrid_sv_pkg::*;

    // CoreState: declaration-order encoding.
    localparam logic [2:0] S_FETCH_REQUEST  = 3'd0;
    localparam logic [2:0] S_FETCH_RESPONSE = 3'd1;
    localparam logic [2:0] S_EXECUTE        = 3'd2;
    localparam logic [2:0] S_DATA_REQUEST   = 3'd3;
    localparam logic [2:0] S_DATA_RESPONSE  = 3'd4;
    localparam logic [2:0] S_HALT           = 3'd5;

    logic [2:0]  state;
    logic [2:0]  next_state;
    logic [63:0] pc;
    logic [63:0] next_pc;
    logic [31:0] instruction;
    logic [31:0] next_instruction;
    logic [2:0]  latched_reason;
    logic [2:0]  next_halt_reason;

    logic fetching;
    logic awaiting_fetch;
    logic executing;
    logic requesting_data;
    logic awaiting_data;

    // Decoded instruction and register file.
    sv_decoded_t decoded;
    logic        wb_valid;
    logic [4:0]  wb_rd;
    logic [63:0] wb_data;
    logic [63:0] rs1;
    logic [63:0] rs2;
    logic [63:0] dbg_read;

    logic [63:0] a;
    logic [63:0] b;
    logic [63:0] alu_result;
    logic        alu_eq;
    logic        alu_lt;
    logic        alu_ltu;

    logic branch_taken;

    logic is_illegal;
    logic is_alu;
    logic is_load;
    logic is_store;
    logic is_branch;
    logic is_jump;
    logic is_jalr;
    logic is_fence;
    logic is_system;
    logic is_jump_or_jalr;

    // Memory-unit handshake (Rv ready lines and responses).
    logic        fetch_ready;
    logic        data_ready;
    logic        fetch_rsp_valid;
    logic [31:0] fetch_rsp_instruction;
    logic        fetch_rsp_fault;
    logic        data_rsp_valid;
    logic [63:0] data_rsp_result;
    logic        data_rsp_fault;
    logic        fetched_valid;
    logic        fetch_done;
    logic        fetch_fault;
    logic        data_done;
    logic        data_fault;
    logic [63:0] load_value;

    logic        fetch_req_valid;
    logic [31:0] fetch_req_address;
    logic        data_req_valid;
    logic [31:0] data_req_address;
    logic [63:0] data_req_write_data;
    logic [3:0]  data_req_op;

    logic pc_in_range;
    logic data_in_range;
    logic [64:0] pc_sum;
    logic [63:0] pc_plus_four;
    logic [63:0] target;
    logic        target_ok;
    logic        seq_ok;
    logic        needs_seq_next;
    logic        execute_faulting;
    logic [2:0]  execute_reason;
    logic        halted;
    logic        next_state_halts;

    // Unused ports kept explicit so synthesis/simulation sees no X.
    logic unused_irqs;
    assign unused_irqs = irq_software | irq_timer | irq_external;

    // The fetched instruction remains registered until its operation
    // completes.
    assign decoded = sv_decode(instruction);

    ingrid_sv_regfile u_regfile (
        .clk      (clk),
        .rst      (rst),
        .rs1      (decoded.rs1),
        .rs2      (decoded.rs2),
        .dbg      (dbg_addr),
        .wr_valid (wb_valid),
        .wr_rd    (wb_rd),
        .wr_data  (wb_data),
        .rs1_data (rs1),
        .rs2_data (rs2),
        .dbg_data (dbg_read)
    );

    assign a = (decoded.alu_a == ALU_A_PC)  ? pc               : rs1;
    assign b = (decoded.alu_b == ALU_B_IMM) ? decoded.immediate : rs2;

    ingrid_sv_alu u_alu (
        .op      (decoded.alu_op),
        .a       (a),
        .b       (b),
        .result  (alu_result),
        .a_eq_b  (alu_eq),
        .a_lt_b  (alu_lt),
        .a_ltu_b (alu_ltu)
    );

    // Branch comparisons use rs1/rs2, whereas the ALU selects PC + immediate.
    always_comb begin
        case (decoded.branch_op)
            BOP_EQUAL:                     branch_taken = (rs1 == rs2);
            BOP_NOT_EQUAL:                 branch_taken = (rs1 != rs2);
            BOP_LESS_THAN_SIGNED:          branch_taken = ($signed(rs1) < $signed(rs2));
            BOP_GREATER_OR_EQUAL_SIGNED:   branch_taken = !($signed(rs1) < $signed(rs2));
            BOP_LESS_THAN_UNSIGNED:        branch_taken = (rs1 < rs2);
            BOP_GREATER_OR_EQUAL_UNSIGNED: branch_taken = !(rs1 < rs2);
            default:                       branch_taken = 1'b0;
        endcase
    end

    always_comb begin
        is_illegal = (decoded.kind == KIND_ILLEGAL);
        is_alu     = (decoded.kind == KIND_ALU);
        is_load    = (decoded.kind == KIND_LOAD);
        is_store   = (decoded.kind == KIND_STORE);
        is_branch  = (decoded.kind == KIND_BRANCH);
        is_jump    = (decoded.kind == KIND_JUMP);
        is_jalr    = (decoded.kind == KIND_JUMP_REG);
        is_fence   = (decoded.kind == KIND_FENCE);
        is_system  = (decoded.kind == KIND_SYSTEM);
    end

    assign is_jump_or_jalr = is_jump || is_jalr;

    // State one-hots.
    assign fetching        = (state == S_FETCH_REQUEST);
    assign awaiting_fetch  = (state == S_FETCH_RESPONSE);
    assign executing       = (state == S_EXECUTE);
    assign requesting_data = (state == S_DATA_REQUEST);
    assign awaiting_data   = (state == S_DATA_RESPONSE);

    // Request payload only while the corresponding state is active and the
    // address is inside the physical (32-bit) bus range.
    assign pc_in_range  = ((pc >> 32) == 64'b0);
    assign data_in_range = ((alu_result >> 32) == 64'b0);

    assign fetch_req_valid   = fetching && pc_in_range;
    assign fetch_req_address = pc[31:0];

    assign data_req_valid      = requesting_data && data_in_range;
    assign data_req_address    = alu_result[31:0];
    assign data_req_write_data = rs2;
    assign data_req_op         = decoded.memory_op;

    ingrid_sv_memory u_memory (
        .clk               (clk),
        .rst               (rst),
        .fetch_valid       (fetch_req_valid),
        .fetch_address     (fetch_req_address),
        .fetch_ready       (fetch_ready),
        .data_valid        (data_req_valid),
        .data_address      (data_req_address),
        .data_write_data   (data_req_write_data),
        .data_op           (data_req_op),
        .data_ready        (data_ready),
        .fetch_rsp_ready   (awaiting_fetch),
        .fetch_rsp_valid   (fetch_rsp_valid),
        .fetch_instruction (fetch_rsp_instruction),
        .fetch_fault       (fetch_rsp_fault),
        .data_rsp_ready    (awaiting_data),
        .data_rsp_valid    (data_rsp_valid),
        .data_result       (data_rsp_result),
        .data_fault        (data_rsp_fault),
        .waitrequest       (avm_waitrequest),
        .readdata          (avm_readdata),
        .readdatavalid     (avm_readdatavalid),
        .address           (avm_address),
        .read              (avm_read),
        .write             (avm_write),
        .writedata         (avm_writedata),
        .byteenable        (avm_byteenable)
    );

    // The core accepts a response only in the matching wait state
    // (with_readiness(awaiting_*)).
    assign fetched_valid = awaiting_fetch && fetch_rsp_valid;
    assign fetch_done    = fetched_valid;
    assign fetch_fault   = fetched_valid && fetch_rsp_fault;

    assign data_done  = awaiting_data && data_rsp_valid;
    assign data_fault = awaiting_data && data_rsp_fault;
    assign load_value = data_done ? data_rsp_result : 64'b0;

    // Link values stay full 64-bit RV64 values; only fetch/data *addresses*
    // are constrained to the 32-bit physical bus. Spade adds with a carry,
    // so keep the sum wide for the range check and truncate for the register
    // value (no wrap is possible for pc < 2^32).
    assign pc_sum       = {1'b0, pc} + 65'd4;
    assign pc_plus_four = pc_sum[63:0];

    // JALR clears bit zero as required by its instruction definition.
    assign target = is_jalr ? (alu_result & 64'hFFFFFFFFFFFFFFFE) : alu_result;

    // A servable instruction address is 4-byte aligned (RV64I has no C
    // extension) and inside the 32-bit physical address space.
    assign target_ok = ((target >> 32) == 64'b0) && ((target & 64'd3) == 64'd0);

    // The next sequential instruction must be servable too: an instruction
    // never commits at a PC from which the core could not continue.
    assign seq_ok = ((pc_sum >> 32) == 65'b0);

    assign needs_seq_next = is_alu || is_fence || is_load || is_store
        || (is_branch && !branch_taken);

    // Precise faults at execute: nothing commits, the PC does not move.
    assign execute_faulting = executing && (
        is_illegal
        || is_system
        || (((is_branch && branch_taken) || is_jump_or_jalr) && !target_ok)
        || (needs_seq_next && !seq_ok)
    );

    always_comb begin
        if (is_illegal || is_system) begin
            if (is_system) begin
                case (decoded.system_op)
                    SOP_ECALL:  execute_reason = HR_ECALL;
                    SOP_EBREAK: execute_reason = HR_EBREAK;
                    // MRET and CSRs are unsupported
                    default:    execute_reason = HR_ILLEGAL_INSTRUCTION;
                endcase
            end else begin
                execute_reason = HR_ILLEGAL_INSTRUCTION;
            end
        end else if ((is_branch && branch_taken) || is_jump_or_jalr) begin
            execute_reason = HR_TARGET_FAULT;
        end else begin
            execute_reason = HR_NEXT_PC_FAULT;
        end
    end

    assign next_instruction = fetched_valid ? fetch_rsp_instruction : instruction;

    always_comb begin
        if (executing && execute_faulting) begin
            next_pc = pc;
        end else if (executing && is_jump_or_jalr) begin
            next_pc = target;
        end else if (executing && is_branch && branch_taken) begin
            next_pc = alu_result;
        end
        // Untaken branches and completing ALU/FENCE instructions advance
        // immediately; loads and stores advance when their data completes.
        else if (executing && (is_alu || is_fence || is_branch)) begin
            next_pc = pc_plus_four;
        end else if (awaiting_data && data_done && !data_fault) begin
            next_pc = pc_plus_four;
        end else begin
            next_pc = pc;
        end
    end

    // Loads write back only after a successful response; stores never do.
    always_comb begin
        if (executing && execute_faulting) begin
            wb_valid = 1'b0;
            wb_rd    = decoded.rd;
            wb_data  = alu_result;
        end else if (executing && is_alu) begin
            wb_valid = 1'b1;
            wb_rd    = decoded.rd;
            wb_data  = alu_result;
        end else if (executing && is_jump_or_jalr) begin
            wb_valid = 1'b1;
            wb_rd    = decoded.rd;
            wb_data  = pc_plus_four;
        end else if (awaiting_data && data_done && !data_fault && is_load) begin
            wb_valid = 1'b1;
            wb_rd    = decoded.rd;
            wb_data  = load_value;
        end else begin
            wb_valid = 1'b0;
            wb_rd    = decoded.rd;
            wb_data  = alu_result;
        end
    end

    // Unsupported system instructions and local faults halt until reset.
    always_comb begin
        case (state)
            S_FETCH_REQUEST:
                next_state = !pc_in_range ? S_HALT
                           : fetch_ready  ? S_FETCH_RESPONSE
                           :                S_FETCH_REQUEST;
            S_FETCH_RESPONSE:
                next_state = fetch_done ? (fetch_fault ? S_HALT : S_EXECUTE)
                                         : S_FETCH_RESPONSE;
            S_EXECUTE:
                next_state = execute_faulting ? S_HALT
                           : (is_load || is_store) ? S_DATA_REQUEST
                           : S_FETCH_REQUEST;
            S_DATA_REQUEST:
                next_state = !data_in_range ? S_HALT
                           : data_ready     ? S_DATA_RESPONSE
                           :                  S_DATA_REQUEST;
            S_DATA_RESPONSE:
                next_state = data_done ? (data_fault ? S_HALT : S_FETCH_REQUEST)
                                       : S_DATA_RESPONSE;
            S_HALT:
                next_state = S_HALT;
            default:
                next_state = S_HALT;
        endcase
    end

    assign halted           = (state == S_HALT);
    assign next_state_halts = (next_state == S_HALT);

    always_comb begin
        if (!next_state_halts) begin
            next_halt_reason = HR_NONE;
        end else if (halted) begin
            next_halt_reason = latched_reason;  // stay latched
        end else if (executing) begin
            next_halt_reason = execute_reason;
        end else if (awaiting_fetch) begin
            next_halt_reason = HR_FETCH_FAULT;
        end else if (awaiting_data || requesting_data) begin
            next_halt_reason = HR_ADDRESS_FAULT;
        end else begin
            next_halt_reason = HR_FETCH_FAULT;
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            state          <= S_FETCH_REQUEST;
            pc             <= 64'b0;
            instruction    <= 32'b0;
            latched_reason <= HR_NONE;
        end else begin
            state          <= next_state;
            pc             <= next_pc;
            instruction    <= next_instruction;
            latched_reason <= next_halt_reason;
        end
    end

    assign halt        = halted;
    assign halt_reason = latched_reason;
    assign halt_pc     = pc;
    assign dbg_value   = dbg_read;

    // Keep alu flag outputs referenced (they are part of the twin ALU port
    // contract but unused by the core datapath, like in the Spade core).
    logic unused_alu_flags;
    assign unused_alu_flags = alu_eq | alu_lt | alu_ltu | unused_irqs;

/* verilator lint_on UNUSEDSIGNAL */
endmodule
