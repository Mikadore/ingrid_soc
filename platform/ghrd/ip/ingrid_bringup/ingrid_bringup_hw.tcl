# Platform Designer component metadata for the minimal HPS core bring-up
# register block.  It runs on the 50 MHz HPS-facing clk_0 domain and
# synchronizes the stable status snapshot from the 40 MHz core wrapper.

package require -exact qsys 13.0

set_module_property NAME             ingrid_bringup
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Core Bring-up Registers"
set_module_property DESCRIPTION      "Sticky core release and synchronized halt status for the Spade core"
set_module_property GROUP            "Ingrid"
set_module_property AUTHOR           "Ingrid"
set_module_property INTERNAL         false
set_module_property INSTANTIATE_IN_SYSTEM_MODULE true
set_module_property EDITABLE         false
set_module_property ANALYZE_HDL      false
set_module_property VALIDATION_CALLBACK validate
set_module_property ELABORATION_CALLBACK elaborate

proc validate {} {}

proc elaborate {} {
    add_interface clk clock end
    set_interface_property clk ENABLED true
    add_interface_port clk clk clk Input 1

    add_interface reset reset sink
    set_interface_property reset associatedClock clk
    set_interface_property reset synchronousEdges DEASSERT
    set_interface_property reset ENABLED true
    add_interface_port reset reset reset Input 1

    add_interface s0 avalon end
    set_interface_property s0 addressUnits SYMBOLS
    set_interface_property s0 associatedClock clk
    set_interface_property s0 associatedReset reset
    set_interface_property s0 bitsPerSymbol 8
    set_interface_property s0 burstOnBurstBoundariesOnly false
    set_interface_property s0 readLatency 1
    set_interface_property s0 readWaitTime 0
    set_interface_property s0 writeWaitTime 0
    set_interface_property s0 maximumPendingReadTransactions 0
    set_interface_property s0 maximumPendingWriteTransactions 0
    set_interface_property s0 ENABLED true
    add_interface_port s0 s0_address address Input 6
    add_interface_port s0 s0_read read Input 1
    add_interface_port s0 s0_write write Input 1
    add_interface_port s0 s0_writedata writedata Input 32
    add_interface_port s0 s0_byteenable byteenable Input 4
    add_interface_port s0 s0_readdata readdata Output 32

    # Status conduit from the core wrapper (same port names).
    add_interface status conduit end
    set_interface_property status ENABLED true
    add_interface_port status halt halt Input 1
    add_interface_port status halt_reason halt_reason Input 3
    add_interface_port status halt_pc halt_pc Input 64
    add_interface_port status core_released core_released Input 1
    add_interface_port status drain_ack drain_ack Input 1
    add_interface_port status reset_ack reset_ack Input 1
    add_interface_port status drain_stage_gray drain_stage_gray Input 4

    # Release and warm-restart control output to the core wrapper.
    add_interface control conduit end
    set_interface_property control ENABLED true
    add_interface_port control core_release core_release Output 1
    add_interface_port control restart_req restart_req Output 1
    add_interface_port control reset_phase_go reset_phase_go Output 1

    # Synchronous active-high warm-restart clear to ingrid_mailbox (clk_0).
    add_interface mbox_soft_reset conduit end
    set_interface_property mbox_soft_reset associatedClock clk
    set_interface_property mbox_soft_reset associatedReset reset
    set_interface_property mbox_soft_reset ENABLED true
    add_interface_port mbox_soft_reset mbox_soft_rst soft_reset Output 1
}

add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_bringup
add_fileset_file ingrid_bringup_map_pkg.sv SYSTEM_VERILOG PATH ingrid_bringup_map_pkg.sv
add_fileset_file ingrid_bringup.sv SYSTEM_VERILOG PATH ingrid_bringup.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_bringup
add_fileset_file ingrid_bringup_map_pkg.sv SYSTEM_VERILOG PATH ingrid_bringup_map_pkg.sv
add_fileset_file ingrid_bringup.sv SYSTEM_VERILOG PATH ingrid_bringup.sv
