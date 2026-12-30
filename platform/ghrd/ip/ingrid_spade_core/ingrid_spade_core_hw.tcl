# Platform Designer component metadata for the Spade core MVP.
# The top-level module is a wrapper around the Swim-generated
# ingrid_spade_core (build/spade.sv); the wrapper exposes the Avalon-MM
# master, clock, active-high reset, and the external-device interrupt
# receiver vector (reduced to the core's single irq_external level).

package require -exact qsys 13.0

set_module_property NAME             ingrid_spade_core
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Spade Core Shell"
set_module_property DESCRIPTION      "Sequential Spade core MVP with Avalon-MM host"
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

    # Halt-on-fault and restart handshake status to ingrid_bringup.
    add_interface status conduit end
    set_interface_property status ENABLED true
    add_interface_port status halt halt Output 1
    add_interface_port status halt_reason halt_reason Output 3
    add_interface_port status halt_pc halt_pc Output 64
    add_interface_port status core_released core_released Output 1
    add_interface_port status drain_ack drain_ack Output 1
    add_interface_port status reset_ack reset_ack Output 1
    add_interface_port status drain_stage_gray drain_stage_gray Output 3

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

    # External-device interrupt receiver vector in the 40 MHz core clock
    # domain. Platform Designer connects the mailbox doorbell (through the
    # 50 -> 40 MHz IRQ clock crosser, the single CDC owner) and the UART
    # (already in the 40 MHz core clock domain) as separate sources; the
    # wrapper reduces this vector to the scalar core irq_external input.
    # Firmware identifies the source from the mailbox PENDING and UART
    # IRQ_PENDING/STATUS registers (docs/19 sections 4.4 and 11; docs/23).
    add_interface irq_external interrupt start
    set_interface_property irq_external associatedClock clk
    set_interface_property irq_external associatedReset reset
    set_interface_property irq_external irqScheme INDIVIDUAL_REQUESTS
    set_interface_property irq_external ENABLED true
    add_interface_port irq_external irq_external irq Input 2

    # Machine software (msip) and timer (mtime >= mtimecmp) interrupts arrive
    # synchronously from ingrid_clint in the 40 MHz core clock domain.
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

    add_interface debug conduit end
    set_interface_property debug associatedClock clk
    set_interface_property debug associatedReset reset
    set_interface_property debug ENABLED true
    add_interface_port debug dbg_addr dbg_addr Input 5
    add_interface_port debug dbg_value dbg_value Output 64
}
