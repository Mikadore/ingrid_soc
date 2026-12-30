`default_nettype none
import ingrid_svc_pkg::sys_op_e;

// Thin flat-port DUT for the internal CSR/trap/MRET/interrupt unit suite.
module ingrid_svc_csr_dut (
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
    ingrid_svc_csr u_csr (
        .clk (clk), .rst (rst),
        .csr_check (csr_check), .csr_commit (csr_commit), .csr_op (csr_op),
        .csr_address (csr_address), .csr_source (csr_source),
        .csr_source_field (csr_source_field), .csr_rd (csr_rd),
        .trap_valid (trap_valid), .trap_cause (trap_cause),
        .trap_pc (trap_pc), .trap_tval (trap_tval),
        .mret_valid (mret_valid),
        .irq_software (irq_software), .irq_timer (irq_timer),
        .irq_external (irq_external),
        .csr_read_value (csr_read_value), .csr_illegal (csr_illegal),
        .interrupt_pending (interrupt_pending),
        .interrupt_cause (interrupt_cause), .trap_target (trap_target),
        .mret_target (mret_target), .mstatus (mstatus), .mtvec (mtvec),
        .mepc (mepc), .mcause (mcause), .mtval (mtval), .mie (mie),
        .mip (mip), .mscratch (mscratch)
    );
endmodule

`default_nettype wire
