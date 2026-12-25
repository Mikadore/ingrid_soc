// ARCHIVED opt-in differential simulation top: the generated Spade core and
// the archived hand-written SystemVerilog twin (rtl/archive/spade_sv/), side
// by side, driven with identical inputs for historical comparison only.
//
// The cocotb bench (sim/test/test_archive_spade_sv_differential.py) drives
// both instances with the same stimulus every cycle and, on this revision
// where the Spade core is still single-cycle, compares every observable
// output port cycle by cycle (Avalon command outputs, halt status, debug
// read). This top exposes each implementation's outputs separately so the
// bench can name the exact port that diverges. It is not built by default.
module archive_spade_sv_diff_top (
    input  logic        clk,
    input  logic        rst,
    input  logic        avm_waitrequest,
    input  logic [63:0] avm_readdata,
    input  logic        avm_readdatavalid,
    input  logic        irq_software,
    input  logic        irq_timer,
    input  logic        irq_external,
    input  logic [4:0]  dbg_addr,

    // Generated Spade core (build/spade.sv).
    output logic [31:0] spade_avm_address,
    output logic        spade_avm_read,
    output logic        spade_avm_write,
    output logic [63:0] spade_avm_writedata,
    output logic [7:0]  spade_avm_byteenable,
    output logic        spade_halt,
    output logic [2:0]  spade_halt_reason,
    output logic [63:0] spade_halt_pc,
    output logic [63:0] spade_dbg_value,

    // ARCHIVED hand-written SystemVerilog twin (rtl/archive/spade_sv/).
    output logic [31:0] sv_avm_address,
    output logic        sv_avm_read,
    output logic        sv_avm_write,
    output logic [63:0] sv_avm_writedata,
    output logic [7:0]  sv_avm_byteenable,
    output logic        sv_halt,
    output logic [2:0]  sv_halt_reason,
    output logic [63:0] sv_halt_pc,
    output logic [63:0] sv_dbg_value,

    // Combinational "any port differs" flag for cheap cycle monitoring.
    output logic        mismatch
);
    logic mismatch_comb;

    ingrid_spade_core u_spade (
        .clk               (clk),
        .rst               (rst),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .irq_software      (irq_software),
        .irq_timer         (irq_timer),
        .irq_external      (irq_external),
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

    archive_spade_sv_core u_sv (
        .clk               (clk),
        .rst               (rst),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .irq_software      (irq_software),
        .irq_timer         (irq_timer),
        .irq_external      (irq_external),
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

    assign mismatch_comb =
        (spade_avm_address   !== sv_avm_address)   ||
        (spade_avm_read      !== sv_avm_read)      ||
        (spade_avm_write     !== sv_avm_write)     ||
        (spade_avm_writedata !== sv_avm_writedata) ||
        (spade_avm_byteenable !== sv_avm_byteenable) ||
        (spade_halt          !== sv_halt)          ||
        (spade_halt_reason   !== sv_halt_reason)   ||
        (spade_halt_pc       !== sv_halt_pc)       ||
        (spade_dbg_value     !== sv_dbg_value);

    assign mismatch = mismatch_comb;

endmodule
