# Platform Designer component metadata for the Avalon-MM UART
# (src/uart.spade; contract docs/23-uart.md).
#
# One 40 MHz core-clock slave view (64-bit data, byte-addressed, 256-byte
# span, lane-0 registers), a serial conduit (tx/rx), and an Avalon interrupt
# sender.  The UART RTL entity `ingrid_uart` is emitted by Swim into the
# shared generated Spade HDL; the wrapper in this component adapts the reset
# and interrupt port naming for Platform Designer.

package require -exact qsys 13.0

set_module_property NAME             ingrid_uart
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Avalon-MM UART"
set_module_property DESCRIPTION      "64-bit Avalon-MM UART with TX/RX FIFOs, fixed 8N1 baud, and level IRQ"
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

    # Serial pins exported to the fabric top level.
    add_interface serial conduit end
    set_interface_property serial ENABLED true
    add_interface_port serial tx tx Output 1
    add_interface_port serial rx rx Input 1

    # Active-high level interrupt sender in the 40 MHz core clock domain.
    add_interface irq_sender interrupt end
    set_interface_property irq_sender associatedClock clk
    set_interface_property irq_sender associatedReset reset
    set_interface_property irq_sender ENABLED true
    add_interface_port irq_sender irq irq Output 1

    # Synchronous active-high warm-restart clear from core wrapper (core clock).
    add_interface soft_reset conduit end
    set_interface_property soft_reset associatedClock clk
    set_interface_property soft_reset associatedReset reset
    set_interface_property soft_reset ENABLED true
    add_interface_port soft_reset soft_reset soft_reset Input 1
}

# Filesets are declared at module scope (Platform Designer rejects
# add_fileset during the elaboration callback).  The generated `ingrid_uart`
# entity itself comes from the shared Swim Spade HDL compiled in the same
# Platform Designer system; this component supplies the wrapper and the
# generated register-map package.
add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_uart_wrapper
add_fileset_file ingrid_uart_map_pkg.sv SYSTEM_VERILOG PATH ingrid_uart_map_pkg.sv
add_fileset_file ingrid_uart_wrapper.sv SYSTEM_VERILOG PATH ingrid_uart_wrapper.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_uart_wrapper
add_fileset_file ingrid_uart_map_pkg.sv SYSTEM_VERILOG PATH ingrid_uart_map_pkg.sv
add_fileset_file ingrid_uart_wrapper.sv SYSTEM_VERILOG PATH ingrid_uart_wrapper.sv
