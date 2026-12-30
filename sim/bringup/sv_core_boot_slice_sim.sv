// SV-core opt-in variant of sim/bringup/ingrid_boot_slice_sim.sv: same top ports and wiring, module name matches the SV fileset DUT key.
// Two-clock vertical-slice simulation top for the HPS boot milestone
// (docs/19): the Spade core wrapper, the bring-up register block, and the
// real ingrid_mailbox RTL, with the core's Avalon master, the HPS-side
// mailbox view, and the bring-up slave exported to Cocotb.
//
// The Cocotb bench models the shared RAM behind `avm`, decodes the mailbox
// window at INGRID_MAILBOX_BASE (0x20000), the UART window at
// INGRID_UART_BASE (0x20100), and bridges core-domain commands to the
// mailbox's 50 MHz s0 port the way Platform Designer's handshake crossing
// does (waitrequest until the destination-side transaction completes) and to
// the real UART Avalon-MM slave.  The mailbox IRQ crosses 50 -> 40 MHz
// through a simulation model of the Platform Designer IRQ clock crosser (the
// single CDC owner); the UART IRQ is already in the 40 MHz core clock
// domain.  Both feed the wrapper's 2-bit external interrupt vector, reduced
// to the core's scalar irq_external.
//
// clk40 and clk50 are independent clocks; base_reset is asserted for both
// domains and deasserted by the bench.
module sv_core_boot_slice_sim (
    input  logic        clk40,
    input  logic        clk50,
    input  logic        base_reset,

    // Core Avalon-MM master (bench-modeled RAM + mailbox bridge).
    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,
    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,

    // Mailbox core-side view (bench drives it as the modeled clock crossing
    // would after accepting a command on `avm`).
    input  logic [4:0]  mbox_s0_address,
    input  logic        mbox_s0_read,
    input  logic        mbox_s0_write,
    input  logic [63:0] mbox_s0_writedata,
    input  logic [7:0]  mbox_s0_byteenable,
    output logic [63:0] mbox_s0_readdata,

    // Bring-up register Avalon-MM slave (bench register master).
    input  logic [4:0]  bu_address,
    input  logic        bu_read,
    input  logic        bu_write,
    input  logic [31:0] bu_writedata,
    input  logic [3:0]  bu_byteenable,
    output logic [31:0] bu_readdata,

    // Mailbox HPS-side 32-bit Avalon-MM slave (bench HPS master).
    input  logic [7:0]  mbox_address,
    input  logic        mbox_read,
    input  logic        mbox_write,
    input  logic [31:0] mbox_writedata,
    input  logic [3:0]  mbox_byteenable,
    output logic [31:0] mbox_readdata,

    // UART Avalon-MM slave (bench bridges core commands in the UART window).
    input  logic [7:0]  uart_s_address,
    input  logic        uart_s_read,
    input  logic        uart_s_write,
    input  logic [63:0] uart_s_writedata,
    input  logic [7:0]  uart_s_byteenable,
    output logic        uart_s_waitrequest,
    output logic [63:0] uart_s_readdata,
    output logic        uart_s_readdatavalid,
    input  logic        uart_rx,
    output logic        uart_tx,
    output logic        uart_irq,

    // CLINT Avalon-MM slave (bench bridges core commands in the CLINT window).
    input  logic [7:0]  clint_s_address,
    input  logic        clint_s_read,
    input  logic        clint_s_write,
    input  logic [63:0] clint_s_writedata,
    input  logic [7:0]  clint_s_byteenable,
    output logic        clint_s_waitrequest,
    output logic [63:0] clint_s_readdata,
    output logic        clint_s_readdatavalid,
    output logic        clint_irq_software,
    output logic        clint_irq_timer,

    // Observation: pre-synchronizer mailbox IRQ level and the reduced QSys
    // interrupt vector {UART (bit1), mailbox crosser (bit0)}.
    output logic        mailbox_irq,
    output logic [1:0]  irq_external_vector,

    // Architectural register observation (payload evidence).
    input  logic [4:0]  dbg_addr,
    output logic [63:0] dbg_value
);
    logic        core_release;
    logic        core_released;
    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        mbox_irq;
    logic [2:0]  mbox_irq_sync_pipe;
    logic        mbox_irq_sync;

    assign mailbox_irq = mbox_irq;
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
        .clk               (clk40),
        .rst               (base_reset),
        .core_release      (core_release),
        .irq_external      (irq_external_vector),
        .irq_software      (clint_irq_software),
        .irq_timer         (clint_irq_timer),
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
        .dbg_addr          (dbg_addr),
        .dbg_value         (dbg_value)
    );

    ingrid_bringup u_bringup (
        .clk           (clk50),
        .reset         (base_reset),
        .halt          (core_halt),
        .halt_reason   (core_halt_reason),
        .halt_pc       (core_halt_pc),
        .core_released (core_released),
        .core_release  (core_release),
        .s0_address    (bu_address),
        .s0_read       (bu_read),
        .s0_write      (bu_write),
        .s0_writedata  (bu_writedata),
        .s0_byteenable (bu_byteenable),
        .s0_readdata   (bu_readdata)
    );

    ingrid_uart_wrapper u_uart (
        .clk             (clk40),
        .reset           (base_reset),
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
        .s_address       (clint_s_address),
        .s_read          (clint_s_read),
        .s_write         (clint_s_write),
        .s_writedata     (clint_s_writedata),
        .s_byteenable    (clint_s_byteenable),
        .s_readdata      (clint_s_readdata),
        .s_waitrequest   (clint_s_waitrequest),
        .s_readdatavalid (clint_s_readdatavalid),
        .irq_software    (clint_irq_software),
        .irq_timer       (clint_irq_timer)
    );

    ingrid_mailbox u_mailbox (
        .clk           (clk50),
        .reset         (base_reset),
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
        .irq           (mbox_irq)
    );
endmodule
