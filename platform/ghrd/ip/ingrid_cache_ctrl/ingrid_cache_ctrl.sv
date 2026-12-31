// ingrid_cache_ctrl -- Dual-clock DDR / cache control & status register block.
//
// Exposes honest cache/DDR capabilities, maintenance commands (drain,
// forced full-bank drain, invalidate-all), status/dirty-bank observation,
// sticky W1C diagnostics, and DDR address-window constants to BOTH the RV64
// soft core and the HPS without introducing QSys clock crossers onto the
// HPS lightweight bridge (`mm_bridge_0` stays single-clock `clk_0`):
//
//   s0  core view (`clk_core` / `reset_core`, 50 MHz default `core_pll`):
//       64-bit data, SYMBOLS (byte) addressing on an 8-byte aligned grid,
//       256-byte span (core base `0x0002_0300`), readLatency = 0, same-edge
//       `s0_readdatavalid`, `s0_waitrequest = reset_core`.
//   s1  HPS view (`clk_hps` / `reset_hps`, 50 MHz `clk_0`):
//       32-bit data, SYMBOLS (byte) addressing, 256-byte span (LW bridge
//       offset `0x0000_9000` / HPS phys `0xFF20_9000`), readLatency = 1,
//       no `waitrequest`, no `readdatavalid`. LO word at `+0` ([31:0]),
//       HI word at `+4` ([63:32]). Reads stay live and never stall even
//       during `soft_reset` (`ID`/`CAPS`/`DDR_*` always readable).
//
// Register map (authoritative offsets/values from `ingrid_cache_ctrl_map_pkg`):
//   0x00 ID                RO   64'h494E_4752_4341_4348 ("INGRCACH")
//   0x08 CAPS              RO   honest capabilities (16 KiB DM WT L1: HAS_CACHE_STORAGE=1)
//   0x10 CMD               WO   [0] DRAIN, [1] INVAL_ALL, [2] DRAIN_FORCE
//   0x18 STATUS            RO   [0] BUSY, [1] DRAIN_DONE, [2] INVAL_DONE,
//                               [3] DDR_DIRTY, [4] ERR_OVERLAP,
//                               [5] ERR_TIMEOUT, [6] ERR_PROTOCOL,
//                               [7] ERR_UNMAPPED, [15:8] DIRTY_BANK_MASK,
//                               [63:32] MAINT_EPOCH
//   0x20 ERR_CLEAR         W1C  [7:4] clear sticky ERR_* bits
//   0x28 DDR_CORE_BASE     RO   0x0000_0000_8000_0000
//   0x30 DDR_SPAN          RO   0x0000_0000_0400_0000 (64 MiB)
//   0x38 DDR_HPS_PHYS_BASE RO   0x0000_0000_3000_0000
//
// Internal CDC (`clk_hps` <-> `clk_core`):
//   - HPS `s1` writes to `CMD` and `ERR_CLEAR` cross via independent 4-phase
//     toggle handshakes (`hps_cmd_*`, `hps_clr_*`, plus `hps_ovl_*` for
//     back-to-back HPS `CMD` overlap).
//   - `STATUS[63:0]` crosses back from `clk_core` -> `clk_hps` via a 4-phase
//     atomic 64-bit snapshot bridge (`st_req_c`/`st_ack_h`, `st_snapshot_c`),
//     eliminating torn multi-bit reads and guaranteeing that an HPS `CMD`
//     handshake does not complete until the post-command `STATUS` snapshot is
//     already latched in `clk_hps`.

