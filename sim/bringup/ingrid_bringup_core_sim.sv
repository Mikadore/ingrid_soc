// Simulation-only integration top for the bring-up register block and the
// Spade core wrapper.  The two clocks are independent so Cocotb can exercise
// the 40 MHz -> 50 MHz status transfer and warm-restart handshake with
// arbitrary phase relationships.
module ingrid_bringup_core_sim (
    input  logic        clk50,
    input  logic        clk40,
    input  logic        base_reset,

    // Core Avalon-MM master (connected to the Cocotb memory responder).
    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,
    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,

    // Bring-up Avalon-MM slave (connected to the Cocotb register master).
    input  logic [5:0]  s0_address,
    input  logic        s0_read,
    input  logic        s0_write,
    input  logic [31:0] s0_writedata,
    input  logic [3:0]  s0_byteenable,
    output logic [31:0] s0_readdata,

    // Observed internal status/control for assertions.
    output logic        status_halt,
    output logic [2:0]  status_reason,
    output logic [63:0] status_pc,
    output logic        status_core_released,
    output logic        core_release,
    output logic        mbox_soft_rst,
    output logic        uart_soft_rst,
    output logic        clint_soft_rst,
    output logic        cache_ctrl_soft_rst
);
    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        core_released;
    logic        restart_req;
    logic        reset_phase_go;
    logic        drain_ack;
    logic        reset_ack;
    logic [3:0]  drain_stage_gray;

    logic        maint_drain_req;
    logic        maint_drain_force;
    logic        maint_inval_req;
    logic        maint_ack;
    logic        maint_busy;
    logic        maint_err_timeout;
    logic        ddr_dirty;
    logic [7:0]  dirty_bank_mask;
    logic        err_protocol_pulse;
    logic        err_unmapped_pulse;

    assign status_halt = core_halt;
    assign status_reason = core_halt_reason;
    assign status_pc = core_halt_pc;
    assign status_core_released = core_released;

    ingrid_spade_core_wrapper u_wrapper (
        .clk                   (clk40),
        .rst                   (base_reset),
        .core_release          (core_release),
        .restart_req           (restart_req),
        .reset_phase_go        (reset_phase_go),
        // No peripheral interrupts in this bring-up-only top; the mailbox
        // and UART vector is exercised by the separate boot-slice simulation.
        .irq_m_external        (1'b0),
        .irq_s_external        (1'b0),
        .irq_software          (1'b0),
        .irq_timer             (1'b0),
        .mtime_value           (64'd0),
        .avm_waitrequest       (avm_waitrequest),
        .avm_readdata          (avm_readdata),
        .avm_readdatavalid     (avm_readdatavalid),
        .avm_address           (avm_address),
        .avm_read              (avm_read),
        .avm_write             (avm_write),
        .avm_writedata         (avm_writedata),
        .avm_byteenable        (avm_byteenable),
        .avm_ddr_waitrequest   (1'b0),
        .avm_ddr_readdata      (256'b0),
        .avm_ddr_readdatavalid (1'b0),
        .avm_ddr_address       (),
        .avm_ddr_burstcount    (),
        .avm_ddr_read          (),
        .avm_ddr_write         (),
        .avm_ddr_writedata     (),
        .avm_ddr_byteenable    (),
        .halt                  (core_halt),
        .halt_reason           (core_halt_reason),
        .halt_pc               (core_halt_pc),
        .core_released         (core_released),
        .drain_ack             (drain_ack),
        .reset_ack             (reset_ack),
        .drain_stage_gray      (drain_stage_gray),
        .uart_soft_rst         (uart_soft_rst),
        .clint_soft_rst        (clint_soft_rst),
        .cache_ctrl_soft_rst   (cache_ctrl_soft_rst),
        .plic_soft_rst         (),
        .hdmi_soft_rst         (),
        .maint_drain_req       (maint_drain_req),
        .maint_drain_force     (maint_drain_force),
        .maint_inval_req       (maint_inval_req),
        .maint_ack             (maint_ack),
        .maint_busy            (maint_busy),
        .maint_err_timeout     (maint_err_timeout),
        .ddr_dirty             (ddr_dirty),
        .dirty_bank_mask       (dirty_bank_mask),
        .err_protocol_pulse    (err_protocol_pulse),
        .err_unmapped_pulse    (err_unmapped_pulse),
        .dbg_addr              (5'b0),
        .dbg_value             ()
    );

    ingrid_cache_ctrl u_cache_ctrl (
        .clk_core           (clk40),
        .reset_core         (base_reset),
        .soft_reset         (cache_ctrl_soft_rst),
        .s0_address         (8'b0),
        .s0_read            (1'b0),
        .s0_write           (1'b0),
        .s0_writedata       (64'b0),
        .s0_byteenable      (8'b0),
        .s0_readdata        (),
        .s0_waitrequest     (),
        .s0_readdatavalid   (),
        .clk_hps            (clk50),
        .reset_hps          (base_reset),
        .s1_address         (8'b0),
        .s1_read            (1'b0),
        .s1_write           (1'b0),
        .s1_writedata       (32'b0),
        .s1_byteenable      (4'b0),
        .s1_readdata        (),
        .maint_drain_req    (maint_drain_req),
        .maint_drain_force  (maint_drain_force),
        .maint_inval_req    (maint_inval_req),
        .maint_ack          (maint_ack),
        .maint_busy         (maint_busy),
        .maint_err_timeout  (maint_err_timeout),
        .ddr_dirty          (ddr_dirty),
        .dirty_bank_mask    (dirty_bank_mask),
        .err_protocol_pulse (err_protocol_pulse),
        .err_unmapped_pulse (err_unmapped_pulse)
    );

    ingrid_bringup u_bringup (
        .clk              (clk50),
        .reset            (base_reset),
        .halt             (core_halt),
        .halt_reason      (core_halt_reason),
        .halt_pc          (core_halt_pc),
        .core_released    (core_released),
        .drain_ack        (drain_ack),
        .reset_ack        (reset_ack),
        .drain_stage_gray (drain_stage_gray),
        .core_release     (core_release),
        .restart_req      (restart_req),
        .reset_phase_go   (reset_phase_go),
        .mbox_soft_rst    (mbox_soft_rst),
        .s0_address       (s0_address),
        .s0_read          (s0_read),
        .s0_write         (s0_write),
        .s0_writedata     (s0_writedata),
        .s0_byteenable    (s0_byteenable),
        .s0_readdata      (s0_readdata)
    );
endmodule
