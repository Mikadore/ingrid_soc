# Quartus inference experiment for ingrid_dpram (experiments/dpram-synth/).
#
#   source toolchain/env-quartus.sh
#   quartus_sh -t experiments/dpram-synth/synth.tcl     (from the repo root)
#
# Runs Analysis & Synthesis + mapping on the production RAM through
# experiments/dpram-synth/rtl/dpram_synth_top.sv and prints the
# memory-inference verdict.  The dpram_variant*_top.sv files in the same
# directory reproduce the style-bisect matrix in the README (change
# TOP_LEVEL_ENTITY + the source file line below to re-run one).

if { $argc >= 1 } {
    set root [lindex $argv 0]
} else {
    set root [pwd]
}

set projdir $root/build/synth-dpram
file mkdir $projdir
cd $projdir

project_new -overwrite -family "Cyclone V" -part 5CSEBA6U23I7 dpram_synth

load_package flow

set_global_assignment -name TOP_LEVEL_ENTITY dpram_synth_top
set_global_assignment -name SYSTEMVERILOG_FILE $root/experiments/dpram-synth/rtl/dpram_synth_top.sv
set_global_assignment -name SYSTEMVERILOG_FILE $root/src/rtl/ingrid/ingrid_dpram.sv

# Keep the experiment quiet; inference info messages are what we want.
set_global_assignment -name NUM_PARALLEL_PROCESSORS 2

# Analysis & Synthesis + technology mapping: the mapping report is where
# M10K inference (or its absence) shows up.
execute_flow -compile

project_close
