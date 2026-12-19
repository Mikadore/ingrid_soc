// XLEN-wide architectural PC for a fixed 32-bit instruction stream.

import ingrid_pkg::*;

module ingrid_fetch #(
    parameter int XLEN = 64,
    parameter int INSTR_WIDTH = 32,
    parameter logic [XLEN-1:0] RESET_ADDR = '0
) (
    input  logic              clk,
    input  logic              rst_n,
    input  pc_sel_t           pc_sel,
    input  logic [XLEN-1:0]  target,
    output logic [XLEN-1:0]  pc
);
    localparam int INSTR_BYTES = INSTR_WIDTH / 8;
    localparam logic [XLEN-1:0] IALIGN_MASK = {{(XLEN-2){1'b1}}, 2'b00};

    logic [XLEN-1:0] pc_q;
    logic [XLEN-1:0] pc_next;

    always_comb begin
        pc_next = (pc_sel == PC_TARGET) ? (target & IALIGN_MASK)
                                        : (pc_q + XLEN'(INSTR_BYTES));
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
