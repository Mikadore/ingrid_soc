`default_nettype none
import ingrid_svc_pkg::state_e;

// Probe wrapper for internal core verification. The boundary ports are a
// straight pass-through of ingrid_svc_core; the extra observation outputs are
// simulation-only hierarchical reads of action/state registers. Verilator and
// Questa resolve these references; synthesis never compiles this top.
module ingrid_svc_core_probe (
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
    output logic [63:0] dbg_value,
    output state_e      state_obs,
    output logic        trap_taken_obs,
    output logic [63:0] trap_cause_obs,
    output logic [63:0] trap_tval_obs,
    output logic [63:0] trap_pc_obs,
    output logic        mret_valid_obs,
    output logic        csr_commit_obs,
    output logic        wb_valid_obs,
    output logic [4:0]  wb_rd_obs,
    output logic [63:0] wb_data_obs,
    output logic        mdu_req_valid_obs,
    output logic        mdu_req_accepted_obs,
    output logic        wait_wake_obs,
    output logic        mem_rsp_valid_obs,
    output logic        mem_store_accepted_obs
);
    ingrid_svc_core u_core (
        .clk (clk), .rst (rst),
        .avm_waitrequest (avm_waitrequest),
        .avm_readdata (avm_readdata), .avm_readdatavalid (avm_readdatavalid),
        .irq_software (irq_software), .irq_timer (irq_timer),
        .irq_external (irq_external), .dbg_addr (dbg_addr),
        .avm_address (avm_address), .avm_read (avm_read),
        .avm_write (avm_write), .avm_writedata (avm_writedata),
        .avm_byteenable (avm_byteenable),
        .halt (halt), .halt_reason (halt_reason), .halt_pc (halt_pc),
        .dbg_value (dbg_value)
    );

    assign state_obs = u_core.state_q;
    assign trap_taken_obs = u_core.trap_taken_v;
    assign trap_cause_obs = u_core.trap_cause_v;
    assign trap_tval_obs = u_core.trap_tval_v;
    assign trap_pc_obs = u_core.trap_pc_v;
    assign mret_valid_obs = u_core.mret_valid_v;
    assign csr_commit_obs = u_core.csr_commit_v;
    assign wb_valid_obs = u_core.wb_valid_v;
    assign wb_rd_obs = u_core.wb_rd_v;
    assign wb_data_obs = u_core.wb_data_v;
    assign mdu_req_valid_obs = u_core.mul_req_valid_v || u_core.div_req_valid_v;
    assign mdu_req_accepted_obs = u_core.mdu_req_accepted_v;
    assign wait_wake_obs = u_core.wait_wake_v;
    assign mem_rsp_valid_obs = u_core.mem_rsp_valid_q;
    assign mem_store_accepted_obs = u_core.mem_store_accepted_q;
endmodule

`default_nettype wire
