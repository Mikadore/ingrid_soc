# Platform Designer component metadata for the Spade core shell.
# The top-level module wraps the Swim-generated `ingrid_spade_core` and
# `ingrid_cache_l1_v0` (`build/spade.sv`) with hardware-bounded DDR routing
# (`avm_ddr` -> `hps_0.f2h_sdram0_data`), low-bus peripheral routing (`avm`),
# Cyclone V multi-bank DDR ordering barriers, `ingrid_cache_ctrl` maintenance
# arbitration, and repeatable warm core restart.

package require -exact qsys 13.0

set_module_property NAME             ingrid_spade_core
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Spade Core Shell"
set_module_property DESCRIPTION      "Sequential RV64IM Spade core with unified L1 cache and hardware-bounded DDR master"
set_module_property GROUP            "Ingrid"
set_module_property AUTHOR           "Ingrid"
set_module_property INTERNAL         false
set_module_property INSTANTIATE_IN_SYSTEM_MODULE true
set_module_property EDITABLE         false
set_module_property ANALYZE_HDL      false
set_module_property ELABORATION_CALLBACK elaborate

proc spade_synth {entity_name} {
    set d [get_module_property MODULE_DIRECTORY]
    set spade ""
    foreach cand [list \
        [file join $d spade.quartus.sv] \
        [file join $d ../../../spade.quartus.sv] \
        [file join $d ../../../../build/spade.quartus.sv]] {
        if {[file exists $cand]} {
            set spade $cand
            break
        }
    }
    if {$spade eq ""} {
        send_message error "ingrid_spade_core: build/spade.sv not found; run Swim first"
        return
    }
    add_fileset_file ingrid_bringup_map_pkg.sv SYSTEM_VERILOG PATH ingrid_bringup_map_pkg.sv
    add_fileset_file ingrid_cache_ctrl_map_pkg.sv SYSTEM_VERILOG PATH ingrid_cache_ctrl_map_pkg.sv
    add_fileset_file spade.sv SYSTEM_VERILOG PATH $spade
    add_fileset_file ingrid_spade_core_wrapper.sv SYSTEM_VERILOG PATH ingrid_spade_core_wrapper.sv
}

add_fileset QUARTUS_SYNTH QUARTUS_SYNTH spade_synth
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_spade_core_wrapper
add_fileset SIM_VERILOG SIM_VERILOG spade_synth
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_spade_core_wrapper

