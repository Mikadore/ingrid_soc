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
    output logic        clint_soft_rst
);
    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        core_released;
    logic        restart_req;
    logic        reset_phase_go;
    logic        drain_ack;
    logic        reset_ack;
    logic [2:0]  drain_stage_gray;

    assign status_halt = core_halt;
    assign status_reason = core_halt_reason;
    assign status_pc = core_halt_pc;
    assign status_core_released = core_released;

    ingrid_spade_core_wrapper u_wrapper (
        .clk               (clk40),
        .rst               (base_reset),
        .core_release      (core_release),
        .restart_req       (restart_req),
        .reset_phase_go    (reset_phase_go),
        // No peripheral interrupts in this bring-up-only top; the mailbox
        // and UART vector is exercised by the separate boot-slice simulation.
        .irq_external      (2'b00),
        .irq_software      (1'b0),
        .irq_timer         (1'b0),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .avm_address       (avm_address),
        .avm_read          (avm_read),
        .avm_write         (avm_write),
        .avm_writedata     (avm_writedata),
        .avm_byteenable    (avm_byteenable),
        .halt              (core_halt),
        .halt_reason       (core_halt_reason),
        .halt_pc           (core_halt_pc),
        .core_released     (core_released),
        .drain_ack         (drain_ack),
        .reset_ack         (reset_ack),
        .drain_stage_gray  (drain_stage_gray),
        .uart_soft_rst     (uart_soft_rst),
        .clint_soft_rst    (clint_soft_rst),
        .dbg_addr          (5'b0),
        .dbg_value         ()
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
