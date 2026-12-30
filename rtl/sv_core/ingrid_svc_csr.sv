`default_nettype none
import ingrid_svc_pkg::CSR_MCAUSE;
import ingrid_svc_pkg::CSR_MEPC;
import ingrid_svc_pkg::CSR_MIE;
import ingrid_svc_pkg::CSR_MIP;
import ingrid_svc_pkg::CSR_MSCRATCH;
import ingrid_svc_pkg::CSR_MSTATUS;
import ingrid_svc_pkg::CSR_MTVAL;
import ingrid_svc_pkg::CSR_MTVEC;
import ingrid_svc_pkg::IRQ_CAUSE_EXT;
import ingrid_svc_pkg::IRQ_CAUSE_SW;
import ingrid_svc_pkg::IRQ_CAUSE_TIMER;
import ingrid_svc_pkg::IRQ_PENDING_EXT;
import ingrid_svc_pkg::IRQ_PENDING_SW;
import ingrid_svc_pkg::IRQ_PENDING_TIMER;
import ingrid_svc_pkg::SYS_CSRRC;
import ingrid_svc_pkg::SYS_CSRRCI;
import ingrid_svc_pkg::SYS_CSRRS;
import ingrid_svc_pkg::SYS_CSRRSI;
import ingrid_svc_pkg::SYS_CSRRW;
import ingrid_svc_pkg::SYS_CSRRWI;
import ingrid_svc_pkg::sys_op_e;

// M-mode CSR storage, query/write semantics and trap/interrupt bookkeeping
// (docs/18 sections 3.1, 5 and 6). Query outputs are combinational and remain
// responsive during reset; state updates only on the clock with priority
// rst > trap_valid > mret_valid > csr_commit. `mip` is a live combinational
// view of the three synchronous IRQ inputs and has no stored state.
module ingrid_svc_csr (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic        csr_check,
    input  wire logic        csr_commit,
    input  wire sys_op_e     csr_op,
    input  wire logic [11:0] csr_address,
    input  wire logic [63:0] csr_source,
    input  wire logic [4:0]  csr_source_field,
    input  wire logic [4:0]  csr_rd,
    input  wire logic        trap_valid,
    input  wire logic [63:0] trap_cause,
    input  wire logic [63:0] trap_pc,
    input  wire logic [63:0] trap_tval,
    input  wire logic        mret_valid,
    input  wire logic        irq_software,
    input  wire logic        irq_timer,
    input  wire logic        irq_external,
    output logic [63:0] csr_read_value,
    output logic        csr_illegal,
    output logic        interrupt_pending,
    output logic [63:0] interrupt_cause,
    output logic [63:0] trap_target,
    output logic [63:0] mret_target,
    output logic [63:0] mstatus,
    output logic [63:0] mtvec,
    output logic [63:0] mepc,
    output logic [63:0] mcause,
    output logic [63:0] mtval,
    output logic [63:0] mie,
    output logic [63:0] mip,
    output logic [63:0] mscratch
);
    localparam logic [63:0] MSTATUS_MPP_FIXED = 64'h0000000000001800;
    localparam logic [63:0] ADDR_MASK = 64'hfffffffffffffffc;

    logic [63:0] mstatus_q, mtvec_q, mepc_q, mcause_q, mtval_q, mie_q, mscratch_q;
    logic        is_csr_op_v, is_immediate_op_v, is_read_write_op_v;
    logic        address_supported_v;
    logic [63:0] selected_read_v, mip_value_v;
    logic [63:0] source_value_v, write_base_value_v;
    logic        write_enabled_v, commit_allowed_v;
    logic        csr_illegal_v;
    logic        commit_mstatus_v, commit_mie_v, commit_mtvec_v, commit_mscratch_v;
    logic        commit_mepc_v, commit_mcause_v, commit_mtval_v;
    logic [63:0] mstatus_write_value_v, mie_write_value_v;
    logic [63:0] mtvec_write_value_v, mepc_write_value_v;
    logic [63:0] trap_mstatus_value_v, mret_mstatus_value_v;
    logic [63:0] mtvec_base_v, vector_offset_v, trap_target_sum_v;
    logic [63:0] enabled_pending_v;

    always_comb begin
        is_csr_op_v = (csr_op == SYS_CSRRW) || (csr_op == SYS_CSRRS)
                   || (csr_op == SYS_CSRRC) || (csr_op == SYS_CSRRWI)
                   || (csr_op == SYS_CSRRSI) || (csr_op == SYS_CSRRCI);
        is_immediate_op_v = (csr_op == SYS_CSRRWI) || (csr_op == SYS_CSRRSI)
                         || (csr_op == SYS_CSRRCI);
        is_read_write_op_v = (csr_op == SYS_CSRRW) || (csr_op == SYS_CSRRWI);
        address_supported_v = (csr_address == CSR_MSTATUS)
                           || (csr_address == CSR_MIE)
                           || (csr_address == CSR_MTVEC)
                           || (csr_address == CSR_MSCRATCH)
                           || (csr_address == CSR_MEPC)
                           || (csr_address == CSR_MCAUSE)
                           || (csr_address == CSR_MTVAL)
                           || (csr_address == CSR_MIP);
    end

    assign mip_value_v = (irq_software ? IRQ_PENDING_SW : 64'd0)
                       | (irq_timer ? IRQ_PENDING_TIMER : 64'd0)
                       | (irq_external ? IRQ_PENDING_EXT : 64'd0);

    always_comb begin
        priority case (csr_address)
            CSR_MSTATUS: selected_read_v = mstatus_q;
            CSR_MIE: selected_read_v = mie_q;
            CSR_MTVEC: selected_read_v = mtvec_q;
            CSR_MSCRATCH: selected_read_v = mscratch_q;
            CSR_MEPC: selected_read_v = mepc_q;
            CSR_MCAUSE: selected_read_v = mcause_q;
            CSR_MTVAL: selected_read_v = mtval_q;
            CSR_MIP: selected_read_v = mip_value_v;
            default: selected_read_v = 64'd0;
        endcase
    end

    assign csr_illegal_v = csr_check && (!is_csr_op_v || !address_supported_v);
    assign csr_illegal = csr_illegal_v;
    assign csr_read_value = (csr_check && !csr_illegal_v
                              && !(is_read_write_op_v && csr_rd == 5'd0))
                           ? selected_read_v : 64'd0;

    assign source_value_v = is_immediate_op_v
        ? {59'b0, csr_source_field} : csr_source;
    assign write_enabled_v = (csr_op == SYS_CSRRW) || (csr_op == SYS_CSRRWI)
        || (((csr_op == SYS_CSRRS) || (csr_op == SYS_CSRRC)
          || (csr_op == SYS_CSRRSI) || (csr_op == SYS_CSRRCI))
            && (csr_source_field != 5'd0));
    assign write_base_value_v = (csr_op == SYS_CSRRW || csr_op == SYS_CSRRWI)
        ? source_value_v
        : ((csr_op == SYS_CSRRS || csr_op == SYS_CSRRSI)
           ? (selected_read_v | source_value_v)
           : ((csr_op == SYS_CSRRC || csr_op == SYS_CSRRCI)
              ? (selected_read_v & ~source_value_v) : selected_read_v));

    assign commit_allowed_v = csr_check && csr_commit && !csr_illegal_v
        && write_enabled_v && !trap_valid && !mret_valid;
    assign commit_mstatus_v = commit_allowed_v && (csr_address == CSR_MSTATUS);
    assign commit_mie_v = commit_allowed_v && (csr_address == CSR_MIE);
    assign commit_mtvec_v = commit_allowed_v && (csr_address == CSR_MTVEC);
    assign commit_mscratch_v = commit_allowed_v && (csr_address == CSR_MSCRATCH);
    assign commit_mepc_v = commit_allowed_v && (csr_address == CSR_MEPC);
    assign commit_mcause_v = commit_allowed_v && (csr_address == CSR_MCAUSE);
    assign commit_mtval_v = commit_allowed_v && (csr_address == CSR_MTVAL);

    assign mstatus_write_value_v = MSTATUS_MPP_FIXED
        | (write_base_value_v & 64'h0000000000000088);
    assign mie_write_value_v = write_base_value_v & 64'h0000000000000888;
    assign mtvec_write_value_v = (write_base_value_v & ADDR_MASK)
        | ((write_base_value_v[1:0] == 2'd1) ? 64'd1 : 64'd0);
    assign mepc_write_value_v = write_base_value_v & ADDR_MASK;

    assign trap_mstatus_value_v = MSTATUS_MPP_FIXED
        | ((mstatus_q[3] && 1'b1) ? 64'h0000000000000080 : 64'd0);
    assign mret_mstatus_value_v = MSTATUS_MPP_FIXED
        | 64'h0000000000000080
        | ((mstatus_q[7] && 1'b1) ? 64'h0000000000000008 : 64'd0);

    always_ff @(posedge clk) begin
        if (rst) begin
            mstatus_q <= MSTATUS_MPP_FIXED;
            mtvec_q <= 64'd0;
            mepc_q <= 64'd0;
            mcause_q <= 64'd0;
            mtval_q <= 64'd0;
            mie_q <= 64'd0;
            mscratch_q <= 64'd0;
        end else if (trap_valid) begin
            mstatus_q <= trap_mstatus_value_v;
            mepc_q <= trap_pc & ADDR_MASK;
            mcause_q <= trap_cause;
            mtval_q <= trap_tval;
        end else if (mret_valid) begin
            mstatus_q <= mret_mstatus_value_v;
        end else begin
            if (commit_mstatus_v) mstatus_q <= mstatus_write_value_v;
            if (commit_mie_v) mie_q <= mie_write_value_v;
            if (commit_mtvec_v) mtvec_q <= mtvec_write_value_v;
            if (commit_mscratch_v) mscratch_q <= write_base_value_v;
            if (commit_mepc_v) mepc_q <= mepc_write_value_v;
            if (commit_mcause_v) mcause_q <= write_base_value_v;
            if (commit_mtval_v) mtval_q <= write_base_value_v;
        end
    end

    assign mstatus = mstatus_q;
    assign mtvec = mtvec_q;
    assign mepc = mepc_q;
    assign mcause = mcause_q;
    assign mtval = mtval_q;
    assign mie = mie_q;
    assign mscratch = mscratch_q;
    assign mip = mip_value_v;
    assign mret_target = mepc_q;

    // Enabled-pending priority: external (11) > software (3) > timer (7).
    assign enabled_pending_v = mie_q & mip_value_v;
    assign interrupt_pending = mstatus_q[3] && (enabled_pending_v != 64'd0);
    always_comb begin
        interrupt_cause = 64'd0;
        if ((enabled_pending_v & IRQ_PENDING_EXT) != 64'd0) begin
            interrupt_cause = IRQ_CAUSE_EXT;
        end else if ((enabled_pending_v & IRQ_PENDING_SW) != 64'd0) begin
            interrupt_cause = IRQ_CAUSE_SW;
        end else if ((enabled_pending_v & IRQ_PENDING_TIMER) != 64'd0) begin
            interrupt_cause = IRQ_CAUSE_TIMER;
        end
    end

    // Trap target uses pre-trap mtvec; vectored mode applies only when the
    // cause is an interrupt (bit 63 set), synchronous exceptions use base.
    always_comb begin
        mtvec_base_v = mtvec_q & ADDR_MASK;
        vector_offset_v = (trap_cause & 64'h7fffffffffffffff) << 2;
        trap_target_sum_v = mtvec_base_v + vector_offset_v;
        trap_target = ((mtvec_q[1:0] == 2'b01) && trap_cause[63])
            ? trap_target_sum_v : mtvec_base_v;
    end
endmodule

`default_nettype wire
