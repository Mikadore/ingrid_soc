# Read-only Timing Analyzer evidence extraction for one GHRD build.
# Usage: quartus_sta -t core_paths.tcl DE10_NANO_SoC_GHRD   (run in the build
# directory; writes *_setup/hold/clocks/unconstrained reports next to it).
project_open [lindex $quartus(args) 0]
create_timing_netlist
read_sdc
update_timing_netlist

set core "u0|core_pll|altera_pll_i|general\[0\].gpll~PLL_OUTPUT_COUNTER|divclk"

report_timing -setup -npaths 10 -detail full_path \
    -from_clock [get_clocks $core] -to_clock [get_clocks $core] \
    -file core_setup_paths.rpt
report_timing -hold -npaths 3 -detail full_path \
    -from_clock [get_clocks $core] -to_clock [get_clocks $core] \
    -file core_hold_paths.rpt
report_clocks -file core_clocks.rpt
report_exceptions -file core_exceptions.rpt

project_close
