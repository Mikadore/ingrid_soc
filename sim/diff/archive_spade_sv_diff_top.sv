// ARCHIVED opt-in differential simulation top: the generated Spade core and
// the archived hand-written SystemVerilog twin (rtl/archive/spade_sv/), side
// by side, each with its own Avalon slave interface so the bench can run
// them to architectural completion independently.
//
// Since the registered-ALU-inputs change (docs/17), the Spade core spends
// one extra core clock in the Compute state and is therefore NOT
// cycle-equivalent to the archived twin anymore (the twin still implements
// the original single-cycle-execute core). The cocotb bench
// (sim/test/test_archive_spade_sv_differential.py) consequently compares
// *architectural outcomes*: it runs the same program on each core against
// an identical slave model (same stall pattern, same read latency) and
// compares registers (through dbg_addr/dbg_value), memory contents, the
// accepted write transactions, and the halt reason/PC. This top is not
// built by default and is an explicit opt-in comparison only.
module archive_spade_sv_diff_top (
    input  logic        clk,
    input  logic        spade_rst,
    input  logic        sv_rst,
    input  logic        irq_software,
    input  logic        irq_timer,
    input  logic        irq_external,
    input  logic [4:0]  dbg_addr,

    // Avalon slave inputs for the generated Spade core.
    input  logic        spade_waitrequest,
    input  logic [63:0] spade_readdata,
    input  logic        spade_readdatavalid,

    // Avalon slave inputs for the SystemVerilog twin.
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

    // ARCHIVED hand-written SystemVerilog twin (rtl/archive/spade_sv/).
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
        .irq_software      (irq_software),
        .irq_timer         (irq_timer),
        .irq_external      (irq_external),
        .mtime_value       (64'd0),
        .amo_allowed       (1'b1),
        .order_ack         (1'b1),
        .cbo_ack           (1'b1),
        .dbg_addr          (dbg_addr),
        .avm_address       (spade_avm_address),
        .avm_read          (spade_avm_read),
        .avm_write         (spade_avm_write),
        .avm_writedata     (spade_avm_writedata),
        .avm_byteenable    (spade_avm_byteenable),
        .avm_pbmt          (),
        .amo_addr          (),
        .order_req         (),
        .cbo_req           (),
        .cbo_op            (),
        .fence_i_req       (),
        .halt              (spade_halt),
        .halt_reason       (spade_halt_reason),
        .halt_pc           (spade_halt_pc),
        .dbg_value         (spade_dbg_value)
    );

    archive_spade_sv_core u_sv (
        .clk               (clk),
        .rst               (sv_rst),
        .avm_waitrequest   (sv_waitrequest),
        .avm_readdata      (sv_readdata),
        .avm_readdatavalid (sv_readdatavalid),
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

endmodule
