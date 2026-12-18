# scripts/create_project.tcl -- headless Quartus project creation.
#
# Usage: quartus_sh -t scripts/create_project.tcl -project build/ingrid_smoke \
#        -device 5CSEBA6U23I7
#
# Creates a .qpf/.qsf for the DE10-Nano Cyclone V (5CSEBA6U23I7) wrapping the
# smoke_blinky design with the ported pin assignments and SDC.

set here [file dirname [file normalize [info script]]]
set projdir [file dirname $here]

# CLI options
set project  "build/ingrid_smoke"
set device   "5CSEBA6U23I7"
foreach {opt val} $quartus(args) {
    switch -- $opt {
        -project { set project $val }
        -device  { set device  $val }
        default  { puts "unknown option $opt"; exit 1 }
    }
}

set projname [file tail $project]
set projdir_ [file dirname $project]
file mkdir $projdir_

project_new $project -overwrite
set_global_assignment -name FAMILY "Cyclone V"
set_global_assignment -name DEVICE $device
set_global_assignment -name TOP_LEVEL_ENTITY de10_nano_blinky
set_global_assignment -name PROJECT_OUTPUT_DIRECTORY output_files

# RTL sources (relative to the project dir)
set_global_assignment -name SYSTEMVERILOG_FILE [file join $projdir_ rtl smoke_blinky.sv]
set_global_assignment -name SYSTEMVERILOG_FILE [file join $projdir_ rtl de10_nano_blinky.sv]

# Constraints ported from the old ingrid-new project
set_global_assignment -name SDC_FILE [file join $projdir_ quartus de10_nano.sdc]

# pin assignments (clock, KEY[0], LED)
set_global_assignment -name SOURCE_TCL_SCRIPT_FILE [file join $projdir_ quartus de10_nano_pins.tcl]

# headless-friendly settings
set_global_assignment -name GENERATE_SDF_SYMBOLIC_TIMING OFF
set_global_assignment -name MIN_CORE_JUNCTION_TEMP 0
set_global_assignment -name MAX_CORE_JUNCTION_TEMP 85

project_close
puts "Created project $project ($device)"
