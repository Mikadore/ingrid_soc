// HPS-visible bring-up and repeatable warm-restart controller for the Ingrid
// Spade core (50 MHz clk_0 domain).
//
// Register map (byte-addressed Avalon-MM slave, 32-bit data, 64-byte span,
// authoritative constants from ingrid_bringup_map_pkg.sv):
//   0x00 CONTROL         R/W   bit 0 CORE_RELEASE (W1S in IDLE; ignored +
//                              ERR_OVERLAP while busy/fault; cleared on warm
//                              restart with AUTO_RESUME=0)
//   0x04 STATUS          RO    [0] HALTED, [1] CORE_RELEASED,
//                              [2] RESTART_CAPABLE (=1), [3] RESTART_BUSY,
//                              [4] RESTART_DONE, [5] RESTART_ERR_TIMEOUT,
//                              [6] RESTART_ERR_OVERLAP,
//                              [7] RESTART_STALL_ACTIVE, [8] CORE_HELD,
//                              [11:9] FSM_STATE, [14:12] DRAIN_STAGE
//   0x08 HALT_REASON     RO    [2:0] captured HaltReason (cleared on restart)
//   0x0C HALT_PC_LO      RO    low 32 bits of captured halt PC
//   0x10 HALT_PC_HI      RO    high 32 bits of captured halt PC
//   0x14 RESTART_CTRL    WO/R0 [0] RESTART_REQ, [1] AUTO_RESUME
//   0x18 RESTART_STATUS  R/W1C [0] BUSY, [1] DONE, [2] ERR_TIMEOUT (W1C when
//                              !STALL_ACTIVE), [3] ERR_OVERLAP (W1C),
//                              [4] STALL_ACTIVE, [5] CORE_HELD,
//                              [10:8] FAULT_STAGE, [14:12] LIVE_STAGE
//   0x1C RESTART_TIMEOUT R/W   32-bit clk_0 drain watchdog cycles (0=infinite;
//                              writes ignored while RESTART_BUSY=1)
//   0x20 RESTART_EPOCH   RO    32-bit monotonic count of completed restarts

