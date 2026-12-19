# scripts/create_project.tcl -- headless Quartus project creation.
#
# Usage (from quartus/): quartus_sh -t scripts/create_project.tcl [-device <dev>]
#
# Creates build/ingrid_smoke.qpf/.qsf for the DE10-Nano Cyclone V
# (5CSEBA6U23I7) wrapping the de10_nano_blinky smoke design with the ported
# pin assignments and SDC. Uses relative paths so the project is relocatable.

set here [file normalize [file dirname [info script]]]   ;# quartus/scripts
set root [file normalize [file join $here .. ..]]         ;# repo root

set device "5CSEBA6U23I7"
foreach {opt val} $quartus(args) {
    switch -- $opt {
        -device { set device $val }
        default { puts "unknown option $opt"; exit 1 }
    }
}

file mkdir build
cd build

project_new ingrid_smoke -overwrite
set_global_assignment -name FAMILY "Cyclone V"
set_global_assignment -name DEVICE $device
set_global_assignment -name TOP_LEVEL_ENTITY de10_nano_blinky
set_global_assignment -name PROJECT_OUTPUT_DIRECTORY output_files

# RTL sources and constraints (relative to the build dir = quartus/build)
set_global_assignment -name SYSTEMVERILOG_FILE ../../rtl/smoke_blinky.sv
set_global_assignment -name SYSTEMVERILOG_FILE ../../rtl/de10_nano_blinky.sv

# Constraints ported from the old ingrid-new project
set_global_assignment -name SDC_FILE ../de10_nano.sdc

# Pin assignments: source the ported pins file at creation time so the
# assignments are recorded into the .qsf.
source [file join $root quartus de10_nano_pins.tcl]

set_global_assignment -name MIN_CORE_JUNCTION_TEMP 0
set_global_assignment -name MAX_CORE_JUNCTION_TEMP 85

project_close
puts "Created project build/ingrid_smoke ($device)"
