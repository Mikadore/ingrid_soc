`default_nettype none

// 32 x 64 register file: synchronous write, three asynchronous read ports
// (rs1, rs2, debug), x0 hardwired zero and reads all-zero after reset.
//
// REGFILE_STYLE:
//   "flops": reset flop array, asynchronous indexable reads.
//   "mlab":  one synchronous-write / asynchronous-read memory array per port,
//            carrying (* ramstyle = "MLAB, no_rw_check" *). Memory contents are
//            not reset; a written-since-reset valid vector (31 used bits for
//            x1..x31 plus constant-zero bit0 slot) masks reads, preserving the
//            reset-reads-zero contract without resetting inferred memories.
module ingrid_svc_regfile #(
    parameter string REGFILE_STYLE = "flops"
) (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic [4:0]  rs1,
    input  wire logic [4:0]  rs2,
    input  wire logic [4:0]  dbg_addr,
    input  wire logic        wr_valid,
    input  wire logic [4:0]  wr_rd,
    input  wire logic [63:0] wr_data,
    output logic [63:0] rs1_data,
    output logic [63:0] rs2_data,
    output logic [63:0] dbg_data
);
    generate
        if (REGFILE_STYLE == "flops") begin : gen_style_flops
            logic [63:0] regs [0:31];
            integer idx;

            always_ff @(posedge clk) begin
                if (rst) begin
                    for (idx = 0; idx < 32; idx = idx + 1) begin
                        regs[idx] <= 64'b0;
                    end
                end else if (wr_valid && wr_rd != 5'd0) begin
                    regs[wr_rd] <= wr_data;
                end
            end

            assign rs1_data = (rs1 == 5'd0) ? 64'b0 : regs[rs1];
            assign rs2_data = (rs2 == 5'd0) ? 64'b0 : regs[rs2];
            assign dbg_data = (dbg_addr == 5'd0) ? 64'b0 : regs[dbg_addr];
        end else begin : gen_style_mlab
            // Replicated arrays: each read port is an independent async-read /
            // sync-write memory written identically on the same edge. x0 is
            // never stored, so the 31-bit written-since-reset valid mask maps
            // x1..x31 to bits 0..30. Reads of never-written/x0 entries return
            // zero without resetting the inferred memories.
            (* ramstyle = "MLAB, no_rw_check" *) logic [63:0] mem_rs1 [0:31];
            (* ramstyle = "MLAB, no_rw_check" *) logic [63:0] mem_rs2 [0:31];
            (* ramstyle = "MLAB, no_rw_check" *) logic [63:0] mem_dbg [0:31];
            logic [30:0] written_q;
            logic [4:0] wr_idx, rs1_idx, rs2_idx, dbg_idx;
            assign rs1_idx = (rs1 == 5'd0) ? 5'd0 : (rs1 - 5'd1);
            assign rs2_idx = (rs2 == 5'd0) ? 5'd0 : (rs2 - 5'd1);
            assign dbg_idx = (dbg_addr == 5'd0) ? 5'd0 : (dbg_addr - 5'd1);
            assign wr_idx = (wr_rd == 5'd0) ? 5'd0 : (wr_rd - 5'd1);

            always_ff @(posedge clk) begin
                if (rst) begin
                    written_q <= 31'b0;
                end else if (wr_valid && wr_rd != 5'd0) begin
                    mem_rs1[wr_rd] <= wr_data;
                    mem_rs2[wr_rd] <= wr_data;
                    mem_dbg[wr_rd] <= wr_data;
                    written_q[wr_idx] <= 1'b1;
                end
            end

            logic [63:0] raw_rs1;
            logic [63:0] raw_rs2;
            logic [63:0] raw_dbg;
            assign raw_rs1 = mem_rs1[rs1];
            assign raw_rs2 = mem_rs2[rs2];
            assign raw_dbg = mem_dbg[dbg_addr];
            assign rs1_data = (rs1 != 5'd0 && written_q[rs1_idx]) ? raw_rs1 : 64'b0;
            assign rs2_data = (rs2 != 5'd0 && written_q[rs2_idx]) ? raw_rs2 : 64'b0;
            assign dbg_data = (dbg_addr != 5'd0 && written_q[dbg_idx]) ? raw_dbg : 64'b0;
        end
    endgenerate
endmodule

`default_nettype wire
