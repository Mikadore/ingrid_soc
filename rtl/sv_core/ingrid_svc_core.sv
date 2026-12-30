`default_nettype none
import ingrid_svc_pkg::ASRC_PC;
import ingrid_svc_pkg::BSRC_IMM;
import ingrid_svc_pkg::CAUSE_BREAKPOINT;
import ingrid_svc_pkg::CAUSE_ECALL;
import ingrid_svc_pkg::CAUSE_ILLEGAL;
import ingrid_svc_pkg::CAUSE_INSN_ACCESS;
import ingrid_svc_pkg::CAUSE_INSN_MISALIGNED;
import ingrid_svc_pkg::CAUSE_LOAD_ACCESS;
import ingrid_svc_pkg::CAUSE_LOAD_MISALIGNED;
import ingrid_svc_pkg::CAUSE_STORE_ACCESS;
import ingrid_svc_pkg::CAUSE_STORE_MISALIGNED;
import ingrid_svc_pkg::KIND_ALU;
import ingrid_svc_pkg::KIND_BRANCH;
import ingrid_svc_pkg::KIND_DEAD;
import ingrid_svc_pkg::KIND_DIVIDE;
import ingrid_svc_pkg::KIND_FENCE;
import ingrid_svc_pkg::KIND_ILLEGAL;
import ingrid_svc_pkg::KIND_JUMP;
import ingrid_svc_pkg::KIND_JUMP_REGISTER;
import ingrid_svc_pkg::KIND_LOAD;
import ingrid_svc_pkg::KIND_MULTIPLY;
import ingrid_svc_pkg::KIND_STORE;
import ingrid_svc_pkg::KIND_SYSTEM;
import ingrid_svc_pkg::ST_BOUNDARY;
import ingrid_svc_pkg::ST_DECODE;
import ingrid_svc_pkg::ST_EXECUTE;
import ingrid_svc_pkg::ST_FETCH;
import ingrid_svc_pkg::ST_FETCH_WAIT;
import ingrid_svc_pkg::ST_MDU_REQ;
import ingrid_svc_pkg::ST_MDU_RESP;
import ingrid_svc_pkg::ST_MEM;
import ingrid_svc_pkg::ST_MEM_ISSUE;
import ingrid_svc_pkg::ST_MEM_WAIT;
import ingrid_svc_pkg::ST_WFI;
import ingrid_svc_pkg::SYS_CSRRC;
import ingrid_svc_pkg::SYS_CSRRCI;
import ingrid_svc_pkg::SYS_CSRRS;
import ingrid_svc_pkg::SYS_CSRRSI;
import ingrid_svc_pkg::SYS_CSRRW;
import ingrid_svc_pkg::SYS_CSRRWI;
import ingrid_svc_pkg::SYS_EBREAK;
import ingrid_svc_pkg::SYS_ECALL;
import ingrid_svc_pkg::SYS_MRET;
import ingrid_svc_pkg::SYS_WFI;
import ingrid_svc_pkg::alu_asrc_e;
import ingrid_svc_pkg::alu_bsrc_e;
import ingrid_svc_pkg::alu_op_e;
import ingrid_svc_pkg::fetch_instruction;
import ingrid_svc_pkg::lane_width_mask;
import ingrid_svc_pkg::load_lane_value;
import ingrid_svc_pkg::mem_alignment_mask;
import ingrid_svc_pkg::shifted_byteenable;
import ingrid_svc_pkg::state_e;
import ingrid_svc_pkg::store_lane_data;
import ingrid_svc_pkg::uop_t;

// From-scratch SystemVerilog Ingrid RV64IM+Zicsr M-mode core with the exact
// ingrid_spade_core drop-in boundary (docs/30 section 1). One instruction in
// flight; registered Avalon outputs; single-outstanding bus sequencer;
// precise trap commit and M-mode CSR/interrupt/WFI semantics from src/main.spade
// and docs/18/19/27/29. The named FSM states are ST_BOUNDARY, ST_FETCH,
// ST_FETCH_WAIT, ST_DECODE, ST_EXECUTE, ST_MEM, ST_MEM_ISSUE, ST_MEM_WAIT,
// ST_MDU_REQ, ST_MDU_RESP, ST_WFI; Execute/Compute are merged into one state
// (marked as deviation from the recommended structure in docs/30 section 5).
module ingrid_svc_core #(
    parameter int unsigned XLEN = 64,
    parameter int unsigned INSTR_WIDTH = 32,
    parameter int unsigned ADDR_WIDTH = 32
) (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic        avm_waitrequest,
    input  wire logic [63:0] avm_readdata,
    input  wire logic        avm_readdatavalid,
    input  wire logic        irq_software,
    input  wire logic        irq_timer,
    input  wire logic        irq_external,
    input  wire logic [4:0]  dbg_addr,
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
    // Boundary width parameters are fixed by docs/30 section 1 (XLEN=64,
    // INSTR_WIDTH=32, ADDR_WIDTH=32). Elaboration-time $error checks were
    // removed for Quartus Prime parser compatibility (docs/30 section 5);
    // non-default instantiations remain outside the supported boundary.

    state_e      state_q, next_state_v;
    logic [XLEN-1:0] pc_q, next_pc_v;
    logic [INSTR_WIDTH-1:0] instruction_q, next_instruction_v;
    uop_t        uop_q, next_uop_v;
    logic [63:0] rs1_val_q, next_rs1_val_v, rs2_val_q, next_rs2_val_v;
    logic [63:0] mem_rsp_data_q, next_mem_rsp_data_v;
    logic        mem_rsp_valid_q, next_mem_rsp_valid_v;
    logic        mem_store_accepted_q, next_mem_store_accepted_v;

    // Registered Avalon outputs.
    logic [ADDR_WIDTH-1:0] avm_address_q, next_avm_address_v;
    logic        avm_read_q, next_avm_read_v;
    logic        avm_write_q, next_avm_write_v;
    logic [63:0] avm_writedata_q, next_avm_writedata_v;
    logic [7:0]  avm_byteenable_q, next_avm_byteenable_v;

    // Decoder/regfile/ALU wires.
    uop_t        decoded_uop;
    logic [63:0] rs1_read_v, rs2_read_v, dbg_read_v;
    alu_op_e     alu_op_v;
    alu_asrc_e   alu_a_sel_v;
    alu_bsrc_e   alu_b_sel_v;
    logic [63:0] alu_a_in_v, alu_b_in_v, alu_result_v;
    logic        branch_taken_v;
    logic [63:0] alu_pc_plus_imm_v;
    logic [64:0] alu_pc_plus_four_wide_v;

    // MDU connections.
    logic        mul_req_valid_v, div_req_valid_v;
    logic        mul_req_ready_v, div_req_ready_v;
    logic        mul_resp_valid_v, div_resp_valid_v;
    logic [63:0] mul_resp_result_v, div_resp_result_v;
    logic        mul_resp_ready_v, div_resp_ready_v;
    logic        mdu_req_accepted_v, mdu_resp_valid_v;
    logic [63:0] mdu_resp_result_v;

    // CSR result wires.
    logic        csr_check_v, csr_illegal_v;
    logic        interrupt_pending_v;
    logic [63:0] csr_read_value_v, interrupt_cause_v, csr_trap_target_v;
    logic [63:0] csr_mret_target_v;
    /* verilator lint_off UNUSEDSIGNAL */
    logic [63:0] csr_mstatus_v, csr_mtvec_v, csr_mepc_v;
    logic [63:0] csr_mcause_v, csr_mtval_v, csr_mscratch_v;
    /* verilator lint_on UNUSEDSIGNAL */
    logic [63:0] csr_mie_v, csr_mip_v;

    // Trap and commit signals produced by the trap-selection block.
    logic        trap_taken_v;
    logic [63:0] trap_cause_v, trap_tval_v, trap_pc_v;
    logic        mret_valid_v, csr_commit_v;
    logic        wb_valid_v;
    logic [4:0]  wb_rd_v;
    logic [63:0] wb_data_v;

    // Pure combinational helper wires used by the action blocks.
    logic [63:0] pc_plus_four_v;
    logic        pc_aligned_v, pc_in_range_v, seq_ok_v;
    logic        is_mul_v, is_div_v, is_load_v, is_store_v;
    logic        is_branch_v, is_jump_v, is_jalr_v, is_fence_v, is_alu_v;
    logic        is_mret_v, is_ecall_v, is_ebreak_v, is_wfi_v, is_csr_op_v;
    logic        taken_target_v, seq_needed_v;
    logic [63:0] target_v;
    logic        target_aligned_v, target_in_range_v;
    logic        mret_target_aligned_v, mret_target_in_range_v;
    logic        wait_wake_v;
    logic [63:0] mem_addr_full_v;
    logic [2:0]  mem_addr_low_v, mem_alignment_mask_v;
    logic        mem_misaligned_v;
    logic [7:0]  mem_lane_mask_v, mem_byteenable_v;
    logic [63:0] mem_store_data_v;
    logic [ADDR_WIDTH-1:0] fetch_addr_v;

    assign pc_plus_four_v = alu_pc_plus_four_wide_v[63:0];
    assign pc_aligned_v = (pc_q[1:0] == 2'b00);
    assign pc_in_range_v = (pc_q[63:32] == 32'd0);
    assign seq_ok_v = (alu_pc_plus_four_wide_v[64:32] == 33'd0);

    assign is_mul_v = (uop_q.kind == KIND_MULTIPLY);
    assign is_div_v = (uop_q.kind == KIND_DIVIDE);
    assign is_alu_v = (uop_q.kind == KIND_ALU);
    assign is_load_v = (uop_q.kind == KIND_LOAD);
    assign is_store_v = (uop_q.kind == KIND_STORE);
    assign is_branch_v = (uop_q.kind == KIND_BRANCH);
    assign is_jump_v = (uop_q.kind == KIND_JUMP);
    assign is_jalr_v = (uop_q.kind == KIND_JUMP_REGISTER);
    assign is_fence_v = (uop_q.kind == KIND_FENCE);
    assign is_ecall_v = (uop_q.kind == KIND_SYSTEM) && (uop_q.sys_op == SYS_ECALL);
    assign is_ebreak_v = (uop_q.kind == KIND_SYSTEM) && (uop_q.sys_op == SYS_EBREAK);
    assign is_mret_v = (uop_q.kind == KIND_SYSTEM) && (uop_q.sys_op == SYS_MRET);
    assign is_wfi_v = (uop_q.kind == KIND_SYSTEM) && (uop_q.sys_op == SYS_WFI);
    assign is_csr_op_v = (uop_q.kind == KIND_SYSTEM)
        && ((uop_q.sys_op == SYS_CSRRW) || (uop_q.sys_op == SYS_CSRRS)
         || (uop_q.sys_op == SYS_CSRRC) || (uop_q.sys_op == SYS_CSRRWI)
         || (uop_q.sys_op == SYS_CSRRSI) || (uop_q.sys_op == SYS_CSRRCI));

    assign taken_target_v = (is_branch_v && branch_taken_v) || is_jump_v || is_jalr_v;
    assign seq_needed_v = is_alu_v || is_fence_v || is_load_v || is_store_v
        || (is_branch_v && !branch_taken_v);
    assign target_v = is_jalr_v ? (alu_result_v & 64'hfffffffffffffffe) : alu_pc_plus_imm_v;
    assign target_aligned_v = (target_v[1:0] == 2'b00);
    assign target_in_range_v = (target_v[63:32] == 32'd0);
    assign mret_target_aligned_v = (csr_mret_target_v[1:0] == 2'b00);
    assign mret_target_in_range_v = (csr_mret_target_v[63:32] == 32'd0);
    assign wait_wake_v = (state_q == ST_WFI) && !rst
        && ((csr_mie_v & csr_mip_v) != 64'd0);

    assign mem_addr_full_v = alu_result_v;
    assign mem_addr_low_v = mem_addr_full_v[2:0];
    assign mem_alignment_mask_v = mem_alignment_mask(uop_q.mem_op);
    assign mem_misaligned_v = ((mem_addr_low_v & mem_alignment_mask_v) != 3'b000);
    assign mem_lane_mask_v = lane_width_mask(uop_q.mem_op);
    assign mem_byteenable_v = shifted_byteenable(mem_lane_mask_v, mem_addr_low_v);
    assign mem_store_data_v = store_lane_data(rs2_val_q, mem_addr_low_v);
    assign fetch_addr_v = {pc_q[31:3], 3'b000};

    assign csr_check_v = (state_q == ST_EXECUTE) && !rst && is_csr_op_v;
    assign mul_req_valid_v = (state_q == ST_MDU_REQ) && !rst && is_mul_v && seq_ok_v;
    assign div_req_valid_v = (state_q == ST_MDU_REQ) && !rst && is_div_v && seq_ok_v;
    assign mul_resp_ready_v = (state_q == ST_MDU_RESP) && !rst && is_mul_v;
    assign div_resp_ready_v = (state_q == ST_MDU_RESP) && !rst && is_div_v;
    assign mdu_req_accepted_v = ((is_mul_v && mul_req_valid_v && mul_req_ready_v)
                              || (is_div_v && div_req_valid_v && div_req_ready_v));
    assign mdu_resp_valid_v = (is_mul_v && mul_resp_valid_v)
                           || (is_div_v && div_resp_valid_v);
    assign mdu_resp_result_v = is_mul_v ? mul_resp_result_v : div_resp_result_v;

    // Output boundary assignments: registered normal outputs, explicitly
    // suppressed while reset is high (including before the first reset edge).
    // Legacy halt/halt_reason/halt_pc constants are always inactive.
    assign avm_address = rst ? 32'd0 : avm_address_q;
    assign avm_read = rst ? 1'b0 : avm_read_q;
    assign avm_write = rst ? 1'b0 : avm_write_q;
    assign avm_writedata = rst ? 64'd0 : avm_writedata_q;
    assign avm_byteenable = rst ? 8'd0 : avm_byteenable_q;
    assign halt = 1'b0;
    assign halt_reason = 3'd0;
    assign halt_pc = 64'd0;
    assign dbg_value = rst ? 64'd0 : dbg_read_v;

    assign alu_op_v = uop_q.alu_op;
    assign alu_a_sel_v = uop_q.alu_a;
    assign alu_b_sel_v = uop_q.alu_b;
    assign alu_a_in_v = (alu_a_sel_v == ASRC_PC) ? pc_q : rs1_val_q;
    assign alu_b_in_v = (alu_b_sel_v == BSRC_IMM) ? uop_q.immediate : rs2_val_q;

    ingrid_svc_decode u_decode (
        .instr   (instruction_q),
        .decoded (decoded_uop)
    );

    ingrid_svc_regfile #(.REGFILE_STYLE("mlab")) u_regfile (
        .clk      (clk),
        .rst      (rst),
        .rs1      (decoded_uop.rs1),
        .rs2      (decoded_uop.rs2),
        .dbg_addr (dbg_addr),
        .wr_valid (wb_valid_v),
        .wr_rd    (wb_rd_v),
        .wr_data  (wb_data_v),
        .rs1_data (rs1_read_v),
        .rs2_data (rs2_read_v),
        .dbg_data (dbg_read_v)
    );

    ingrid_svc_alu u_alu (
        .op               (alu_op_v),
        .a                (alu_a_in_v),
        .b                (alu_b_in_v),
        .result           (alu_result_v),
        .pc               (pc_q),
        .pc_imm           (uop_q.immediate),
        .pc_plus_imm      (alu_pc_plus_imm_v),
        .pc_plus_four_wide(alu_pc_plus_four_wide_v),
        .branch_op        (uop_q.branch_op),
        .cmp_a            (rs1_val_q),
        .cmp_b            (rs2_val_q),
        .branch_taken     (branch_taken_v)
    );

    ingrid_svc_mul u_mul (
        .clk            (clk),
        .rst            (rst),
        .request_valid  (mul_req_valid_v),
        .request_op     (uop_q.mul_op),
        .request_a      (rs1_val_q),
        .request_b      (rs2_val_q),
        .response_ready (mul_resp_ready_v),
        .request_ready  (mul_req_ready_v),
        .response_valid (mul_resp_valid_v),
        .response_result(mul_resp_result_v)
    );

    ingrid_svc_div u_div (
        .clk            (clk),
        .rst            (rst),
        .request_valid  (div_req_valid_v),
        .request_op     (uop_q.div_op),
        .request_a      (rs1_val_q),
        .request_b      (rs2_val_q),
        .response_ready (div_resp_ready_v),
        .request_ready  (div_req_ready_v),
        .response_valid (div_resp_valid_v),
        .response_result(div_resp_result_v)
    );

    ingrid_svc_csr u_csr (
        .clk              (clk),
        .rst              (rst),
        .csr_check        (csr_check_v),
        .csr_commit       (csr_commit_v),
        .csr_op           (uop_q.sys_op),
        .csr_address      (uop_q.csr_address),
        .csr_source       (rs1_val_q),
        .csr_source_field (uop_q.rs1),
        .csr_rd           (uop_q.rd),
        .trap_valid       (trap_taken_v),
        .trap_cause       (trap_cause_v),
        .trap_pc          (trap_pc_v),
        .trap_tval        (trap_tval_v),
        .mret_valid       (mret_valid_v),
        .irq_software     (irq_software),
        .irq_timer        (irq_timer),
        .irq_external     (irq_external),
        .csr_read_value   (csr_read_value_v),
        .csr_illegal      (csr_illegal_v),
        .interrupt_pending(interrupt_pending_v),
        .interrupt_cause  (interrupt_cause_v),
        .trap_target      (csr_trap_target_v),
        .mret_target      (csr_mret_target_v),
        .mstatus          (csr_mstatus_v),
        .mtvec            (csr_mtvec_v),
        .mepc             (csr_mepc_v),
        .mcause           (csr_mcause_v),
        .mtval            (csr_mtval_v),
        .mie              (csr_mie_v),
        .mip              (csr_mip_v),
        .mscratch         (csr_mscratch_v)
    );

    // Single trap-selection/commit block. It consumes CSR query outputs that
    // do not depend on trap_target; CSR trap_target depends on trap_cause_v
    // and is consumed only by the next-state block below, so no loop forms.
    always_comb begin
        trap_taken_v = 1'b0;
        trap_cause_v = 64'd0;
        trap_tval_v = 64'd0;
        trap_pc_v = pc_q;
        mret_valid_v = 1'b0;
        csr_commit_v = 1'b0;
        wb_valid_v = 1'b0;
        wb_rd_v = 5'd0;
        wb_data_v = 64'd0;

        if (!rst) begin
            priority case (state_q)
                ST_BOUNDARY: begin
                    // Boundary interrupt has priority over fetch checks and
                    // issues no command on the trap edge.
                    if (interrupt_pending_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = interrupt_cause_v;
                        trap_tval_v = 64'd0;
                    end
                end
                ST_FETCH: begin
                    if (!pc_aligned_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = CAUSE_INSN_MISALIGNED;
                        trap_tval_v = pc_q;
                    end else if (!pc_in_range_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = CAUSE_INSN_ACCESS;
                        trap_tval_v = pc_q;
                    end
                end
                ST_EXECUTE: begin
                    // Priority: illegal > ECALL > EBREAK > MRET > CSR > WFI,
                    // then the normal Execute/Compute class checks.
                    if (uop_q.kind == KIND_ILLEGAL || uop_q.kind == KIND_DEAD) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = CAUSE_ILLEGAL;
                        trap_tval_v = {32'b0, instruction_q};
                    end else if (is_ecall_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = CAUSE_ECALL;
                        trap_tval_v = 64'd0;
                    end else if (is_ebreak_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = CAUSE_BREAKPOINT;
                        trap_tval_v = 64'd0;
                    end else if (is_mret_v) begin
                        if (!mret_target_aligned_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_MISALIGNED;
                            trap_tval_v = csr_mret_target_v;
                        end else if (!mret_target_in_range_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_ACCESS;
                            trap_tval_v = csr_mret_target_v;
                        end else begin
                            mret_valid_v = 1'b1;
                        end
                    end else if (is_csr_op_v) begin
                        // CSR illegal precedes next-PC overflow.
                        if (csr_illegal_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_ILLEGAL;
                            trap_tval_v = {32'b0, instruction_q};
                        end else if (!seq_ok_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_ACCESS;
                            trap_tval_v = pc_plus_four_v;
                        end else begin
                            csr_commit_v = 1'b1;
                            if (uop_q.rd != 5'd0) begin
                                wb_valid_v = 1'b1;
                                wb_rd_v = uop_q.rd;
                                wb_data_v = csr_read_value_v;
                            end
                        end
                    end else if (is_wfi_v) begin
                        if (!seq_ok_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_ACCESS;
                            trap_tval_v = pc_plus_four_v;
                        end
                    end else begin
                        // Taken branch/JAL/JALR target check alignment first
                        // then range; untaken/ALU/LoadStore/FENCE next-PC check.
                        if (taken_target_v && !target_aligned_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_MISALIGNED;
                            trap_tval_v = target_v;
                        end else if (taken_target_v && !target_in_range_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_ACCESS;
                            trap_tval_v = target_v;
                        end else if (!taken_target_v && seq_needed_v && !seq_ok_v) begin
                            trap_taken_v = 1'b1;
                            trap_cause_v = CAUSE_INSN_ACCESS;
                            trap_tval_v = pc_plus_four_v;
                        end else if ((is_jump_v || is_jalr_v) && uop_q.rd != 5'd0) begin
                            wb_valid_v = 1'b1;
                            wb_rd_v = uop_q.rd;
                            wb_data_v = pc_plus_four_v;
                        end else if (is_alu_v && uop_q.rd != 5'd0) begin
                            wb_valid_v = 1'b1;
                            wb_rd_v = uop_q.rd;
                            wb_data_v = alu_result_v;
                        end
                    end
                end
                ST_MEM: begin
                    if (mem_addr_full_v[63:32] != 32'd0) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = is_store_v ? CAUSE_STORE_ACCESS : CAUSE_LOAD_ACCESS;
                        trap_tval_v = mem_addr_full_v;
                    end else if (mem_misaligned_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = is_store_v ? CAUSE_STORE_MISALIGNED : CAUSE_LOAD_MISALIGNED;
                        trap_tval_v = mem_addr_full_v;
                    end
                end
                ST_MEM_WAIT: begin
                    if (mem_rsp_valid_q && uop_q.rd != 5'd0) begin
                        wb_valid_v = 1'b1;
                        wb_rd_v = uop_q.rd;
                        wb_data_v = load_lane_value(mem_rsp_data_q, mem_addr_low_v, uop_q.mem_op);
                    end
                end
                ST_MDU_REQ: begin
                    if (!seq_ok_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = CAUSE_INSN_ACCESS;
                        trap_tval_v = pc_plus_four_v;
                    end
                end
                ST_MDU_RESP: begin
                    if (mdu_resp_valid_v && uop_q.rd != 5'd0) begin
                        wb_valid_v = 1'b1;
                        wb_rd_v = uop_q.rd;
                        wb_data_v = mdu_resp_result_v;
                    end
                end
                ST_WFI: begin
                    // Wake on (mie & mip) != 0 independent of global MIE.
                    // With MIE set this wake takes interrupt trap at WFI+4;
                    // with MIE clear it resumes at WFI+4 without trap updates.
                    if (wait_wake_v && interrupt_pending_v) begin
                        trap_taken_v = 1'b1;
                        trap_cause_v = interrupt_cause_v;
                        trap_tval_v = 64'd0;
                        trap_pc_v = pc_plus_four_v;
                    end
                end
                default: ;
            endcase
        end
    end

    // Next-state action block. Uses trap selection results and CSR trap_target
    // (computed combinationally from trap_cause_v) without feeding trap_target
    // back into selection. Registered outputs and state registers update on
    // the rising edge; reset has priority in the sequential block below.
    always_comb begin
        next_state_v = ST_BOUNDARY;
        next_pc_v = pc_q;
        next_instruction_v = instruction_q;
        next_uop_v = uop_q;
        next_rs1_val_v = rs1_val_q;
        next_rs2_val_v = rs2_val_q;
        next_mem_rsp_data_v = 64'd0;
        next_mem_rsp_valid_v = 1'b0;
        next_mem_store_accepted_v = 1'b0;
        next_avm_address_v = 32'd0;
        next_avm_read_v = 1'b0;
        next_avm_write_v = 1'b0;
        next_avm_writedata_v = 64'd0;
        next_avm_byteenable_v = 8'd0;

        priority case (state_q)
            ST_BOUNDARY: begin
                if (trap_taken_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = csr_trap_target_v;
                end else if (!rst) begin
                    next_state_v = ST_FETCH;
                end
            end
            ST_FETCH: begin
                if (trap_taken_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = csr_trap_target_v;
                end else if (!rst) begin
                    next_state_v = ST_FETCH_WAIT;
                    next_avm_address_v = fetch_addr_v;
                    next_avm_read_v = 1'b1;
                    next_avm_byteenable_v = pc_q[2] ? 8'hF0 : 8'h0F;
                end
            end
            ST_FETCH_WAIT: begin
                if (avm_read_q) begin
                    if (avm_waitrequest) begin
                        // Hold the registered command stable through stall.
                        next_avm_address_v = avm_address_q;
                        next_avm_read_v = avm_read_q;
                        next_avm_write_v = avm_write_q;
                        next_avm_writedata_v = avm_writedata_q;
                        next_avm_byteenable_v = avm_byteenable_q;
                        next_state_v = ST_FETCH_WAIT;
                    end else if (avm_readdatavalid) begin
                        next_instruction_v = fetch_instruction(avm_readdata, pc_q[2]);
                        next_state_v = ST_DECODE;
                    end else begin
                        next_state_v = ST_FETCH_WAIT;
                    end
                end else if (avm_readdatavalid) begin
                    next_instruction_v = fetch_instruction(avm_readdata, pc_q[2]);
                    next_state_v = ST_DECODE;
                end else begin
                    next_state_v = ST_FETCH_WAIT;
                end
            end
            ST_DECODE: begin
                next_uop_v = decoded_uop;
                next_rs1_val_v = rs1_read_v;
                next_rs2_val_v = rs2_read_v;
                next_state_v = ST_EXECUTE;
            end
            ST_EXECUTE: begin
                if (trap_taken_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = csr_trap_target_v;
                end else if (mret_valid_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = csr_mret_target_v;
                end else if (csr_commit_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = pc_plus_four_v;
                end else if (is_wfi_v) begin
                    next_state_v = ST_WFI;
                end else if (is_mul_v || is_div_v) begin
                    next_state_v = ST_MDU_REQ;
                end else if (is_load_v || is_store_v) begin
                    next_state_v = ST_MEM;
                end else begin
                    next_state_v = ST_BOUNDARY;
                    if (is_jump_v || is_jalr_v || (is_branch_v && branch_taken_v)) begin
                        next_pc_v = target_v;
                    end else if (is_alu_v || is_fence_v || is_branch_v) begin
                        next_pc_v = pc_plus_four_v;
                    end
                end
            end
            ST_MEM: begin
                if (trap_taken_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = csr_trap_target_v;
                end else begin
                    next_state_v = ST_MEM_ISSUE;
                end
            end
            ST_MEM_ISSUE: begin
                next_state_v = ST_MEM_WAIT;
                next_avm_address_v = {mem_addr_full_v[31:3], 3'b000};
                next_avm_byteenable_v = mem_byteenable_v;
                if (is_store_v) begin
                    next_avm_write_v = 1'b1;
                    next_avm_writedata_v = mem_store_data_v;
                end else begin
                    next_avm_read_v = 1'b1;
                end
            end
            ST_MEM_WAIT: begin
                if (mem_rsp_valid_q || mem_store_accepted_q) begin
                    // One completion cycle after acceptance/response latch, so
                    // same-edge responses still defer retirement to the next
                    // edge (keeps interrupt sampling at the next boundary).
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = pc_plus_four_v;
                end else if (avm_read_q || avm_write_q) begin
                    if (avm_waitrequest) begin
                        next_avm_address_v = avm_address_q;
                        next_avm_read_v = avm_read_q;
                        next_avm_write_v = avm_write_q;
                        next_avm_writedata_v = avm_writedata_q;
                        next_avm_byteenable_v = avm_byteenable_q;
                        next_state_v = ST_MEM_WAIT;
                    end else begin
                        if (avm_write_q) begin
                            next_mem_store_accepted_v = 1'b1;
                            next_state_v = ST_MEM_WAIT;
                        end else if (avm_readdatavalid) begin
                            next_mem_rsp_data_v = avm_readdata;
                            next_mem_rsp_valid_v = 1'b1;
                            next_state_v = ST_MEM_WAIT;
                        end else begin
                            next_state_v = ST_MEM_WAIT;
                        end
                    end
                end else begin
                    if (avm_readdatavalid) begin
                        next_mem_rsp_data_v = avm_readdata;
                        next_mem_rsp_valid_v = 1'b1;
                    end
                    next_state_v = ST_MEM_WAIT;
                end
            end
            ST_MDU_REQ: begin
                if (trap_taken_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = csr_trap_target_v;
                end else if (mdu_req_accepted_v) begin
                    next_state_v = ST_MDU_RESP;
                end else begin
                    next_state_v = ST_MDU_REQ;
                end
            end
            ST_MDU_RESP: begin
                if (mdu_resp_valid_v) begin
                    next_state_v = ST_BOUNDARY;
                    next_pc_v = pc_plus_four_v;
                end else begin
                    next_state_v = ST_MDU_RESP;
                end
            end
            ST_WFI: begin
                if (wait_wake_v) begin
                    next_state_v = ST_BOUNDARY;
                    if (trap_taken_v) begin
                        next_pc_v = csr_trap_target_v;
                    end else begin
                        next_pc_v = pc_plus_four_v;
                    end
                end else begin
                    next_state_v = ST_WFI;
                end
            end
            default: begin
                next_state_v = ST_BOUNDARY;
            end
        endcase
    end
    // Registered core state, transaction flags, and Avalon outputs.
    // Synchronous active-high reset has priority over every action.
    always_ff @(posedge clk) begin
        if (rst) begin
            state_q <= ST_BOUNDARY;
            pc_q <= 64'd0;
            instruction_q <= 32'd0;
            uop_q <= '0;
            rs1_val_q <= 64'd0;
            rs2_val_q <= 64'd0;
            mem_rsp_data_q <= 64'd0;
            mem_rsp_valid_q <= 1'b0;
            mem_store_accepted_q <= 1'b0;
            avm_address_q <= 32'd0;
            avm_read_q <= 1'b0;
            avm_write_q <= 1'b0;
            avm_writedata_q <= 64'd0;
            avm_byteenable_q <= 8'd0;
        end else begin
            state_q <= next_state_v;
            pc_q <= next_pc_v;
            instruction_q <= next_instruction_v;
            uop_q <= next_uop_v;
            rs1_val_q <= next_rs1_val_v;
            rs2_val_q <= next_rs2_val_v;
            mem_rsp_data_q <= next_mem_rsp_data_v;
            mem_rsp_valid_q <= next_mem_rsp_valid_v;
            mem_store_accepted_q <= next_mem_store_accepted_v;
            avm_address_q <= next_avm_address_v;
            avm_read_q <= next_avm_read_v;
            avm_write_q <= next_avm_write_v;
            avm_writedata_q <= next_avm_writedata_v;
            avm_byteenable_q <= next_avm_byteenable_v;
        end
    end

    // Simulation-only guarded SVA. Hidden from Quartus by `ifndef SYNTHESIS`
    // and translate_off directives; Verilator/Questa execute the checks.
`ifndef SYNTHESIS
    // synthesis translate_off
    // synopsys translate_off
    property p_at_most_one_command;
        @(posedge clk) disable iff (rst)
        !(avm_read_q && avm_write_q);
    endproperty
    assert property (p_at_most_one_command);

    property p_reset_suppresses_commands;
        @(posedge clk)
        rst |-> !(avm_read || avm_write);
    endproperty
    assert property (p_reset_suppresses_commands);

    property p_wfi_no_command;
        @(posedge clk) disable iff (rst)
        (state_q == ST_WFI) |-> !(avm_read || avm_write);
    endproperty
    assert property (p_wfi_no_command);

    property p_command_stable_under_stall;
        @(posedge clk) disable iff (rst)
        $past(avm_waitrequest && (avm_read_q || avm_write_q))
        |-> $stable({avm_address_q, avm_read_q, avm_write_q,
                     avm_writedata_q, avm_byteenable_q});
    endproperty
    assert property (p_command_stable_under_stall);

    property p_no_command_on_trap_redirect;
        @(posedge clk) disable iff (rst)
        trap_taken_v |-> !(next_avm_read_v || next_avm_write_v);
    endproperty
    assert property (p_no_command_on_trap_redirect);
    // synthesis translate_on
    // synopsys translate_on
`endif
endmodule

`default_nettype wire
