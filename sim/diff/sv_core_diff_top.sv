// Differential simulation top for the opt-in from-scratch SystemVerilog core.
//
// Instantiates the generated Spade core (``ingrid_spade_core`` from
// ``build/spade.sv``) and the reimplementation (``ingrid_svc_core`` from
// ``rtl/sv_core/``) side by side.  No renaming is required because the two
// core module names differ.
//
// Each core has its own Avalon-MM slave inputs, reset, interrupt inputs and
// slave model in the cocotb bench (sim/test/test_sv_core_differential.py).
// The two implementations deliberately differ in cycle counts, so the bench
// compares architectural outcomes: the ordered accepted Avalon command
// sequence, the final register file through the debug ports, the final
// memory contents, mailbox completion and legacy halt inactivity, while also
// recording each core's cycles-to-mailbox for the CPI comparison.
module sv_core_diff_top (
    input  logic        clk,
    input  logic        spade_rst,
    input  logic        sv_rst,
    input  logic [4:0]  dbg_addr,

    // Interrupt levels for the generated Spade core.
    input  logic        spade_irq_software,
    input  logic        spade_irq_timer,
    input  logic        spade_irq_external,

    // Interrupt levels for the SystemVerilog core.
    input  logic        sv_irq_software,
    input  logic        sv_irq_timer,
    input  logic        sv_irq_external,

    // Avalon slave inputs for the generated Spade core.
    input  logic        spade_waitrequest,
    input  logic [63:0] spade_readdata,
    input  logic        spade_readdatavalid,

    // Avalon slave inputs for the SystemVerilog core.
    input  logic        sv_waitrequest,
    input  logic [63:0] sv_readdata,
    input  logic        sv_readdatavalid,

    // Generated Spade core outputs.
    output logic [31:0] spade_avm_address,
    output logic        spade_avm_read,
    output logic        spade_avm_write,
    output logic [63:0] spade_avm_writedata,
    output logic [7:0]  spade_avm_byteenable,
    output logic        spade_halt,
    output logic [2:0]  spade_halt_reason,
    output logic [63:0] spade_halt_pc,
    output logic [63:0] spade_dbg_value,

    // SystemVerilog core outputs.
    output logic [31:0] sv_avm_address,
    output logic        sv_avm_read,
    output logic        sv_avm_write,
    output logic [63:0] sv_avm_writedata,
    output logic [7:0]  sv_avm_byteenable,
    output logic        sv_halt,
    output logic [2:0]  sv_halt_reason,
    output logic [63:0] sv_halt_pc,
    output logic [63:0] sv_dbg_value
);

    ingrid_spade_core u_spade (
        .clk               (clk),
        .rst               (spade_rst),
        .avm_waitrequest   (spade_waitrequest),
        .avm_readdata      (spade_readdata),
        .avm_readdatavalid (spade_readdatavalid),
        .irq_software      (spade_irq_software),
        .irq_timer         (spade_irq_timer),
        .irq_external      (spade_irq_external),
        .dbg_addr          (dbg_addr),
        .avm_address       (spade_avm_address),
        .avm_read          (spade_avm_read),
        .avm_write         (spade_avm_write),
        .avm_writedata     (spade_avm_writedata),
        .avm_byteenable    (spade_avm_byteenable),
        .halt              (spade_halt),
        .halt_reason       (spade_halt_reason),
        .halt_pc           (spade_halt_pc),
        .dbg_value         (spade_dbg_value)
    );

    ingrid_svc_core u_sv (
        .clk               (clk),
        .rst               (sv_rst),
        .avm_waitrequest   (sv_waitrequest),
        .avm_readdata      (sv_readdata),
        .avm_readdatavalid (sv_readdatavalid),
        .irq_software      (sv_irq_software),
        .irq_timer         (sv_irq_timer),
        .irq_external      (sv_irq_external),
        .dbg_addr          (dbg_addr),
        .avm_address       (sv_avm_address),
        .avm_read          (sv_avm_read),
        .avm_write         (sv_avm_write),
        .avm_writedata     (sv_avm_writedata),
        .avm_byteenable    (sv_avm_byteenable),
        .halt              (sv_halt),
        .halt_reason       (sv_halt_reason),
        .halt_pc           (sv_halt_pc),
        .dbg_value         (sv_dbg_value)
    );

endmodule
