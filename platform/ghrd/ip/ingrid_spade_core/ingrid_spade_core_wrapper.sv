// Platform Designer wrapper for the sequential Spade core MVP with repeatable
// HPS-requested warm core restart (quiesce, 4-slave write-commit barrier, and
// synchronized core/peripheral reset without ever resetting one side of QSys's
// generated Avalon-MM handshake clock crossers).
//
// The core is held in synchronous reset after hard/base reset until
// core_release is asserted by ingrid_bringup (50 MHz clk_0 domain).
//
// During a warm restart (restart_req = 1):
//   1. If an Avalon-MM command is currently stalled (waitrequest=1), the shim
//      passes all command signals through untouched until acceptance.
//   2. Once the current command is accepted (or if idle), bus_gated latches 1
//      (stalling any new core command with core_avm_waitrequest=1) and drains
//      any outstanding core read response (readdatavalid).
//   3. The shim issues 4 sequential, side-effect-free barrier reads covering
//      every downstream slave in soc_system_mm_interconnect_0:
//        0: onchip_memory2_0.s2 (0x0000_0000) -- drains crosser_001/003
//        1: ingrid_mailbox.s0   (0x0002_0000) -- drains crosser/002
//        2: ingrid_uart.s0      (0x0002_0108) -- drains UART path (STATUS)
//        3: ingrid_clint.s0     (0x0002_0200) -- drains CLINT path (MSIP)
//      Completion of all 4 barrier reads mathematically proves all prior
//      posted writes have committed at their destinations and zero stale
//      commands/responses remain in any clock crosser.
//   4. The wrapper asserts core_soft_rst and periph_soft_rst (resetting the
//      core, UART, and CLINT in the same core_pll domain) and raises drain_ack.
//   5. After ingrid_bringup resets ingrid_mailbox on clk_0 and raises
//      reset_phase_go, a 3-FF synchronizer + 2 hold cycles (>= 5 core_pll
//      edges > altera_irq_clock_crosser depth 3) guarantees the mailbox IRQ
//      crosser has flushed to 0 before periph_soft_rst deasserts and reset_ack
//      rises.
//   6. Once ingrid_bringup drops mbox_soft_rst, reset_phase_go, and
//      restart_req, the wrapper releases (AUTO_RESUME=1) or holds
//      (AUTO_RESUME=0) the core cleanly.

import ingrid_bringup_map_pkg::*;

