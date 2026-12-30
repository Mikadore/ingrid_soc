# Platform Designer component metadata for the dual-clock Ingrid DDR / cache
# control and status register block (`ingrid_cache_ctrl.sv`).
#
# Two Avalon-MM slave views bridged cleanly inside the component:
#   s0 -- core view (40 MHz `core_pll`): 64-bit data, SYMBOLS addressing,
#         256 B span (core base `0x0002_0300`), readLatency = 0,
#         `readdatavalid`, `waitrequest`.
#   s1 -- HPS view (50 MHz `clk_0`): 32-bit data, SYMBOLS addressing,
#         256 B span (LW offset `0x0000_9000` / HPS phys `0xFF20_9000`),
#         readLatency = 1, no `waitrequest`, no `readdatavalid`. Keeping `s1`
#         on `clk_0` preserves `mm_bridge_0` as single-clock with zero QSys
#         clock crossers on the HPS lightweight bridge.
#
# Register offsets and constants are imported from the generated package
# `ingrid_cache_ctrl_map_pkg.sv` (rendered by pybuild.mapgen from build.py),
# staged next to this component before `qsys-generate` runs.

package require -exact qsys 13.0

set_module_property NAME             ingrid_cache_ctrl
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Cache & DDR Control Registers"
set_module_property DESCRIPTION      "Dual-clock DDR/cache capabilities, maintenance commands, and diagnostic status"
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
    # Core clock and reset (`core_pll.outclk0`, 40 MHz).
    add_interface clk_core clock end
    set_interface_property clk_core ENABLED true
    add_interface_port clk_core clk_core clk Input 1

    add_interface reset_core reset sink
    set_interface_property reset_core associatedClock clk_core
    set_interface_property reset_core synchronousEdges DEASSERT
    set_interface_property reset_core ENABLED true
    add_interface_port reset_core reset_core reset Input 1

    # HPS clock and reset (`clk_0`, 50 MHz).
    add_interface clk_hps clock end
    set_interface_property clk_hps ENABLED true
    add_interface_port clk_hps clk_hps clk Input 1

    add_interface reset_hps reset sink
    set_interface_property reset_hps associatedClock clk_hps
    set_interface_property reset_hps synchronousEdges DEASSERT
    set_interface_property reset_hps ENABLED true
    add_interface_port reset_hps reset_hps reset Input 1

    # Core-side 64-bit byte-addressed Avalon-MM slave (256-byte span, lat-0).
    add_interface s0 avalon end
    set_interface_property s0 addressUnits SYMBOLS
    set_interface_property s0 associatedClock clk_core
    set_interface_property s0 associatedReset reset_core
    set_interface_property s0 bitsPerSymbol 8
    set_interface_property s0 burstOnBurstBoundariesOnly false
    set_interface_property s0 explicitAddressSpan 256
    set_interface_property s0 readLatency 0
    set_interface_property s0 readWaitTime 0
    set_interface_property s0 writeWaitTime 0
    set_interface_property s0 maximumPendingReadTransactions 1
    set_interface_property s0 maximumPendingWriteTransactions 0
    set_interface_property s0 ENABLED true
    add_interface_port s0 s0_address address Input 8
    add_interface_port s0 s0_read read Input 1
    add_interface_port s0 s0_write write Input 1
    add_interface_port s0 s0_writedata writedata Input 64
    add_interface_port s0 s0_byteenable byteenable Input 8
    add_interface_port s0 s0_readdata readdata Output 64
    add_interface_port s0 s0_waitrequest waitrequest Output 1
    add_interface_port s0 s0_readdatavalid readdatavalid Output 1

    # HPS-side 32-bit byte-addressed Avalon-MM slave (256-byte span, lat-1).
    add_interface s1 avalon end
    set_interface_property s1 addressUnits SYMBOLS
    set_interface_property s1 associatedClock clk_hps
    set_interface_property s1 associatedReset reset_hps
    set_interface_property s1 bitsPerSymbol 8
    set_interface_property s1 burstOnBurstBoundariesOnly false
    set_interface_property s1 explicitAddressSpan 256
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

    # Synchronous active-high warm-restart clear from core wrapper (`clk_core`).
    add_interface soft_reset conduit end
    set_interface_property soft_reset associatedClock clk_core
    set_interface_property soft_reset associatedReset reset_core
    set_interface_property soft_reset ENABLED true
    add_interface_port soft_reset soft_reset soft_reset Input 1

    # Maintenance & diagnostic conduit to/from ingrid_spade_core_wrapper (`clk_core`).
    add_interface maint conduit end
    set_interface_property maint associatedClock clk_core
    set_interface_property maint associatedReset reset_core
    set_interface_property maint ENABLED true
    add_interface_port maint maint_drain_req maint_drain_req Output 1
    add_interface_port maint maint_drain_force maint_drain_force Output 1
    add_interface_port maint maint_inval_req maint_inval_req Output 1
    add_interface_port maint maint_ack maint_ack Input 1
    add_interface_port maint maint_busy maint_busy Input 1
    add_interface_port maint maint_err_timeout maint_err_timeout Input 1
    add_interface_port maint ddr_dirty ddr_dirty Input 1
    add_interface_port maint dirty_bank_mask dirty_bank_mask Input 8
    add_interface_port maint err_protocol_pulse err_protocol_pulse Input 1
    add_interface_port maint err_unmapped_pulse err_unmapped_pulse Input 1
}

add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_cache_ctrl
add_fileset_file ingrid_cache_ctrl_map_pkg.sv SYSTEM_VERILOG PATH ingrid_cache_ctrl_map_pkg.sv
add_fileset_file ingrid_cache_ctrl.sv SYSTEM_VERILOG PATH ingrid_cache_ctrl.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_cache_ctrl
add_fileset_file ingrid_cache_ctrl_map_pkg.sv SYSTEM_VERILOG PATH ingrid_cache_ctrl_map_pkg.sv
add_fileset_file ingrid_cache_ctrl.sv SYSTEM_VERILOG PATH ingrid_cache_ctrl.sv
