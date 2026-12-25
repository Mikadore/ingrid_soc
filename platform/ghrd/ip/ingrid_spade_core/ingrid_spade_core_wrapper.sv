// Platform Designer wrapper for the sequential Spade core MVP.
// The core is held in synchronous reset until core_release is asserted by the
// HPS-facing bring-up register block.  The release level arrives from the
// 50 MHz domain and is synchronized to the 40 MHz core clock here.
//
// The wrapper also snapshots the core's halt/reason/PC together on the first
// core clock edge where halt is observed, so the multi-bit status conduit is
// stable before it crosses to the 50 MHz HPS domain.  See
// docs/12-spade-workspace.md for the execution-environment contract.
module ingrid_spade_core_wrapper (
    input  logic        clk,
    input  logic        rst,
    input  logic        core_release,

    // Level interrupt inputs from the 50 MHz peripheral domain (mailbox
    // doorbell on irq_ext; irq_timer is reserved for a future timer). They
    // are synchronized to the core clock here; see docs/19 section 4.4.
    input  logic        irq_ext,
    input  logic        irq_timer,

    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,

    output logic [31:0] avm_address,
    output logic        avm_read,
    output logic        avm_write,
    output logic [63:0] avm_writedata,
    output logic [7:0]  avm_byteenable,

    // Coherent halt-on-fault status snapshot in the core clock domain.
    output logic        halt,
    output logic [2:0]  halt_reason,
    output logic [63:0] halt_pc,
    output logic        core_released,
    // Debug observation of the architectural register file.
    input  logic [4:0]  dbg_addr,
    output logic [63:0] dbg_value
);
    // Synchronize the sticky release level from the 50 MHz domain.
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic release_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic release_sync;

    logic        status_halt_q;
    logic [2:0]  status_reason_q;
    logic [63:0] status_pc_q;

    // Two-flop synchronizers for the peripheral-domain level IRQs. Quartus
    // synchronizer attributes mirror the release synchronizer above.
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic irq_ext_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic irq_ext_sync;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic irq_timer_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic irq_timer_sync;

    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;

    wire core_rst = rst | ~release_sync;

    always @(posedge clk) begin
        if (rst) begin
            release_meta   <= 1'b0;
            release_sync   <= 1'b0;
            irq_ext_meta   <= 1'b0;
            irq_ext_sync   <= 1'b0;
            irq_timer_meta <= 1'b0;
            irq_timer_sync <= 1'b0;
            status_halt_q  <= 1'b0;
            status_reason_q <= 3'b000;
            status_pc_q    <= 64'b0;
        end else begin
            release_meta <= core_release;
            release_sync <= release_meta;

            irq_ext_meta   <= irq_ext;
            irq_ext_sync   <= irq_ext_meta;
            irq_timer_meta <= irq_timer;
            irq_timer_sync <= irq_timer_meta;

            if (!status_halt_q && core_halt) begin
                status_halt_q   <= 1'b1;
                status_reason_q <= core_halt_reason;
                status_pc_q     <= core_halt_pc;
            end
        end
    end

    assign halt        = status_halt_q;
    assign halt_reason = status_reason_q;
    assign halt_pc     = status_pc_q;
    assign core_released = release_sync;

    ingrid_spade_core u_ingrid_spade_core (
        .clk               (clk),
        .rst               (core_rst),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .irq_software      (1'b0),
        .irq_timer         (irq_timer_sync),
        .irq_external      (irq_ext_sync),
        .dbg_addr          (dbg_addr),
        .avm_address       (avm_address),
        .avm_read          (avm_read),
        .avm_write         (avm_write),
        .avm_writedata     (avm_writedata),
        .avm_byteenable    (avm_byteenable),
        .halt              (core_halt),
        .halt_reason       (core_halt_reason),
        .halt_pc           (core_halt_pc),
        .dbg_value         (dbg_value)
    );
endmodule

// The Swim-generated spade.sv ends with an active `default_nettype none
// and never resets it. Platform Designer copies that file into the
// system's submodule list ahead of other components (for example
// hps_sdram_pll.sv), so the directive would leak into files that rely on
// implicit nets and fail Quartus Analysis & Synthesis with Error 10162.
// Reset it here: this wrapper sits directly after spade.sv in both the
// QUARTUS_SYNTH and SIM_VERILOG component filesets.
`default_nettype wire