module ingrid_spade_core_wrapper (
    input  wire logic        clk,
    input  wire logic        rst,

    // Control conduit from ingrid_bringup (50 MHz clk_0 -> synchronized here).
    input  wire logic        core_release,
    input  wire logic        restart_req,
    input  wire logic        reset_phase_go,

    // External-device interrupt vector already synchronized to the core
    // clock (mailbox through the Platform Designer IRQ clock crosser, UART
    // in the same core clock domain). Reduced to the core's scalar irq_external.
    input  wire logic [1:0]  irq_external,
    // Machine software and timer interrupts from ingrid_clint (core clock domain).
    input  wire logic        irq_software,
    input  wire logic        irq_timer,

    input  wire logic        avm_waitrequest,
    input  wire logic [63:0] avm_readdata,
    input  wire logic        avm_readdatavalid,

    output logic [31:0]      avm_address,
    output logic             avm_read,
    output logic             avm_write,
    output logic [63:0]      avm_writedata,
    output logic [7:0]       avm_byteenable,

    // Status conduit to ingrid_bringup (core clock domain -> synchronized there).
    output logic             halt,
    output logic [2:0]       halt_reason,
    output logic [63:0]      halt_pc,
    output logic             core_released,
    output logic             drain_ack,
    output logic             reset_ack,
    output logic [2:0]       drain_stage_gray,

    // Synchronous active-high warm-restart conduits to core-domain peripherals
    // (separate 1-to-1 QSys conduits driven from the same registered flop).
    output logic             uart_soft_rst,
    output logic             clint_soft_rst,

    // Debug observation of the architectural register file.
    input  wire logic [4:0]  dbg_addr,
    output logic [63:0]      dbg_value
);
    // ------------------------------------------------------------------
    // Synchronizers from 50 MHz clk_0 (ingrid_bringup) into core_pll.
    // ------------------------------------------------------------------
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic release_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic release_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic restart_req_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic restart_req_sync;

    // 3-FF synchronizer strictly matching altera_irq_clock_crosser depth 3.
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_phase_meta0;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_phase_meta1;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_phase_sync;

    // ------------------------------------------------------------------
    // Core-side Avalon-MM wires and quiesce/barrier shim state.
    // ------------------------------------------------------------------
    typedef enum logic [2:0] {
        C_HELD          = 3'd0,
        C_RUN           = 3'd1,
        C_QUIESCE_CMD   = 3'd2,
        C_WAIT_CORE_RD  = 3'd3,
        C_BARRIER_ISSUE = 3'd4,
        C_BARRIER_WAIT  = 3'd5,
        C_HOLD_RESET    = 3'd6,
        C_WAIT_COMPLETE = 3'd7
    } shim_state_t;

    shim_state_t shim_state;
    logic        core_soft_rst;
    logic        periph_soft_rst;
    logic        bus_gated;
    logic        outstanding_read;
    logic [1:0]  barrier_idx;
    logic [1:0]  flush_cnt;
    logic        drain_ack_q;
    logic        reset_ack_q;
    logic [2:0]  drain_stage_gray_q;

    logic        status_halt_q;
    logic [2:0]  status_reason_q;
    logic [63:0] status_pc_q;

    wire core_irq_external = |irq_external;

    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;

    logic [31:0] core_avm_address;
    logic        core_avm_read;
    logic        core_avm_write;
    logic [63:0] core_avm_writedata;
    logic [7:0]  core_avm_byteenable;
    logic        core_avm_waitrequest;
    logic [63:0] core_avm_readdata;
    logic        core_avm_readdatavalid;

    wire core_rst = rst | core_soft_rst;

    function automatic logic [2:0] bin2gray3(input logic [2:0] b);
        return b ^ {1'b0, b[2:1]};
    endfunction

    function automatic logic [31:0] barrier_addr(input logic [1:0] idx);
        case (idx)
            2'd0:    return INGRID_BARRIER_ADDR_BRAM;
            2'd1:    return INGRID_BARRIER_ADDR_MBOX;
            2'd2:    return INGRID_BARRIER_ADDR_UART;
            default: return INGRID_BARRIER_ADDR_CLINT;
        endcase
    endfunction

    function automatic logic [2:0] stage_for_state(
        input shim_state_t st,
        input logic [1:0]  bidx
    );
        case (st)
            C_HELD, C_RUN:   return INGRID_BRINGUP_DRAIN_STAGE_IDLE;
            C_QUIESCE_CMD:   return INGRID_BRINGUP_DRAIN_STAGE_QUIESCE_CMD;
            C_WAIT_CORE_RD:  return INGRID_BRINGUP_DRAIN_STAGE_WAIT_CORE_RD;
            C_BARRIER_ISSUE,
            C_BARRIER_WAIT: begin
                case (bidx)
                    2'd0:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_BRAM;
                    2'd1:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_MBOX;
                    2'd2:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_UART;
                    default: return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_CLINT;
                endcase
            end
            default:         return INGRID_BRINGUP_DRAIN_STAGE_HOLD_RESET;
        endcase
    endfunction

    // Core command tracking while bus is ungated (C_RUN / C_QUIESCE_CMD).
    wire core_cmd_active   = !bus_gated && (core_avm_read || core_avm_write);
    wire core_cmd_accepted = core_cmd_active && !avm_waitrequest;
    wire next_outstanding_read = core_cmd_accepted
        ? (core_avm_read && !avm_readdatavalid)
        : (outstanding_read && !avm_readdatavalid);

    // Combinational Avalon-MM bus mux (all control terms are registered FFs;
    // avm_waitrequest never feeds back combinationally to avm_read/avm_write).
    wire barrier_read_en = (shim_state == C_BARRIER_ISSUE);
    assign avm_address    = bus_gated ? barrier_addr(barrier_idx) : core_avm_address;
    assign avm_read       = bus_gated ? barrier_read_en           : core_avm_read;
    assign avm_write      = bus_gated ? 1'b0                      : core_avm_write;
    assign avm_writedata  = bus_gated ? 64'b0                     : core_avm_writedata;
    assign avm_byteenable = bus_gated ? 8'hFF                     : core_avm_byteenable;

    assign core_avm_waitrequest   = bus_gated ? 1'b1 : avm_waitrequest;
    assign core_avm_readdata      = avm_readdata;
    assign core_avm_readdatavalid = ((shim_state == C_RUN) ||
                                     (shim_state == C_QUIESCE_CMD) ||
                                     (shim_state == C_WAIT_CORE_RD))
                                    ? avm_readdatavalid : 1'b0;

    always_ff @(posedge clk) begin
        if (rst) begin
            release_meta       <= 1'b0;
            release_sync       <= 1'b0;
            restart_req_meta   <= 1'b0;
            restart_req_sync   <= 1'b0;
            reset_phase_meta0  <= 1'b0;
            reset_phase_meta1  <= 1'b0;
            reset_phase_sync   <= 1'b0;

            shim_state         <= C_HELD;
            core_soft_rst      <= 1'b1;
            periph_soft_rst    <= 1'b0;
            bus_gated          <= 1'b1;
            outstanding_read   <= 1'b0;
            barrier_idx        <= 2'd0;
            flush_cnt          <= 2'd0;
            drain_ack_q        <= 1'b0;
            reset_ack_q        <= 1'b0;
            drain_stage_gray_q <= bin2gray3(INGRID_BRINGUP_DRAIN_STAGE_IDLE);

            status_halt_q      <= 1'b0;
            status_reason_q    <= 3'b000;
            status_pc_q        <= 64'b0;
        end else begin
            // Synchronize clk_0 control levels into core_pll.
            release_meta      <= core_release;
            release_sync      <= release_meta;
            restart_req_meta  <= restart_req;
            restart_req_sync  <= restart_req_meta;
            reset_phase_meta0 <= reset_phase_go;
            reset_phase_meta1 <= reset_phase_meta0;
            reset_phase_sync  <= reset_phase_meta1;

            // Legacy coherent halt snapshot (cleared when entering reset).
            if (!core_soft_rst && !status_halt_q && core_halt) begin
                status_halt_q   <= 1'b1;
                status_reason_q <= core_halt_reason;
                status_pc_q     <= core_halt_pc;
            end

            // Registered Gray-coded drain stage for glitch-free clk_0 sampling.
            drain_stage_gray_q <= bin2gray3(stage_for_state(shim_state, barrier_idx));

            case (shim_state)
                C_HELD: begin
                    core_soft_rst    <= 1'b1;
                    periph_soft_rst  <= 1'b0;
                    bus_gated        <= 1'b1;
                    outstanding_read <= 1'b0;
                    drain_ack_q      <= 1'b0;
                    reset_ack_q      <= 1'b0;
                    if (restart_req_sync) begin
                        barrier_idx <= 2'd0;
                        shim_state  <= C_BARRIER_ISSUE;
                    end else if (release_sync) begin
                        core_soft_rst <= 1'b0;
                        bus_gated     <= 1'b0;
                        shim_state    <= C_RUN;
                    end
                end

                C_RUN: begin
                    outstanding_read <= next_outstanding_read;
                    if (restart_req_sync) begin
                        if (core_cmd_active && avm_waitrequest) begin
                            // Preserve Avalon command stability while stalled.
                            bus_gated  <= 1'b0;
                            shim_state <= C_QUIESCE_CMD;
                        end else begin
                            bus_gated <= 1'b1;
                            if (next_outstanding_read) begin
                                shim_state <= C_WAIT_CORE_RD;
                            end else begin
                                barrier_idx <= 2'd0;
                                shim_state  <= C_BARRIER_ISSUE;
                            end
                        end
                    end
                end

                C_QUIESCE_CMD: begin
                    outstanding_read <= next_outstanding_read;
                    if (!core_cmd_active || !avm_waitrequest) begin
                        bus_gated <= 1'b1;
                        if (next_outstanding_read) begin
                            shim_state <= C_WAIT_CORE_RD;
                        end else begin
                            barrier_idx <= 2'd0;
                            shim_state  <= C_BARRIER_ISSUE;
                        end
                    end
                end

                C_WAIT_CORE_RD: begin
                    if (avm_readdatavalid || !outstanding_read) begin
                        outstanding_read <= 1'b0;
                        barrier_idx      <= 2'd0;
                        shim_state       <= C_BARRIER_ISSUE;
                    end
                end

                C_BARRIER_ISSUE: begin
                    if (!avm_waitrequest) begin
                        if (avm_readdatavalid) begin
                            // Latency-0 same-edge completion (UART/CLINT).
                            if (barrier_idx == 2'd3) begin
                                core_soft_rst   <= 1'b1;
                                periph_soft_rst <= 1'b1;
                                drain_ack_q     <= 1'b1;
                                flush_cnt       <= 2'd0;
                                status_halt_q   <= 1'b0;
                                status_reason_q <= 3'b000;
                                status_pc_q     <= 64'b0;
                                shim_state      <= C_HOLD_RESET;
                            end else begin
                                barrier_idx <= barrier_idx + 2'd1;
                                shim_state  <= C_BARRIER_ISSUE;
                            end
                        end else begin
                            shim_state <= C_BARRIER_WAIT;
                        end
                    end
                end

                C_BARRIER_WAIT: begin
                    if (avm_readdatavalid) begin
                        if (barrier_idx == 2'd3) begin
                            core_soft_rst   <= 1'b1;
                            periph_soft_rst <= 1'b1;
                            drain_ack_q     <= 1'b1;
                            flush_cnt       <= 2'd0;
                            status_halt_q   <= 1'b0;
                            status_reason_q <= 3'b000;
                            status_pc_q     <= 64'b0;
                            shim_state      <= C_HOLD_RESET;
                        end else begin
                            barrier_idx <= barrier_idx + 2'd1;
                            shim_state  <= C_BARRIER_ISSUE;
                        end
                    end
                end

                C_HOLD_RESET: begin
                    core_soft_rst   <= 1'b1;
                    periph_soft_rst <= 1'b1;
                    bus_gated       <= 1'b1;
                    drain_ack_q     <= 1'b1;
                    if (reset_phase_sync) begin
                        // 3-FF sync + 2 extra hold cycles (>= 5 core_pll edges
                        // after ingrid_mailbox.irq went 0 > 3-FF IRQ crosser).
                        if (flush_cnt == 2'd2) begin
                            periph_soft_rst <= 1'b0;
                            reset_ack_q     <= 1'b1;
                            shim_state      <= C_WAIT_COMPLETE;
                        end else begin
                            flush_cnt <= flush_cnt + 2'd1;
                        end
                    end else begin
                        flush_cnt <= 2'd0;
                    end
                end

                C_WAIT_COMPLETE: begin
                    core_soft_rst   <= 1'b1;
                    periph_soft_rst <= 1'b0;
                    bus_gated       <= 1'b1;
                    if (!restart_req_sync && !reset_phase_sync) begin
                        drain_ack_q <= 1'b0;
                        reset_ack_q <= 1'b0;
                        if (release_sync) begin
                            core_soft_rst <= 1'b0;
                            bus_gated     <= 1'b0;
                            shim_state    <= C_RUN;
                        end else begin
                            core_soft_rst <= 1'b1;
                            bus_gated     <= 1'b1;
                            shim_state    <= C_HELD;
                        end
                    end
                end

                default: begin
                    shim_state <= C_HELD;
                end
            endcase
        end
    end

    assign halt             = status_halt_q;
    assign halt_reason      = status_reason_q;
    assign halt_pc          = status_pc_q;
    assign core_released    = ~core_soft_rst;
    assign drain_ack        = drain_ack_q;
    assign reset_ack        = reset_ack_q;
    assign drain_stage_gray = drain_stage_gray_q;
    assign uart_soft_rst    = periph_soft_rst;
    assign clint_soft_rst   = periph_soft_rst;

    ingrid_spade_core u_ingrid_spade_core (
        .clk               (clk),
        .rst               (core_rst),
        .avm_waitrequest   (core_avm_waitrequest),
        .avm_readdata      (core_avm_readdata),
        .avm_readdatavalid (core_avm_readdatavalid),
        .irq_software      (irq_software),
        .irq_timer         (irq_timer),
        .irq_external      (core_irq_external),
        .dbg_addr          (dbg_addr),
        .avm_address       (core_avm_address),
        .avm_read          (core_avm_read),
        .avm_write         (core_avm_write),
        .avm_writedata     (core_avm_writedata),
        .avm_byteenable    (core_avm_byteenable),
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
