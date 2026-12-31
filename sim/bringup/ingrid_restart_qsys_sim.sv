// Real-interconnect two-clock simulation top for warm-restart torture
// verification across low-bus clock crossers AND the direct 256-bit DDR path.
//
// Instantiates the ACTUAL QSys-generated `soc_system_mm_interconnect_0`
// (including its 4 `altera_avalon_st_handshake_clock_crosser` instances for
// `ingrid_mailbox` and `onchip_memory2_0.s2`, plus core-domain `ingrid_uart`,
// `ingrid_clint`, `ingrid_cache_ctrl`, `ingrid_plic`, and `ingrid_hdmi`) and
// the real `altera_irq_clock_crosser` (depth 3), alongside
// `ingrid_spade_core_wrapper` (including Spade `ingrid_cache_l1_v0`),
// `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart_wrapper`,
// `ingrid_clint_wrapper`, `ingrid_plic_wrapper`, `ingrid_hdmi_wrapper`,
// `ingrid_cache_ctrl`, and a 32 KiB dual-port BRAM model matching
// `onchip_memory2_0` (4096 x 64-bit s2 core side + 32-bit s1 HPS side, both
// on `clk_hps`).
//
// The direct 256-bit DDR master (`avm_ddr_*`, WORDS addressing) is exported
// to Cocotb alongside optional lossless `fault_*` stall hooks covering core
// commands, each low-bus barrier slave (BRAM, MBOX, UART, CLINT, CACHE_CTRL,
// PLIC, HDMI), and DDR drain/quiesce stalls.
`default_nettype none

module ingrid_restart_qsys_sim (
    input  wire logic         clk_hps,
    input  wire logic         clk_core,
    input  wire logic         base_reset,

    // HPS Avalon-MM slave port to ingrid_bringup (clk_hps, 64-byte span).
    input  wire logic [5:0]   bu_address,
    input  wire logic         bu_read,
    input  wire logic         bu_write,
    input  wire logic [31:0]  bu_writedata,
    input  wire logic [3:0]   bu_byteenable,
    output logic [31:0]       bu_readdata,

    // HPS Avalon-MM slave port to ingrid_mailbox.s1 (clk_hps, 256-byte span).
    input  wire logic [7:0]   mbox_address,
    input  wire logic         mbox_read,
    input  wire logic         mbox_write,
    input  wire logic [31:0]  mbox_writedata,
    input  wire logic [3:0]   mbox_byteenable,
    output logic [31:0]       mbox_readdata,

    // HPS Avalon-MM slave port to ingrid_cache_ctrl.s1 (clk_hps, 256-byte span).
    input  wire logic [7:0]   cache_address,
    input  wire logic         cache_read,
    input  wire logic         cache_write,
    input  wire logic [31:0]  cache_writedata,
    input  wire logic [3:0]   cache_byteenable,
    output logic [31:0]       cache_readdata,

    // HPS Avalon-MM slave port to dual-port BRAM s1 (clk_hps, 32 KiB byte-addressed).
    input  wire logic [14:0]  bram_s1_address,
    input  wire logic         bram_s1_read,
    input  wire logic         bram_s1_write,
    input  wire logic [31:0]  bram_s1_writedata,
    input  wire logic [3:0]   bram_s1_byteenable,
    output logic [31:0]       bram_s1_readdata,

    // Direct 256-bit Avalon-MM DDR master exported to Cocotb sparse DDR model.
    input  wire logic         avm_ddr_waitrequest,
    input  wire logic [255:0] avm_ddr_readdata,
    input  wire logic         avm_ddr_readdatavalid,
    output logic [26:0]       avm_ddr_address,
    output logic [7:0]        avm_ddr_burstcount,
    output logic              avm_ddr_read,
    output logic              avm_ddr_write,
    output logic [255:0]      avm_ddr_writedata,
    output logic [31:0]       avm_ddr_byteenable,

    // UART serial pins.
    input  wire logic         uart_rx,
    output logic              uart_tx,

    // Optional fault-injection hooks (drive 0 during normal operation).
    input  wire logic         fault_avm_waitreq,
    input  wire logic         fault_avm_hold_rdv,
    input  wire logic         fault_uart_waitreq,
    input  wire logic         fault_clint_waitreq,
    input  wire logic         fault_cache_ctrl_waitreq,
    input  wire logic         fault_plic_waitreq,
    input  wire logic         fault_hdmi_waitreq,

    // Architectural register debug port on ingrid_spade_core.
    input  wire logic [4:0]   dbg_addr,
    output logic [63:0]       dbg_value,

    // Source-side (clk_core) observability taps for Avalon stability & scoreboard.
    output logic [31:0]       obs_avm_address,
    output logic              obs_avm_read,
    output logic              obs_avm_write,
    output logic [63:0]       obs_avm_writedata,
    output logic [7:0]        obs_avm_byteenable,
    output logic              obs_avm_waitrequest,
    output logic [63:0]       obs_avm_readdata,
    output logic              obs_avm_readdatavalid,

    // Destination-side (clk_hps) write-commit taps for dual-side scoreboard.
    output logic              obs_bram_s2_commit_write,
    output logic [11:0]       obs_bram_s2_address,
    output logic [63:0]       obs_bram_s2_writedata,
    output logic [7:0]        obs_bram_s2_byteenable,
    output logic              obs_mbox_s0_write,
    output logic              obs_mbox_s0_read,
    output logic [4:0]        obs_mbox_s0_address,
    output logic [63:0]       obs_mbox_s0_writedata,
    output logic [7:0]        obs_mbox_s0_byteenable,

    // Interrupt & warm-restart handshake observation.
    output logic              mailbox_irq,
    output logic              mailbox_hps_irq,
    output logic              mailbox_irq_crosser_sender,
    output logic              uart_irq,
    output logic              clint_irq_software,
    output logic              clint_irq_timer,
    output logic              core_release,
    output logic              restart_req,
    output logic              reset_phase_go,
    output logic              mbox_soft_rst,
    output logic              uart_soft_rst,
    output logic              clint_soft_rst,
    output logic              cache_ctrl_soft_rst,
    output logic              plic_soft_rst,
    output logic              hdmi_soft_rst,
    output logic              core_released,
    output logic              drain_ack,
    output logic              reset_ack,
    output logic [3:0]        drain_stage_gray,
    output logic              ddr_dirty,
    output logic [7:0]        dirty_bank_mask,
    output logic              core_halt
);
    // ------------------------------------------------------------------
    // Bring-up <-> Core wrapper <-> Cache-ctrl conduits.
    // ------------------------------------------------------------------
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        mbox_irq_sync;
    logic        hdmi_irq;
    wire [3:0]   plic_irq_sources = {1'b0, hdmi_irq, uart_irq, mbox_irq_sync};
    logic        plic_irq_m_external;
    logic        plic_irq_s_external;
    logic [63:0] clint_mtime_value;

    logic        maint_drain_req;
    logic        maint_drain_force;
    logic        maint_inval_req;
    logic        maint_ack;
    logic        maint_busy;
    logic        maint_err_timeout;
    logic        err_protocol_pulse;
    logic        err_unmapped_pulse;

    assign mailbox_irq_crosser_sender = mbox_irq_sync;

    // ------------------------------------------------------------------
    // Core wrapper <-> soc_system_mm_interconnect_0 with lossless optional
    // fault-injection gates (0 = pure zero-latency combinational pass-through).
    // ------------------------------------------------------------------
    logic [31:0] wrapper_avm_address;
    logic        wrapper_avm_read;
    logic        wrapper_avm_write;
    logic [63:0] wrapper_avm_writedata;
    logic [7:0]  wrapper_avm_byteenable;
    logic        wrapper_avm_waitrequest;
    logic [63:0] wrapper_avm_readdata;
    logic        wrapper_avm_readdatavalid;

    logic        ic_avm_read;
    logic        ic_avm_write;
    logic        ic_avm_waitrequest;
    logic [63:0] ic_avm_readdata;
    logic        ic_avm_readdatavalid;

    // Never retract a command that the interconnect already sampled while stalled.
    logic ic_cmd_stalled;
    wire  gate_avm_cmd = fault_avm_waitreq && !ic_cmd_stalled;

    assign ic_avm_read             = gate_avm_cmd ? 1'b0 : wrapper_avm_read;
    assign ic_avm_write            = gate_avm_cmd ? 1'b0 : wrapper_avm_write;
    assign wrapper_avm_waitrequest = gate_avm_cmd ? 1'b1 : ic_avm_waitrequest;

    // 1-deep lossless response holding register for fault_avm_hold_rdv.
    logic        rdv_held_valid;
    logic [63:0] rdv_held_data;

    always_ff @(posedge clk_core) begin
        if (base_reset) begin
            ic_cmd_stalled <= 1'b0;
            rdv_held_valid <= 1'b0;
            rdv_held_data  <= 64'b0;
        end else begin
            ic_cmd_stalled <= (ic_avm_read || ic_avm_write) && ic_avm_waitrequest;
            if (fault_avm_hold_rdv) begin
                if (ic_avm_readdatavalid) begin
                    rdv_held_valid <= 1'b1;
                    rdv_held_data  <= ic_avm_readdata;
                end
            end else begin
                rdv_held_valid <= 1'b0;
            end
        end
    end

    assign wrapper_avm_readdatavalid = fault_avm_hold_rdv
                                     ? 1'b0
                                     : (rdv_held_valid || ic_avm_readdatavalid);
    assign wrapper_avm_readdata      = rdv_held_valid ? rdv_held_data : ic_avm_readdata;

    // Export wrapper-side AVM signals for continuous Avalon-MM stability monitor
    // and source-side write acceptance tracking.
    assign obs_avm_address       = wrapper_avm_address;
    assign obs_avm_read          = wrapper_avm_read;
    assign obs_avm_write         = wrapper_avm_write;
    assign obs_avm_writedata     = wrapper_avm_writedata;
    assign obs_avm_byteenable    = wrapper_avm_byteenable;
    assign obs_avm_waitrequest   = wrapper_avm_waitrequest;
    assign obs_avm_readdata      = wrapper_avm_readdata;
    assign obs_avm_readdatavalid = wrapper_avm_readdatavalid;

    // ------------------------------------------------------------------
    // Interconnect slave wires + optional slave-boundary waitrequest stalls.
    // ------------------------------------------------------------------
    logic [7:0]  ic_uart_address;
    logic        ic_uart_write;
    logic        ic_uart_read;
    logic [63:0] ic_uart_writedata;
    logic [7:0]  ic_uart_byteenable;
    logic [63:0] uart_readdata;
    logic        uart_readdatavalid;
    logic        uart_waitrequest_raw;

    wire uart_read_gated       = fault_uart_waitreq ? 1'b0 : ic_uart_read;
    wire uart_write_gated      = fault_uart_waitreq ? 1'b0 : ic_uart_write;
    wire uart_waitrequest_eff  = fault_uart_waitreq ? 1'b1 : uart_waitrequest_raw;

    logic [7:0]  ic_clint_address;
    logic        ic_clint_write;
    logic        ic_clint_read;
    logic [63:0] ic_clint_writedata;
    logic [7:0]  ic_clint_byteenable;
    logic [63:0] clint_readdata;
    logic        clint_readdatavalid;
    logic        clint_waitrequest_raw;

    wire clint_read_gated      = fault_clint_waitreq ? 1'b0 : ic_clint_read;
    wire clint_write_gated     = fault_clint_waitreq ? 1'b0 : ic_clint_write;
    wire clint_waitrequest_eff = fault_clint_waitreq ? 1'b1 : clint_waitrequest_raw;

    logic [7:0]  ic_cache_ctrl_address;
    logic        ic_cache_ctrl_write;
    logic        ic_cache_ctrl_read;
    logic [63:0] ic_cache_ctrl_writedata;
    logic [7:0]  ic_cache_ctrl_byteenable;
    logic [63:0] cache_ctrl_readdata;
    logic        cache_ctrl_readdatavalid;
    logic        cache_ctrl_waitrequest_raw;

    wire cache_ctrl_read_gated      = fault_cache_ctrl_waitreq ? 1'b0 : ic_cache_ctrl_read;
    wire cache_ctrl_write_gated     = fault_cache_ctrl_waitreq ? 1'b0 : ic_cache_ctrl_write;
    wire cache_ctrl_waitrequest_eff = fault_cache_ctrl_waitreq ? 1'b1 : cache_ctrl_waitrequest_raw;

    logic [21:0] ic_plic_address;
    logic        ic_plic_write;
    logic        ic_plic_read;
    logic [63:0] ic_plic_writedata;
    logic [7:0]  ic_plic_byteenable;
    logic [63:0] plic_readdata;
    logic        plic_readdatavalid;
    logic        plic_waitrequest_raw;

    wire plic_read_gated      = fault_plic_waitreq ? 1'b0 : ic_plic_read;
    wire plic_write_gated     = fault_plic_waitreq ? 1'b0 : ic_plic_write;
    wire plic_waitrequest_eff = fault_plic_waitreq ? 1'b1 : plic_waitrequest_raw;

    logic [8:0]  ic_hdmi_ctrl_address;
    logic        ic_hdmi_ctrl_write;
    logic        ic_hdmi_ctrl_read;
    logic [63:0] ic_hdmi_ctrl_writedata;
    logic [7:0]  ic_hdmi_ctrl_byteenable;
    logic [63:0] hdmi_ctrl_readdata;
    logic        hdmi_ctrl_readdatavalid;
    logic        hdmi_ctrl_waitrequest_raw;

    wire hdmi_ctrl_read_gated      = fault_hdmi_waitreq ? 1'b0 : ic_hdmi_ctrl_read;
    wire hdmi_ctrl_write_gated     = fault_hdmi_waitreq ? 1'b0 : ic_hdmi_ctrl_write;
    wire hdmi_ctrl_waitrequest_eff = fault_hdmi_waitreq ? 1'b1 : hdmi_ctrl_waitrequest_raw;

    logic [14:0] ic_hdmi_fb_address;
    logic        ic_hdmi_fb_write;
    logic        ic_hdmi_fb_read;
    logic [63:0] ic_hdmi_fb_writedata;
    logic [7:0]  ic_hdmi_fb_byteenable;
    logic [63:0] hdmi_fb_readdata;
    logic        hdmi_fb_readdatavalid;
    logic        hdmi_fb_waitrequest;

    logic [11:0] ic_hdmi_font_address;
    logic        ic_hdmi_font_write;
    logic        ic_hdmi_font_read;
    logic [63:0] ic_hdmi_font_writedata;
    logic [7:0]  ic_hdmi_font_byteenable;
    logic [63:0] hdmi_font_readdata;
    logic        hdmi_font_readdatavalid;
    logic        hdmi_font_waitrequest;

    logic [4:0]  ic_mbox_s0_address;
    logic        ic_mbox_s0_write;
    logic        ic_mbox_s0_read;
    logic [63:0] ic_mbox_s0_writedata;
    logic [7:0]  ic_mbox_s0_byteenable;
    logic [63:0] mbox_s0_readdata;

    logic [11:0] ic_bram_s2_address;
    logic        ic_bram_s2_write;
    logic [63:0] ic_bram_s2_writedata;
    logic [7:0]  ic_bram_s2_byteenable;
    logic        ic_bram_s2_chipselect;
    logic        ic_bram_s2_clken;
    logic [63:0] bram_s2_readdata;

    assign obs_bram_s2_commit_write = ic_bram_s2_chipselect && ic_bram_s2_clken && ic_bram_s2_write;
    assign obs_bram_s2_address      = ic_bram_s2_address;
    assign obs_bram_s2_writedata    = ic_bram_s2_writedata;
    assign obs_bram_s2_byteenable   = ic_bram_s2_byteenable;

    assign obs_mbox_s0_write        = ic_mbox_s0_write;
    assign obs_mbox_s0_read         = ic_mbox_s0_read;
    assign obs_mbox_s0_address      = ic_mbox_s0_address;
    assign obs_mbox_s0_writedata    = ic_mbox_s0_writedata;
    assign obs_mbox_s0_byteenable   = ic_mbox_s0_byteenable;

    // ------------------------------------------------------------------
    // Dual-port 32 KiB BRAM model on clk_hps (matching onchip_memory2_0):
    //   - s2: 64-bit word-addressed core port (4096 x 64-bit), readLatency=1
    //   - s1: 32-bit byte-addressed HPS port, readLatency=1
    // Retained across warm core restart (never cleared on base_reset either,
    // matching on-chip SRAM contents loaded before release).
    // ------------------------------------------------------------------
    logic [63:0] bram_mem [0:4095];

    wire [11:0] bram_s1_word_idx = bram_s1_address[14:3];
    wire        bram_s1_high     = bram_s1_address[2];

    function automatic logic [63:0] apply_be64(
        input logic [63:0] cur,
        input logic [7:0]  be,
        input logic [63:0] wdata
    );
        logic [63:0] res;
        res = cur;
        for (int b = 0; b < 8; b++) begin
            if (be[b]) res[8*b +: 8] = wdata[8*b +: 8];
        end
        return res;
    endfunction

    always_ff @(posedge clk_hps) begin
        // Core s2 port (64-bit)
        if (ic_bram_s2_chipselect && ic_bram_s2_clken) begin
            if (ic_bram_s2_write) begin
                bram_mem[ic_bram_s2_address] <= apply_be64(
                    bram_mem[ic_bram_s2_address],
                    ic_bram_s2_byteenable,
                    ic_bram_s2_writedata
                );
            end
            bram_s2_readdata <= bram_mem[ic_bram_s2_address];
        end

        // HPS s1 port (32-bit byte-addressed)
        if (bram_s1_write && (bram_s1_byteenable != 4'b0)) begin
            if (bram_s1_high) begin
                bram_mem[bram_s1_word_idx] <= apply_be64(
                    bram_mem[bram_s1_word_idx],
                    {bram_s1_byteenable, 4'b0000},
                    {bram_s1_writedata, 32'b0}
                );
            end else begin
                bram_mem[bram_s1_word_idx] <= apply_be64(
                    bram_mem[bram_s1_word_idx],
                    {4'b0000, bram_s1_byteenable},
                    {32'b0, bram_s1_writedata}
                );
            end
        end
        if (bram_s1_read) begin
            bram_s1_readdata <= bram_s1_high
                              ? bram_mem[bram_s1_word_idx][63:32]
                              : bram_mem[bram_s1_word_idx][31:0];
        end
    end

    // ------------------------------------------------------------------
    // Real QSys-generated Avalon-MM Interconnect (4 handshake clock crossers).
    // Reset ONLY on hard base_reset — NEVER during warm core restart.
    // ------------------------------------------------------------------
    soc_system_mm_interconnect_0 u_mm_interconnect_0 (
        .clk_0_clk_clk                                       (clk_hps),
        .core_pll_outclk0_clk                                (clk_core),
        .ingrid_mailbox_reset_reset_bridge_in_reset_reset    (base_reset),
        .ingrid_spade_core_reset_reset_bridge_in_reset_reset (base_reset),

        .ingrid_spade_core_avm_address                       (wrapper_avm_address),
        .ingrid_spade_core_avm_waitrequest                   (ic_avm_waitrequest),
        .ingrid_spade_core_avm_byteenable                    (wrapper_avm_byteenable),
        .ingrid_spade_core_avm_read                          (ic_avm_read),
        .ingrid_spade_core_avm_readdata                      (ic_avm_readdata),
        .ingrid_spade_core_avm_readdatavalid                 (ic_avm_readdatavalid),
        .ingrid_spade_core_avm_write                         (ic_avm_write),
        .ingrid_spade_core_avm_writedata                     (wrapper_avm_writedata),

        .hdmi_pll_reconfig_mgmt_avalon_slave_address         (),
        .hdmi_pll_reconfig_mgmt_avalon_slave_write           (),
        .hdmi_pll_reconfig_mgmt_avalon_slave_read            (),
        .hdmi_pll_reconfig_mgmt_avalon_slave_readdata        (32'd1),
        .hdmi_pll_reconfig_mgmt_avalon_slave_writedata       (),
        .hdmi_pll_reconfig_mgmt_avalon_slave_byteenable      (),
        .hdmi_pll_reconfig_mgmt_avalon_slave_waitrequest     (1'b0),

        .ingrid_cache_ctrl_s0_address                        (ic_cache_ctrl_address),
        .ingrid_cache_ctrl_s0_write                          (ic_cache_ctrl_write),
        .ingrid_cache_ctrl_s0_read                           (ic_cache_ctrl_read),
        .ingrid_cache_ctrl_s0_readdata                       (cache_ctrl_readdata),
        .ingrid_cache_ctrl_s0_writedata                      (ic_cache_ctrl_writedata),
        .ingrid_cache_ctrl_s0_byteenable                     (ic_cache_ctrl_byteenable),
        .ingrid_cache_ctrl_s0_readdatavalid                  (cache_ctrl_readdatavalid),
        .ingrid_cache_ctrl_s0_waitrequest                    (cache_ctrl_waitrequest_eff),

        .ingrid_clint_s0_address                             (ic_clint_address),
        .ingrid_clint_s0_write                               (ic_clint_write),
        .ingrid_clint_s0_read                                (ic_clint_read),
        .ingrid_clint_s0_readdata                            (clint_readdata),
        .ingrid_clint_s0_writedata                           (ic_clint_writedata),
        .ingrid_clint_s0_byteenable                          (ic_clint_byteenable),
        .ingrid_clint_s0_readdatavalid                       (clint_readdatavalid),
        .ingrid_clint_s0_waitrequest                         (clint_waitrequest_eff),

        .ingrid_hdmi_s_ctrl_address                          (ic_hdmi_ctrl_address),
        .ingrid_hdmi_s_ctrl_write                            (ic_hdmi_ctrl_write),
        .ingrid_hdmi_s_ctrl_read                             (ic_hdmi_ctrl_read),
        .ingrid_hdmi_s_ctrl_readdata                         (hdmi_ctrl_readdata),
        .ingrid_hdmi_s_ctrl_writedata                        (ic_hdmi_ctrl_writedata),
        .ingrid_hdmi_s_ctrl_byteenable                       (ic_hdmi_ctrl_byteenable),
        .ingrid_hdmi_s_ctrl_readdatavalid                    (hdmi_ctrl_readdatavalid),
        .ingrid_hdmi_s_ctrl_waitrequest                      (hdmi_ctrl_waitrequest_eff),

        .ingrid_hdmi_s_fb_address                            (ic_hdmi_fb_address),
        .ingrid_hdmi_s_fb_write                              (ic_hdmi_fb_write),
        .ingrid_hdmi_s_fb_read                               (ic_hdmi_fb_read),
        .ingrid_hdmi_s_fb_readdata                           (hdmi_fb_readdata),
        .ingrid_hdmi_s_fb_writedata                          (ic_hdmi_fb_writedata),
        .ingrid_hdmi_s_fb_byteenable                         (ic_hdmi_fb_byteenable),
        .ingrid_hdmi_s_fb_readdatavalid                      (hdmi_fb_readdatavalid),
        .ingrid_hdmi_s_fb_waitrequest                        (hdmi_fb_waitrequest),

        .ingrid_hdmi_s_font_address                          (ic_hdmi_font_address),
        .ingrid_hdmi_s_font_write                            (ic_hdmi_font_write),
        .ingrid_hdmi_s_font_read                             (ic_hdmi_font_read),
        .ingrid_hdmi_s_font_readdata                         (hdmi_font_readdata),
        .ingrid_hdmi_s_font_writedata                        (ic_hdmi_font_writedata),
        .ingrid_hdmi_s_font_byteenable                       (ic_hdmi_font_byteenable),
        .ingrid_hdmi_s_font_readdatavalid                    (hdmi_font_readdatavalid),
        .ingrid_hdmi_s_font_waitrequest                      (hdmi_font_waitrequest),

        .ingrid_mailbox_s0_address                           (ic_mbox_s0_address),
        .ingrid_mailbox_s0_write                             (ic_mbox_s0_write),
        .ingrid_mailbox_s0_read                              (ic_mbox_s0_read),
        .ingrid_mailbox_s0_readdata                          (mbox_s0_readdata),
        .ingrid_mailbox_s0_writedata                         (ic_mbox_s0_writedata),
        .ingrid_mailbox_s0_byteenable                        (ic_mbox_s0_byteenable),

        .ingrid_plic_s0_address                              (ic_plic_address),
        .ingrid_plic_s0_write                                (ic_plic_write),
        .ingrid_plic_s0_read                                 (ic_plic_read),
        .ingrid_plic_s0_readdata                             (plic_readdata),
        .ingrid_plic_s0_writedata                            (ic_plic_writedata),
        .ingrid_plic_s0_byteenable                           (ic_plic_byteenable),
        .ingrid_plic_s0_readdatavalid                        (plic_readdatavalid),
        .ingrid_plic_s0_waitrequest                          (plic_waitrequest_eff),

        .ingrid_uart_s0_address                              (ic_uart_address),
        .ingrid_uart_s0_write                                (ic_uart_write),
        .ingrid_uart_s0_read                                 (ic_uart_read),
        .ingrid_uart_s0_readdata                             (uart_readdata),
        .ingrid_uart_s0_writedata                            (ic_uart_writedata),
        .ingrid_uart_s0_byteenable                           (ic_uart_byteenable),
        .ingrid_uart_s0_readdatavalid                        (uart_readdatavalid),
        .ingrid_uart_s0_waitrequest                          (uart_waitrequest_eff),

        .onchip_memory2_0_s2_address                         (ic_bram_s2_address),
        .onchip_memory2_0_s2_write                           (ic_bram_s2_write),
        .onchip_memory2_0_s2_readdata                        (bram_s2_readdata),
        .onchip_memory2_0_s2_writedata                       (ic_bram_s2_writedata),
        .onchip_memory2_0_s2_byteenable                      (ic_bram_s2_byteenable),
        .onchip_memory2_0_s2_chipselect                      (ic_bram_s2_chipselect),
        .onchip_memory2_0_s2_clken                           (ic_bram_s2_clken)
    );

    // ------------------------------------------------------------------
    // Real QSys-generated Mailbox IRQ Clock Crosser (depth 3, clk_hps -> clk_core).
    // ------------------------------------------------------------------
    altera_irq_clock_crosser #(
        .IRQ_WIDTH          (1),
        .SYNCHRONIZER_DEPTH (3)
    ) u_mailbox_irq_crosser (
        .receiver_clk   (clk_hps),
        .receiver_reset (base_reset),
        .sender_clk     (clk_core),
        .sender_reset   (base_reset),
        .receiver_irq   (mailbox_irq),
        .sender_irq     (mbox_irq_sync)
    );

    // ------------------------------------------------------------------
    // Ingrid SoC IP instances (identical wiring to soc_system.qsys).
    // ------------------------------------------------------------------
    ingrid_spade_core_wrapper u_wrapper (
        .clk                   (clk_core),
        .rst                   (base_reset),
        .core_release          (core_release),
        .restart_req           (restart_req),
        .reset_phase_go        (reset_phase_go),
        .irq_m_external        (plic_irq_m_external),
        .irq_s_external        (plic_irq_s_external),
        .irq_software          (clint_irq_software),
        .irq_timer             (clint_irq_timer),
        .mtime_value           (clint_mtime_value),
        .avm_waitrequest       (wrapper_avm_waitrequest),
        .avm_readdata          (wrapper_avm_readdata),
        .avm_readdatavalid     (wrapper_avm_readdatavalid),
        .avm_address           (wrapper_avm_address),
        .avm_read              (wrapper_avm_read),
        .avm_write             (wrapper_avm_write),
        .avm_writedata         (wrapper_avm_writedata),
        .avm_byteenable        (wrapper_avm_byteenable),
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
        .plic_soft_rst         (plic_soft_rst),
        .hdmi_soft_rst         (hdmi_soft_rst),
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
        .clk_core           (clk_core),
        .reset_core         (base_reset),
        .soft_reset         (cache_ctrl_soft_rst),
        .s0_address         (ic_cache_ctrl_address),
        .s0_read            (cache_ctrl_read_gated),
        .s0_write           (cache_ctrl_write_gated),
        .s0_writedata       (ic_cache_ctrl_writedata),
        .s0_byteenable      (ic_cache_ctrl_byteenable),
        .s0_readdata        (cache_ctrl_readdata),
        .s0_waitrequest     (cache_ctrl_waitrequest_raw),
        .s0_readdatavalid   (cache_ctrl_readdatavalid),
        .clk_hps            (clk_hps),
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
        .clk              (clk_hps),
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

    ingrid_mailbox u_mailbox (
        .clk           (clk_hps),
        .reset         (base_reset),
        .soft_reset    (mbox_soft_rst),
        .s0_address    (ic_mbox_s0_address),
        .s0_read       (ic_mbox_s0_read),
        .s0_write      (ic_mbox_s0_write),
        .s0_writedata  (ic_mbox_s0_writedata),
        .s0_byteenable (ic_mbox_s0_byteenable),
        .s0_readdata   (mbox_s0_readdata),
        .s1_address    (mbox_address),
        .s1_read       (mbox_read),
        .s1_write      (mbox_write),
        .s1_writedata  (mbox_writedata),
        .s1_byteenable (mbox_byteenable),
        .s1_readdata   (mbox_readdata),
        .irq           (mailbox_irq),
        .irq_hps       (mailbox_hps_irq)
    );

    ingrid_uart_wrapper u_uart (
        .clk             (clk_core),
        .reset           (base_reset),
        .soft_reset      (uart_soft_rst),
        .s_address       (ic_uart_address),
        .s_read          (uart_read_gated),
        .s_write         (uart_write_gated),
        .s_writedata     (ic_uart_writedata),
        .s_byteenable    (ic_uart_byteenable),
        .s_readdata      (uart_readdata),
        .s_waitrequest   (uart_waitrequest_raw),
        .s_readdatavalid (uart_readdatavalid),
        .tx              (uart_tx),
        .rx              (uart_rx),
        .irq             (uart_irq)
    );

    ingrid_clint_wrapper u_clint (
        .clk             (clk_core),
        .reset           (base_reset),
        .soft_reset      (clint_soft_rst),
        .s_address       (ic_clint_address),
        .s_read          (clint_read_gated),
        .s_write         (clint_write_gated),
        .s_writedata     (ic_clint_writedata),
        .s_byteenable    (ic_clint_byteenable),
        .s_readdata      (clint_readdata),
        .s_waitrequest   (clint_waitrequest_raw),
        .s_readdatavalid (clint_readdatavalid),
        .irq_software    (clint_irq_software),
        .irq_timer       (clint_irq_timer),
        .mtime_value     (clint_mtime_value)
    );

    ingrid_plic_wrapper u_plic (
        .clk             (clk_core),
        .reset           (base_reset),
        .soft_reset      (plic_soft_rst),
        .s_address       (ic_plic_address),
        .s_read          (plic_read_gated),
        .s_write         (plic_write_gated),
        .s_writedata     (ic_plic_writedata),
        .s_byteenable    (ic_plic_byteenable),
        .s_readdata      (plic_readdata),
        .s_waitrequest   (plic_waitrequest_raw),
        .s_readdatavalid (plic_readdatavalid),
        .irq_sources     (plic_irq_sources),
        .irq_m_external  (plic_irq_m_external),
        .irq_s_external  (plic_irq_s_external)
    );

    ingrid_hdmi_wrapper u_hdmi (
        .clk                  (clk_core),
        .reset                (base_reset),
        .soft_reset           (hdmi_soft_rst),
        .pix_clk              (clk_core),
        .pix_reset            (base_reset),
        .i2c_clk              (clk_hps),
        .i2c_reset            (base_reset),
        .s_ctrl_address       (ic_hdmi_ctrl_address),
        .s_ctrl_read          (hdmi_ctrl_read_gated),
        .s_ctrl_write         (hdmi_ctrl_write_gated),
        .s_ctrl_writedata     (ic_hdmi_ctrl_writedata),
        .s_ctrl_byteenable    (ic_hdmi_ctrl_byteenable),
        .s_ctrl_readdata      (hdmi_ctrl_readdata),
        .s_ctrl_waitrequest   (hdmi_ctrl_waitrequest_raw),
        .s_ctrl_readdatavalid (hdmi_ctrl_readdatavalid),
        .s_fb_address         (ic_hdmi_fb_address),
        .s_fb_read            (ic_hdmi_fb_read),
        .s_fb_write           (ic_hdmi_fb_write),
        .s_fb_writedata       (ic_hdmi_fb_writedata),
        .s_fb_byteenable      (ic_hdmi_fb_byteenable),
        .s_fb_readdata        (hdmi_fb_readdata),
        .s_fb_waitrequest     (hdmi_fb_waitrequest),
        .s_fb_readdatavalid   (hdmi_fb_readdatavalid),
        .s_font_address       (ic_hdmi_font_address),
        .s_font_read          (ic_hdmi_font_read),
        .s_font_write         (ic_hdmi_font_write),
        .s_font_writedata     (ic_hdmi_font_writedata),
        .s_font_byteenable    (ic_hdmi_font_byteenable),
        .s_font_readdata      (hdmi_font_readdata),
        .s_font_waitrequest   (hdmi_font_waitrequest),
        .s_font_readdatavalid (hdmi_font_readdatavalid),
        .irq                  (hdmi_irq),
        .hdmi_tx_clk          (),
        .hdmi_tx_d            (),
        .hdmi_tx_de           (),
        .hdmi_tx_hs           (),
        .hdmi_tx_vs           (),
        .hdmi_tx_int          (1'b1),
        .hdmi_i2c_scl_oe      (),
        .hdmi_i2c_sda_oe      (),
        .hdmi_i2c_sda_in      (1'b1)
    );
endmodule

`default_nettype wire
