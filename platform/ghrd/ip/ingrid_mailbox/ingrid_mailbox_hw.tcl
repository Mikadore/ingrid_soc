# Platform Designer component metadata for the HPS <-> RISC-V core doorbell
# mailbox (docs/19-hps-boot-handoff.md).
#
# Two Avalon-MM slave views over one 50 MHz register file:
#   s0 -- core view:   64-bit data, WORDS addressing, 32 words (256 B span)
#   s1 -- HPS view:    32-bit data, SYMBOLS addressing, 256 B span
# The level `irq` output is the sticky PENDING flag exposed as an Avalon
# interrupt sender in the 50 MHz clk_0 domain. Platform Designer's interrupt
# clock crosser is the single CDC owner into the 40 MHz core clock domain
# (the core wrapper does not add another synchronizer).
#
# The register offsets are imported by the RTL from the generated package
# `ingrid_mbox_map_pkg.sv` (rendered by pybuild.mapgen from build.py), which
# the build stages next to this component before qsys-generate runs.

package require -exact qsys 13.0

set_module_property NAME             ingrid_mailbox
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid HPS Boot Mailbox"
set_module_property DESCRIPTION      "Shadow-latching doorbell mailbox with sticky pending IRQ"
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

    # Core-side 64-bit view.
    add_interface s0 avalon end
    set_interface_property s0 addressUnits WORDS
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
    add_interface_port s0 s0_address address Input 5
    add_interface_port s0 s0_read read Input 1
    add_interface_port s0 s0_write write Input 1
    add_interface_port s0 s0_writedata writedata Input 64
    add_interface_port s0 s0_byteenable byteenable Input 8
    add_interface_port s0 s0_readdata readdata Output 64

    # HPS-side 32-bit view (byte-addressed).
    add_interface s1 avalon end
    set_interface_property s1 addressUnits SYMBOLS
    set_interface_property s1 associatedClock clk
    set_interface_property s1 associatedReset reset
    set_interface_property s1 bitsPerSymbol 8
    set_interface_property s1 burstOnBurstBoundariesOnly false
    set_interface_property s1 readLatency 1
    set_interface_property s1 readWaitTime 0
    set_interface_property s1 writeWaitTime 0
    set_interface_property s1 maximumPendingReadTransactions 0
    set_interface_property s1 maximumPendingWriteTransactions 0
    set_interface_property s1 ENABLED true
    add_interface_port s1 s1_address address Input 8
    add_interface_port s1 s1_read read Input 1
    add_interface_port s1 s1_write write Input 1
    add_interface_port s1 s1_writedata writedata Input 32
    add_interface_port s1 s1_byteenable byteenable Input 4
    add_interface_port s1 s1_readdata readdata Output 32

    # Active-high level interrupt sender (sticky PENDING) in the clk_0 domain.
    add_interface irq interrupt end
    set_interface_property irq associatedClock clk
    set_interface_property irq associatedReset reset
    set_interface_property irq ENABLED true
    add_interface_port irq irq irq Output 1

    # Active-high level interrupt sender (HPS_NOTIFY) to HPS f2h_irq0.
    add_interface irq_hps interrupt end
    set_interface_property irq_hps associatedClock clk
    set_interface_property irq_hps associatedReset reset
    set_interface_property irq_hps ENABLED true
    add_interface_port irq_hps irq_hps irq Output 1

    # Synchronous active-high warm-restart clear from ingrid_bringup (clk_0).
    add_interface soft_reset conduit end
    set_interface_property soft_reset associatedClock clk
    set_interface_property soft_reset associatedReset reset
    set_interface_property soft_reset ENABLED true
    add_interface_port soft_reset soft_reset soft_reset Input 1
}

# Filesets are declared at module scope (Platform Designer rejects
# add_fileset during the elaboration callback).
add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_mailbox
add_fileset_file ingrid_mbox_map_pkg.sv SYSTEM_VERILOG PATH ingrid_mbox_map_pkg.sv
add_fileset_file ingrid_mailbox.sv SYSTEM_VERILOG PATH ingrid_mailbox.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_mailbox
add_fileset_file ingrid_mbox_map_pkg.sv SYSTEM_VERILOG PATH ingrid_mbox_map_pkg.sv
add_fileset_file ingrid_mailbox.sv SYSTEM_VERILOG PATH ingrid_mailbox.sv
