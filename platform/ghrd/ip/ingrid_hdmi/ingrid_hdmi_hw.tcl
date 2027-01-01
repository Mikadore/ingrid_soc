# Platform Designer component metadata for the Ingrid variable-mode HDMI
# framebuffer shell (src/hdmi_timing.spade, src/hdmi_ctrl.spade,
# src/hdmi_pixel_gen.spade, src/adv7513_i2c.spade + Cyclone V dual-clock
# 32 KiB Cell RAM and 4 KiB loadable M10K Video Font RAM wrapper).
#
# Interfaces:
#   - clk / reset           : core_pll (80 MHz default)
#   - pix_clk / pix_reset   : hdmi_pll (74.25 MHz boot default, dynamic reconfig)
#   - i2c_clk / i2c_reset   : clk_0 (50 MHz always-on)
#   - s_ctrl                : 64-bit Avalon-MM CSR slave (512 B at 0x0002_0400)
#   - s_font                : 64-bit Avalon-MM Font RAM slave (4 KiB at 0x0002_4000)
#   - s_fb                  : 64-bit Avalon-MM Cell RAM slave (32 KiB at 0x0002_8000)
#   - irq_sender            : active-high level IRQ to ingrid_plic Source 3
#   - soft_reset            : synchronous core-domain warm-restart conduit
#   - hdmi                  : external video & open-drain I2C conduit to DE10-Nano pins

package require -exact qsys 13.0

set_module_property NAME             ingrid_hdmi
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Variable-Mode HDMI Framebuffer Shell"
set_module_property DESCRIPTION      "Dual-clock 32 KiB cell RAM, 4 KiB loadable M10K font RAM, programmable timing/presets, CSRs, and mode-aware ADV7513 I2C init"
set_module_property GROUP            "Ingrid"
set_module_property AUTHOR           "Ingrid"
set_module_property INTERNAL         false
set_module_property INSTANTIATE_IN_SYSTEM_MODULE true
set_module_property EDITABLE         false
set_module_property ANALYZE_HDL      false
set_module_property ELABORATION_CALLBACK elaborate

