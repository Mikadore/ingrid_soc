// Two-clock vertical-slice simulation top for the HPS boot milestone
// (docs/19), RISC-V-to-HPS mailbox IRQ, repeatable warm core restart, and
// DDR3 main memory via Spade `ingrid_cache_l1_v0` + `ingrid_cache_ctrl`:
// the Spade core wrapper, bring-up block, cache_ctrl, mailbox, UART, and
// CLINT across independent clk40 and clk50 clocks.
module ingrid_boot_slice_sim #(
    parameter logic [15:0] UART_BAUD_DIVISOR = ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR
) (
    input  logic         clk40,
    input  logic         clk50,
    input  logic         base_reset,

    // Core low-bus Avalon-MM master (bench-modeled 32 KiB BRAM + peripheral bridge).
    input  logic         avm_waitrequest,
    input  logic [63:0]  avm_readdata,
    input  logic         avm_readdatavalid,
    output logic [31:0]  avm_address,
    output logic         avm_read,
    output logic         avm_write,
    output logic [63:0]  avm_writedata,
    output logic [7:0]   avm_byteenable,

    // Core direct 256-bit Avalon-MM DDR master (WORDS addressing, 0x3000_0000..0x33FF_FFFF).
    input  logic         avm_ddr_waitrequest,
    input  logic [255:0] avm_ddr_readdata,
    input  logic         avm_ddr_readdatavalid,
    output logic [26:0]  avm_ddr_address,
    output logic [7:0]   avm_ddr_burstcount,
    output logic         avm_ddr_read,
    output logic         avm_ddr_write,
    output logic [255:0] avm_ddr_writedata,
    output logic [31:0]  avm_ddr_byteenable,

    // Mailbox core-side view (bench drives it as the modeled clock crossing
    // would after accepting a command on `avm`).
    input  logic [4:0]   mbox_s0_address,
    input  logic         mbox_s0_read,
    input  logic         mbox_s0_write,
    input  logic [63:0]  mbox_s0_writedata,
    input  logic [7:0]   mbox_s0_byteenable,
    output logic [63:0]  mbox_s0_readdata,

    // Bring-up register Avalon-MM slave (64-byte span, bench register master).
    input  logic [5:0]   bu_address,
    input  logic         bu_read,
    input  logic         bu_write,
    input  logic [31:0]  bu_writedata,
    input  logic [3:0]   bu_byteenable,
    output logic [31:0]  bu_readdata,

    // Mailbox HPS-side 32-bit Avalon-MM slave (bench HPS master).
    input  logic [7:0]   mbox_address,
    input  logic         mbox_read,
    input  logic         mbox_write,
    input  logic [31:0]  mbox_writedata,
    input  logic [3:0]   mbox_byteenable,
    output logic [31:0]  mbox_readdata,

    // Cache-ctrl core-side 64-bit Avalon-MM slave (bench bridges 0x20300..0x203FF).
    input  logic [7:0]   cache_s0_address,
    input  logic         cache_s0_read,
    input  logic         cache_s0_write,
    input  logic [63:0]  cache_s0_writedata,
    input  logic [7:0]   cache_s0_byteenable,
    output logic         cache_s0_waitrequest,
    output logic [63:0]  cache_s0_readdata,
    output logic         cache_s0_readdatavalid,

    // Cache-ctrl HPS-side 32-bit Avalon-MM slave (bench HPS master on clk50).
    input  logic [7:0]   cache_address,
    input  logic         cache_read,
    input  logic         cache_write,
    input  logic [31:0]  cache_writedata,
    input  logic [3:0]   cache_byteenable,
    output logic [31:0]  cache_readdata,

    // UART Avalon-MM slave (bench bridges core commands in the UART window).
    input  logic [7:0]   uart_s_address,
    input  logic         uart_s_read,
    input  logic         uart_s_write,
    input  logic [63:0]  uart_s_writedata,
    input  logic [7:0]   uart_s_byteenable,
    output logic         uart_s_waitrequest,
    output logic [63:0]  uart_s_readdata,
    output logic         uart_s_readdatavalid,
    input  logic         uart_rx,
    output logic         uart_tx,
    output logic         uart_irq,

    // CLINT Avalon-MM slave (bench bridges core commands in the CLINT window).
    input  logic [7:0]   clint_s_address,
    input  logic         clint_s_read,
    input  logic         clint_s_write,
    input  logic [63:0]  clint_s_writedata,
    input  logic [7:0]   clint_s_byteenable,
    output logic         clint_s_waitrequest,
    output logic [63:0]  clint_s_readdata,
    output logic         clint_s_readdatavalid,
    output logic         clint_irq_software,
    output logic         clint_irq_timer,

    // Observation: pre-synchronizer mailbox IRQs, reduced core vector,
    // warm-restart soft-reset signals, and DDR dirty/error signals.
    output logic         mailbox_irq,
    output logic         mailbox_hps_irq,
    output logic [1:0]   irq_external_vector,
    output logic         mbox_soft_rst,
    output logic         uart_soft_rst,
    output logic         clint_soft_rst,
    output logic         cache_ctrl_soft_rst,
    output logic         ddr_dirty,
    output logic [7:0]   dirty_bank_mask,

    // Architectural register observation (payload evidence).
    input  logic [4:0]   dbg_addr,
    output logic [63:0]  dbg_value
);
    logic        core_release;
    logic        restart_req;
    logic        reset_phase_go;
    logic        core_released;
    logic        drain_ack;
    logic        reset_ack;
    logic [3:0]  drain_stage_gray;
    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        mbox_irq;
    logic        mbox_irq_hps;
    logic [2:0]  mbox_irq_sync_pipe;
    logic        mbox_irq_sync;

    logic        maint_drain_req;
    logic        maint_drain_force;
    logic        maint_inval_req;
    logic        maint_ack;
    logic        maint_busy;
    logic        maint_err_timeout;
    logic        err_protocol_pulse;
    logic        err_unmapped_pulse;
    logic [63:0] clint_mtime_value;

    assign mailbox_irq = mbox_irq;
    assign mailbox_hps_irq = mbox_irq_hps;
    assign irq_external_vector = {uart_irq, mbox_irq_sync};

    // Model of the Platform Designer altera_irq_clock_crosser (50 -> 40 MHz)
    // used only for the mailbox interrupt; the QSys vector maps UART to bit1
    // and the mailbox crosser output to bit0.
    always_ff @(posedge clk40) begin
        if (base_reset) begin
            mbox_irq_sync_pipe <= 3'b000;
        end else begin
            mbox_irq_sync_pipe <= {mbox_irq_sync_pipe[1:0], mbox_irq};
        end
    end
    assign mbox_irq_sync = mbox_irq_sync_pipe[2];

    ingrid_spade_core_wrapper u_wrapper (
        .clk                   (clk40),
        .rst                   (base_reset),
        .core_release          (core_release),
        .restart_req           (restart_req),
        .reset_phase_go        (reset_phase_go),
        .irq_m_external        (|irq_external_vector),
        .irq_s_external        (1'b0),
        .irq_software          (clint_irq_software),
        .irq_timer             (clint_irq_timer),
        .mtime_value           (clint_mtime_value),
        .avm_waitrequest       (avm_waitrequest),
        .avm_readdata          (avm_readdata),
        .avm_readdatavalid     (avm_readdatavalid),
        .avm_address           (avm_address),
        .avm_read              (avm_read),
        .avm_write             (avm_write),
        .avm_writedata         (avm_writedata),
        .avm_byteenable        (avm_byteenable),
        .avm_ddr_waitrequest   (avm_ddr_waitrequest),
        .avm_ddr_readdata      (avm_ddr_readdata),
        .avm_ddr_readdatavalid (avm_ddr_readdatavalid),
        .avm_ddr_address       (avm_ddr_address),
        .avm_ddr_burstcount    (avm_ddr_burstcount),
        .avm_ddr_read          (avm_ddr_read),
        .avm_ddr_write         (avm_ddr_write),
        .avm_ddr_writedata     (avm_ddr_writedata),
        .avm_ddr_byteenable    (avm_ddr_byteenable),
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
        .dbg_addr              (dbg_addr),
        .dbg_value             (dbg_value)
    );

    ingrid_cache_ctrl u_cache_ctrl (
        .clk_core           (clk40),
        .reset_core         (base_reset),
        .soft_reset         (cache_ctrl_soft_rst),
        .s0_address         (cache_s0_address),
        .s0_read            (cache_s0_read),
        .s0_write           (cache_s0_write),
        .s0_writedata       (cache_s0_writedata),
        .s0_byteenable      (cache_s0_byteenable),
        .s0_readdata        (cache_s0_readdata),
        .s0_waitrequest     (cache_s0_waitrequest),
        .s0_readdatavalid   (cache_s0_readdatavalid),
        .clk_hps            (clk50),
        .reset_hps          (base_reset),
        .s1_address         (cache_address),
        .s1_read            (cache_read),
        .s1_write           (cache_write),
        .s1_writedata       (cache_writedata),
        .s1_byteenable      (cache_byteenable),
        .s1_readdata        (cache_readdata),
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
        .s0_address       (bu_address),
        .s0_read          (bu_read),
        .s0_write         (bu_write),
        .s0_writedata     (bu_writedata),
        .s0_byteenable    (bu_byteenable),
        .s0_readdata      (bu_readdata)
    );

    ingrid_uart_wrapper #(
        .BAUD_DIVISOR    (UART_BAUD_DIVISOR)
    ) u_uart (
        .clk             (clk40),
        .reset           (base_reset),
        .soft_reset      (uart_soft_rst),
        .s_address       (uart_s_address),
        .s_read          (uart_s_read),
        .s_write         (uart_s_write),
        .s_writedata     (uart_s_writedata),
        .s_byteenable    (uart_s_byteenable),
        .s_readdata      (uart_s_readdata),
        .s_waitrequest   (uart_s_waitrequest),
        .s_readdatavalid (uart_s_readdatavalid),
        .tx              (uart_tx),
        .rx              (uart_rx),
        .irq             (uart_irq)
    );

    ingrid_clint_wrapper u_clint (
        .clk             (clk40),
        .reset           (base_reset),
        .soft_reset      (clint_soft_rst),
        .s_address       (clint_s_address),
        .s_read          (clint_s_read),
        .s_write         (clint_s_write),
        .s_writedata     (clint_s_writedata),
        .s_byteenable    (clint_s_byteenable),
        .s_readdata      (clint_s_readdata),
        .s_waitrequest   (clint_s_waitrequest),
        .s_readdatavalid (clint_s_readdatavalid),
        .irq_software    (clint_irq_software),
        .irq_timer       (clint_irq_timer),
        .mtime_value     (clint_mtime_value)
    );

    ingrid_mailbox u_mailbox (
        .clk           (clk50),
        .reset         (base_reset),
        .soft_reset    (mbox_soft_rst),
        .s0_address    (mbox_s0_address),
        .s0_read       (mbox_s0_read),
        .s0_write      (mbox_s0_write),
        .s0_writedata  (mbox_s0_writedata),
        .s0_byteenable (mbox_s0_byteenable),
        .s0_readdata   (mbox_s0_readdata),
        .s1_address    (mbox_address),
        .s1_read       (mbox_read),
        .s1_write      (mbox_write),
        .s1_writedata  (mbox_writedata),
        .s1_byteenable (mbox_byteenable),
        .s1_readdata   (mbox_readdata),
        .irq           (mbox_irq),
        .irq_hps       (mbox_irq_hps)
    );
endmodule
