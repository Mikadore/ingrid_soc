# Platform Designer component metadata for the Avalon-MM CLINT
# (src/clint.spade; contract docs/29-clint-mtime-msip.md).
#
# One 40 MHz core-clock slave view (64-bit data, byte-addressed, 256-byte
# span: MSIP=0x00, MTIME=0x08, MTIMECMP=0x10) and two synchronous level
# interrupt conduits (irq_software, irq_timer) in the 40 MHz core domain.

package require -exact qsys 13.0

set_module_property NAME             ingrid_clint
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Avalon-MM CLINT (mtime/msip)"
set_module_property DESCRIPTION      "64-bit Avalon-MM CLINT with mtime, mtimecmp, and msip software interrupt"
set_module_property GROUP            "Ingrid"
set_module_property AUTHOR           "Ingrid"
set_module_property INTERNAL         false
set_module_property INSTANTIATE_IN_SYSTEM_MODULE true
set_module_property EDITABLE         false
set_module_property ANALYZE_HDL      false
set_module_property ELABORATION_CALLBACK elaborate

proc elaborate {} {
    add_interface clk clock end
    set_interface_property clk ENABLED true
    add_interface_port clk clk clk Input 1

    add_interface reset reset sink
    set_interface_property reset associatedClock clk
    set_interface_property reset synchronousEdges DEASSERT
    set_interface_property reset ENABLED true
    add_interface_port reset reset reset Input 1

    # Core-side 64-bit byte-addressed Avalon-MM slave (256-byte span).
    add_interface s0 avalon end
    set_interface_property s0 addressUnits SYMBOLS
    set_interface_property s0 associatedClock clk
    set_interface_property s0 associatedReset reset
    set_interface_property s0 bitsPerSymbol 8
    set_interface_property s0 burstOnBurstBoundariesOnly false
    set_interface_property s0 explicitAddressSpan 256
    set_interface_property s0 readLatency 0
    set_interface_property s0 readWaitTime 0
    set_interface_property s0 writeWaitTime 0
    set_interface_property s0 maximumPendingReadTransactions 1
    set_interface_property s0 maximumPendingWriteTransactions 0
    set_interface_property s0 ENABLED true
    add_interface_port s0 s_address address Input 8
    add_interface_port s0 s_read read Input 1
    add_interface_port s0 s_write write Input 1
    add_interface_port s0 s_writedata writedata Input 64
    add_interface_port s0 s_byteenable byteenable Input 8
    add_interface_port s0 s_readdata readdata Output 64
    add_interface_port s0 s_waitrequest waitrequest Output 1
    add_interface_port s0 s_readdatavalid readdatavalid Output 1

    # Active-high synchronous level interrupts in the 40 MHz core domain.
    add_interface irq_software conduit end
    set_interface_property irq_software associatedClock clk
    set_interface_property irq_software associatedReset reset
    set_interface_property irq_software ENABLED true
    add_interface_port irq_software irq_software irq_software Output 1

    add_interface irq_timer conduit end
    set_interface_property irq_timer associatedClock clk
    set_interface_property irq_timer associatedReset reset
    set_interface_property irq_timer ENABLED true
    add_interface_port irq_timer irq_timer irq_timer Output 1

    # Live 64-bit mtime counter exported to ingrid_spade_core (Zicntr `time` CSR).
    add_interface mtime_value conduit end
    set_interface_property mtime_value associatedClock clk
    set_interface_property mtime_value associatedReset reset
    set_interface_property mtime_value ENABLED true
    add_interface_port mtime_value mtime_value mtime_value Output 64

    # Synchronous active-high warm-restart clear from core wrapper (core clock).
    add_interface soft_reset conduit end
    set_interface_property soft_reset associatedClock clk
    set_interface_property soft_reset associatedReset reset
    set_interface_property soft_reset ENABLED true
    add_interface_port soft_reset soft_reset soft_reset Input 1
}

add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_clint_wrapper
add_fileset_file ingrid_clint_map_pkg.sv SYSTEM_VERILOG PATH ingrid_clint_map_pkg.sv
add_fileset_file ingrid_clint_wrapper.sv SYSTEM_VERILOG PATH ingrid_clint_wrapper.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_clint_wrapper
add_fileset_file ingrid_clint_map_pkg.sv SYSTEM_VERILOG PATH ingrid_clint_map_pkg.sv
add_fileset_file ingrid_clint_wrapper.sv SYSTEM_VERILOG PATH ingrid_clint_wrapper.sv
