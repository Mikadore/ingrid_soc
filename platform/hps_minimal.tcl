# platform/hps_minimal.tcl -- reproducible Platform Designer (Qsys) system for
# the DE10-Nano HPS.
#
# Usage (headless, once Quartus is installed):
#   qsys-script --script=hps_minimal.tcl --qsys-dir=build
#   qsys-generate build/hps_minimal --synthesis=verilog
#
# Status: DOCUMENTED-BUT-UNTESTED until Quartus 25.1 Lite is installed on this
# machine; interface names follow the Intel "Hard Processor System" IP
# parameterization used by the classic GHRD / zangman guide.
#
# What it instantiates:
#   * clock source (50 MHz, matching the board oscillator)
#   * cyclonev HPS (arm_a9_0/1, DDR, plus the FPGA-facing bridges)
#   * exported: h2f lw axi (axi_bridge), h2f axi, f2h axi, f2sdram,
#     clocks (h2f_user0_clk), resets (h2f_rst_n), and FPGA-to-HPS interrupts.
#
# The generation must be validated against Quartus 25.1's HPS IP wizard;
# expect parameter renames between 20.1-era and 25.x HPS IP.

# NOTE: this file is a SKELETON. Until Quartus 25.1 Lite is installed on this
# machine, the exact component names and parameter names must be confirmed
# from the HPS IP wizard (see docs/02-toolchain-research.md, "Platform Designer").
# Do not run it yet.

set usb_clk_mhz 50.0

add_instance clk_0 clock_source
set_instance_parameter_value clk_0 {externallyDriven} {true}
set_instance_parameter_value clk_0 {clockFrequency} $usb_clk_mhz

add_instance sys_clk clock_source
set_instance_parameter_value sys_clk {clockFrequency} $usb_clk_mhz
set_instance_parameter_value sys_clk {SlopeType} {mono_increasing}

add_instance hps_0 altera_arria10_hps   ;# placeholder; replace with
#   add_instance hps_0 cyclonev_hps / altera_cyclonev_hps as named by 25.1 Lite
# The exact component name differs by Quartus version -- verify with
#   qsys-script --script=... or via the "Component Editor" list once installed.

# Export FPGA-facing interfaces (names per classic Cyclone V HPS IP):
#   h2f_reset, h2f_user0_clk, h2f_axi_clock, h2f_lw_axi_clock,
#   h2f_lw_axi_master, h2f_axi_master, f2h_axi_slave,
#   h2f GP interrupts (f2h_irq) and HPS GP out interrupts.

# --- connections (clocks/resets) ---
# add_connection clk_0.clk hps_0.h2f_axi_clock
# add_connection clk_0.clk hps_0.h2f_lw_axi_clock
# add_connection clk_0.clk hps_0.f2h_axi_clock
# add_connection clk_0.clk_reset hps_0.h2f_rst_n

# --- exports ---
# set_interface h2f_lw_axi   export hps_0.h2f_lw_axi_master
# set_interface h2f_axi      export hps_0.h2f_axi_master
# set_interface f2h_axi      export hps_0.f2h_axi_slave
# set_interface user0_clk    export hps_0.h2f_user0_clk
# set_interface fpga_irq     export hps_0.f2h_irq0

sync_sysinfo_parameters
save_system hps_minimal.qsys
puts "Wrote hps_minimal.qsys -- run qsys-generate next"
