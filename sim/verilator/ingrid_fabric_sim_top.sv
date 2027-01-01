// Portable open-source Verilator fabric top-level for Ingrid HPS-to-fabric
// end-to-end simulation (`ingrid_fabric_sim_top`).
//
// Exposes the exact HPS-facing Avalon-MM slave boundaries and the direct
// 256-bit DDR master (`hps_0.f2h_sdram0_data`) without proprietary Quartus IP:
//   - `ingrid_spade_core_wrapper` (`clk_core`, instantiating real Spade
//     `ingrid_spade_core` + `ingrid_cache_l1_v0`, pre-interconnect isolation,
//     and Cyclone V `dirty_bank_mask[7:0]` ordering)
//   - `ingrid_bringup`            (`clk_hps`, 4-bit Gray `drain_stage_gray`)
//   - `ingrid_mailbox`            (`clk_hps`, core s0 bridged from `clk_core`)
//   - `ingrid_uart_wrapper`       (`clk_core`, latency-0 Avalon-MM)
//   - `ingrid_clint_wrapper`      (`clk_core`, latency-0 Avalon-MM)
//   - `ingrid_plic_wrapper`       (`clk_core`, latency-0 Avalon-MM, Sources 1..3)
//   - `ingrid_cache_ctrl`         (core s0 `0x0002_0300` lat-0, HPS s1 lat-1)
//   - `ingrid_hdmi_wrapper`       (core `s_ctrl` `0x0002_0400` lat-0,
//     `s_fb` `0x0002_8000` 32 KiB Cell RAM lat-1, `clk_pix` 74.25 MHz,
//     `i2c_clk` = `clk_hps` 50 MHz, IRQ -> PLIC Source 3)
//   - 32 KiB dual-port BRAM (`bram_mem[0:4095]` x 64-bit, single `clk_hps`
//     process serving HPS `s1` directly and core `s2` via the 2-clock bridge;
//     contents retained across both warm core restart and hard `base_reset`)
//   - Direct 256-bit `avm_ddr_*` pins exported to C++ `DdrMemoryModel`
//     (64 MiB SDRAM window `27'h180_0000..27'h19F_FFFF`, `0x3000_0000..0x33FF_FFFF`)
//   - 3-FF `mailbox_irq` synchronizer (`clk_hps` -> `clk_core`, matching
//     `altera_irq_clock_crosser` depth 3)
//
// Hardware invariants preserved from `soc_system.qsys`:
//   - The core-side interconnect, 2-clock `clk_core` <-> `clk_hps` handshake
//     bridge, `ingrid_cache_l1_v0`, and 3-FF IRQ synchronizer receive ONLY hard
//     `base_reset`, never warm-restart soft resets.
//   - All 7 core-side low-bus slaves respond cleanly to normal transactions
//     and to `ingrid_spade_core_wrapper`'s 7 sequential warm-restart barrier
//     reads (`BRAM`, `MBOX`, `UART`, `CLINT`, `CACHE_CTRL`, `PLIC`, `HDMI`).
//   - Read response routing (`avm_readdatavalid`/`avm_readdata`) is driven by
//     slave response valids, never live `avm_address`.
`default_nettype none

module ingrid_fabric_sim_top (
    input  wire logic         clk_hps,
    input  wire logic         clk_core,
    input  wire logic         clk_pix,
    input  wire logic         base_reset,

    // HPS Avalon-MM slave port to ingrid_bringup (clk_hps, 64-byte span, readLatency=1).
    input  wire logic [5:0]   bu_address,
    input  wire logic         bu_read,
    input  wire logic         bu_write,
    input  wire logic [31:0]  bu_writedata,
    input  wire logic [3:0]   bu_byteenable,
    output logic [31:0]       bu_readdata,

    // HPS Avalon-MM slave port to ingrid_mailbox.s1 (clk_hps, 256-byte span, readLatency=1).
    input  wire logic [7:0]   mbox_address,
    input  wire logic         mbox_read,
    input  wire logic         mbox_write,
    input  wire logic [31:0]  mbox_writedata,
    input  wire logic [3:0]   mbox_byteenable,
    output logic [31:0]       mbox_readdata,

    // HPS Avalon-MM slave port to ingrid_cache_ctrl.s1 (clk_hps, 256-byte span, readLatency=1).
    input  wire logic [7:0]   cache_address,
    input  wire logic         cache_read,
    input  wire logic         cache_write,
    input  wire logic [31:0]  cache_writedata,
    input  wire logic [3:0]   cache_byteenable,
    output logic [31:0]       cache_readdata,

    // HPS Avalon-MM slave port to dual-port BRAM s1 (clk_hps, 32 KiB byte-addressed, readLatency=1).
    input  wire logic [14:0]  bram_s1_address,
    input  wire logic         bram_s1_read,
    input  wire logic         bram_s1_write,
    input  wire logic [31:0]  bram_s1_writedata,
    input  wire logic [3:0]   bram_s1_byteenable,
    output logic [31:0]       bram_s1_readdata,

    // Direct 256-bit Avalon-MM DDR master exported to C++ DdrMemoryModel (clk_core).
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

    // 720p60 HDMI video pattern generator & ADV7513 I2C pins.
    input  wire logic         hdmi_tx_int,
    input  wire logic         hdmi_i2c_sda_in,
    output logic              hdmi_tx_clk,
    output logic [23:0]       hdmi_tx_d,
    output logic              hdmi_tx_de,
    output logic              hdmi_tx_hs,
    output logic              hdmi_tx_vs,
    output logic              hdmi_i2c_scl_oe,
    output logic              hdmi_i2c_sda_oe,

    // Architectural register debug port on ingrid_spade_core.
    input  wire logic [4:0]   dbg_addr,
    output logic [63:0]       dbg_value,

    // Interrupt and warm-restart observation outputs.
    output logic              mailbox_irq,
    output logic              mailbox_hps_irq,
    output logic              uart_irq,
    output logic              hdmi_irq,
    output logic              clint_irq_software,
    output logic              clint_irq_timer,
    output logic              core_released,
    output logic              mbox_soft_rst,
    output logic              uart_soft_rst,
    output logic              clint_soft_rst,
    output logic              cache_ctrl_soft_rst,
    output logic              hdmi_soft_rst,

    // ------------------------------------------------------------------
    // RVFI-lite commit/trap observation tap exported to the C++ harness
    // (Spike lockstep co-simulation). These are simulation-only wires tapped
    // hierarchically from the real `ingrid_spade_core`; the QSys wrapper and
    // its `ingrid_spade_core_hw.tcl` component interface are unchanged, so
    // Quartus synthesis and core Fmax are unaffected.
    //
    // `rvfi_valid` / `rvfi_trap` / `rvfi_insn*` / `rvfi_pc` / `rvfi_priv` /
    // `rvfi_cause` / `rvfi_tval` / `rvfi_epc` / `rvfi_trap_to_s` /
    // `rvfi_mem_*` describe the commit that retires on the *current*
    // `clk_core` rising edge (sample before the edge). `rvfi_csr_*` is live
    // combinational CSR state (sample after the edge for post-commit values).
    // ------------------------------------------------------------------
    output logic              rvfi_valid,
    output logic              rvfi_trap,
    output logic              rvfi_intr,
    output logic              rvfi_insn_valid,
    output logic [63:0]       rvfi_pc,
    output logic [63:0]       rvfi_next_pc,
    output logic [31:0]       rvfi_insn,
    output logic [2:0]        rvfi_insn_len,
    output logic              rvfi_rd_wen,
    output logic [4:0]        rvfi_rd_addr,
    output logic [63:0]       rvfi_rd_wdata,
    output logic [1:0]        rvfi_priv,
    output logic [63:0]       rvfi_cause,
    output logic [63:0]       rvfi_tval,
    output logic [63:0]       rvfi_epc,
    output logic              rvfi_trap_to_s,
    output logic              rvfi_mem_valid,
    output logic              rvfi_mem_write,
    output logic [3:0]        rvfi_mem_size,
    output logic [31:0]       rvfi_mem_addr,
    output logic [63:0]       rvfi_mem_wdata,
    output logic [63:0]       rvfi_mem_rdata,
    output logic [31:0]       rvfi_fetch_addr,
    output logic [31:0]       rvfi_fetch_addr_plus_2,
    output logic [63:0]       rvfi_mtime,
    output logic [63:0]       rvfi_csr_mstatus,
    output logic [63:0]       rvfi_csr_mtvec,
    output logic [63:0]       rvfi_csr_mepc,
    output logic [63:0]       rvfi_csr_mcause,
    output logic [63:0]       rvfi_csr_mtval,
    output logic [63:0]       rvfi_csr_mie,
    output logic [63:0]       rvfi_csr_mip,
    output logic [63:0]       rvfi_csr_medeleg,
    output logic [63:0]       rvfi_csr_mideleg,
    output logic [63:0]       rvfi_csr_mcounteren,
    output logic [63:0]       rvfi_csr_mcountinhibit,
    output logic [63:0]       rvfi_csr_menvcfg,
    output logic [63:0]       rvfi_csr_senvcfg,
    output logic [63:0]       rvfi_csr_sscratch,
    output logic [63:0]       rvfi_csr_stvec,
    output logic [63:0]       rvfi_csr_sepc,
    output logic [63:0]       rvfi_csr_scause,
    output logic [63:0]       rvfi_csr_stval,
    output logic [63:0]       rvfi_csr_stimecmp,
    output logic [63:0]       rvfi_csr_satp,
    output logic [63:0]       rvfi_csr_pmpcfg0,
    output logic [63:0]       rvfi_csr_pmpaddr0,
    output logic [63:0]       rvfi_csr_pmpaddr1,
    output logic [63:0]       rvfi_csr_pmpaddr2,
    output logic [63:0]       rvfi_csr_pmpaddr3,
    output logic [63:0]       rvfi_csr_pmpaddr4,
    output logic [63:0]       rvfi_csr_pmpaddr5,
    output logic [63:0]       rvfi_csr_pmpaddr6,
    output logic [63:0]       rvfi_csr_pmpaddr7,

    // ------------------------------------------------------------------
    // Simulation-only HDMI/PLIC observation taps for the Spike cosim
    // addon. Pure hierarchical fan-out of existing RTL state/bus signals;
    // nothing here feeds a functional datapath or the QSys wrapper.
    // ------------------------------------------------------------------
    output logic              cosim_bus_gated,
    output logic              cosim_plic_soft_rst,

    output logic [8:0]        cosim_hdmi_ctrl_address,
    output logic              cosim_hdmi_ctrl_read,
    output logic              cosim_hdmi_ctrl_write,
    output logic [63:0]       cosim_hdmi_ctrl_writedata,
    output logic [7:0]        cosim_hdmi_ctrl_byteenable,
    output logic [63:0]       cosim_hdmi_ctrl_readdata,
    output logic              cosim_hdmi_ctrl_waitrequest,
    output logic              cosim_hdmi_ctrl_readdatavalid,

    output logic [7:0]        cosim_hdmi_pll_address,
    output logic              cosim_hdmi_pll_read,
    output logic              cosim_hdmi_pll_write,
    output logic [63:0]       cosim_hdmi_pll_writedata,
    output logic [7:0]        cosim_hdmi_pll_byteenable,
    output logic [63:0]       cosim_hdmi_pll_readdata,
    output logic              cosim_hdmi_pll_waitrequest,
    output logic              cosim_hdmi_pll_readdatavalid,
    output logic              cosim_hdmi_pll_mode_q,
    output logic [31:0]       cosim_hdmi_pll_n_q,
    output logic [31:0]       cosim_hdmi_pll_m_q,
    output logic [31:0]       cosim_hdmi_pll_c_q,
    output logic [31:0]       cosim_hdmi_pll_k_q,
    output logic [31:0]       cosim_hdmi_pll_bw_q,
    output logic [31:0]       cosim_hdmi_pll_cp_q,
    output logic [31:0]       cosim_hdmi_pll_vco_q,
    output logic [3:0]        cosim_hdmi_pll_relock_cnt_q,

    output logic [11:0]       cosim_hdmi_font_address,
    output logic              cosim_hdmi_font_read,
    output logic              cosim_hdmi_font_write,
    output logic [63:0]       cosim_hdmi_font_writedata,
    output logic [7:0]        cosim_hdmi_font_byteenable,
    output logic [63:0]       cosim_hdmi_font_readdata,
    output logic              cosim_hdmi_font_waitrequest,
    output logic              cosim_hdmi_font_readdatavalid,

    output logic [14:0]       cosim_hdmi_fb_address,
    output logic              cosim_hdmi_fb_read,
    output logic              cosim_hdmi_fb_write,
    output logic [63:0]       cosim_hdmi_fb_writedata,
    output logic [7:0]        cosim_hdmi_fb_byteenable,
    output logic [63:0]       cosim_hdmi_fb_readdata,
    output logic              cosim_hdmi_fb_waitrequest,
    output logic              cosim_hdmi_fb_readdatavalid,

    output logic              cosim_hdmi_vblank_sync,
    output logic              cosim_hdmi_vsync_pulse,
    output logic              cosim_hdmi_cfg_ack_sync,
    output logic              cosim_hdmi_i2c_cfg_ack_sync,
    output logic              cosim_hdmi_i2c_done_sync,
    output logic              cosim_hdmi_hpd_sync,
    output logic              cosim_hdmi_i2c_nack_sync,
    output logic              cosim_hdmi_pll_locked_sync,
    output logic [15:0]       cosim_hdmi_i2c_init_count,

    output logic [7:0]        cosim_hdmi_ctrl_reg,
    output logic [5:0]        cosim_hdmi_scroll_row_reg,
    output logic [15:0]       cosim_hdmi_cursor_pos_reg,
    output logic [17:0]       cosim_hdmi_cursor_shape_reg,
    output logic [23:0]       cosim_hdmi_border_rgb_reg,
    output logic [383:0]      cosim_hdmi_palette_reg,
    output logic [63:0]       cosim_hdmi_mode_timing_h_reg,
    output logic [63:0]       cosim_hdmi_mode_timing_v_reg,
    output logic [18:0]       cosim_hdmi_mode_config_reg,
    output logic [63:0]       cosim_hdmi_frame_count_reg,
    output logic [2:0]        cosim_hdmi_irq_enable_reg,
    output logic [2:0]        cosim_hdmi_irq_pending_reg,
    output logic              cosim_hdmi_cfg_req_tog,
    output logic              cosim_hdmi_rearm_commit,
    output logic              cosim_hdmi_prev_in_flight,
    output logic              cosim_hdmi_i2c_cfg_req_tog,
    output logic              cosim_hdmi_i2c_cfg_rearm,
    output logic              cosim_hdmi_i2c_reinit_rearm,
    output logic              cosim_hdmi_i2c_snap_hdmi_mode,
    output logic              cosim_hdmi_i2c_snap_hsync_neg,
    output logic              cosim_hdmi_i2c_snap_vsync_neg,
    output logic              cosim_hdmi_i2c_snap_aspect_16_9,
    output logic [6:0]        cosim_hdmi_i2c_snap_avi_vic,
    output logic              cosim_hdmi_i2c_snap_do_reinit,
    output logic              cosim_hdmi_prev_hpd,
    output logic [7:0]        cosim_hdmi_snap_ctrl,
    output logic [5:0]        cosim_hdmi_snap_scroll,
    output logic [15:0]       cosim_hdmi_snap_cpos,
    output logic [17:0]       cosim_hdmi_snap_cshp,
    output logic [23:0]       cosim_hdmi_snap_border,
    output logic [383:0]      cosim_hdmi_snap_palette,
    output logic [63:0]       cosim_hdmi_snap_timing_h,
    output logic [63:0]       cosim_hdmi_snap_timing_v,
    output logic [14:0]       cosim_hdmi_snap_mode_cfg,
    output logic [63:0]       cosim_hdmi_fb_q_a,
    output logic              cosim_hdmi_fb_rd_valid,
    output logic [63:0]       cosim_hdmi_font_q_a,
    output logic              cosim_hdmi_font_rd_valid,

    output logic [21:0]       cosim_plic_address,
    output logic              cosim_plic_read,
    output logic              cosim_plic_write,
    output logic [63:0]       cosim_plic_writedata,
    output logic [7:0]        cosim_plic_byteenable,
    output logic [63:0]       cosim_plic_readdata,
    output logic              cosim_plic_waitrequest,
    output logic              cosim_plic_readdatavalid,
    output logic [3:0]        cosim_plic_irq_sources,
    output logic [2:0]        cosim_plic_prio1,
    output logic [2:0]        cosim_plic_prio2,
    output logic [2:0]        cosim_plic_prio3,
    output logic [2:0]        cosim_plic_prio4,
    output logic [3:0]        cosim_plic_enable_m,
    output logic [3:0]        cosim_plic_enable_s,
    output logic [2:0]        cosim_plic_thresh_m,
    output logic [2:0]        cosim_plic_thresh_s,
    output logic [3:0]        cosim_plic_claimed,
    output logic              cosim_plic_irq_m_external,
    output logic              cosim_plic_irq_s_external
);
    // ------------------------------------------------------------------
    // Bring-up <-> Core wrapper conduits and 3-FF mailbox IRQ crosser.
    // ------------------------------------------------------------------
    logic        core_release;
    logic        restart_req;
    logic        reset_phase_go;
    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        drain_ack;
    logic        reset_ack;
    logic [3:0]  drain_stage_gray;
    logic [63:0] clint_mtime_value;

    // Wrapper <-> ingrid_cache_ctrl maintenance conduit (`clk_core`).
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

    logic [2:0]  mbox_irq_sync_pipe;
    wire         mbox_irq_sync       = mbox_irq_sync_pipe[2];
    wire  [3:0]  plic_irq_sources    = {1'b0, hdmi_irq, uart_irq, mbox_irq_sync};
    logic        plic_irq_m_external;
    logic        plic_irq_s_external;
    logic        plic_soft_rst;

    always_ff @(posedge clk_core) begin
        if (base_reset) begin
            mbox_irq_sync_pipe <= 3'b000;
        end else begin
            mbox_irq_sync_pipe <= {mbox_irq_sync_pipe[1:0], mailbox_irq};
        end
    end

    // ------------------------------------------------------------------
    // Core low-bus Avalon-MM master wires (`clk_core` domain).
    // ------------------------------------------------------------------
    logic [31:0] avm_address;
    logic        avm_read;
    logic        avm_write;
    logic [63:0] avm_writedata;
    logic [7:0]  avm_byteenable;
    logic        avm_waitrequest;
    logic [63:0] avm_readdata;
    logic        avm_readdatavalid;

    // Low-bus address map decode (32 KiB BRAM + 9 core MMIO/FB/Font/PLL blocks):
    //   0x0000_0000 .. 0x0000_7FFF : BRAM s2              (clk_hps via bridge)
    //   0x0002_0000 .. 0x0002_00FF : ingrid_mailbox.s0    (clk_hps via bridge)
    //   0x0002_0100 .. 0x0002_01FF : ingrid_uart          (clk_core direct)
    //   0x0002_0200 .. 0x0002_02FF : ingrid_clint         (clk_core direct)
    //   0x0002_0300 .. 0x0002_03FF : ingrid_cache_ctrl.s0 (clk_core direct)
    //   0x0002_0400 .. 0x0002_05FF : ingrid_hdmi.s_ctrl   (clk_core direct, 512 B)
    //   0x0002_0600 .. 0x0002_06FF : hdmi_pll_reconfig    (behavioral AN661 model, 256 B)
    //   0x0002_4000 .. 0x0002_4FFF : ingrid_hdmi.s_font   (clk_core direct, 4 KiB Font RAM)
    //   0x0002_8000 .. 0x0002_FFFF : ingrid_hdmi.s_fb     (clk_core direct, 32 KiB Cell RAM)
    //   0x0C00_0000 .. 0x0C3F_FFFF : ingrid_plic.s0       (clk_core direct)
    wire sel_bram       = (avm_address[31:15] == 17'd0);
    wire sel_mbox       = (avm_address[31:8]  == 24'h0002_00);
    wire sel_uart       = (avm_address[31:8]  == 24'h0002_01);
    wire sel_clint      = (avm_address[31:8]  == 24'h0002_02);
    wire sel_cache_ctrl = (avm_address[31:8]  == 24'h0002_03);
    wire sel_hdmi_ctrl  = (avm_address[31:9]  == 23'h000102);
    wire sel_hdmi_pll   = (avm_address[31:8]  == 24'h0002_06);
    wire sel_hdmi_font  = (avm_address[31:12] == 20'h00024);
    wire sel_hdmi_fb    = (avm_address[31:15] == 17'h0005);
    wire sel_plic       = (avm_address[31:22] == 10'h030);
    wire sel_hps_domain = sel_bram || sel_mbox;
    wire sel_unmapped   = !(sel_bram || sel_mbox || sel_uart || sel_clint || sel_cache_ctrl || sel_hdmi_ctrl || sel_hdmi_pll || sel_hdmi_font || sel_hdmi_fb || sel_plic);

    // ------------------------------------------------------------------
    // 2-clock Avalon-MM toggle-handshake bridge (`clk_core` <-> `clk_hps`)
    // serving BRAM s2 (32 KiB) and ingrid_mailbox.s0.
    //
    // Reset ONLY on hard `base_reset` (never during warm core restart).
    // ------------------------------------------------------------------
    logic        bridge_busy;
    logic        bridge_req_tog;
    logic        bridge_ack_meta;
    logic        bridge_ack_sync;
    logic        bridge_is_mbox;
    logic        bridge_is_read;
    logic        bridge_is_write;
    logic [11:0] bridge_word_addr;
    logic [63:0] bridge_wdata;
    logic [7:0]  bridge_be;

    logic        hps_req_meta;
    logic        hps_req_sync;
    logic        hps_ack_tog;
    logic        hps_read_wait;
    logic [63:0] hps_rdata_hold;

    wire bridge_done = bridge_busy && (bridge_ack_sync == bridge_req_tog);

    always_ff @(posedge clk_core) begin
        if (base_reset) begin
            bridge_busy      <= 1'b0;
            bridge_req_tog   <= 1'b0;
            bridge_ack_meta  <= 1'b0;
            bridge_ack_sync  <= 1'b0;
            bridge_is_mbox   <= 1'b0;
            bridge_is_read   <= 1'b0;
            bridge_is_write  <= 1'b0;
            bridge_word_addr <= 12'd0;
            bridge_wdata     <= 64'd0;
            bridge_be        <= 8'd0;
        end else begin
            bridge_ack_meta <= hps_ack_tog;
            bridge_ack_sync <= bridge_ack_meta;

            if (!bridge_busy) begin
                if (sel_hps_domain && (avm_read || avm_write)) begin
                    bridge_busy      <= 1'b1;
                    bridge_req_tog   <= ~bridge_req_tog;
                    bridge_is_mbox   <= sel_mbox;
                    bridge_is_read   <= avm_read;
                    bridge_is_write  <= avm_write;
                    bridge_word_addr <= avm_address[14:3];
                    bridge_wdata     <= avm_writedata;
                    bridge_be        <= avm_byteenable;
                end
            end else if (bridge_done) begin
                bridge_busy <= 1'b0;
            end
        end
    end

    // `clk_hps` side of the handshake bridge.
    wire         hps_fire      = !base_reset && !hps_read_wait && (hps_req_sync != hps_ack_tog);
    wire         bram_s2_read  = hps_fire && !bridge_is_mbox && bridge_is_read;
    wire         bram_s2_write = hps_fire && !bridge_is_mbox && bridge_is_write;
    wire [11:0]  bram_s2_addr  = bridge_word_addr;
    wire [63:0]  bram_s2_wdata = bridge_wdata;
    wire [7:0]   bram_s2_be    = bridge_be;
    logic [63:0] bram_s2_readdata;

    wire [4:0]   mbox_s0_address    = bridge_word_addr[4:0];
    wire         mbox_s0_read       = hps_fire && bridge_is_mbox && bridge_is_read;
    wire         mbox_s0_write      = hps_fire && bridge_is_mbox && bridge_is_write;
    wire [63:0]  mbox_s0_writedata  = bridge_wdata;
    wire [7:0]   mbox_s0_byteenable = bridge_be;
    logic [63:0] mbox_s0_readdata;

    always_ff @(posedge clk_hps) begin
        if (base_reset) begin
            hps_req_meta   <= 1'b0;
            hps_req_sync   <= 1'b0;
            hps_ack_tog    <= 1'b0;
            hps_read_wait  <= 1'b0;
            hps_rdata_hold <= 64'd0;
        end else begin
            hps_req_meta <= bridge_req_tog;
            hps_req_sync <= hps_req_meta;

            if (hps_read_wait) begin
                hps_rdata_hold <= bridge_is_mbox ? mbox_s0_readdata : bram_s2_readdata;
                hps_ack_tog    <= hps_req_sync;
                hps_read_wait  <= 1'b0;
            end else if (hps_req_sync != hps_ack_tog) begin
                if (bridge_is_read) begin
                    hps_read_wait <= 1'b1;
                end else begin
                    hps_ack_tog <= hps_req_sync;
                end
            end
        end
    end

    // ------------------------------------------------------------------
    // Dual-port 32 KiB BRAM on `clk_hps` (32768 x 8-bit bytes).
    // Retained across both warm core restart and hard `base_reset`.
    //
    // The storage is byte-addressed so the Spike co-simulation harness can
    // expose the *authoritative* array directly as Spike's `addr_to_mem`
    // backing store (`0x0000_0000..0x0000_7FFF`) with no shadow copy. The
    // s2 (core, 64-bit word + byte enables) and s1 (HPS, 32-bit byte lanes)
    // Avalon ports keep the exact same byte-level write semantics as before.
    // ------------------------------------------------------------------
    logic [7:0] bram_mem [0:32767];

    initial begin
        for (int i = 0; i < 32768; i++) begin
            bram_mem[i] = 8'd0;
        end
    end

    wire [31:0] bram_s2_byte_base = {19'b0, bram_s2_addr, 3'b000};
    wire [31:0] bram_s1_byte_base = {17'b0, bram_s1_address};

    always_ff @(posedge clk_hps) begin
        // Core s2 port (64-bit word-addressed, byte-enabled).
        if (bram_s2_write && (bram_s2_be != 8'b0)) begin
            for (int b = 0; b < 8; b++) begin
                if (bram_s2_be[b]) begin
                    bram_mem[bram_s2_byte_base + b] <= bram_s2_wdata[8*b +: 8];
                end
            end
        end
        if (bram_s2_read) begin
            for (int b = 0; b < 8; b++) begin
                bram_s2_readdata[8*b +: 8] <= bram_mem[bram_s2_byte_base + b];
            end
        end

        // HPS s1 port (32-bit byte-addressed, byte-enabled).
        if (bram_s1_write && (bram_s1_byteenable != 4'b0)) begin
            for (int b = 0; b < 4; b++) begin
                if (bram_s1_byteenable[b]) begin
                    bram_mem[bram_s1_byte_base + b] <= bram_s1_writedata[8*b +: 8];
                end
            end
        end
        if (bram_s1_read) begin
            for (int b = 0; b < 4; b++) begin
                bram_s1_readdata[8*b +: 8] <= bram_mem[bram_s1_byte_base + b];
            end
        end
    end

    // ------------------------------------------------------------------
    // Core-domain direct slaves: UART (0x20100), CLINT (0x20200),
    // and ingrid_cache_ctrl.s0 (0x20300). All have readLatency=0.
    // ------------------------------------------------------------------
    wire [7:0]   uart_s_address    = avm_address[7:0];
    wire         uart_s_read       = !base_reset && !bridge_busy && sel_uart && avm_read;
    wire         uart_s_write      = !base_reset && !bridge_busy && sel_uart && avm_write;
    wire [63:0]  uart_s_writedata  = avm_writedata;
    wire [7:0]   uart_s_byteenable = avm_byteenable;
    logic [63:0] uart_s_readdata;
    logic        uart_s_waitrequest;
    logic        uart_s_readdatavalid;

    wire [7:0]   clint_s_address    = avm_address[7:0];
    wire         clint_s_read       = !base_reset && !bridge_busy && sel_clint && avm_read;
    wire         clint_s_write      = !base_reset && !bridge_busy && sel_clint && avm_write;
    wire [63:0]  clint_s_writedata  = avm_writedata;
    wire [7:0]   clint_s_byteenable = avm_byteenable;
    logic [63:0] clint_s_readdata;
    logic        clint_s_waitrequest;
    logic        clint_s_readdatavalid;

    wire [7:0]   cache_s0_address    = avm_address[7:0];
    wire         cache_s0_read       = !base_reset && !bridge_busy && sel_cache_ctrl && avm_read;
    wire         cache_s0_write      = !base_reset && !bridge_busy && sel_cache_ctrl && avm_write;
    wire [63:0]  cache_s0_writedata  = avm_writedata;
    wire [7:0]   cache_s0_byteenable = avm_byteenable;
    logic [63:0] cache_s0_readdata;
    logic        cache_s0_waitrequest;
    logic        cache_s0_readdatavalid;

    wire [21:0]  plic_s_address      = avm_address[21:0];
    wire         plic_s_read         = !base_reset && !bridge_busy && sel_plic && avm_read;
    wire         plic_s_write        = !base_reset && !bridge_busy && sel_plic && avm_write;
    wire [63:0]  plic_s_writedata    = avm_writedata;
    wire [7:0]   plic_s_byteenable   = avm_byteenable;
    logic [63:0] plic_s_readdata;
    logic        plic_s_waitrequest;
    logic        plic_s_readdatavalid;

    wire [8:0]   hdmi_ctrl_s_address    = avm_address[8:0];
    wire         hdmi_ctrl_s_read       = !base_reset && !bridge_busy && sel_hdmi_ctrl && avm_read;
    wire         hdmi_ctrl_s_write      = !base_reset && !bridge_busy && sel_hdmi_ctrl && avm_write;
    wire [63:0]  hdmi_ctrl_s_writedata  = avm_writedata;
    wire [7:0]   hdmi_ctrl_s_byteenable = avm_byteenable;
    logic [63:0] hdmi_ctrl_s_readdata;
    logic        hdmi_ctrl_s_waitrequest;
    logic        hdmi_ctrl_s_readdatavalid;

    // Behavioral Cyclone V `altera_pll_reconfig` model (`0x0002_0600..0x0002_06FF`).
    // Supports 32-bit accesses on both even (offset[2]==0) and odd (offset[2]==1)
    // 4-byte lanes within the 64-bit core Avalon-MM bus, matching QSys's 64->32
    // width adapter. Preserved across warm `hdmi_soft_rst` (resets only on `base_reset`).
    wire         hdmi_pll_s_read  = !base_reset && !bridge_busy && sel_hdmi_pll && avm_read;
    wire         hdmi_pll_s_write = !base_reset && !bridge_busy && sel_hdmi_pll && avm_write;
    wire         hdmi_pll_hi_lane = avm_address[2] || (avm_byteenable[7:4] != 4'h0 && avm_byteenable[3:0] == 4'h0);
    wire [5:0]   hdmi_pll_reg_idx = {avm_address[7:3], hdmi_pll_hi_lane};
    wire [31:0]  hdmi_pll_wdata32 = hdmi_pll_hi_lane ? avm_writedata[63:32] : avm_writedata[31:0];

    logic        hdmi_pll_mode_q;      // 0 = waitrequest, 1 = polling
    logic [31:0] hdmi_pll_n_q;
    logic [31:0] hdmi_pll_m_q;
    logic [31:0] hdmi_pll_c_q;
    logic [31:0] hdmi_pll_k_q;
    logic [31:0] hdmi_pll_bw_q;
    logic [31:0] hdmi_pll_cp_q;
    logic [31:0] hdmi_pll_vco_q;
    logic [3:0]  hdmi_pll_relock_cnt_q;
    wire         hdmi_pll_busy = (hdmi_pll_relock_cnt_q != 4'd0);

    always_ff @(posedge clk_core) begin
        if (base_reset) begin
            hdmi_pll_mode_q       <= 1'b0;
            hdmi_pll_n_q          <= 32'h0001_0101; // N=1 bypass
            hdmi_pll_m_q          <= 32'h0000_0404; // M=8 (720p60 pll_vco_div=2 default)
            hdmi_pll_c_q          <= 32'h0000_0303; // C0=6 (74.25 MHz)
            hdmi_pll_k_q          <= 32'hE8F5_C28F; // K=0.91
            hdmi_pll_bw_q         <= 32'd0;
            hdmi_pll_cp_q         <= 32'd0;
            hdmi_pll_vco_q        <= 32'd1;         // pll_vco_div=2
            hdmi_pll_relock_cnt_q <= 4'd0;
        end else begin
            if (hdmi_pll_relock_cnt_q != 4'd0) begin
                hdmi_pll_relock_cnt_q <= hdmi_pll_relock_cnt_q - 4'd1;
            end
            if (hdmi_pll_s_write) begin
                case (hdmi_pll_reg_idx)
                    6'd0:  hdmi_pll_mode_q       <= hdmi_pll_wdata32[0];
                    6'd2:  hdmi_pll_relock_cnt_q <= 4'd6; // START -> simulate brief relock
                    6'd3:  hdmi_pll_n_q          <= hdmi_pll_wdata32;
                    6'd4:  hdmi_pll_m_q          <= hdmi_pll_wdata32;
                    6'd5:  hdmi_pll_c_q          <= hdmi_pll_wdata32;
                    6'd7:  hdmi_pll_k_q          <= hdmi_pll_wdata32;
                    6'd8:  hdmi_pll_bw_q         <= {28'd0, hdmi_pll_wdata32[3:0]};
                    6'd9:  hdmi_pll_cp_q         <= {29'd0, hdmi_pll_wdata32[2:0]};
                    6'd28: hdmi_pll_vco_q        <= {31'd0, hdmi_pll_wdata32[0]};
                    default: ;
                endcase
            end
        end
    end

    logic [31:0] hdmi_pll_rdata32;
    always_comb begin
        case (hdmi_pll_reg_idx)
            6'd0:  hdmi_pll_rdata32 = {31'd0, hdmi_pll_mode_q};
            6'd1:  hdmi_pll_rdata32 = {31'd0, !hdmi_pll_busy}; // STATUS: 1=ready/locked, 0=busy
            6'd3:  hdmi_pll_rdata32 = hdmi_pll_n_q;
            6'd4:  hdmi_pll_rdata32 = hdmi_pll_m_q;
            6'd5:  hdmi_pll_rdata32 = hdmi_pll_c_q;
            6'd7:  hdmi_pll_rdata32 = hdmi_pll_k_q;
            6'd8:  hdmi_pll_rdata32 = hdmi_pll_bw_q;
            6'd9:  hdmi_pll_rdata32 = hdmi_pll_cp_q;
            6'd28: hdmi_pll_rdata32 = hdmi_pll_vco_q;
            default: hdmi_pll_rdata32 = 32'd0;
        endcase
    end

    wire [63:0] hdmi_pll_s_readdata      = {hdmi_pll_rdata32, hdmi_pll_rdata32};
    wire        hdmi_pll_s_waitrequest   = base_reset;
    wire        hdmi_pll_s_readdatavalid = hdmi_pll_s_read;

    wire [14:0]  hdmi_fb_s_address      = avm_address[14:0];
    wire         hdmi_fb_s_read         = !base_reset && !bridge_busy && sel_hdmi_fb && avm_read;
    wire         hdmi_fb_s_write        = !base_reset && !bridge_busy && sel_hdmi_fb && avm_write;
    wire [63:0]  hdmi_fb_s_writedata    = avm_writedata;
    wire [7:0]   hdmi_fb_s_byteenable   = avm_byteenable;
    logic [63:0] hdmi_fb_s_readdata;
    logic        hdmi_fb_s_waitrequest;
    logic        hdmi_fb_s_readdatavalid;

    wire [11:0]  hdmi_font_s_address    = avm_address[11:0];
    wire         hdmi_font_s_read       = !base_reset && !bridge_busy && sel_hdmi_font && avm_read;
    wire         hdmi_font_s_write      = !base_reset && !bridge_busy && sel_hdmi_font && avm_write;
    wire [63:0]  hdmi_font_s_writedata  = avm_writedata;
    wire [7:0]   hdmi_font_s_byteenable = avm_byteenable;
    logic [63:0] hdmi_font_s_readdata;
    logic        hdmi_font_s_waitrequest;
    logic        hdmi_font_s_readdatavalid;

    // ------------------------------------------------------------------
    // Core low-bus Avalon-MM waitrequest & response mux.
    // Read responses are muxed strictly by slave `*_rdv` signals.
    // ------------------------------------------------------------------
    wire hps_bridge_rdv = !base_reset && bridge_done && bridge_is_read;
    wire uart_rdv       = !base_reset && uart_s_readdatavalid;
    wire clint_rdv      = !base_reset && clint_s_readdatavalid;
    wire cache_rdv      = !base_reset && cache_s0_readdatavalid;
    wire hdmi_ctrl_rdv  = !base_reset && hdmi_ctrl_s_readdatavalid;
    wire hdmi_pll_rdv   = !base_reset && hdmi_pll_s_readdatavalid;
    wire hdmi_font_rdv  = !base_reset && hdmi_font_s_readdatavalid;
    wire hdmi_fb_rdv    = !base_reset && hdmi_fb_s_readdatavalid;
    wire plic_rdv       = !base_reset && plic_s_readdatavalid;
    wire unmapped_rdv   = !base_reset && !bridge_busy && sel_unmapped && avm_read;

    assign avm_readdatavalid = hps_bridge_rdv || uart_rdv || clint_rdv || cache_rdv || hdmi_ctrl_rdv || hdmi_pll_rdv || hdmi_font_rdv || hdmi_fb_rdv || plic_rdv || unmapped_rdv;

    always_comb begin
        if (hps_bridge_rdv) begin
            avm_readdata = hps_rdata_hold;
        end else if (uart_rdv) begin
            avm_readdata = uart_s_readdata;
        end else if (clint_rdv) begin
            avm_readdata = clint_s_readdata;
        end else if (cache_rdv) begin
            avm_readdata = cache_s0_readdata;
        end else if (hdmi_ctrl_rdv) begin
            avm_readdata = hdmi_ctrl_s_readdata;
        end else if (hdmi_pll_rdv) begin
            avm_readdata = hdmi_pll_s_readdata;
        end else if (hdmi_font_rdv) begin
            avm_readdata = hdmi_font_s_readdata;
        end else if (hdmi_fb_rdv) begin
            avm_readdata = hdmi_fb_s_readdata;
        end else if (plic_rdv) begin
            avm_readdata = plic_s_readdata;
        end else begin
            avm_readdata = 64'd0;
        end
    end

    always_comb begin
        if (base_reset) begin
            avm_waitrequest = 1'b1;
        end else if (bridge_busy) begin
            avm_waitrequest = !bridge_done;
        end else if (sel_hps_domain) begin
            avm_waitrequest = avm_read || avm_write;
        end else if (sel_uart) begin
            avm_waitrequest = uart_s_waitrequest;
        end else if (sel_clint) begin
            avm_waitrequest = clint_s_waitrequest;
        end else if (sel_cache_ctrl) begin
            avm_waitrequest = cache_s0_waitrequest;
        end else if (sel_hdmi_ctrl) begin
            avm_waitrequest = hdmi_ctrl_s_waitrequest;
        end else if (sel_hdmi_pll) begin
            avm_waitrequest = hdmi_pll_s_waitrequest;
        end else if (sel_hdmi_font) begin
            avm_waitrequest = hdmi_font_s_waitrequest;
        end else if (sel_hdmi_fb) begin
            avm_waitrequest = hdmi_fb_s_waitrequest;
        end else if (sel_plic) begin
            avm_waitrequest = plic_s_waitrequest;
        end else begin
            avm_waitrequest = 1'b0;
        end
    end

    // ------------------------------------------------------------------
    // Ingrid SoC IP instances.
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
        .irq           (mailbox_irq),
        .irq_hps       (mailbox_hps_irq)
    );

    ingrid_uart_wrapper u_uart (
        .clk             (clk_core),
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
        .clk             (clk_core),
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

    ingrid_plic_wrapper u_plic (
        .clk             (clk_core),
        .reset           (base_reset),
        .soft_reset      (plic_soft_rst),
        .s_address       (plic_s_address),
        .s_read          (plic_s_read),
        .s_write         (plic_s_write),
        .s_writedata     (plic_s_writedata),
        .s_byteenable    (plic_s_byteenable),
        .s_readdata      (plic_s_readdata),
        .s_waitrequest   (plic_s_waitrequest),
        .s_readdatavalid (plic_s_readdatavalid),
        .irq_sources     (plic_irq_sources),
        .irq_m_external  (plic_irq_m_external),
        .irq_s_external  (plic_irq_s_external)
    );

    ingrid_cache_ctrl u_cache_ctrl (
        .clk_core           (clk_core),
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

    ingrid_hdmi_wrapper u_hdmi (
        .clk                  (clk_core),
        .reset                (base_reset),
        .soft_reset           (hdmi_soft_rst),
        .pix_clk              (clk_pix),
        .pix_reset            (base_reset | hdmi_pll_busy),
        .i2c_clk              (clk_hps),
        .i2c_reset            (base_reset),
        .s_ctrl_address       (hdmi_ctrl_s_address),
        .s_ctrl_read          (hdmi_ctrl_s_read),
        .s_ctrl_write         (hdmi_ctrl_s_write),
        .s_ctrl_writedata     (hdmi_ctrl_s_writedata),
        .s_ctrl_byteenable    (hdmi_ctrl_s_byteenable),
        .s_ctrl_readdata      (hdmi_ctrl_s_readdata),
        .s_ctrl_waitrequest   (hdmi_ctrl_s_waitrequest),
        .s_ctrl_readdatavalid (hdmi_ctrl_s_readdatavalid),
        .s_fb_address         (hdmi_fb_s_address),
        .s_fb_read            (hdmi_fb_s_read),
        .s_fb_write           (hdmi_fb_s_write),
        .s_fb_writedata       (hdmi_fb_s_writedata),
        .s_fb_byteenable      (hdmi_fb_s_byteenable),
        .s_fb_readdata        (hdmi_fb_s_readdata),
        .s_fb_waitrequest     (hdmi_fb_s_waitrequest),
        .s_fb_readdatavalid   (hdmi_fb_s_readdatavalid),
        .s_font_address       (hdmi_font_s_address),
        .s_font_read          (hdmi_font_s_read),
        .s_font_write         (hdmi_font_s_write),
        .s_font_writedata     (hdmi_font_s_writedata),
        .s_font_byteenable    (hdmi_font_s_byteenable),
        .s_font_readdata      (hdmi_font_s_readdata),
        .s_font_waitrequest   (hdmi_font_s_waitrequest),
        .s_font_readdatavalid (hdmi_font_s_readdatavalid),
        .irq                  (hdmi_irq),
        .hdmi_tx_clk          (hdmi_tx_clk),
        .hdmi_tx_d            (hdmi_tx_d),
        .hdmi_tx_de           (hdmi_tx_de),
        .hdmi_tx_hs           (hdmi_tx_hs),
        .hdmi_tx_vs           (hdmi_tx_vs),
        .hdmi_tx_int          (hdmi_tx_int),
        .hdmi_i2c_scl_oe      (hdmi_i2c_scl_oe),
        .hdmi_i2c_sda_oe      (hdmi_i2c_sda_oe),
        .hdmi_i2c_sda_in      (hdmi_i2c_sda_in)
    );
    // ------------------------------------------------------------------
    // RVFI-lite tap: read-only hierarchical references into the real Spade
    // `ingrid_spade_core` inside `ingrid_spade_core_wrapper`. The wrapper's
    // QSys component port list (`ingrid_spade_core_hw.tcl`) and synthesis
    // boundary are untouched, so Quartus never sees this observation bundle.
    // ------------------------------------------------------------------
    assign rvfi_valid        = u_wrapper.u_ingrid_spade_core.rvfi_valid;
    assign rvfi_trap         = u_wrapper.u_ingrid_spade_core.rvfi_trap;
    assign rvfi_intr         = u_wrapper.u_ingrid_spade_core.rvfi_intr;
    assign rvfi_insn_valid   = u_wrapper.u_ingrid_spade_core.rvfi_insn_valid;
    assign rvfi_pc           = u_wrapper.u_ingrid_spade_core.rvfi_pc;
    assign rvfi_next_pc      = u_wrapper.u_ingrid_spade_core.rvfi_next_pc;
    assign rvfi_insn         = u_wrapper.u_ingrid_spade_core.rvfi_insn;
    assign rvfi_insn_len     = u_wrapper.u_ingrid_spade_core.rvfi_insn_len;
    assign rvfi_rd_wen       = u_wrapper.u_ingrid_spade_core.rvfi_rd_wen;
    assign rvfi_rd_addr      = u_wrapper.u_ingrid_spade_core.rvfi_rd_addr;
    assign rvfi_rd_wdata     = u_wrapper.u_ingrid_spade_core.rvfi_rd_wdata;
    assign rvfi_priv         = u_wrapper.u_ingrid_spade_core.rvfi_priv;
    assign rvfi_cause        = u_wrapper.u_ingrid_spade_core.rvfi_cause;
    assign rvfi_tval         = u_wrapper.u_ingrid_spade_core.rvfi_tval;
    assign rvfi_epc          = u_wrapper.u_ingrid_spade_core.rvfi_epc;
    assign rvfi_trap_to_s    = u_wrapper.u_ingrid_spade_core.rvfi_trap_to_s;
    assign rvfi_mem_valid    = u_wrapper.u_ingrid_spade_core.rvfi_mem_valid;
    assign rvfi_mem_write    = u_wrapper.u_ingrid_spade_core.rvfi_mem_write;
    assign rvfi_mem_size     = u_wrapper.u_ingrid_spade_core.rvfi_mem_size;
    assign rvfi_mem_addr     = u_wrapper.u_ingrid_spade_core.rvfi_mem_addr;
    assign rvfi_mem_wdata    = u_wrapper.u_ingrid_spade_core.rvfi_mem_wdata;
    assign rvfi_mem_rdata    = u_wrapper.u_ingrid_spade_core.rvfi_mem_rdata;
    assign rvfi_fetch_addr   = u_wrapper.u_ingrid_spade_core.rvfi_fetch_addr;
    assign rvfi_fetch_addr_plus_2 = u_wrapper.u_ingrid_spade_core.rvfi_fetch_addr_plus_2;
    assign rvfi_mtime        = clint_mtime_value;
    assign rvfi_csr_mstatus  = u_wrapper.u_ingrid_spade_core.rvfi_csr_mstatus;
    assign rvfi_csr_mtvec    = u_wrapper.u_ingrid_spade_core.rvfi_csr_mtvec;
    assign rvfi_csr_mepc     = u_wrapper.u_ingrid_spade_core.rvfi_csr_mepc;
    assign rvfi_csr_mcause   = u_wrapper.u_ingrid_spade_core.rvfi_csr_mcause;
    assign rvfi_csr_mtval    = u_wrapper.u_ingrid_spade_core.rvfi_csr_mtval;
    assign rvfi_csr_mie      = u_wrapper.u_ingrid_spade_core.rvfi_csr_mie;
    assign rvfi_csr_mip      = u_wrapper.u_ingrid_spade_core.rvfi_csr_mip;
    assign rvfi_csr_medeleg  = u_wrapper.u_ingrid_spade_core.rvfi_csr_medeleg;
    assign rvfi_csr_mideleg  = u_wrapper.u_ingrid_spade_core.rvfi_csr_mideleg;
    assign rvfi_csr_mcounteren = u_wrapper.u_ingrid_spade_core.rvfi_csr_mcounteren;
    assign rvfi_csr_mcountinhibit = u_wrapper.u_ingrid_spade_core.rvfi_csr_mcountinhibit;
    assign rvfi_csr_menvcfg   = u_wrapper.u_ingrid_spade_core.rvfi_csr_menvcfg;
    assign rvfi_csr_senvcfg   = u_wrapper.u_ingrid_spade_core.rvfi_csr_senvcfg;
    assign rvfi_csr_sscratch = u_wrapper.u_ingrid_spade_core.rvfi_csr_sscratch;
    assign rvfi_csr_stvec    = u_wrapper.u_ingrid_spade_core.rvfi_csr_stvec;
    assign rvfi_csr_sepc     = u_wrapper.u_ingrid_spade_core.rvfi_csr_sepc;
    assign rvfi_csr_scause   = u_wrapper.u_ingrid_spade_core.rvfi_csr_scause;
    assign rvfi_csr_stval    = u_wrapper.u_ingrid_spade_core.rvfi_csr_stval;
    assign rvfi_csr_stimecmp = u_wrapper.u_ingrid_spade_core.rvfi_csr_stimecmp;
    assign rvfi_csr_satp     = u_wrapper.u_ingrid_spade_core.rvfi_csr_satp;
    assign rvfi_csr_pmpcfg0  = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpcfg0;
    assign rvfi_csr_pmpaddr0 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr0;
    assign rvfi_csr_pmpaddr1 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr1;
    assign rvfi_csr_pmpaddr2 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr2;
    assign rvfi_csr_pmpaddr3 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr3;
    assign rvfi_csr_pmpaddr4 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr4;
    assign rvfi_csr_pmpaddr5 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr5;
    assign rvfi_csr_pmpaddr6 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr6;
    assign rvfi_csr_pmpaddr7 = u_wrapper.u_ingrid_spade_core.rvfi_csr_pmpaddr7;

    // ------------------------------------------------------------------
    // HDMI/PLIC cosim observation taps (read-only fan-out).
    // ------------------------------------------------------------------
    assign cosim_bus_gated          = u_wrapper.bus_gated;
    assign cosim_plic_soft_rst      = plic_soft_rst;

    assign cosim_hdmi_ctrl_address    = hdmi_ctrl_s_address;
    assign cosim_hdmi_ctrl_read       = hdmi_ctrl_s_read;
    assign cosim_hdmi_ctrl_write      = hdmi_ctrl_s_write;
    assign cosim_hdmi_ctrl_writedata  = hdmi_ctrl_s_writedata;
    assign cosim_hdmi_ctrl_byteenable = hdmi_ctrl_s_byteenable;
    assign cosim_hdmi_ctrl_readdata   = hdmi_ctrl_s_readdata;
    assign cosim_hdmi_ctrl_waitrequest = hdmi_ctrl_s_waitrequest;
    assign cosim_hdmi_ctrl_readdatavalid = hdmi_ctrl_s_readdatavalid;

    assign cosim_hdmi_pll_address     = avm_address[7:0];
    assign cosim_hdmi_pll_read        = hdmi_pll_s_read;
    assign cosim_hdmi_pll_write       = hdmi_pll_s_write;
    assign cosim_hdmi_pll_writedata   = avm_writedata;
    assign cosim_hdmi_pll_byteenable  = avm_byteenable;
    assign cosim_hdmi_pll_readdata    = hdmi_pll_s_readdata;
    assign cosim_hdmi_pll_waitrequest = hdmi_pll_s_waitrequest;
    assign cosim_hdmi_pll_readdatavalid = hdmi_pll_s_readdatavalid;
    assign cosim_hdmi_pll_mode_q      = hdmi_pll_mode_q;
    assign cosim_hdmi_pll_n_q         = hdmi_pll_n_q;
    assign cosim_hdmi_pll_m_q         = hdmi_pll_m_q;
    assign cosim_hdmi_pll_c_q         = hdmi_pll_c_q;
    assign cosim_hdmi_pll_k_q         = hdmi_pll_k_q;
    assign cosim_hdmi_pll_bw_q        = hdmi_pll_bw_q;
    assign cosim_hdmi_pll_cp_q        = hdmi_pll_cp_q;
    assign cosim_hdmi_pll_vco_q       = hdmi_pll_vco_q;
    assign cosim_hdmi_pll_relock_cnt_q = hdmi_pll_relock_cnt_q;

    assign cosim_hdmi_font_address    = hdmi_font_s_address;
    assign cosim_hdmi_font_read       = hdmi_font_s_read;
    assign cosim_hdmi_font_write      = hdmi_font_s_write;
    assign cosim_hdmi_font_writedata  = hdmi_font_s_writedata;
    assign cosim_hdmi_font_byteenable = hdmi_font_s_byteenable;
    assign cosim_hdmi_font_readdata   = hdmi_font_s_readdata;
    assign cosim_hdmi_font_waitrequest = hdmi_font_s_waitrequest;
    assign cosim_hdmi_font_readdatavalid = hdmi_font_s_readdatavalid;

    assign cosim_hdmi_fb_address      = hdmi_fb_s_address;
    assign cosim_hdmi_fb_read         = hdmi_fb_s_read;
    assign cosim_hdmi_fb_write        = hdmi_fb_s_write;
    assign cosim_hdmi_fb_writedata    = hdmi_fb_s_writedata;
    assign cosim_hdmi_fb_byteenable   = hdmi_fb_s_byteenable;
    assign cosim_hdmi_fb_readdata     = hdmi_fb_s_readdata;
    assign cosim_hdmi_fb_waitrequest  = hdmi_fb_s_waitrequest;
    assign cosim_hdmi_fb_readdatavalid = hdmi_fb_s_readdatavalid;

    assign cosim_hdmi_vblank_sync     = u_hdmi.vblank_sync_c;
    assign cosim_hdmi_vsync_pulse     = u_hdmi.vsync_pulse_c;
    assign cosim_hdmi_cfg_ack_sync    = u_hdmi.cfg_ack_sync_c;
    assign cosim_hdmi_i2c_cfg_ack_sync = u_hdmi.i2c_cfg_ack_sync_c;
    assign cosim_hdmi_i2c_done_sync   = u_hdmi.i2c_done_sync_c;
    assign cosim_hdmi_hpd_sync        = u_hdmi.hpd_sync_c;
    assign cosim_hdmi_i2c_nack_sync   = u_hdmi.i2c_nack_sync_c;
    assign cosim_hdmi_pll_locked_sync = u_hdmi.pll_locked_sync_c;
    assign cosim_hdmi_i2c_init_count  = u_hdmi.i2c_init_cnt_capture_c;

    assign cosim_hdmi_ctrl_reg        = u_hdmi.u_hdmi_ctrl.ctrl_reg;
    assign cosim_hdmi_scroll_row_reg  = u_hdmi.u_hdmi_ctrl.scroll_row_reg;
    assign cosim_hdmi_cursor_pos_reg  = u_hdmi.u_hdmi_ctrl.cursor_pos_reg;
    assign cosim_hdmi_cursor_shape_reg = u_hdmi.u_hdmi_ctrl.cursor_shape_reg;
    assign cosim_hdmi_border_rgb_reg  = u_hdmi.u_hdmi_ctrl.border_rgb_reg;
    assign cosim_hdmi_palette_reg     = u_hdmi.u_hdmi_ctrl.palette_reg;
    assign cosim_hdmi_mode_timing_h_reg = u_hdmi.u_hdmi_ctrl.mode_timing_h_reg;
    assign cosim_hdmi_mode_timing_v_reg = u_hdmi.u_hdmi_ctrl.mode_timing_v_reg;
    assign cosim_hdmi_mode_config_reg = u_hdmi.u_hdmi_ctrl.mode_config_reg;
    assign cosim_hdmi_frame_count_reg = u_hdmi.u_hdmi_ctrl.frame_count_r;
    assign cosim_hdmi_irq_enable_reg  = u_hdmi.u_hdmi_ctrl.irq_enable_r;
    assign cosim_hdmi_irq_pending_reg = u_hdmi.u_hdmi_ctrl.irq_pending_r;
    assign cosim_hdmi_cfg_req_tog     = u_hdmi.u_hdmi_ctrl.cfg_req_tog_r;
    assign cosim_hdmi_rearm_commit    = u_hdmi.u_hdmi_ctrl.rearm_commit_r;
    assign cosim_hdmi_prev_in_flight  = u_hdmi.u_hdmi_ctrl.prev_in_flight_r;
    assign cosim_hdmi_i2c_cfg_req_tog = u_hdmi.u_hdmi_ctrl.i2c_cfg_req_tog_r;
    assign cosim_hdmi_i2c_cfg_rearm   = u_hdmi.u_hdmi_ctrl.i2c_cfg_rearm_r;
    assign cosim_hdmi_i2c_reinit_rearm = u_hdmi.u_hdmi_ctrl.i2c_reinit_rearm_r;
    assign cosim_hdmi_i2c_snap_hdmi_mode = u_hdmi.u_hdmi_ctrl.i2c_snap_hdmi_mode_r;
    assign cosim_hdmi_i2c_snap_hsync_neg = u_hdmi.u_hdmi_ctrl.i2c_snap_hsync_neg_r;
    assign cosim_hdmi_i2c_snap_vsync_neg = u_hdmi.u_hdmi_ctrl.i2c_snap_vsync_neg_r;
    assign cosim_hdmi_i2c_snap_aspect_16_9 = u_hdmi.u_hdmi_ctrl.i2c_snap_aspect_16_9_r;
    assign cosim_hdmi_i2c_snap_avi_vic = u_hdmi.u_hdmi_ctrl.i2c_snap_avi_vic_r;
    assign cosim_hdmi_i2c_snap_do_reinit = u_hdmi.u_hdmi_ctrl.i2c_snap_do_reinit_r;
    assign cosim_hdmi_prev_hpd        = u_hdmi.u_hdmi_ctrl.prev_hpd_r;
    assign cosim_hdmi_snap_ctrl       = u_hdmi.u_hdmi_ctrl.snap_ctrl_r;
    assign cosim_hdmi_snap_scroll     = u_hdmi.u_hdmi_ctrl.snap_scroll_r;
    assign cosim_hdmi_snap_cpos       = u_hdmi.u_hdmi_ctrl.snap_cpos_r;
    assign cosim_hdmi_snap_cshp       = u_hdmi.u_hdmi_ctrl.snap_cshp_r;
    assign cosim_hdmi_snap_border     = u_hdmi.u_hdmi_ctrl.snap_border_r;
    assign cosim_hdmi_snap_palette    = u_hdmi.u_hdmi_ctrl.snap_pal_r;
    assign cosim_hdmi_snap_timing_h   = u_hdmi.u_hdmi_ctrl.snap_timing_h_r;
    assign cosim_hdmi_snap_timing_v   = u_hdmi.u_hdmi_ctrl.snap_timing_v_r;
    assign cosim_hdmi_snap_mode_cfg   = u_hdmi.u_hdmi_ctrl.snap_mode_cfg_r;
    assign cosim_hdmi_fb_q_a          = u_hdmi.fb_q_a;
    assign cosim_hdmi_fb_rd_valid     = u_hdmi.fb_rd_valid_q;
    assign cosim_hdmi_font_q_a        = u_hdmi.font_q_a;
    assign cosim_hdmi_font_rd_valid   = u_hdmi.font_rd_valid_q;

    assign cosim_plic_address         = plic_s_address;
    assign cosim_plic_read            = plic_s_read;
    assign cosim_plic_write           = plic_s_write;
    assign cosim_plic_writedata       = plic_s_writedata;
    assign cosim_plic_byteenable      = plic_s_byteenable;
    assign cosim_plic_readdata        = plic_s_readdata;
    assign cosim_plic_waitrequest     = plic_s_waitrequest;
    assign cosim_plic_readdatavalid   = plic_s_readdatavalid;
    assign cosim_plic_irq_sources     = plic_irq_sources;
    assign cosim_plic_prio1           = u_plic.u_ingrid_plic.prio1;
    assign cosim_plic_prio2           = u_plic.u_ingrid_plic.prio2;
    assign cosim_plic_prio3           = u_plic.u_ingrid_plic.prio3;
    assign cosim_plic_prio4           = u_plic.u_ingrid_plic.prio4;
    assign cosim_plic_enable_m        = u_plic.u_ingrid_plic.enable_m;
    assign cosim_plic_enable_s        = u_plic.u_ingrid_plic.enable_s;
    assign cosim_plic_thresh_m        = u_plic.u_ingrid_plic.thresh_m;
    assign cosim_plic_thresh_s        = u_plic.u_ingrid_plic.thresh_s;
    assign cosim_plic_claimed         = u_plic.u_ingrid_plic.claimed;
    assign cosim_plic_irq_m_external  = plic_irq_m_external;
    assign cosim_plic_irq_s_external  = plic_irq_s_external;
endmodule

`default_nettype wire
