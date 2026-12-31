#**************************************************************
# This .sdc file is created by Terasic Tool.
# Users are recommended to modify this file to match users logic.
#**************************************************************

#**************************************************************
# Create Clock
#**************************************************************
create_clock -period "50.0 MHz" [get_ports FPGA_CLK1_50]
create_clock -period "50.0 MHz" [get_ports FPGA_CLK2_50]
create_clock -period "50.0 MHz" [get_ports FPGA_CLK3_50]

# for enhancing USB BlasterII to be reliable, 25MHz
create_clock -name {altera_reserved_tck} -period 40 {altera_reserved_tck}
set_input_delay -clock altera_reserved_tck -clock_fall 3 [get_ports altera_reserved_tdi]
set_input_delay -clock altera_reserved_tck -clock_fall 3 [get_ports altera_reserved_tms]
set_output_delay -clock altera_reserved_tck 3 [get_ports altera_reserved_tdo]

#**************************************************************
# Create Generated Clock
#**************************************************************
derive_pll_clocks



#**************************************************************
# Set Clock Latency
#**************************************************************



#**************************************************************
# Set Clock Uncertainty
#**************************************************************
derive_clock_uncertainty



#**************************************************************
# Set Input Delay
#**************************************************************



#**************************************************************
# Set Output Delay
#**************************************************************



#**************************************************************
# Set Clock Groups
#**************************************************************



#**************************************************************
# Set False Path
#**************************************************************



#**************************************************************
# Set Multicycle Path
#**************************************************************



#**************************************************************
# Set Maximum Delay
#**************************************************************



#**************************************************************
# Set Minimum Delay
#**************************************************************



#**************************************************************
# Set Input Transition
#**************************************************************



#**************************************************************
# Set Load
#**************************************************************

#**************************************************************
# Ingrid bring-up chip CDC constraints
#**************************************************************
# The 50 MHz bring-up register block releases the core through a
# two-flop synchronizer in the 40 MHz wrapper, and the wrapper's
# coherent halt/reason/PC snapshot crosses from the 40 MHz core
# domain to synchronizers/capture registers in the 50 MHz block.
set ingrid_clk50 [get_clocks {FPGA_CLK1_50}]
set ingrid_clk40 [get_clocks {*core_pll*PLL_OUTPUT_COUNTER*divclk}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_bringup*|halt_meta}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_bringup*|released_meta}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_bringup*|drain_ack_meta}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_bringup*|reset_ack_meta}]
# Gray-coded 4-bit live drain stage: bound skew well within one 50 MHz period.
set ingrid_stage_meta [get_registers {*ingrid_bringup*|drain_stage_gray_meta*}]
set_max_delay -from $ingrid_clk40 -to $ingrid_stage_meta 20.000
set_false_path -hold -from $ingrid_clk40 -to $ingrid_stage_meta
set ingrid_status_capture [get_registers {*ingrid_bringup*|*capture*}]
# The payload and halt flag are launched together. The destination captures
# the payload only after the halt synchronizer and an extra destination edge.
# Bound the payload's arrival to one 50 MHz period, well inside that window.
set_max_delay -from $ingrid_clk40 -to $ingrid_status_capture 20.000
set_false_path -hold -from $ingrid_clk40 -to $ingrid_status_capture
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_spade_core_wrapper*release_meta*}]
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_spade_core_wrapper*restart_req_meta*}]
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_spade_core_wrapper*reset_phase_meta0*}]
# Dual-clock ingrid_cache_ctrl internal CDC (50 MHz clk_0 <-> 40 MHz core_pll):
# 1-bit toggle synchronizers plus static handshake-gated command/status payloads.
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_cache_ctrl*|hps_cmd_req_meta}]
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_cache_ctrl*|hps_ovl_req_meta}]
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_cache_ctrl*|hps_clr_req_meta}]
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_cache_ctrl*|st_ack_meta_c}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_cache_ctrl*|hps_cmd_ack_meta_h}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_cache_ctrl*|hps_ovl_ack_meta_h}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_cache_ctrl*|hps_clr_ack_meta_h}]
set_false_path -from $ingrid_clk40 -to [get_registers {*ingrid_cache_ctrl*|st_req_meta_h}]
set ingrid_cache_cmd_bits [get_registers {*ingrid_cache_ctrl*|hps_cmd_bits_h*}]
set_max_delay -from $ingrid_cache_cmd_bits -to $ingrid_clk40 12.000
set_false_path -hold -from $ingrid_cache_cmd_bits -to $ingrid_clk40
set ingrid_cache_clr_mask [get_registers {*ingrid_cache_ctrl*|hps_clr_mask_h*}]
set_max_delay -from $ingrid_cache_clr_mask -to $ingrid_clk40 12.000
set_false_path -hold -from $ingrid_cache_clr_mask -to $ingrid_clk40
set ingrid_cache_st_snap [get_registers {*ingrid_cache_ctrl*|st_snapshot_c*}]
set ingrid_cache_st_shadow [get_registers {*ingrid_cache_ctrl*|st_shadow_h*}]
set_max_delay -from $ingrid_cache_st_snap -to $ingrid_cache_st_shadow 20.000
set_false_path -hold -from $ingrid_cache_st_snap -to $ingrid_cache_st_shadow
# External-device interrupt sources: the mailbox doorbell (50 MHz clk_0) is
# the only crossing and is synchronized into the 40 MHz core domain by the
# Platform Designer altera_irq_clock_crosser instance `mailbox_irq_crosser`
# (the single CDC owner for external IRQs). The UART interrupt sender is
# already in the 40 MHz core clock domain. The wrapper reduces the QSys
# interrupt vector to irq_external without another synchronizer.
set_false_path -from $ingrid_clk50 -to [get_registers {*mailbox_irq_crosser*}]
# Machine software (msip) and timer (mtime >= mtimecmp) interrupts originate
# in ingrid_clint on the same 40 MHz core clock domain (no CDC path).