proc elaborate {} {
    add_interface clk clock end
    set_interface_property clk ENABLED true
    add_interface_port clk clk clk Input 1

    add_interface reset reset sink
    set_interface_property reset associatedClock clk
    set_interface_property reset synchronousEdges DEASSERT
    set_interface_property reset ENABLED true
    add_interface_port reset rst reset Input 1

    # Low-bus 64-bit Avalon-MM master (`mm_interconnect_0`: BRAM + core peripherals).
    add_interface avm avalon start
    set_interface_property avm addressUnits SYMBOLS
    set_interface_property avm associatedClock clk
    set_interface_property avm associatedReset reset
    set_interface_property avm bitsPerSymbol 8
    set_interface_property avm burstOnBurstBoundariesOnly false
    set_interface_property avm doStreamReads false
    set_interface_property avm doStreamWrites false
    set_interface_property avm linewrapBursts false
    set_interface_property avm readLatency 0
    set_interface_property avm readWaitTime 1
    set_interface_property avm writeWaitTime 0
    set_interface_property avm maximumPendingReadTransactions 1
    set_interface_property avm maximumPendingWriteTransactions 0
    set_interface_property avm ENABLED true
    add_interface_port avm avm_address address Output 32
    add_interface_port avm avm_read read Output 1
    add_interface_port avm avm_write write Output 1
    add_interface_port avm avm_writedata writedata Output 64
    add_interface_port avm avm_byteenable byteenable Output 8
    add_interface_port avm avm_waitrequest waitrequest Input 1
    add_interface_port avm avm_readdata readdata Input 64
    add_interface_port avm avm_readdatavalid readdatavalid Input 1

    # Direct 256-bit Avalon-MM DDR master (`hps_0.f2h_sdram0_data`, WORDS addressing).
    add_interface avm_ddr avalon start
    set_interface_property avm_ddr addressUnits WORDS
    set_interface_property avm_ddr associatedClock clk
    set_interface_property avm_ddr associatedReset reset
    set_interface_property avm_ddr bitsPerSymbol 8
    set_interface_property avm_ddr burstOnBurstBoundariesOnly false
    set_interface_property avm_ddr burstcountUnits WORDS
    set_interface_property avm_ddr doStreamReads false
    set_interface_property avm_ddr doStreamWrites false
    set_interface_property avm_ddr linewrapBursts false
    set_interface_property avm_ddr readLatency 0
    set_interface_property avm_ddr readWaitTime 0
    set_interface_property avm_ddr writeWaitTime 0
    set_interface_property avm_ddr maximumPendingReadTransactions 1
    set_interface_property avm_ddr maximumPendingWriteTransactions 0
    set_interface_property avm_ddr ENABLED true
    add_interface_port avm_ddr avm_ddr_address address Output 27
    add_interface_port avm_ddr avm_ddr_burstcount burstcount Output 8
    add_interface_port avm_ddr avm_ddr_read read Output 1
    add_interface_port avm_ddr avm_ddr_write write Output 1
    add_interface_port avm_ddr avm_ddr_writedata writedata Output 256
    add_interface_port avm_ddr avm_ddr_byteenable byteenable Output 32
    add_interface_port avm_ddr avm_ddr_waitrequest waitrequest Input 1
    add_interface_port avm_ddr avm_ddr_readdata readdata Input 256
    add_interface_port avm_ddr avm_ddr_readdatavalid readdatavalid Input 1

    # Halt-on-fault and restart handshake status to ingrid_bringup (4-bit drain_stage_gray).
    add_interface status conduit end
    set_interface_property status ENABLED true
    add_interface_port status halt halt Output 1
    add_interface_port status halt_reason halt_reason Output 3
    add_interface_port status halt_pc halt_pc Output 64
    add_interface_port status core_released core_released Output 1
    add_interface_port status drain_ack drain_ack Output 1
    add_interface_port status reset_ack reset_ack Output 1
    add_interface_port status drain_stage_gray drain_stage_gray Output 4

    # Release and warm-restart control from ingrid_bringup (async clk_0 -> core_pll).
    add_interface control conduit end
    set_interface_property control ENABLED true
    add_interface_port control core_release core_release Input 1
    add_interface_port control restart_req restart_req Input 1
    add_interface_port control reset_phase_go reset_phase_go Input 1

    # Synchronous core-domain soft-reset conduits (point-to-point for QSys).
    add_interface uart_soft_reset conduit end
    set_interface_property uart_soft_reset associatedClock clk
    set_interface_property uart_soft_reset associatedReset reset
    set_interface_property uart_soft_reset ENABLED true
    add_interface_port uart_soft_reset uart_soft_rst soft_reset Output 1

    add_interface clint_soft_reset conduit end
    set_interface_property clint_soft_reset associatedClock clk
    set_interface_property clint_soft_reset associatedReset reset
    set_interface_property clint_soft_reset ENABLED true
    add_interface_port clint_soft_reset clint_soft_rst soft_reset Output 1

    add_interface cache_ctrl_soft_reset conduit end
    set_interface_property cache_ctrl_soft_reset associatedClock clk
    set_interface_property cache_ctrl_soft_reset associatedReset reset
    set_interface_property cache_ctrl_soft_reset ENABLED true
    add_interface_port cache_ctrl_soft_reset cache_ctrl_soft_rst soft_reset Output 1

    add_interface plic_soft_reset conduit end
    set_interface_property plic_soft_reset associatedClock clk
    set_interface_property plic_soft_reset associatedReset reset
    set_interface_property plic_soft_reset ENABLED true
    add_interface_port plic_soft_reset plic_soft_rst soft_reset Output 1

    add_interface hdmi_soft_reset conduit end
    set_interface_property hdmi_soft_reset associatedClock clk
    set_interface_property hdmi_soft_reset associatedReset reset
    set_interface_property hdmi_soft_reset ENABLED true
    add_interface_port hdmi_soft_reset hdmi_soft_rst soft_reset Output 1

    # Maintenance & diagnostic conduit to/from ingrid_cache_ctrl (core clock).
    add_interface cache_maint conduit end
    set_interface_property cache_maint associatedClock clk
    set_interface_property cache_maint associatedReset reset
    set_interface_property cache_maint ENABLED true
    add_interface_port cache_maint maint_drain_req maint_drain_req Input 1
    add_interface_port cache_maint maint_drain_force maint_drain_force Input 1
    add_interface_port cache_maint maint_inval_req maint_inval_req Input 1
    add_interface_port cache_maint maint_ack maint_ack Output 1
    add_interface_port cache_maint maint_busy maint_busy Output 1
    add_interface_port cache_maint maint_err_timeout maint_err_timeout Output 1
    add_interface_port cache_maint ddr_dirty ddr_dirty Output 1
    add_interface_port cache_maint dirty_bank_mask dirty_bank_mask Output 8
    add_interface_port cache_maint err_protocol_pulse err_protocol_pulse Output 1
    add_interface_port cache_maint err_unmapped_pulse err_unmapped_pulse Output 1

    # External interrupts from ingrid_plic (Context 0 M-mode, Context 1 S-mode).
    add_interface irq_m_external conduit end
    set_interface_property irq_m_external associatedClock clk
    set_interface_property irq_m_external associatedReset reset
    set_interface_property irq_m_external ENABLED true
    add_interface_port irq_m_external irq_m_external irq_m_external Input 1

    add_interface irq_s_external conduit end
    set_interface_property irq_s_external associatedClock clk
    set_interface_property irq_s_external associatedReset reset
    set_interface_property irq_s_external ENABLED true
    add_interface_port irq_s_external irq_s_external irq_s_external Input 1

    # Machine software (msip) and timer (mtime >= mtimecmp) interrupts from ingrid_clint.
    add_interface irq_software conduit end
    set_interface_property irq_software associatedClock clk
    set_interface_property irq_software associatedReset reset
    set_interface_property irq_software ENABLED true
    add_interface_port irq_software irq_software irq_software Input 1

    add_interface irq_timer conduit end
    set_interface_property irq_timer associatedClock clk
    set_interface_property irq_timer associatedReset reset
    set_interface_property irq_timer ENABLED true
    add_interface_port irq_timer irq_timer irq_timer Input 1

    # Live 64-bit CLINT mtime counter (same core clock domain) for Zicntr `time` CSR.
    add_interface mtime_value conduit end
    set_interface_property mtime_value associatedClock clk
    set_interface_property mtime_value associatedReset reset
    set_interface_property mtime_value ENABLED true
    add_interface_port mtime_value mtime_value mtime_value Input 64

    add_interface debug conduit end
    set_interface_property debug associatedClock clk
    set_interface_property debug associatedReset reset
    set_interface_property debug ENABLED true
    add_interface_port debug dbg_addr dbg_addr Input 5
    add_interface_port debug dbg_value dbg_value Output 64
}