proc elaborate {} {
    # Core clock domain (80 MHz default core_pll).
    add_interface clk clock end
    set_interface_property clk ENABLED true
    add_interface_port clk clk clk Input 1

    add_interface reset reset sink
    set_interface_property reset associatedClock clk
    set_interface_property reset synchronousEdges DEASSERT
    set_interface_property reset ENABLED true
    add_interface_port reset reset reset Input 1

    # Pixel clock domain (74.25 MHz hdmi_pll).
    add_interface pix_clk clock end
    set_interface_property pix_clk ENABLED true
    add_interface_port pix_clk pix_clk clk Input 1

    add_interface pix_reset reset sink
    set_interface_property pix_reset associatedClock pix_clk
    set_interface_property pix_reset synchronousEdges DEASSERT
    set_interface_property pix_reset ENABLED true
    add_interface_port pix_reset pix_reset reset Input 1

    # Always-on I2C clock domain (50 MHz clk_0).
    add_interface i2c_clk clock end
    set_interface_property i2c_clk ENABLED true
    add_interface_port i2c_clk i2c_clk clk Input 1

    add_interface i2c_reset reset sink
    set_interface_property i2c_reset associatedClock i2c_clk
    set_interface_property i2c_reset synchronousEdges DEASSERT
    set_interface_property i2c_reset ENABLED true
    add_interface_port i2c_reset i2c_reset reset Input 1

    # Core-side 64-bit Avalon-MM CSR slave (512-byte span: 0x0002_0400..0x0002_05FF).
    add_interface s_ctrl avalon end
    set_interface_property s_ctrl addressUnits SYMBOLS
    set_interface_property s_ctrl associatedClock clk
    set_interface_property s_ctrl associatedReset reset
    set_interface_property s_ctrl bitsPerSymbol 8
    set_interface_property s_ctrl burstOnBurstBoundariesOnly false
    set_interface_property s_ctrl explicitAddressSpan 512
    set_interface_property s_ctrl readLatency 0
    set_interface_property s_ctrl readWaitTime 0
    set_interface_property s_ctrl writeWaitTime 0
    set_interface_property s_ctrl maximumPendingReadTransactions 1
    set_interface_property s_ctrl maximumPendingWriteTransactions 0
    set_interface_property s_ctrl ENABLED true
    add_interface_port s_ctrl s_ctrl_address address Input 9
    add_interface_port s_ctrl s_ctrl_read read Input 1
    add_interface_port s_ctrl s_ctrl_write write Input 1
    add_interface_port s_ctrl s_ctrl_writedata writedata Input 64
    add_interface_port s_ctrl s_ctrl_byteenable byteenable Input 8
    add_interface_port s_ctrl s_ctrl_readdata readdata Output 64
    add_interface_port s_ctrl s_ctrl_waitrequest waitrequest Output 1
    add_interface_port s_ctrl s_ctrl_readdatavalid readdatavalid Output 1

    # Core-side 64-bit Avalon-MM Cell Framebuffer RAM slave (32 KiB span).
    add_interface s_fb avalon end
    set_interface_property s_fb addressUnits SYMBOLS
    set_interface_property s_fb associatedClock clk
    set_interface_property s_fb associatedReset reset
    set_interface_property s_fb bitsPerSymbol 8
    set_interface_property s_fb burstOnBurstBoundariesOnly false
    set_interface_property s_fb explicitAddressSpan 32768
    set_interface_property s_fb readLatency 0
    set_interface_property s_fb readWaitTime 0
    set_interface_property s_fb writeWaitTime 0
    set_interface_property s_fb maximumPendingReadTransactions 1
    set_interface_property s_fb maximumPendingWriteTransactions 0
    set_interface_property s_fb ENABLED true
    add_interface_port s_fb s_fb_address address Input 15
    add_interface_port s_fb s_fb_read read Input 1
    add_interface_port s_fb s_fb_write write Input 1
    add_interface_port s_fb s_fb_writedata writedata Input 64
    add_interface_port s_fb s_fb_byteenable byteenable Input 8
    add_interface_port s_fb s_fb_readdata readdata Output 64
    add_interface_port s_fb s_fb_waitrequest waitrequest Output 1
    add_interface_port s_fb s_fb_readdatavalid readdatavalid Output 1

    # Core-side 64-bit Avalon-MM Video Font RAM slave (4 KiB span).
    add_interface s_font avalon end
    set_interface_property s_font addressUnits SYMBOLS
    set_interface_property s_font associatedClock clk
    set_interface_property s_font associatedReset reset
    set_interface_property s_font bitsPerSymbol 8
    set_interface_property s_font burstOnBurstBoundariesOnly false
    set_interface_property s_font explicitAddressSpan 4096
    set_interface_property s_font readLatency 0
    set_interface_property s_font readWaitTime 0
    set_interface_property s_font writeWaitTime 0
    set_interface_property s_font maximumPendingReadTransactions 1
    set_interface_property s_font maximumPendingWriteTransactions 0
    set_interface_property s_font ENABLED true
    add_interface_port s_font s_font_address address Input 12
    add_interface_port s_font s_font_read read Input 1
    add_interface_port s_font s_font_write write Input 1
    add_interface_port s_font s_font_writedata writedata Input 64
    add_interface_port s_font s_font_byteenable byteenable Input 8
    add_interface_port s_font s_font_readdata readdata Output 64
    add_interface_port s_font s_font_waitrequest waitrequest Output 1
    add_interface_port s_font s_font_readdatavalid readdatavalid Output 1

    # Active-high level interrupt sender (core_pll -> ingrid_plic Source 3).
    add_interface irq_sender interrupt end
    set_interface_property irq_sender associatedClock clk
    set_interface_property irq_sender associatedReset reset
    set_interface_property irq_sender ENABLED true
    add_interface_port irq_sender irq irq Output 1

    # Synchronous active-high warm-restart clear from core wrapper (core_pll).
    add_interface soft_reset conduit end
    set_interface_property soft_reset associatedClock clk
    set_interface_property soft_reset associatedReset reset
    set_interface_property soft_reset ENABLED true
    add_interface_port soft_reset soft_reset soft_reset Input 1

    # External HDMI + open-drain I2C conduit to DE10_NANO_SoC_GHRD top.
    add_interface hdmi conduit end
    set_interface_property hdmi ENABLED true
    add_interface_port hdmi hdmi_tx_clk     tx_clk     Output 1
    add_interface_port hdmi hdmi_tx_d       tx_d       Output 24
    add_interface_port hdmi hdmi_tx_de      tx_de      Output 1
    add_interface_port hdmi hdmi_tx_hs      tx_hs      Output 1
    add_interface_port hdmi hdmi_tx_vs      tx_vs      Output 1
    add_interface_port hdmi hdmi_tx_int     tx_int     Input  1
    add_interface_port hdmi hdmi_i2c_scl_oe i2c_scl_oe Output 1
    add_interface_port hdmi hdmi_i2c_sda_oe i2c_sda_oe Output 1
    add_interface_port hdmi hdmi_i2c_sda_in i2c_sda_in Input  1
}

add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_hdmi_wrapper
add_fileset_file ingrid_hdmi_font.mif MIF PATH ingrid_hdmi_font.mif
add_fileset_file ingrid_hdmi_map_pkg.sv SYSTEM_VERILOG PATH ingrid_hdmi_map_pkg.sv
add_fileset_file ingrid_hdmi_wrapper.sv SYSTEM_VERILOG PATH ingrid_hdmi_wrapper.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_hdmi_wrapper
add_fileset_file ingrid_hdmi_font.mif MIF PATH ingrid_hdmi_font.mif
add_fileset_file ingrid_hdmi_map_pkg.sv SYSTEM_VERILOG PATH ingrid_hdmi_map_pkg.sv
add_fileset_file ingrid_hdmi_wrapper.sv SYSTEM_VERILOG PATH ingrid_hdmi_wrapper.sv