#**************************************************************
# Ingrid Variable-Mode HDMI Framebuffer Shell, PLL Reconfig & ADV7513 Constraints
#**************************************************************
# Pixel clock domain: hdmi_pll.outclk0 (74.25 MHz boot default via derive_pll_clocks;
# dynamically reconfigurable across 25.175 / 40.0 / 65.0 / 74.25 / 148.5 MHz via
# `hdmi_pll_reconfig` on clk_0). Asynchronous to clk_0 & core_pll.
set ingrid_clk_pix [get_clocks {*hdmi_pll*PLL_OUTPUT_COUNTER*divclk}]

# 2-FF synchronizers between core_pll, hdmi_pll, and clk_0 inside ingrid_hdmi_wrapper.
set_false_path -from $ingrid_clk_pix -to [get_registers {*ingrid_hdmi*|vblank_meta_c}]
set_false_path -from $ingrid_clk_pix -to [get_registers {*ingrid_hdmi*|vsync_tog_meta_c}]
set_false_path -from $ingrid_clk_pix -to [get_registers {*ingrid_hdmi*|cfg_ack_meta_c}]
set_false_path -from $ingrid_clk_pix -to [get_registers {*ingrid_hdmi*|pll_locked_meta_c}]
set_false_path -from $ingrid_clk50   -to [get_registers {*ingrid_hdmi*|i2c_done_meta_c}]
set_false_path -from $ingrid_clk50   -to [get_registers {*ingrid_hdmi*|hpd_meta_c}]
set_false_path -from $ingrid_clk50   -to [get_registers {*ingrid_hdmi*|i2c_nack_meta_c}]
set_false_path -from $ingrid_clk40   -to [get_registers {*ingrid_hdmi*|cfg_req_meta_p}]
set_false_path -from $ingrid_clk40   -to [get_registers {*ingrid_hdmi*|hdmi_mode_meta_i}]
set_false_path -from $ingrid_clk40   -to [get_registers {*ingrid_hdmi*|hsync_neg_meta_i}]
set_false_path -from $ingrid_clk40   -to [get_registers {*ingrid_hdmi*|vsync_neg_meta_i}]
set_false_path -from $ingrid_clk40   -to [get_registers {*ingrid_hdmi*|aspect_16_9_meta_i}]
set_false_path -from $ingrid_clk40   -to [get_registers {*ingrid_hdmi*|reinit_tog_meta_i}]

