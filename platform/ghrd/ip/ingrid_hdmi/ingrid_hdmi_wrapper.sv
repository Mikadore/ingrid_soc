// Platform Designer wrapper for the Ingrid variable-mode HDMI framebuffer shell.
//
// Connects four vendor-agnostic Spade entities (`ingrid_hdmi_ctrl`,
// `ingrid_hdmi_timing`, `ingrid_hdmi_pixel_gen`, `ingrid_adv7513_i2c`) with
// Cyclone V platform primitives:
//   - 32 KiB mixed-width dual-clock Cell Framebuffer RAM (Port A: core_pll
//     4096 x 64-bit R/W with 8 byte enables; Port B: hdmi_pll 16384 x 16-bit
//     read-only -> `ingrid_hdmi_pixel_gen`).
//   - 4 KiB dual-clock Video Font RAM (Port A: core_pll 512 x 64-bit R/W
//     with 8 byte enables at 0x0002_4000..0x0002_4FFF; Port B: hdmi_pll
//     4096 x 8-bit read-only -> `ingrid_hdmi_pixel_gen`), pre-initialized
//     at FPGA configuration with a native 8x16 VGA/CP437 font and preserved
//     across warm `soft_reset`.
//   - Shadow-config toggle-handshake CDC (`core_pll` -> `hdmi_pll`, latched
//     atomically on VSYNC or immediately when disabled, and auto-re-armed on
//     `hdmi_pll` relock after dynamic PLL reconfiguration) and VSYNC/I2C status
//     CDC (`hdmi_pll`/`clk_0` -> `core_pll`).
//   - Source-synchronous ADV7513 output stage: FAST_OUTPUT_REGISTER flops for
//     `hdmi_tx_d[23:0]`, `hdmi_tx_de`, `hdmi_tx_hs`, `hdmi_tx_vs`, and
//     180-degree inverted `hdmi_tx_clk` via `altddio_out`.
`default_nettype none

import ingrid_hdmi_map_pkg::*;

module ingrid_hdmi_wrapper #(
    // Autonomous ADV7513 I2C timing parameters (clk_i2c = 50 MHz defaults).
    // Override with small values in unit simulation benches.
    parameter logic [15:0] I2C_QUARTER_CYCLES   = 16'd250,       // 50 kHz SCL @ 50 MHz
    parameter logic [23:0] I2C_BOOT_WAIT_CYCLES = 24'd10000000,  // 200 ms @ 50 MHz
    parameter logic [23:0] I2C_POLL_WAIT_CYCLES = 24'd5000000    // 100 ms @ 50 MHz
) (
    // Core clock domain (`core_pll`).
    input  wire logic        clk,
    input  wire logic        reset,
    input  wire logic        soft_reset,

    // Pixel clock domain (`hdmi_pll`, boot default 74.25 MHz, dynamically reconfigurable).
    input  wire logic        pix_clk,
    input  wire logic        pix_reset,

    // Always-on I2C clock domain (`clk_0`, 50 MHz).
    input  wire logic        i2c_clk,
    input  wire logic        i2c_reset,

    // Core Avalon-MM slave: control/status/mode CSRs (`0x0002_0400..0x0002_05FF`, 512 B).
    input  wire logic [8:0]  s_ctrl_address,
    input  wire logic        s_ctrl_read,
    input  wire logic        s_ctrl_write,
    input  wire logic [63:0] s_ctrl_writedata,
    input  wire logic [7:0]  s_ctrl_byteenable,
    output logic [63:0]      s_ctrl_readdata,
    output logic             s_ctrl_waitrequest,
    output logic             s_ctrl_readdatavalid,

    // Core Avalon-MM slave: 32 KiB Cell Framebuffer RAM (`0x0002_8000..0x0002_FFFF`).
    input  wire logic [14:0] s_fb_address,
    input  wire logic        s_fb_read,
    input  wire logic        s_fb_write,
    input  wire logic [63:0] s_fb_writedata,
    input  wire logic [7:0]  s_fb_byteenable,
    output logic [63:0]      s_fb_readdata,
    output logic             s_fb_waitrequest,
    output logic             s_fb_readdatavalid,

    // Core Avalon-MM slave: 4 KiB Video Font RAM (`0x0002_4000..0x0002_4FFF`).
    input  wire logic [11:0] s_font_address,
    input  wire logic        s_font_read,
    input  wire logic        s_font_write,
    input  wire logic [63:0] s_font_writedata,
    input  wire logic [7:0]  s_font_byteenable,
    output logic [63:0]      s_font_readdata,
    output logic             s_font_waitrequest,
    output logic             s_font_readdatavalid,

    // Active-high level IRQ to ingrid_plic Source 3 (`core_pll` domain).
    output logic             irq,

    // Board-facing HDMI & open-drain I2C conduit (to DE10_NANO_SoC_GHRD top).
    output logic             hdmi_tx_clk,
    output logic [23:0]      hdmi_tx_d,
    output logic             hdmi_tx_de,
    output logic             hdmi_tx_hs,
    output logic             hdmi_tx_vs,
    input  wire logic        hdmi_tx_int,
    output logic             hdmi_i2c_scl_oe,
    output logic             hdmi_i2c_sda_oe,
    input  wire logic        hdmi_i2c_sda_in
);

    // ------------------------------------------------------------------
    // 1. 32 KiB Dual-Clock Cell Framebuffer RAM (4096 x 64-bit, 32 M10Ks)
    //    Port A (`clk`):     4096 x 64-bit R/W + 8 byte enables
    //    Port B (`pix_clk`): 4096 x 64-bit RO -> 4:1 16b lane mux
    // ------------------------------------------------------------------
    wire         fb_any_rst = reset | soft_reset;
    wire         fb_wr_en   = !fb_any_rst && s_fb_write && !s_fb_read && (s_fb_byteenable != 8'h00);
    wire         fb_rd_acc  = !fb_any_rst && s_fb_read && !s_fb_write;
    wire [11:0]  fb_word_a  = s_fb_address[14:3];
    logic [63:0] fb_q_a;
    logic        fb_rd_valid_q;

    logic [13:0] cell_addr_p;
    logic [1:0]  cell_lane_q;
    logic [63:0] cell_q_b;
    wire  [15:0] cell_rdata_p = cell_q_b[cell_lane_q * 16 +: 16];

    always_ff @(posedge clk) begin
        if (fb_any_rst) begin
            fb_rd_valid_q <= 1'b0;
        end else begin
            fb_rd_valid_q <= fb_rd_acc;
        end
    end

    always_ff @(posedge pix_clk) begin
        if (pix_reset) begin
            cell_lane_q <= 2'd0;
        end else begin
            cell_lane_q <= cell_addr_p[1:0];
        end
    end

    assign s_fb_waitrequest   = fb_any_rst;
    assign s_fb_readdatavalid = fb_rd_valid_q;
    assign s_fb_readdata      = fb_rd_valid_q ? fb_q_a : 64'd0;

`ifdef ALTERA_RESERVED_QIS
    altsyncram #(
        .address_reg_b                  ("CLOCK1"),
        .byte_size                      (8),
        .byteena_reg_b                  ("CLOCK1"),
        .clock_enable_input_a           ("BYPASS"),
        .clock_enable_input_b           ("BYPASS"),
        .clock_enable_output_a          ("BYPASS"),
        .clock_enable_output_b          ("BYPASS"),
        .indata_reg_b                   ("CLOCK1"),
        .intended_device_family         ("Cyclone V"),
        .lpm_type                       ("altsyncram"),
        .maximum_depth                  (4096),
        .numwords_a                     (4096),
        .numwords_b                     (4096),
        .operation_mode                 ("BIDIR_DUAL_PORT"),
        .outdata_aclr_a                 ("NONE"),
        .outdata_aclr_b                 ("NONE"),
        .outdata_reg_a                  ("UNREGISTERED"),
        .outdata_reg_b                  ("UNREGISTERED"),
        .power_up_uninitialized         ("FALSE"),
        .ram_block_type                 ("M10K"),
        .read_during_write_mode_port_a  ("NEW_DATA_NO_NBE_READ"),
        .read_during_write_mode_port_b  ("NEW_DATA_NO_NBE_READ"),
        .widthad_a                      (12),
        .widthad_b                      (12),
        .width_a                        (64),
        .width_b                        (64),
        .width_byteena_a                (8),
        .width_byteena_b                (8),
        .wrcontrol_wraddress_reg_b      ("CLOCK1")
    ) u_cell_ram (
        .clock0         (clk),
        .clock1         (pix_clk),
        .address_a      (fb_word_a),
        .byteena_a      (s_fb_byteenable),
        .data_a         (s_fb_writedata),
        .wren_a         (fb_wr_en),
        .q_a            (fb_q_a),
        .address_b      (cell_addr_p[13:2]),
        .byteena_b      (8'hFF),
        .data_b         (64'd0),
        .wren_b         (1'b0),
        .q_b            (cell_q_b),
        .aclr0          (1'b0),
        .aclr1          (1'b0),
        .addressstall_a (1'b0),
        .addressstall_b (1'b0),
        .clocken0       (1'b1),
        .clocken1       (1'b1),
        .clocken2       (1'b1),
        .clocken3       (1'b1),
        .eccstatus      (),
        .rden_a         (1'b1),
        .rden_b         (1'b1)
    );
`else
    // Portable behavioral dual-clock 4096 x 64-bit RAM model for Verilator/Questa.
    logic [63:0] cell_mem [0:4095];
    initial begin
        for (int i = 0; i < 4096; i++) begin
            cell_mem[i] = 64'd0;
        end
    end

    always_ff @(posedge clk) begin
        if (fb_wr_en) begin
            for (int b = 0; b < 8; b++) begin
                if (s_fb_byteenable[b]) begin
                    cell_mem[fb_word_a][8*b +: 8] <= s_fb_writedata[8*b +: 8];
                end
            end
        end
        fb_q_a <= cell_mem[fb_word_a];
    end

    always_ff @(posedge pix_clk) begin
        cell_q_b <= cell_mem[cell_addr_p[13:2]];
    end
`endif

    // ------------------------------------------------------------------
    // 1b. 4 KiB Dual-Clock Video Font RAM (512 x 64-bit, 4 M10Ks)
    //     Port A (`clk`, core_pll):      512 x 64-bit R/W + 8 byte enables
    //     Port B (`pix_clk`, hdmi_pll):  512 x 64-bit RO -> 8:1 8b lane mux
    //     Pre-initialized with native 8x16 ASCII/CP437 font; preserved
    //     across warm `soft_reset`.
    // ------------------------------------------------------------------
    wire         font_any_rst = reset | soft_reset;
    wire         font_wr_en   = !font_any_rst && s_font_write && !s_font_read && (s_font_byteenable != 8'h00);
    wire         font_rd_acc  = !font_any_rst && s_font_read && !s_font_write;
    wire [8:0]   font_word_a  = s_font_address[11:3];
    logic [63:0] font_q_a;
    logic        font_rd_valid_q;

    logic [11:0] font_addr_p;
    logic [2:0]  font_lane_q;
    logic [63:0] font_q_b;
    wire  [7:0]  font_rdata_p = font_q_b[font_lane_q * 8 +: 8];

    always_ff @(posedge clk) begin
        if (font_any_rst) begin
            font_rd_valid_q <= 1'b0;
        end else begin
            font_rd_valid_q <= font_rd_acc;
        end
    end

    always_ff @(posedge pix_clk) begin
        if (pix_reset) begin
            font_lane_q <= 3'd0;
        end else begin
            font_lane_q <= font_addr_p[2:0];
        end
    end

    assign s_font_waitrequest   = font_any_rst;
    assign s_font_readdatavalid = font_rd_valid_q;
    assign s_font_readdata      = font_rd_valid_q ? font_q_a : 64'd0;

`ifdef ALTERA_RESERVED_QIS
    altsyncram #(
        .address_reg_b                  ("CLOCK1"),
        .byte_size                      (8),
        .byteena_reg_b                  ("CLOCK1"),
        .clock_enable_input_a           ("BYPASS"),
        .clock_enable_input_b           ("BYPASS"),
        .clock_enable_output_a          ("BYPASS"),
        .clock_enable_output_b          ("BYPASS"),
        .indata_reg_b                   ("CLOCK1"),
        .init_file                      ("ingrid_hdmi_font.mif"),
        .intended_device_family         ("Cyclone V"),
        .lpm_type                       ("altsyncram"),
        .maximum_depth                  (512),
        .numwords_a                     (512),
        .numwords_b                     (512),
        .operation_mode                 ("BIDIR_DUAL_PORT"),
        .outdata_aclr_a                 ("NONE"),
        .outdata_aclr_b                 ("NONE"),
        .outdata_reg_a                  ("UNREGISTERED"),
        .outdata_reg_b                  ("UNREGISTERED"),
        .power_up_uninitialized         ("FALSE"),
        .ram_block_type                 ("M10K"),
        .read_during_write_mode_port_a  ("NEW_DATA_NO_NBE_READ"),
        .read_during_write_mode_port_b  ("NEW_DATA_NO_NBE_READ"),
        .widthad_a                      (9),
        .widthad_b                      (9),
        .width_a                        (64),
        .width_b                        (64),
        .width_byteena_a                (8),
        .width_byteena_b                (8),
        .wrcontrol_wraddress_reg_b      ("CLOCK1")
    ) u_font_ram (
        .clock0         (clk),
        .clock1         (pix_clk),
        .address_a      (font_word_a),
        .byteena_a      (s_font_byteenable),
        .data_a         (s_font_writedata),
        .wren_a         (font_wr_en),
        .q_a            (font_q_a),
        .address_b      (font_addr_p[11:3]),
        .byteena_b      (8'hFF),
        .data_b         (64'd0),
        .wren_b         (1'b0),
        .q_b            (font_q_b),
        .aclr0          (1'b0),
        .aclr1          (1'b0),
        .addressstall_a (1'b0),
        .addressstall_b (1'b0),
        .clocken0       (1'b1),
        .clocken1       (1'b1),
        .clocken2       (1'b1),
        .clocken3       (1'b1),
        .eccstatus      (),
        .rden_a         (1'b1),
        .rden_b         (1'b1)
    );
`else
    // Portable behavioral dual-clock 512 x 64-bit Font RAM model for Verilator/Questa,
    // pre-initialized bit-identically to `ingrid_hdmi_font.mif`.
    logic [63:0] font_mem [0:511];
    initial begin
        for (int i = 0; i < 512; i++) begin
            font_mem[i] = INGRID_HDMI_DEFAULT_FONT[i];
        end
    end

    always_ff @(posedge clk) begin
        if (font_wr_en) begin
            for (int b = 0; b < 8; b++) begin
                if (s_font_byteenable[b]) begin
                    font_mem[font_word_a][8*b +: 8] <= s_font_writedata[8*b +: 8];
                end
            end
        end
        font_q_a <= font_mem[font_word_a];
    end

    always_ff @(posedge pix_clk) begin
        font_q_b <= font_mem[font_addr_p[11:3]];
    end
`endif

    // ------------------------------------------------------------------
    // 2. Core-domain CSR block (`ingrid_hdmi_ctrl`) & CDC signals
    // ------------------------------------------------------------------
    logic         cfg_req_tog_c;
    logic [7:0]   snap_ctrl_c;
    logic [5:0]   snap_scroll_c;
    logic [15:0]  snap_cpos_c;
    logic [17:0]  snap_cshp_c;
    logic [23:0]  snap_border_c;
    logic [383:0] snap_palette_c;
    logic [63:0]  snap_timing_h_c;
    logic [63:0]  snap_timing_v_c;
    logic [14:0]  snap_mode_cfg_c;
    logic         hdmi_mode_c;
    logic         i2c_hsync_neg_c;
    logic         i2c_vsync_neg_c;
    logic         i2c_aspect_16_9_c;
    logic [6:0]   i2c_avi_vic_c;
    logic         i2c_reinit_tog_c;

    // Crossed status signals into `clk` (core_pll) domain.
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic vblank_meta_c, vblank_sync_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic vsync_tog_meta_c, vsync_tog_sync_c, vsync_tog_prev_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic cfg_ack_meta_c, cfg_ack_sync_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic i2c_done_meta_c, i2c_done_sync_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hpd_meta_c, hpd_sync_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic i2c_nack_meta_c, i2c_nack_sync_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic pll_locked_meta_c, pll_locked_sync_c;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic i2c_done_prev_c;
    logic [15:0] i2c_init_cnt_capture_c;

    // Signals driven from pixel / I2C domains.
    logic        vblank_p;
    logic        vsync_tog_p;
    logic        cfg_ack_tog_p;
    logic        i2c_done_i;
    logic        hpd_detected_i;
    logic        i2c_nack_i;
    logic [15:0] i2c_init_cnt_i;

    always_ff @(posedge clk) begin
        if (reset) begin
            vblank_meta_c          <= 1'b1;
            vblank_sync_c          <= 1'b1;
            vsync_tog_meta_c       <= 1'b0;
            vsync_tog_sync_c       <= 1'b0;
            vsync_tog_prev_c       <= 1'b0;
            cfg_ack_meta_c         <= 1'b0;
            cfg_ack_sync_c         <= 1'b0;
            i2c_done_meta_c        <= 1'b0;
            i2c_done_sync_c        <= 1'b0;
            i2c_done_prev_c        <= 1'b0;
            hpd_meta_c             <= 1'b0;
            hpd_sync_c             <= 1'b0;
            i2c_nack_meta_c        <= 1'b0;
            i2c_nack_sync_c        <= 1'b0;
            pll_locked_meta_c      <= 1'b0;
            pll_locked_sync_c      <= 1'b0;
            i2c_init_cnt_capture_c <= 16'd0;
        end else begin
            vblank_meta_c     <= vblank_p;
            vblank_sync_c     <= vblank_meta_c;
            vsync_tog_meta_c  <= vsync_tog_p;
            vsync_tog_sync_c  <= vsync_tog_meta_c;
            vsync_tog_prev_c  <= vsync_tog_sync_c;
            cfg_ack_meta_c    <= cfg_ack_tog_p;
            cfg_ack_sync_c    <= cfg_ack_meta_c;
            i2c_done_meta_c   <= i2c_done_i;
            i2c_done_sync_c   <= i2c_done_meta_c;
            i2c_done_prev_c   <= i2c_done_sync_c;
            hpd_meta_c        <= hpd_detected_i;
            hpd_sync_c        <= hpd_meta_c;
            i2c_nack_meta_c   <= i2c_nack_i;
            i2c_nack_sync_c   <= i2c_nack_meta_c;
            pll_locked_meta_c <= !pix_reset;
            pll_locked_sync_c <= pll_locked_meta_c;
            if (i2c_done_sync_c && !i2c_done_prev_c) begin
                i2c_init_cnt_capture_c <= i2c_init_cnt_i;
            end
        end
    end

    wire vsync_pulse_c = vsync_tog_sync_c ^ vsync_tog_prev_c;

    ingrid_hdmi_ctrl u_hdmi_ctrl (
        .clk                 (clk),
        .hard_rst            (reset),
        .soft_rst            (soft_reset),
        .s_address           ({23'b0, s_ctrl_address}),
        .s_read              (s_ctrl_read),
        .s_write             (s_ctrl_write),
        .s_writedata         (s_ctrl_writedata),
        .s_byteenable        (s_ctrl_byteenable),
        .s_waitrequest       (s_ctrl_waitrequest),
        .s_readdata          (s_ctrl_readdata),
        .s_readdatavalid     (s_ctrl_readdatavalid),
        .vblank_sync         (vblank_sync_c),
        .vsync_pulse         (vsync_pulse_c),
        .cfg_ack_tog_sync    (cfg_ack_sync_c),
        .i2c_done_sync       (i2c_done_sync_c),
        .hpd_detected_sync   (hpd_sync_c),
        .i2c_nack_sync       (i2c_nack_sync_c),
        .pll_locked_sync     (pll_locked_sync_c),
        .i2c_init_count_sync (i2c_init_cnt_capture_c),
        .cfg_req_tog         (cfg_req_tog_c),
        .snap_ctrl           (snap_ctrl_c),
        .snap_scroll_row     (snap_scroll_c),
        .snap_cursor_pos     (snap_cpos_c),
        .snap_cursor_shape   (snap_cshp_c),
        .snap_border_rgb     (snap_border_c),
        .snap_palette_flat   (snap_palette_c),
        .snap_timing_h       (snap_timing_h_c),
        .snap_timing_v       (snap_timing_v_c),
        .snap_mode_cfg       (snap_mode_cfg_c),
        .hdmi_mode_out       (hdmi_mode_c),
        .i2c_hsync_neg_out   (i2c_hsync_neg_c),
        .i2c_vsync_neg_out   (i2c_vsync_neg_c),
        .i2c_aspect_16_9_out (i2c_aspect_16_9_c),
        .i2c_avi_vic_out     (i2c_avi_vic_c),
        .i2c_reinit_tog      (i2c_reinit_tog_c),
        .irq_hdmi            (irq)
    );

    // ------------------------------------------------------------------
    // 3. Pixel-domain VSYNC-latched shadow config & programmable pipeline
    // ------------------------------------------------------------------
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic cfg_req_meta_p, cfg_req_sync_p;

    logic [7:0]   latched_ctrl_p;
    logic [5:0]   latched_scroll_p;
    logic [15:0]  latched_cpos_p;
    logic [17:0]  latched_cshp_p;
    logic [23:0]  latched_border_p;
    logic [383:0] latched_palette_p;
    logic [63:0]  latched_timing_h_p;
    logic [63:0]  latched_timing_v_p;
    logic [14:0]  latched_mode_cfg_p;
    logic [7:0]   frame_cnt_lo_p;

    logic [11:0]  tim_x_p;
    logic [10:0]  tim_y_p;
    logic         tim_de_p;
    logic         tim_hs_p;
    logic         tim_vs_p;
    logic         tim_frame_start_p;
    logic         tim_vsync_rise_p;

    // Default VGA 16-color palette matching ingrid_hdmi_ctrl reset state.
    localparam logic [383:0] DEFAULT_PALETTE_FLAT = {
        24'hFFFFFF, 24'hFFFF55, 24'hFF55FF, 24'hFF5555,
        24'h55FFFF, 24'h55FF55, 24'h5555FF, 24'h555555,
        24'hAAAAAA, 24'hAA5500, 24'hAA00AA, 24'hAA0000,
        24'h00AAAA, 24'h00AA00, 24'h0000AA, 24'h000000
    };

    // Power-on default timing = CEA-861 VIC 4 (1280x720@60, +H/+V, 16:9).
    localparam logic [63:0] DEFAULT_TIMING_H = 64'h06720596056E0500;
    localparam logic [63:0] DEFAULT_TIMING_V = 64'h02EE02DA02D502D0;
    localparam logic [14:0] DEFAULT_MODE_CFG = 15'h0404;

    logic         pix_post_reset_sync_p;
    wire cfg_pending_p = (cfg_req_sync_p != cfg_ack_tog_p);
    // Latch shadow bundle on VSYNC rising edge, immediately when timing is
    // disabled, or immediately on the first commit after `pix_reset` (PLL lock/relock).
    wire latch_now_p   = cfg_pending_p && (tim_vsync_rise_p || !latched_ctrl_p[0] || pix_post_reset_sync_p);

    always_ff @(posedge pix_clk) begin
        if (pix_reset) begin
            cfg_req_meta_p        <= 1'b0;
            cfg_req_sync_p        <= 1'b0;
            cfg_ack_tog_p         <= 1'b0;
            pix_post_reset_sync_p <= 1'b1;
            vsync_tog_p           <= 1'b0;
            frame_cnt_lo_p        <= 8'd0;
            latched_ctrl_p        <= 8'h0D;       // ENABLE=1, AUTO_COMMIT=1, TEST_PATTERN=1
            latched_scroll_p      <= 6'd0;
            latched_cpos_p        <= 16'd0;
            latched_cshp_p        <= 18'h30F0E;
            latched_border_p      <= 24'd0;
            latched_palette_p     <= DEFAULT_PALETTE_FLAT;
            latched_timing_h_p    <= DEFAULT_TIMING_H;
            latched_timing_v_p    <= DEFAULT_TIMING_V;
            latched_mode_cfg_p    <= DEFAULT_MODE_CFG;
        end else begin
            cfg_req_meta_p <= cfg_req_tog_c;
            cfg_req_sync_p <= cfg_req_meta_p;

            if (tim_vsync_rise_p) begin
                vsync_tog_p    <= ~vsync_tog_p;
                frame_cnt_lo_p <= frame_cnt_lo_p + 8'd1;
            end

            if (latch_now_p) begin
                latched_ctrl_p        <= snap_ctrl_c;
                latched_scroll_p      <= snap_scroll_c;
                latched_cpos_p        <= snap_cpos_c;
                latched_cshp_p        <= snap_cshp_c;
                latched_border_p      <= snap_border_c;
                latched_palette_p     <= snap_palette_c;
                latched_timing_h_p    <= snap_timing_h_c;
                latched_timing_v_p    <= snap_timing_v_c;
                latched_mode_cfg_p    <= snap_mode_cfg_c;
                cfg_ack_tog_p         <= cfg_req_sync_p;
                pix_post_reset_sync_p <= 1'b0;
            end
        end
    end

    wire [11:0] h_active_p     = latched_timing_h_p[11:0];
    wire [11:0] h_sync_start_p = latched_timing_h_p[27:16];
    wire [11:0] h_sync_end_p   = latched_timing_h_p[43:32];
    wire [11:0] h_total_p      = latched_timing_h_p[59:48];

    wire [10:0] v_active_p     = latched_timing_v_p[10:0];
    wire [10:0] v_sync_start_p = latched_timing_v_p[26:16];
    wire [10:0] v_sync_end_p   = latched_timing_v_p[42:32];
    wire [10:0] v_total_p      = latched_timing_v_p[58:48];

    wire        hsync_neg_p    = latched_mode_cfg_p[0];
    wire        vsync_neg_p    = latched_mode_cfg_p[1];

    wire [8:0]  raw_cols_p     = h_active_p[11:3];
    wire [8:0]  vis_cols_p     = (raw_cols_p > 9'd256) ? 9'd256 : raw_cols_p;
    wire [6:0]  raw_rows_p     = v_active_p[10:4];
    wire [6:0]  vis_rows_p     = (raw_rows_p > 7'd64)  ? 7'd64  : raw_rows_p;

    ingrid_hdmi_timing u_hdmi_timing (
        .clk          (pix_clk),
        .rst          (pix_reset),
        .enable       (latched_ctrl_p[0]),
        .h_active     (h_active_p),
        .h_sync_start (h_sync_start_p),
        .h_sync_end   (h_sync_end_p),
        .h_total      (h_total_p),
        .v_active     (v_active_p),
        .v_sync_start (v_sync_start_p),
        .v_sync_end   (v_sync_end_p),
        .v_total      (v_total_p),
        .hsync_neg    (hsync_neg_p),
        .vsync_neg    (vsync_neg_p),
        .x            (tim_x_p),
        .y            (tim_y_p),
        .de           (tim_de_p),
        .hs           (tim_hs_p),
        .vs           (tim_vs_p),
        .vblank       (vblank_p),
        .frame_start  (tim_frame_start_p),
        .vsync_rise   (tim_vsync_rise_p)
    );

    logic [3:0]  pal_idx_p;
    logic [23:0] pal_rgb_p;
    always_comb begin
        pal_rgb_p = latched_palette_p[pal_idx_p * 24 +: 24];
    end

    logic [7:0] vid_r_p, vid_g_p, vid_b_p;
    logic       vid_de_p, vid_hs_p, vid_vs_p;

    ingrid_hdmi_pixel_gen u_pixel_gen (
        .clk          (pix_clk),
        .rst          (pix_reset),
        .x            (tim_x_p),
        .y            (tim_y_p),
        .de           (tim_de_p),
        .hs           (tim_hs_p),
        .vs           (tim_vs_p),
        .h_active     (h_active_p),
        .v_active     (v_active_p),
        .vis_cols     (vis_cols_p),
        .vis_rows     (vis_rows_p),
        .enable       (latched_ctrl_p[0]),
        .blank        (latched_ctrl_p[1]),
        .test_pattern (latched_ctrl_p[3]),
        .blink_en     (latched_ctrl_p[4]),
        .scroll_row   (latched_scroll_p),
        .cursor_col   (latched_cpos_p[7:0]),
        .cursor_row   (latched_cpos_p[13:8]),
        .cursor_start (latched_cshp_p[3:0]),
        .cursor_end   (latched_cshp_p[11:8]),
        .cursor_en    (latched_cshp_p[16]),
        .cursor_blink (latched_cshp_p[17]),
        .border_rgb   (latched_border_p),
        .frame_cnt_lo (frame_cnt_lo_p),
        .cell_addr    (cell_addr_p),
        .cell_rdata   (cell_rdata_p),
        .font_addr    (font_addr_p),
        .font_rdata   (font_rdata_p),
        .pal_idx      (pal_idx_p),
        .pal_rgb      (pal_rgb_p),
        .vid_r        (vid_r_p),
        .vid_g        (vid_g_p),
        .vid_b        (vid_b_p),
        .vid_de       (vid_de_p),
        .vid_hs       (vid_hs_p),
        .vid_vs       (vid_vs_p)
    );

    // Final I/O output registers (`FAST_OUTPUT_REGISTER ON` for tight skew).
    (* altera_attribute = "-name FAST_OUTPUT_REGISTER ON" *)
    logic [23:0] tx_d_io_q;
    (* altera_attribute = "-name FAST_OUTPUT_REGISTER ON" *)
    logic        tx_de_io_q;
    (* altera_attribute = "-name FAST_OUTPUT_REGISTER ON" *)
    logic        tx_hs_io_q;
    (* altera_attribute = "-name FAST_OUTPUT_REGISTER ON" *)
    logic        tx_vs_io_q;

    always_ff @(posedge pix_clk) begin
        if (pix_reset) begin
            tx_d_io_q  <= 24'd0;
            tx_de_io_q <= 1'b0;
            tx_hs_io_q <= 1'b0;
            tx_vs_io_q <= 1'b0;
        end else begin
            tx_d_io_q  <= {vid_r_p, vid_g_p, vid_b_p};
            tx_de_io_q <= vid_de_p;
            tx_hs_io_q <= vid_hs_p;
            tx_vs_io_q <= vid_vs_p;
        end
    end

    assign hdmi_tx_d  = tx_d_io_q;
    assign hdmi_tx_de = tx_de_io_q;
    assign hdmi_tx_hs = tx_hs_io_q;
    assign hdmi_tx_vs = tx_vs_io_q;

    // 180-degree inverted pixel clock output: centers the ADV7513 rising clock
    // edge inside the data eye across all supported pixel clocks (25..148.5 MHz).
`ifdef ALTERA_RESERVED_QIS
    altddio_out #(
        .extend_oe_disable      ("OFF"),
        .intended_device_family ("Cyclone V"),
        .invert_output          ("OFF"),
        .lpm_hint               ("UNUSED"),
        .lpm_type               ("altddio_out"),
        .oe_reg                 ("UNREGISTERED"),
        .power_up_high          ("OFF"),
        .width                  (1)
    ) u_hdmi_clk_ddio (
        .outclock   (pix_clk),
        .datain_h   (1'b0),
        .datain_l   (1'b1),
        .dataout    (hdmi_tx_clk),
        .aclr       (1'b0),
        .aset       (1'b0),
        .oe         (1'b1),
        .oe_out     (),
        .outclocken (1'b1),
        .sclr       (1'b0),
        .sset       (1'b0)
    );
`else
    assign hdmi_tx_clk = ~pix_clk;
`endif

    // ------------------------------------------------------------------
    // 4. Autonomous ADV7513 I2C init FSM (`i2c_clk` = 50 MHz always-on)
    // ------------------------------------------------------------------
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hdmi_mode_meta_i, hdmi_mode_sync_i;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic hsync_neg_meta_i, hsync_neg_sync_i;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic vsync_neg_meta_i, vsync_neg_sync_i;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic aspect_16_9_meta_i, aspect_16_9_sync_i;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reinit_tog_meta_i, reinit_tog_sync_i, reinit_tog_prev_i;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic tx_int_meta_i, tx_int_sync_i;
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic sda_in_meta_i, sda_in_sync_i;
    logic [6:0] avi_vic_capture_i;

    always_ff @(posedge i2c_clk) begin
        if (i2c_reset) begin
            hdmi_mode_meta_i   <= 1'b0;
            hdmi_mode_sync_i   <= 1'b0;
            hsync_neg_meta_i   <= 1'b0;
            hsync_neg_sync_i   <= 1'b0;
            vsync_neg_meta_i   <= 1'b0;
            vsync_neg_sync_i   <= 1'b0;
            aspect_16_9_meta_i <= 1'b1;
            aspect_16_9_sync_i <= 1'b1;
            reinit_tog_meta_i  <= 1'b0;
            reinit_tog_sync_i  <= 1'b0;
            reinit_tog_prev_i  <= 1'b0;
            tx_int_meta_i      <= 1'b1;
            tx_int_sync_i      <= 1'b1;
            sda_in_meta_i      <= 1'b1;
            sda_in_sync_i      <= 1'b1;
            avi_vic_capture_i  <= 7'd4; // Default CEA-861 VIC 4 (720p60)
        end else begin
            hdmi_mode_meta_i   <= hdmi_mode_c;
            hdmi_mode_sync_i   <= hdmi_mode_meta_i;
            hsync_neg_meta_i   <= i2c_hsync_neg_c;
            hsync_neg_sync_i   <= hsync_neg_meta_i;
            vsync_neg_meta_i   <= i2c_vsync_neg_c;
            vsync_neg_sync_i   <= vsync_neg_meta_i;
            aspect_16_9_meta_i <= i2c_aspect_16_9_c;
            aspect_16_9_sync_i <= aspect_16_9_meta_i;
            reinit_tog_meta_i  <= i2c_reinit_tog_c;
            reinit_tog_sync_i  <= reinit_tog_meta_i;
            reinit_tog_prev_i  <= reinit_tog_sync_i;
            tx_int_meta_i      <= hdmi_tx_int;
            tx_int_sync_i      <= tx_int_meta_i;
            sda_in_meta_i      <= hdmi_i2c_sda_in;
            sda_in_sync_i      <= sda_in_meta_i;
            if (reinit_tog_sync_i != reinit_tog_prev_i) begin
                avi_vic_capture_i <= i2c_avi_vic_c;
            end
        end
    end

    ingrid_adv7513_i2c u_adv7513_i2c (
        .clk              (i2c_clk),
        .rst              (i2c_reset),
        .quarter_cycles   (I2C_QUARTER_CYCLES),
        .boot_wait_cycles (I2C_BOOT_WAIT_CYCLES),
        .poll_wait_cycles (I2C_POLL_WAIT_CYCLES),
        .hdmi_mode        (hdmi_mode_sync_i),
        .hsync_neg        (hsync_neg_sync_i),
        .vsync_neg        (vsync_neg_sync_i),
        .aspect_16_9      (aspect_16_9_sync_i),
        .avi_vic          (avi_vic_capture_i),
        .reinit_req_tog   (reinit_tog_prev_i),
        .hdmi_tx_int_n    (tx_int_sync_i),
        .sda_in           (sda_in_sync_i),
        .scl_drive_low    (hdmi_i2c_scl_oe),
        .sda_drive_low    (hdmi_i2c_sda_oe),
        .i2c_done         (i2c_done_i),
        .hpd_detected     (hpd_detected_i),
        .i2c_nack_err     (i2c_nack_i),
        .init_count       (i2c_init_cnt_i)
    );

endmodule

// Reset default_nettype after the Swim-generated spade.sv (see core wrapper).
`default_nettype wire