`default_nettype none

import ingrid_cache_ctrl_map_pkg::*;

module ingrid_cache_ctrl #(
    // Default maintenance watchdog in clk_core cycles (80 ms @ 50 MHz; 0 = disabled).
    parameter logic [31:0] MAINT_TIMEOUT_CYCLES = 32'd4_000_000
) (
    // Core clock domain (`core_pll.outclk0`, 50 MHz default).
    input  wire logic        clk_core,
    input  wire logic        reset_core,
    // Synchronous warm-restart clear from ingrid_spade_core_wrapper (`clk_core`).
    input  wire logic        soft_reset,

    // Core Avalon-MM slave view: 64-bit, SYMBOLS addressing, 256 B span, lat-0.
    input  wire logic [7:0]  s0_address,
    input  wire logic        s0_read,
    input  wire logic        s0_write,
    input  wire logic [63:0] s0_writedata,
    input  wire logic [7:0]  s0_byteenable,
    output logic [63:0]      s0_readdata,
    output logic             s0_waitrequest,
    output logic             s0_readdatavalid,

    // HPS clock domain (`clk_0`, 50 MHz).
    input  wire logic        clk_hps,
    input  wire logic        reset_hps,

    // HPS Avalon-MM slave view: 32-bit, SYMBOLS addressing, 256 B span, lat-1.
    input  wire logic [7:0]  s1_address,
    input  wire logic        s1_read,
    input  wire logic        s1_write,
    input  wire logic [31:0] s1_writedata,
    input  wire logic [3:0]  s1_byteenable,
    output logic [31:0]      s1_readdata,

    // Maintenance & diagnostic conduit to/from ingrid_spade_core_wrapper (`clk_core`).
    output logic             maint_drain_req,
    output logic             maint_drain_force,
    output logic             maint_inval_req,
    input  wire logic        maint_ack,
    input  wire logic        maint_busy,
    input  wire logic        maint_err_timeout,
    input  wire logic        ddr_dirty,
    input  wire logic [7:0]  dirty_bank_mask,
    input  wire logic        err_protocol_pulse,
    input  wire logic        err_unmapped_pulse
);
    // 64-bit register grid indices (byte offset >> 3).
    localparam logic [4:0] REG_ID                = INGRID_CACHE_CTRL_ID_OFFSET[7:3];
    localparam logic [4:0] REG_CAPS              = INGRID_CACHE_CTRL_CAPS_OFFSET[7:3];
    localparam logic [4:0] REG_CMD               = INGRID_CACHE_CTRL_CMD_OFFSET[7:3];
    localparam logic [4:0] REG_STATUS            = INGRID_CACHE_CTRL_STATUS_OFFSET[7:3];
    localparam logic [4:0] REG_ERR_CLEAR         = INGRID_CACHE_CTRL_ERR_CLEAR_OFFSET[7:3];
    localparam logic [4:0] REG_DDR_CORE_BASE     = INGRID_CACHE_CTRL_DDR_CORE_BASE_OFFSET[7:3];
    localparam logic [4:0] REG_DDR_SPAN          = INGRID_CACHE_CTRL_DDR_SPAN_OFFSET[7:3];
    localparam logic [4:0] REG_DDR_HPS_PHYS_BASE = INGRID_CACHE_CTRL_DDR_HPS_PHYS_BASE_OFFSET[7:3];

    // ==================================================================
    // Cross-domain signals (4-phase toggle handshakes + static payloads).
    // ==================================================================
    // clk_hps -> clk_core: CMD channel
    logic        hps_cmd_req_tog;
    logic [2:0]  hps_cmd_bits_h;
    logic        hps_cmd_ack_c;

    // clk_hps -> clk_core: back-to-back HPS CMD overlap channel
    logic        hps_ovl_req_tog;
    logic        hps_ovl_ack_c;

    // clk_hps -> clk_core: ERR_CLEAR W1C channel
    logic        hps_clr_req_tog;
    logic [3:0]  hps_clr_mask_h;
    logic [3:0]  hps_clr_queued_h;
    logic        hps_clr_ack_c;

    // clk_core -> clk_hps: atomic 64-bit STATUS snapshot channel
    logic        st_req_c;
    logic [63:0] st_snapshot_c;
    logic        st_ack_h;
    logic [63:0] st_shadow_h;

    // ==================================================================
    // Synchronizers into clk_core.
    // ==================================================================
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_cmd_req_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_cmd_req_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_ovl_req_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_ovl_req_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_clr_req_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_clr_req_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic st_ack_meta_c;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic st_ack_sync_c;

    // ==================================================================
    // Synchronizers into clk_hps.
    // ==================================================================
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_cmd_ack_meta_h;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_cmd_ack_sync_h;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_ovl_ack_meta_h;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_ovl_ack_sync_h;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_clr_ack_meta_h;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hps_clr_ack_sync_h;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic st_req_meta_h;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic st_req_sync_h;

    // ==================================================================
    // Core clock domain (`clk_core`): maintenance FSM, status, s0 slave.
    // ==================================================================
    typedef enum logic [2:0] {
        M_IDLE         = 3'd0,
        M_DRAIN_REQ    = 3'd1,
        M_DRAIN_DROP   = 3'd2,
        M_INVAL_REQ    = 3'd3,
        M_INVAL_DROP   = 3'd4,
        M_TIMEOUT_WAIT = 3'd5,
        M_TIMEOUT_DROP = 3'd6
    } maint_state_t;

    maint_state_t maint_state;
    logic         pending_inval;
    logic [31:0]  watchdog_cnt;
    logic         drain_done;
    logic         inval_done;
    logic         err_overlap;
    logic         err_timeout;
    logic         err_protocol;
    logic         err_unmapped;
    logic [31:0]  maint_epoch;

    // Snapshot-barrier state for HPS CMD and ERR_CLEAR handshakes:
    //   2'd0 = idle
    //   2'd1 = command/clear applied on prior edge; wait to push fresh snapshot
    //   2'd2 = fresh snapshot in flight; ack HPS toggle once snapshot lands
    logic [1:0]   hps_cmd_wait_snap;
    logic [1:0]   hps_clr_wait_snap;

    wire [4:0] s0_reg_idx = s0_address[7:3];
    wire       s0_write_en = !reset_core && !soft_reset && s0_write && s0_byteenable[0];

    wire [2:0] core_cmd_bits = {
        s0_writedata[INGRID_CACHE_CTRL_CMD_DRAIN_FORCE_BIT],
        s0_writedata[INGRID_CACHE_CTRL_CMD_INVAL_ALL_BIT],
        s0_writedata[INGRID_CACHE_CTRL_CMD_DRAIN_BIT]
    };
    wire core_cmd_valid = s0_write_en && (s0_reg_idx == REG_CMD) && (|core_cmd_bits);

    wire [3:0] core_clr_mask = (s0_write_en && (s0_reg_idx == REG_ERR_CLEAR)) ? {
        s0_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_UNMAPPED_BIT],
        s0_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_PROTOCOL_BIT],
        s0_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_TIMEOUT_BIT],
        s0_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_OVERLAP_BIT]
    } : 4'b0;

    wire hps_cmd_fire  = (hps_cmd_req_sync != hps_cmd_ack_c) && (hps_cmd_wait_snap == 2'd0);
    wire hps_cmd_valid = hps_cmd_fire && (|hps_cmd_bits_h);
    wire hps_ovl_fire  = (hps_ovl_req_sync != hps_ovl_ack_c);
    wire hps_clr_fire  = (hps_clr_req_sync != hps_clr_ack_c) && (hps_clr_wait_snap == 2'd0);

    wire status_busy_c = (maint_state != M_IDLE) || maint_busy;

    wire [63:0] live_status_c = {
        maint_epoch,      // [63:32] MAINT_EPOCH
        16'b0,            // [31:16] reserved
        dirty_bank_mask,  // [15:8]  DIRTY_BANK_MASK
        err_unmapped,     // [7]     ERR_UNMAPPED
        err_protocol,     // [6]     ERR_PROTOCOL
        err_timeout,      // [5]     ERR_TIMEOUT
        err_overlap,      // [4]     ERR_OVERLAP
        ddr_dirty,        // [3]     DDR_DIRTY
        inval_done,       // [2]     INVAL_DONE
        drain_done,       // [1]     DRAIN_DONE
        status_busy_c     // [0]     BUSY
    };

    // Combinational s0 read mux (latency 0, same contract as CLINT / UART).
    logic [63:0] s0_read_mux;
    always_comb begin
        case (s0_reg_idx)
            REG_ID:                s0_read_mux = INGRID_CACHE_CTRL_ID_VALUE;
            REG_CAPS:              s0_read_mux = INGRID_CACHE_CTRL_CAPS_VALUE;
            REG_CMD:               s0_read_mux = 64'b0;
            REG_STATUS:            s0_read_mux = soft_reset ? 64'b0 : live_status_c;
            REG_ERR_CLEAR:         s0_read_mux = 64'b0;
            REG_DDR_CORE_BASE:     s0_read_mux = INGRID_DDR_CORE_BASE;
            REG_DDR_SPAN:          s0_read_mux = INGRID_DDR_SIZE;
            REG_DDR_HPS_PHYS_BASE: s0_read_mux = INGRID_DDR_HPS_PHYS_BASE;
            default:               s0_read_mux = 64'b0;
        endcase
    end

    assign s0_waitrequest   = reset_core;
    assign s0_readdatavalid = !reset_core && s0_read;
    assign s0_readdata      = s0_readdatavalid ? s0_read_mux : 64'b0;

    wire st_idle_c = (st_req_c == st_ack_sync_c);
    wire st_need_push_c = (st_snapshot_c != live_status_c)
        || (hps_cmd_wait_snap == 2'd1)
        || (hps_clr_wait_snap == 2'd1);

    wire       cmd_in_any = core_cmd_valid || hps_cmd_valid;
    wire [2:0] chosen_cmd = core_cmd_valid ? core_cmd_bits : hps_cmd_bits_h;
    wire       want_drain = chosen_cmd[0] || chosen_cmd[2];
    wire       want_force = chosen_cmd[2];
    wire       want_inval = chosen_cmd[1];
    wire [3:0] clr_mask   = core_clr_mask | (hps_clr_fire ? hps_clr_mask_h : 4'b0);

    wire ev_overlap = hps_ovl_fire
        || ((maint_state == M_IDLE) && cmd_in_any && maint_busy)
        || ((maint_state == M_IDLE) && core_cmd_valid && hps_cmd_valid && !maint_busy)
        || ((maint_state != M_IDLE) && cmd_in_any);

    wire watchdog_expired = (MAINT_TIMEOUT_CYCLES != 32'd0) && (watchdog_cnt <= 32'd1);
    wire ev_timeout = maint_err_timeout
        || (((maint_state == M_DRAIN_REQ) || (maint_state == M_INVAL_REQ))
            && !maint_ack && watchdog_expired);

    always_ff @(posedge clk_core) begin
        if (reset_core) begin
            hps_cmd_req_meta  <= 1'b0;
            hps_cmd_req_sync  <= 1'b0;
            hps_ovl_req_meta  <= 1'b0;
            hps_ovl_req_sync  <= 1'b0;
            hps_clr_req_meta  <= 1'b0;
            hps_clr_req_sync  <= 1'b0;
            st_ack_meta_c     <= 1'b0;
            st_ack_sync_c     <= 1'b0;

            hps_cmd_ack_c     <= 1'b0;
            hps_ovl_ack_c     <= 1'b0;
            hps_clr_ack_c     <= 1'b0;
            hps_cmd_wait_snap <= 2'd0;
            hps_clr_wait_snap <= 2'd0;

            st_req_c          <= 1'b0;
            st_snapshot_c     <= 64'b0;

            maint_state       <= M_IDLE;
            maint_drain_req   <= 1'b0;
            maint_drain_force <= 1'b0;
            maint_inval_req   <= 1'b0;
            pending_inval     <= 1'b0;
            watchdog_cnt      <= 32'd0;
            drain_done        <= 1'b0;
            inval_done        <= 1'b0;
            err_overlap       <= 1'b0;
            err_timeout       <= 1'b0;
            err_protocol      <= 1'b0;
            err_unmapped      <= 1'b0;
            maint_epoch       <= 32'd0;
        end else begin
            // Always keep CDC synchronizers advancing.
            hps_cmd_req_meta <= hps_cmd_req_tog;
            hps_cmd_req_sync <= hps_cmd_req_meta;
            hps_ovl_req_meta <= hps_ovl_req_tog;
            hps_ovl_req_sync <= hps_ovl_req_meta;
            hps_clr_req_meta <= hps_clr_req_tog;
            hps_clr_req_sync <= hps_clr_req_meta;
            st_ack_meta_c    <= st_ack_h;
            st_ack_sync_c    <= st_ack_meta_c;

            if (soft_reset) begin
                // Warm restart: clear protocol/diagnostic state and cancel
                // maintenance requests while continuing to acknowledge any
                // open HPS CDC toggles and pushing a zeroed STATUS snapshot
                // so the clk_hps s1 view never stalls or wedges.
                maint_state       <= M_IDLE;
                maint_drain_req   <= 1'b0;
                maint_drain_force <= 1'b0;
                maint_inval_req   <= 1'b0;
                pending_inval     <= 1'b0;
                watchdog_cnt      <= 32'd0;
                drain_done        <= 1'b0;
                inval_done        <= 1'b0;
                err_overlap       <= 1'b0;
                err_timeout       <= 1'b0;
                err_protocol      <= 1'b0;
                err_unmapped      <= 1'b0;
                maint_epoch       <= 32'd0;

                hps_cmd_ack_c     <= hps_cmd_req_sync;
                hps_cmd_wait_snap <= 2'd0;
                hps_ovl_ack_c     <= hps_ovl_req_sync;
                hps_clr_ack_c     <= hps_clr_req_sync;
                hps_clr_wait_snap <= 2'd0;

                if (st_idle_c && (st_snapshot_c != 64'b0)) begin
                    st_snapshot_c <= 64'b0;
                    st_req_c      <= ~st_req_c;
                end
            end else begin
                if (hps_ovl_fire) begin
                    hps_ovl_ack_c <= hps_ovl_req_sync;
                end

                // Snapshot bridge completion / launch (runs before any Cycle-C0
                // `hps_*_wait_snap <= 2'd1` assignments take effect).
                if (st_idle_c) begin
                    if (hps_cmd_wait_snap == 2'd2) begin
                        hps_cmd_ack_c     <= hps_cmd_req_sync;
                        hps_cmd_wait_snap <= 2'd0;
                    end
                    if (hps_clr_wait_snap == 2'd2) begin
                        hps_clr_ack_c     <= hps_clr_req_sync;
                        hps_clr_wait_snap <= 2'd0;
                    end
                    if (st_need_push_c) begin
                        st_snapshot_c <= live_status_c;
                        st_req_c      <= ~st_req_c;
                        if (hps_cmd_wait_snap == 2'd1) begin
                            hps_cmd_wait_snap <= 2'd2;
                        end
                        if (hps_clr_wait_snap == 2'd1) begin
                            hps_clr_wait_snap <= 2'd2;
                        end
                    end
                end

                if (hps_clr_fire) begin
                    hps_clr_wait_snap <= 2'd1;
                end

                if (hps_cmd_fire) begin
                    hps_cmd_wait_snap <= 2'd1;
                end

                // Maintenance sequencer FSM (`clk_core`).
                case (maint_state)
                    M_IDLE: begin
                        maint_drain_req   <= 1'b0;
                        maint_drain_force <= 1'b0;
                        maint_inval_req   <= 1'b0;
                        pending_inval     <= 1'b0;
                        watchdog_cnt      <= 32'd0;

                        if (cmd_in_any && !maint_busy) begin
                            drain_done   <= 1'b0;
                            inval_done   <= 1'b0;
                            watchdog_cnt <= MAINT_TIMEOUT_CYCLES;

                            if (want_drain) begin
                                maint_drain_req   <= 1'b1;
                                maint_drain_force <= want_force;
                                pending_inval     <= want_inval;
                                maint_state       <= M_DRAIN_REQ;
                            end else if (want_inval) begin
                                maint_inval_req   <= 1'b1;
                                maint_state       <= M_INVAL_REQ;
                            end
                        end
                    end

                    M_DRAIN_REQ: begin
                        if (maint_ack) begin
                            maint_drain_req   <= 1'b0;
                            maint_drain_force <= 1'b0;
                            drain_done        <= 1'b1;
                            maint_state       <= M_DRAIN_DROP;
                        end else if (maint_err_timeout || watchdog_expired) begin
                            maint_state <= M_TIMEOUT_WAIT;
                        end else if (MAINT_TIMEOUT_CYCLES != 32'd0) begin
                            watchdog_cnt <= watchdog_cnt - 32'd1;
                        end
                    end

                    M_DRAIN_DROP: begin
                        if (!maint_ack) begin
                            if (pending_inval) begin
                                pending_inval   <= 1'b0;
                                maint_inval_req <= 1'b1;
                                watchdog_cnt    <= MAINT_TIMEOUT_CYCLES;
                                maint_state     <= M_INVAL_REQ;
                            end else begin
                                maint_epoch <= maint_epoch + 32'd1;
                                maint_state <= M_IDLE;
                            end
                        end
                    end

                    M_INVAL_REQ: begin
                        if (maint_ack) begin
                            maint_inval_req <= 1'b0;
                            inval_done      <= 1'b1;
                            maint_state     <= M_INVAL_DROP;
                        end else if (maint_err_timeout || watchdog_expired) begin
                            maint_state <= M_TIMEOUT_WAIT;
                        end else if (MAINT_TIMEOUT_CYCLES != 32'd0) begin
                            watchdog_cnt <= watchdog_cnt - 32'd1;
                        end
                    end

                    M_INVAL_DROP: begin
                        if (!maint_ack) begin
                            maint_epoch <= maint_epoch + 32'd1;
                            maint_state <= M_IDLE;
                        end
                    end

                    M_TIMEOUT_WAIT: begin
                        // Keep request asserted until wrapper's in-flight bus
                        // command finishes so Avalon stability is never broken.
                        if (maint_ack) begin
                            maint_drain_req   <= 1'b0;
                            maint_drain_force <= 1'b0;
                            maint_inval_req   <= 1'b0;
                            pending_inval     <= 1'b0;
                            maint_state       <= M_TIMEOUT_DROP;
                        end
                    end

                    M_TIMEOUT_DROP: begin
                        if (!maint_ack) begin
                            maint_state <= M_IDLE;
                        end
                    end

                    default: begin
                        maint_state <= M_IDLE;
                    end
                endcase

                // Sticky error bits (hardware set wins over simultaneous W1C).
                err_overlap  <= ev_overlap         ? 1'b1 : (clr_mask[0] ? 1'b0 : err_overlap);
                err_timeout  <= ev_timeout         ? 1'b1 : (clr_mask[1] ? 1'b0 : err_timeout);
                err_protocol <= err_protocol_pulse ? 1'b1 : (clr_mask[2] ? 1'b0 : err_protocol);
                err_unmapped <= err_unmapped_pulse ? 1'b1 : (clr_mask[3] ? 1'b0 : err_unmapped);
            end
        end
    end

    // ==================================================================
    // HPS clock domain (`clk_hps`): 32-bit s1 slave & CDC initiator.
    // ==================================================================
    wire [4:0] s1_reg_idx = s1_address[7:3];
    wire       s1_high    = s1_address[2];
    wire       s1_lo_wr0  = s1_write && !s1_high && s1_byteenable[0];

    wire [2:0] s1_cmd_bits = {
        s1_writedata[INGRID_CACHE_CTRL_CMD_DRAIN_FORCE_BIT[4:0]],
        s1_writedata[INGRID_CACHE_CTRL_CMD_INVAL_ALL_BIT[4:0]],
        s1_writedata[INGRID_CACHE_CTRL_CMD_DRAIN_BIT[4:0]]
    };
    wire s1_cmd_write = s1_lo_wr0 && (s1_reg_idx == REG_CMD) && (|s1_cmd_bits);

    wire [3:0] s1_clr_bits = {
        s1_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_UNMAPPED_BIT[4:0]],
        s1_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_PROTOCOL_BIT[4:0]],
        s1_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_TIMEOUT_BIT[4:0]],
        s1_writedata[INGRID_CACHE_CTRL_ERR_CLEAR_ERR_OVERLAP_BIT[4:0]]
    };
    wire s1_clr_write = s1_lo_wr0 && (s1_reg_idx == REG_ERR_CLEAR) && (|s1_clr_bits);

    wire hps_cmd_inflight = (hps_cmd_req_tog != hps_cmd_ack_sync_h);
    wire hps_ovl_inflight = (hps_ovl_req_tog != hps_ovl_ack_sync_h);
    wire hps_clr_inflight = (hps_clr_req_tog != hps_clr_ack_sync_h);

    // Mask out stale DONE bits and assert BUSY=1 immediately on the HPS side
    // while a newly written HPS CMD is still crossing into clk_core.
    wire [31:0] s1_status_lo = {
        st_shadow_h[31:5],
        st_shadow_h[4] | hps_ovl_inflight,
        st_shadow_h[3],
        hps_cmd_inflight ? 3'b001 : st_shadow_h[2:0]
    };

    logic [31:0] s1_read_mux;
    always_comb begin
        case (s1_reg_idx)
            REG_ID:                s1_read_mux = s1_high ? INGRID_CACHE_CTRL_ID_VALUE[63:32]
                                                         : INGRID_CACHE_CTRL_ID_VALUE[31:0];
            REG_CAPS:              s1_read_mux = s1_high ? INGRID_CACHE_CTRL_CAPS_VALUE[63:32]
                                                         : INGRID_CACHE_CTRL_CAPS_VALUE[31:0];
            REG_CMD:               s1_read_mux = 32'b0;
            REG_STATUS:            s1_read_mux = s1_high ? st_shadow_h[63:32] : s1_status_lo;
            REG_ERR_CLEAR:         s1_read_mux = 32'b0;
            REG_DDR_CORE_BASE:     s1_read_mux = s1_high ? INGRID_DDR_CORE_BASE[63:32]
                                                         : INGRID_DDR_CORE_BASE[31:0];
            REG_DDR_SPAN:          s1_read_mux = s1_high ? INGRID_DDR_SIZE[63:32]
                                                         : INGRID_DDR_SIZE[31:0];
            REG_DDR_HPS_PHYS_BASE: s1_read_mux = s1_high ? INGRID_DDR_HPS_PHYS_BASE[63:32]
                                                         : INGRID_DDR_HPS_PHYS_BASE[31:0];
            default:               s1_read_mux = 32'b0;
        endcase
    end

    always_ff @(posedge clk_hps) begin
        if (reset_hps) begin
            hps_cmd_ack_meta_h <= 1'b0;
            hps_cmd_ack_sync_h <= 1'b0;
            hps_ovl_ack_meta_h <= 1'b0;
            hps_ovl_ack_sync_h <= 1'b0;
            hps_clr_ack_meta_h <= 1'b0;
            hps_clr_ack_sync_h <= 1'b0;
            st_req_meta_h      <= 1'b0;
            st_req_sync_h      <= 1'b0;

            hps_cmd_req_tog    <= 1'b0;
            hps_cmd_bits_h     <= 3'b0;
            hps_ovl_req_tog    <= 1'b0;
            hps_clr_req_tog    <= 1'b0;
            hps_clr_mask_h     <= 4'b0;
            hps_clr_queued_h   <= 4'b0;

            st_ack_h           <= 1'b0;
            st_shadow_h        <= 64'b0;
            s1_readdata        <= 32'b0;
        end else begin
            // Synchronize clk_core handshakes into clk_hps.
            hps_cmd_ack_meta_h <= hps_cmd_ack_c;
            hps_cmd_ack_sync_h <= hps_cmd_ack_meta_h;
            hps_ovl_ack_meta_h <= hps_ovl_ack_c;
            hps_ovl_ack_sync_h <= hps_ovl_ack_meta_h;
            hps_clr_ack_meta_h <= hps_clr_ack_c;
            hps_clr_ack_sync_h <= hps_clr_ack_meta_h;
            st_req_meta_h      <= st_req_c;
            st_req_sync_h      <= st_req_meta_h;

            // Receive atomic 64-bit STATUS snapshot from clk_core.
            if (st_req_sync_h != st_ack_h) begin
                st_shadow_h <= st_snapshot_c;
                st_ack_h    <= st_req_sync_h;
            end

            // Launch HPS CMD or flag overlap if a prior HPS CMD is still crossing.
            if (s1_cmd_write) begin
                if (!hps_cmd_inflight) begin
                    hps_cmd_bits_h  <= s1_cmd_bits;
                    hps_cmd_req_tog <= ~hps_cmd_req_tog;
                end else if (!hps_ovl_inflight) begin
                    hps_ovl_req_tog <= ~hps_ovl_req_tog;
                end
            end

            // Launch or queue HPS ERR_CLEAR W1C masks without dropping back-to-back clears.
            if (!hps_clr_inflight) begin
                if (s1_clr_write || (|hps_clr_queued_h)) begin
                    hps_clr_mask_h   <= (s1_clr_write ? s1_clr_bits : 4'b0) | hps_clr_queued_h;
                    hps_clr_queued_h <= 4'b0;
                    hps_clr_req_tog  <= ~hps_clr_req_tog;
                end
            end else if (s1_clr_write) begin
                hps_clr_queued_h <= hps_clr_queued_h | s1_clr_bits;
            end

            // Registered 1-cycle Avalon-MM read path (never stalls).
            if (s1_read) begin
                s1_readdata <= s1_read_mux;
            end
        end
    end
endmodule

`default_nettype wire
