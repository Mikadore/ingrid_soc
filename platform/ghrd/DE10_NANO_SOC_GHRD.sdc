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
set ingrid_status_capture [get_registers {*ingrid_bringup*|*capture*}]
# The payload and halt flag are launched together. The destination captures
# the payload only after the halt synchronizer and an extra destination edge.
# Bound the payload's arrival to one 50 MHz period, well inside that window.
set_max_delay -from $ingrid_clk40 -to $ingrid_status_capture 20.000
set_false_path -hold -from $ingrid_clk40 -to $ingrid_status_capture
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_spade_core_wrapper*release_meta*}]
# External-device interrupt sources: the mailbox doorbell (50 MHz clk_0) is
# the only crossing and is synchronized into the 40 MHz core domain by the
# Platform Designer altera_irq_clock_crosser instance `mailbox_irq_crosser`
# (the single CDC owner for external IRQs). The UART interrupt sender is
# already in the 40 MHz core clock domain. The wrapper reduces the QSys
# interrupt vector to irq_external without another synchronizer.
set_false_path -from $ingrid_clk50 -to [get_registers {*mailbox_irq_crosser*}]
# The separate machine-timer input (unconnected in the current GHRD, no
# PLIC) keeps its own two-flop wrapper synchronizer from the 50 MHz domain.
set_false_path -from $ingrid_clk50 -to [get_registers {*ingrid_spade_core_wrapper*irq_timer_meta*}]
