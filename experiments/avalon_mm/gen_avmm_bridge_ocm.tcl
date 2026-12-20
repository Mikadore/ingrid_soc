# Reproducible generation script for the Avalon-MM verification spike.
# Creates a Platform Designer system: clock_source + mm_bridge + onchip_memory2.
# Exports the bridge slave as `s0` (full Avalon-MM: read/write/waitrequest/
# readdatavalid/byteenable/burstcount) — the interface cocotbext-avalon drives.
#
# This file is the checked-in declaration; every generated artifact (the .qsys
# and the generated simulation HDL) lands under build/avalon_mm/gen/ and is
# git-ignored. Run from the repo root with Quartus on PATH:
#
#   mkdir -p build/avalon_mm/gen
#   qsys-script --script=experiments/avalon_mm/gen_avmm_bridge_ocm.tcl
#   qsys-generate build/avalon_mm/gen/avmm_bridge_ocm.qsys \
#     --simulation=VERILOG --output-directory=build/avalon_mm/gen/avmm_bridge_ocm
package require -exact qsys 25.1
create_system {avmm_bridge_ocm}
set_project_property DEVICE_FAMILY {Cyclone V}
set_project_property DEVICE {5CSEBA6U23I7}

add_instance ocm altera_avalon_onchip_memory2
set_instance_parameter_value ocm allowInSystemMemoryContentEditor {0}
set_instance_parameter_value ocm blockType {AUTO}
set_instance_parameter_value ocm dataWidth {32}
set_instance_parameter_value ocm dualPort {0}
set_instance_parameter_value ocm initMemContent {1}
set_instance_parameter_value ocm initializationFileName {onchip_mem.hex}
set_instance_parameter_value ocm instanceID {NONE}
set_instance_parameter_value ocm memorySize {1024.0}
set_instance_parameter_value ocm readDuringWriteMode {DONT_CARE}
set_instance_parameter_value ocm simAllowMRAMContentsFile {0}
set_instance_parameter_value ocm simMemInitOnlyFilename {0}
set_instance_parameter_value ocm singleClockOperation {0}
set_instance_parameter_value ocm slave1Latency {1}
set_instance_parameter_value ocm slave2Latency {1}
set_instance_parameter_value ocm useNonDefaultInitFile {0}
set_instance_parameter_value ocm useShallowMemBlocks {0}
set_instance_parameter_value ocm writable {1}
set_instance_parameter_value ocm ecc_enabled {0}
set_instance_parameter_value ocm resetrequest_enabled {0}

add_instance bridge altera_avalon_mm_bridge
set_instance_parameter_value bridge DATA_WIDTH {32}
set_instance_parameter_value bridge SYMBOL_WIDTH {8}
set_instance_parameter_value bridge ADDRESS_WIDTH {10}
set_instance_parameter_value bridge USE_AUTO_ADDRESS_WIDTH {1}
set_instance_parameter_value bridge ADDRESS_UNITS {SYMBOLS}
set_instance_parameter_value bridge MAX_BURST_SIZE {1}
set_instance_parameter_value bridge MAX_PENDING_RESPONSES {4}
set_instance_parameter_value bridge LINEWRAPBURSTS {0}
set_instance_parameter_value bridge PIPELINE_COMMAND {1}
set_instance_parameter_value bridge PIPELINE_RESPONSE {1}
set_instance_parameter_value bridge USE_RESPONSE {0}

add_connection bridge.m0 ocm.s1
set_connection_parameter_value bridge.m0/ocm.s1 arbitrationPriority {1}
set_connection_parameter_value bridge.m0/ocm.s1 baseAddress {0x0000}
set_connection_parameter_value bridge.m0/ocm.s1 defaultConnection {0}

add_instance clk_0 clock_source
set_instance_parameter_value clk_0 clockFrequency {50000000.0}
set_instance_parameter_value clk_0 clockFrequencyKnown {true}
set_instance_parameter_value clk_0 inputClockFrequency {0}
set_instance_parameter_value clk_0 resetSynchronousEdges {NONE}

add_connection clk_0.clk bridge.clk
add_connection clk_0.clk_reset bridge.reset
add_connection clk_0.clk ocm.clk1
add_connection clk_0.clk_reset ocm.reset1

add_interface clk clock sink
set_interface_property clk EXPORT_OF {clk_0.clk_in}
add_interface reset reset sink
set_interface_property reset EXPORT_OF {clk_0.clk_in_reset}
add_interface s0 avalon slave
set_interface_property s0 EXPORT_OF {bridge.s0}

save_system {build/avalon_mm/gen/avmm_bridge_ocm.qsys}