`default_nettype none

import ingrid_bringup_map_pkg::*;

module ingrid_bringup #(
    parameter logic [31:0] DEFAULT_TIMEOUT_CYCLES = INGRID_BRINGUP_DEFAULT_TIMEOUT_CYCLES
) (
    input  wire logic        clk,
    input  wire logic        reset,

    // Status conduit from core_pll domain (ingrid_spade_core_wrapper).
    input  wire logic        halt,
    input  wire logic [2:0]  halt_reason,
    input  wire logic [63:0] halt_pc,
    input  wire logic        core_released,
    input  wire logic        drain_ack,
    input  wire logic        reset_ack,
    input  wire logic [2:0]  drain_stage_gray,

    // Control conduit to core_pll domain (ingrid_spade_core_wrapper).
    output logic             core_release,
    output logic             restart_req,
    output logic             reset_phase_go,

    // Synchronous active-high warm-restart clear to ingrid_mailbox (clk_0).
    output logic             mbox_soft_rst,

    // Byte-addressed Avalon-MM slave (64-byte span, readLatency=1, no waitrequest).
    input  wire logic [5:0]  s0_address,
    input  wire logic        s0_read,
    input  wire logic        s0_write,
    input  wire logic [31:0] s0_writedata,
    input  wire logic [3:0]  s0_byteenable,
    output logic [31:0]      s0_readdata
);
    // ------------------------------------------------------------------
    // Synchronizers from core_pll into clk_0.
    // ------------------------------------------------------------------
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic halt_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic halt_sync;
    logic halt_sync_d;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic released_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic released_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic drain_ack_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic drain_ack_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_ack_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_ack_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic [2:0] drain_stage_gray_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic [2:0] drain_stage_gray_sync;

    function automatic logic [2:0] gray2bin3(input logic [2:0] g);
        return {g[2], g[2] ^ g[1], g[2] ^ g[1] ^ g[0]};
    endfunction

    function automatic logic [31:0] merge_bytes32(
        input logic [31:0] current,
        input logic [3:0]  byteen,
        input logic [31:0] wdata
    );
        logic [31:0] merged;
        for (int b = 0; b < 4; b++) begin
            merged[b*8 +: 8] = byteen[b] ? wdata[b*8 +: 8] : current[b*8 +: 8];
        end
        return merged;
    endfunction

    wire [2:0] live_stage = gray2bin3(drain_stage_gray_sync);

    // ------------------------------------------------------------------
    // Warm-restart sequencer FSM and status registers (clk_0 domain).
    // ------------------------------------------------------------------
    typedef enum logic [3:0] {
        S_IDLE           = 4'd0,
        S_DRAIN          = 4'd1,
        S_MBOX_RESET     = 4'd2,
        S_CORE_FLUSH     = 4'd3,
        S_MBOX_RELEASE   = 4'd4,
        S_WAIT_CLOSE     = 4'd5,
        S_TIMEOUT        = 4'd6,
        S_TIMEOUT_PARKED = 4'd7,
        S_PARKED_READY   = 4'd8
    } fsm_state_t;

    fsm_state_t  fsm;
    logic        resume_after_restart;
    logic        mbox_reset_cnt;
    logic        restart_done;
    logic        err_timeout;
    logic        err_overlap;
    logic [2:0]  fault_stage;
    logic [31:0] timeout_cycles;
    logic [31:0] watchdog_cnt;
    logic        watchdog_en;
    logic [31:0] restart_epoch;

    logic        halted_capture;
    logic [2:0]  reason_capture;
    logic [31:0] pc_lo_capture;
    logic [31:0] pc_hi_capture;

    wire restart_busy = (fsm == S_DRAIN) || (fsm == S_MBOX_RESET) ||
                        (fsm == S_CORE_FLUSH) || (fsm == S_MBOX_RELEASE) ||
                        (fsm == S_WAIT_CLOSE);
    wire stall_active = (fsm == S_TIMEOUT);
    wire core_held    = ((fsm == S_IDLE) && !core_release && !released_sync) ||
                        (fsm == S_TIMEOUT_PARKED) || (fsm == S_PARKED_READY);

    logic [2:0] fsm_code;
    always_comb begin
        case (fsm)
            S_IDLE:           fsm_code = INGRID_BRINGUP_FSM_STATE_IDLE;
            S_DRAIN:          fsm_code = INGRID_BRINGUP_FSM_STATE_DRAIN;
            S_MBOX_RESET:     fsm_code = INGRID_BRINGUP_FSM_STATE_MBOX_RESET;
            S_CORE_FLUSH:     fsm_code = INGRID_BRINGUP_FSM_STATE_CORE_FLUSH;
            S_MBOX_RELEASE:   fsm_code = INGRID_BRINGUP_FSM_STATE_MBOX_RELEASE;
            S_WAIT_CLOSE:     fsm_code = INGRID_BRINGUP_FSM_STATE_WAIT_CLOSE;
            S_TIMEOUT:        fsm_code = INGRID_BRINGUP_FSM_STATE_TIMEOUT;
            default:          fsm_code = INGRID_BRINGUP_FSM_STATE_PARKED;
        endcase
    end

    wire [31:0] status_word = {
        17'b0,
        live_stage,      // [14:12] DRAIN_STAGE
        fsm_code,        // [11:9]  FSM_STATE
        core_held,       // [8]     CORE_HELD
        stall_active,    // [7]     RESTART_STALL_ACTIVE
        err_overlap,     // [6]     RESTART_ERR_OVERLAP
        err_timeout,     // [5]     RESTART_ERR_TIMEOUT
        restart_done,    // [4]     RESTART_DONE
        restart_busy,    // [3]     RESTART_BUSY
        1'b1,            // [2]     RESTART_CAPABLE
        released_sync,   // [1]     CORE_RELEASED
        halted_capture   // [0]     HALTED
    };

    wire [31:0] restart_status_word = {
        17'b0,
        live_stage,      // [14:12] LIVE_STAGE
        1'b0,            // [11]    reserved
        fault_stage,     // [10:8]  FAULT_STAGE
        2'b0,            // [7:6]   reserved
        core_held,       // [5]     CORE_HELD
        stall_active,    // [4]     STALL_ACTIVE
        err_overlap,     // [3]     ERR_OVERLAP
        err_timeout,     // [2]     ERR_TIMEOUT
        restart_done,    // [1]     DONE
        restart_busy     // [0]     BUSY
    };

    wire control_release_write =
        s0_write && (s0_address == INGRID_BRINGUP_CONTROL_OFFSET) &&
        s0_byteenable[0] && s0_writedata[INGRID_BRINGUP_CONTROL_CORE_RELEASE_BIT];

    wire restart_req_write =
        s0_write && (s0_address == INGRID_BRINGUP_RESTART_CTRL_OFFSET) &&
        s0_byteenable[0] && s0_writedata[INGRID_BRINGUP_RESTART_CTRL_RESTART_REQ_BIT];

    wire req_auto_resume = s0_writedata[INGRID_BRINGUP_RESTART_CTRL_AUTO_RESUME_BIT];

    wire restart_status_w1c =
        s0_write && (s0_address == INGRID_BRINGUP_RESTART_STATUS_OFFSET) &&
        s0_byteenable[0];

    wire timeout_write =
        s0_write && (s0_address == INGRID_BRINGUP_RESTART_TIMEOUT_OFFSET) &&
        (s0_byteenable != 4'b0);

    always_ff @(posedge clk) begin
        if (reset) begin
            core_release          <= 1'b0;
            restart_req           <= 1'b0;
            reset_phase_go        <= 1'b0;
            mbox_soft_rst         <= 1'b0;

            halt_meta             <= 1'b0;
            halt_sync             <= 1'b0;
            halt_sync_d           <= 1'b0;
            released_meta         <= 1'b0;
            released_sync         <= 1'b0;
            drain_ack_meta        <= 1'b0;
            drain_ack_sync        <= 1'b0;
            reset_ack_meta        <= 1'b0;
            reset_ack_sync        <= 1'b0;
            drain_stage_gray_meta <= 3'b000;
            drain_stage_gray_sync <= 3'b000;

            fsm                   <= S_IDLE;
            resume_after_restart  <= 1'b0;
            mbox_reset_cnt        <= 1'b0;
            restart_done          <= 1'b0;
            err_timeout           <= 1'b0;
            err_overlap           <= 1'b0;
            fault_stage           <= 3'b000;
            timeout_cycles        <= DEFAULT_TIMEOUT_CYCLES;
            watchdog_cnt          <= 32'b0;
            watchdog_en           <= 1'b0;
            restart_epoch         <= 32'b0;

            halted_capture        <= 1'b0;
            reason_capture        <= 3'b000;
            pc_lo_capture         <= 32'b0;
            pc_hi_capture         <= 32'b0;
            s0_readdata           <= 32'b0;
        end else begin
            // Synchronize core_pll indications into clk_0.
            halt_meta             <= halt;
            halt_sync             <= halt_meta;
            halt_sync_d           <= halt_sync;
            released_meta         <= core_released;
            released_sync         <= released_meta;
            drain_ack_meta        <= drain_ack;
            drain_ack_sync        <= drain_ack_meta;
            reset_ack_meta        <= reset_ack;
            reset_ack_sync        <= reset_ack_meta;
            drain_stage_gray_meta <= drain_stage_gray;
            drain_stage_gray_sync <= drain_stage_gray_meta;

            // Legacy coherent halt capture (active only in IDLE).
            if ((fsm == S_IDLE) && halt_sync_d && !halted_capture) begin
                halted_capture <= 1'b1;
                reason_capture <= halt_reason;
                pc_lo_capture  <= halt_pc[31:0];
                pc_hi_capture  <= halt_pc[63:32];
            end

            // Programmable watchdog timeout (ignored while restart is busy).
            if (timeout_write && !restart_busy) begin
                timeout_cycles <= merge_bytes32(timeout_cycles, s0_byteenable, s0_writedata);
            end

            // W1C ERR_OVERLAP is always allowed.
            if (restart_status_w1c && s0_writedata[INGRID_BRINGUP_RESTART_STATUS_ERR_OVERLAP_BIT]) begin
                err_overlap <= 1'b0;
            end

            // Main warm-restart sequencer FSM.
            case (fsm)
                S_IDLE: begin
                    restart_req    <= 1'b0;
                    reset_phase_go <= 1'b0;
                    mbox_soft_rst  <= 1'b0;
                    if (control_release_write) begin
                        core_release <= 1'b1;
                    end
                    if (restart_req_write) begin
                        resume_after_restart <= req_auto_resume;
                        restart_done         <= 1'b0;
                        restart_req          <= 1'b1;
                        watchdog_cnt         <= timeout_cycles;
                        watchdog_en          <= (timeout_cycles != 32'd0);
                        fsm                  <= S_DRAIN;
                    end
                end

                S_DRAIN: begin
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    if (drain_ack_sync) begin
                        // Drain succeeded (takes priority over watchdog on same edge).
                        mbox_soft_rst  <= 1'b1;
                        mbox_reset_cnt <= 1'b0;
                        restart_epoch  <= restart_epoch + 32'd1;
                        core_release   <= resume_after_restart;
                        halted_capture <= 1'b0;
                        reason_capture <= 3'b000;
                        pc_lo_capture  <= 32'b0;
                        pc_hi_capture  <= 32'b0;
                        fsm            <= S_MBOX_RESET;
                    end else if (watchdog_en && (watchdog_cnt <= 32'd1)) begin
                        // Target stalled past watchdog: fail without resetting core/mbox
                        // and keep restart_req=1 so Avalon command stability holds.
                        err_timeout <= 1'b1;
                        fault_stage <= live_stage;
                        fsm         <= S_TIMEOUT;
                    end else if (watchdog_en) begin
                        watchdog_cnt <= watchdog_cnt - 32'd1;
                    end
                end

                S_MBOX_RESET: begin
                    mbox_soft_rst <= 1'b1;
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    // Hold mbox_soft_rst >= 2 clk_0 cycles so ingrid_mailbox.irq
                    // is registered 0 before launching reset_phase_go.
                    if (mbox_reset_cnt) begin
                        reset_phase_go <= 1'b1;
                        fsm            <= S_CORE_FLUSH;
                    end else begin
                        mbox_reset_cnt <= 1'b1;
                    end
                end

                S_CORE_FLUSH: begin
                    mbox_soft_rst  <= 1'b1;
                    reset_phase_go <= 1'b1;
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    if (reset_ack_sync) begin
                        mbox_soft_rst  <= 1'b0;
                        reset_phase_go <= 1'b0;
                        fsm            <= S_MBOX_RELEASE;
                    end
                end

                S_MBOX_RELEASE: begin
                    mbox_soft_rst  <= 1'b0;
                    reset_phase_go <= 1'b0;
                    restart_req    <= 1'b0;
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    fsm <= S_WAIT_CLOSE;
                end

                S_WAIT_CLOSE: begin
                    mbox_soft_rst  <= 1'b0;
                    reset_phase_go <= 1'b0;
                    restart_req    <= 1'b0;
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    if (!drain_ack_sync && !reset_ack_sync) begin
                        restart_done <= 1'b1;
                        fsm          <= S_IDLE;
                    end
                end

                S_TIMEOUT: begin
                    // Bus still wedged: keep restart_req=1, forbid ERR_TIMEOUT W1C.
                    restart_req    <= 1'b1;
                    mbox_soft_rst  <= 1'b0;
                    reset_phase_go <= 1'b0;
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    if (drain_ack_sync) begin
                        // Slow target finally unstalled; park safely with ERR_TIMEOUT kept 1.
                        fsm <= S_TIMEOUT_PARKED;
                    end
                end

                S_TIMEOUT_PARKED: begin
                    // Core parked in C_HOLD_RESET; require explicit W1C ERR_TIMEOUT before retry.
                    restart_req    <= 1'b1;
                    mbox_soft_rst  <= 1'b0;
                    reset_phase_go <= 1'b0;
                    if (restart_req_write || control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    if (restart_status_w1c && s0_writedata[INGRID_BRINGUP_RESTART_STATUS_ERR_TIMEOUT_BIT]) begin
                        err_timeout <= 1'b0;
                        fault_stage <= 3'b000;
                        fsm         <= S_PARKED_READY;
                    end
                end

                S_PARKED_READY: begin
                    // Error acknowledged; core still parked in C_HOLD_RESET (drain_ack_sync=1).
                    restart_req    <= 1'b1;
                    mbox_soft_rst  <= 1'b0;
                    reset_phase_go <= 1'b0;
                    if (control_release_write) begin
                        err_overlap <= 1'b1;
                    end
                    if (restart_req_write) begin
                        resume_after_restart <= req_auto_resume;
                        restart_done         <= 1'b0;
                        mbox_soft_rst        <= 1'b1;
                        mbox_reset_cnt       <= 1'b0;
                        restart_epoch        <= restart_epoch + 32'd1;
                        core_release         <= req_auto_resume;
                        halted_capture       <= 1'b0;
                        reason_capture       <= 3'b000;
                        pc_lo_capture        <= 32'b0;
                        pc_hi_capture        <= 32'b0;
                        fsm                  <= S_MBOX_RESET;
                    end
                end

                default: begin
                    fsm <= S_IDLE;
                end
            endcase

            // Registered 1-cycle Avalon-MM read path.
            if (s0_read) begin
                case (s0_address)
                    INGRID_BRINGUP_CONTROL_OFFSET:         s0_readdata <= {31'b0, core_release};
                    INGRID_BRINGUP_STATUS_OFFSET:          s0_readdata <= status_word;
                    INGRID_BRINGUP_HALT_REASON_OFFSET:     s0_readdata <= {29'b0, reason_capture};
                    INGRID_BRINGUP_HALT_PC_LO_OFFSET:      s0_readdata <= pc_lo_capture;
                    INGRID_BRINGUP_HALT_PC_HI_OFFSET:      s0_readdata <= pc_hi_capture;
                    INGRID_BRINGUP_RESTART_CTRL_OFFSET:    s0_readdata <= 32'b0;
                    INGRID_BRINGUP_RESTART_STATUS_OFFSET:  s0_readdata <= restart_status_word;
                    INGRID_BRINGUP_RESTART_TIMEOUT_OFFSET: s0_readdata <= timeout_cycles;
                    INGRID_BRINGUP_RESTART_EPOCH_OFFSET:   s0_readdata <= restart_epoch;
                    default:                               s0_readdata <= 32'b0;
                endcase
            end else begin
                s0_readdata <= 32'b0;
            end
        end
    end
endmodule

`default_nettype wire