# Handshake-gated static shadow bundles: bound skew to 6.0 ns (< 1 pix_clk even at 148.5 MHz).
set ingrid_hdmi_snap [get_registers {*ingrid_hdmi*|u_hdmi_ctrl|snap_*_r*}]
set ingrid_hdmi_latch [get_registers {*ingrid_hdmi*|latched_*_p*}]
set_max_delay -from $ingrid_hdmi_snap -to $ingrid_hdmi_latch 6.000
set_false_path -hold -from $ingrid_hdmi_snap -to $ingrid_hdmi_latch

# Handshake-gated static AVI VIC payload (core_pll -> clk_0 on reinit_tog).
set ingrid_hdmi_vic_src [get_registers {*ingrid_hdmi*|u_hdmi_ctrl|mode_config_reg*}]
set ingrid_hdmi_vic_cap [get_registers {*ingrid_hdmi*|avi_vic_capture_i*}]
set_max_delay -from $ingrid_hdmi_vic_src -to $ingrid_hdmi_vic_cap 18.000
set_false_path -hold -from $ingrid_hdmi_vic_src -to $ingrid_hdmi_vic_cap

set ingrid_hdmi_i2c_cnt [get_registers {*ingrid_hdmi*|u_adv7513_i2c|init_count_r*}]
set ingrid_hdmi_i2c_cap [get_registers {*ingrid_hdmi*|i2c_init_cnt_capture_c*}]
set_max_delay -from $ingrid_hdmi_i2c_cnt -to $ingrid_hdmi_i2c_cap 12.000
set_false_path -hold -from $ingrid_hdmi_i2c_cnt -to $ingrid_hdmi_i2c_cap

# Dual-clock Cell Framebuffer RAM (altsyncram): only the cross-clock Port A
# (core_pll) <-> Port B (hdmi_pll) cell array path is asynchronous; keep
# same-clock Port A and Port B paths timed.
set_false_path -from $ingrid_clk40   -through [get_cells -compatibility_mode {*ingrid_hdmi*|u_cell_ram|*}] -to $ingrid_clk_pix
set_false_path -from $ingrid_clk_pix -through [get_cells -compatibility_mode {*ingrid_hdmi*|u_cell_ram|*}] -to $ingrid_clk40

# Dual-clock Video Font RAM (altsyncram): only the cross-clock Port A
# (core_pll) <-> Port B (hdmi_pll) font array path is asynchronous; keep
# same-clock Port A and Port B paths timed.
set_false_path -from $ingrid_clk40   -through [get_cells -compatibility_mode {*ingrid_hdmi*|u_font_ram|*}] -to $ingrid_clk_pix
set_false_path -from $ingrid_clk_pix -through [get_cells -compatibility_mode {*ingrid_hdmi*|u_font_ram|*}] -to $ingrid_clk40

# Asynchronous board-level I2C & ADV7513 interrupt pins (50 kHz open-drain / debounced).
set_false_path -from [get_ports {HDMI_TX_INT HDMI_I2C_SDA}]
set_false_path -to   [get_ports {HDMI_I2C_SCL HDMI_I2C_SDA HDMI_I2S HDMI_LRCLK HDMI_MCLK HDMI_SCLK}]

# Source-synchronous ADV7513 video outputs (180-deg inverted HDMI_TX_CLK via altddio_out).
create_generated_clock -name hdmi_tx_clk_pin -source [get_pins -compatibility_mode {*hdmi_pll*PLL_OUTPUT_COUNTER|divclk}] -invert [get_ports {HDMI_TX_CLK}]
set_output_delay -clock hdmi_tx_clk_pin -max  2.0 [get_ports {HDMI_TX_D[*] HDMI_TX_DE HDMI_TX_HS HDMI_TX_VS}]
set_output_delay -clock hdmi_tx_clk_pin -min -0.5 [get_ports {HDMI_TX_D[*] HDMI_TX_DE HDMI_TX_HS HDMI_TX_VS}]
