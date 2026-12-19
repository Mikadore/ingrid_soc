// ingrid_fetch.sv -- program counter / next-PC select.
// STATUS: Verilator 5.054 lint-checked under both tops; functionally unverified.
//
// Provenance: structure from old-stuff/ingrid-new/src/rtl/pipeline/riscv_fetch.sv,
// semantics reworked:
//   FIX  The old fetch had confused reset polarity ("reset is active low"
//        comment, `reset == 1` check) and parked the PC at -4 during reset
//        as a workaround for its combinational memory. Here: plain
//        synchronous active-low reset to a parameterizable RESET_ADDR.
//   -    Target LSB clearing (`& ~1`) from old mdl.sv's JALR logic, applied
//        unconditionally: required for JALR, a no-op for branch/JAL whose
//        immediates already carry a 0 in bit 0.
//   -    The old module output the raw memory-read signals (read_addr_b etc.);
//        those belong to the memory subsystem now, so this is purely the PC.
//
// pc is exported for instruction fetch (core wires it to the instruction
// memory address input) and for AUIPC / return-address computation.

import ingrid_pkg::*;

module ingrid_fetch #(
    parameter logic [31:0] RESET_ADDR = 32'h0000_0000
) (
    input  logic        clk,
    input  logic        rst_n,
    input  pc_sel_t     pc_sel,   // PC_PLUS4 or PC_TARGET
    input  logic [31:0] target,   // branch/jump target (ALU result)
    output logic [31:0] pc
);
    logic [31:0] pc_q;
    logic [31:0] pc_next;

    always_comb begin
        pc_next = (pc_sel == PC_TARGET) ? {target[31:1], 1'b0}
                                        : (pc_q + 32'd4);
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            pc_q <= RESET_ADDR;
        end else begin
            pc_q <= pc_next;
        end
    end

    assign pc = pc_q;

endmodule
