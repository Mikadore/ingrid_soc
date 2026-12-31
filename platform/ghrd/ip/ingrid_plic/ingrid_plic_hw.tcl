# Platform Designer component metadata for the Avalon-MM RISC-V / SiFive PLIC
# (src/plic.spade; standard `sifive,plic-1.0.0` / `riscv,plic0`).
#
# One core-clock slave view (64-bit data, byte-addressed, 4 MiB NAPOT span at
# 0x0C00_0000 with 22-bit local byte address and dual 32-bit lane decode),
# a 4-input level-triggered interrupt receiver (Sources 1..4), and two
# synchronous level interrupt conduits (Context 0 M-mode `irq_m_external`,
# Context 1 S-mode `irq_s_external`) in the core clock domain.

package require -exact qsys 13.0

set_module_property NAME             ingrid_plic
set_module_property VERSION          1.0
set_module_property DISPLAY_NAME     "Ingrid Avalon-MM PLIC (SiFive 1.0.0)"
set_module_property DESCRIPTION      "64-bit Avalon-MM SiFive PLIC with 4 level-triggered sources and 2 contexts (M/S)"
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

    # Core-side 64-bit byte-addressed Avalon-MM slave (4 MiB NAPOT span).
    add_interface s0 avalon end
    set_interface_property s0 addressUnits SYMBOLS
    set_interface_property s0 associatedClock clk
    set_interface_property s0 associatedReset reset
    set_interface_property s0 bitsPerSymbol 8
    set_interface_property s0 burstOnBurstBoundariesOnly false
    set_interface_property s0 explicitAddressSpan 4194304
    set_interface_property s0 readLatency 0
    set_interface_property s0 readWaitTime 0
    set_interface_property s0 writeWaitTime 0
    set_interface_property s0 maximumPendingReadTransactions 1
    set_interface_property s0 maximumPendingWriteTransactions 0
    set_interface_property s0 ENABLED true
    add_interface_port s0 s_address address Input 22
    add_interface_port s0 s_read read Input 1
    add_interface_port s0 s_write write Input 1
    add_interface_port s0 s_writedata writedata Input 64
    add_interface_port s0 s_byteenable byteenable Input 8
    add_interface_port s0 s_readdata readdata Output 64
    add_interface_port s0 s_waitrequest waitrequest Output 1
    add_interface_port s0 s_readdatavalid readdatavalid Output 1

    # Active-high level-triggered interrupt receiver vector in core_pll:
    #   irq_sources[0] = Source 1 (ingrid_mailbox)
    #   irq_sources[1] = Source 2 (ingrid_uart)
    #   irq_sources[2] = Source 3 (spare)
    #   irq_sources[3] = Source 4 (spare)
    add_interface irq_receiver interrupt start
    set_interface_property irq_receiver associatedClock clk
    set_interface_property irq_receiver associatedReset reset
    set_interface_property irq_receiver irqScheme INDIVIDUAL_REQUESTS
    set_interface_property irq_receiver ENABLED true
    add_interface_port irq_receiver irq_sources irq Input 4

    # Active-high synchronous level external interrupts to ingrid_spade_core.
    add_interface irq_m_external conduit end
    set_interface_property irq_m_external associatedClock clk
    set_interface_property irq_m_external associatedReset reset
    set_interface_property irq_m_external ENABLED true
    add_interface_port irq_m_external irq_m_external irq_m_external Output 1

    add_interface irq_s_external conduit end
    set_interface_property irq_s_external associatedClock clk
    set_interface_property irq_s_external associatedReset reset
    set_interface_property irq_s_external ENABLED true
    add_interface_port irq_s_external irq_s_external irq_s_external Output 1

    # Synchronous active-high warm-restart clear from core wrapper (core clock).
    add_interface soft_reset conduit end
    set_interface_property soft_reset associatedClock clk
    set_interface_property soft_reset associatedReset reset
    set_interface_property soft_reset ENABLED true
    add_interface_port soft_reset soft_reset soft_reset Input 1
}

# The generated `ingrid_plic` entity comes from the shared Swim Spade HDL
# compiled in the Platform Designer system; this component supplies the wrapper.
add_fileset QUARTUS_SYNTH QUARTUS_SYNTH "" ""
set_fileset_property QUARTUS_SYNTH TOP_LEVEL ingrid_plic_wrapper
add_fileset_file ingrid_plic_wrapper.sv SYSTEM_VERILOG PATH ingrid_plic_wrapper.sv

add_fileset SIM_VERILOG SIM_VERILOG "" ""
set_fileset_property SIM_VERILOG TOP_LEVEL ingrid_plic_wrapper
add_fileset_file ingrid_plic_wrapper.sv SYSTEM_VERILOG PATH ingrid_plic_wrapper.sv
