// Hand-written SystemVerilog twins of the flattened Spade cocotb test tops
// (ingrid_spade_alu_dut / ingrid_spade_regfile_dut / ingrid_spade_decode_dut
// / ingrid_spade_memory_dut). Each top has the same ports (names, widths and
// enum encodings) as its Spade counterpart so the existing benches can run
// against either implementation.
/* verilator lint_off DECLFILENAME */
module archive_spade_sv_alu_dut (
    input  logic [3:0]  op,
    input  logic [63:0] a,
    input  logic [63:0] b,
    output logic [63:0] result,
    output logic        a_eq_b,
    output logic        a_lt_b,
    output logic        a_ltu_b
);
    ingrid_sv_alu u_alu (
        .op      (op),
        .a       (a),
        .b       (b),
        .result  (result),
        .a_eq_b  (a_eq_b),
        .a_lt_b  (a_lt_b),
        .a_ltu_b (a_ltu_b)
    );
/* verilator lint_on DECLFILENAME */
endmodule

module archive_spade_sv_regfile_dut (
    input  logic        clk,
    input  logic        rst,
    input  logic [4:0]  rs1,
    input  logic [4:0]  rs2,
    input  logic [4:0]  dbg_addr,
    input  logic        wr_valid,
    input  logic [4:0]  wr_rd,
    input  logic [63:0] wr_data,
    output logic [63:0] rs1_data,
    output logic [63:0] rs2_data,
    output logic [63:0] dbg_data
);
    ingrid_sv_regfile u_regfile (
        .clk      (clk),
        .rst      (rst),
        .rs1      (rs1),
        .rs2      (rs2),
        .dbg      (dbg_addr),
        .wr_valid (wr_valid),
        .wr_rd    (wr_rd),
        .wr_data  (wr_data),
        .rs1_data (rs1_data),
        .rs2_data (rs2_data),
        .dbg_data (dbg_data)
    );
/* verilator lint_on DECLFILENAME */
endmodule

module archive_spade_sv_decode_dut (
    input  logic [31:0] instr,
    output logic [3:0]  kind,
    output logic [4:0]  rs1,
    output logic [4:0]  rs2,
    output logic [4:0]  rd,
    output logic        uses_rs1,
    output logic        uses_rs2,
    output logic        writes_rd,
    output logic [63:0] immediate,
    output logic [3:0]  alu_op,
    output logic        alu_a,
    output logic        alu_b,
    output logic [3:0]  memory_op,
    output logic [2:0]  branch_op,
    output logic [3:0]  system_op,
    output logic [11:0] csr_address
);
    import ingrid_sv_pkg::*;

    sv_decoded_t d;
    assign d = sv_decode(instr);

    assign kind       = d.kind;
    assign rs1        = d.rs1;
    assign rs2        = d.rs2;
    assign rd         = d.rd;
    assign uses_rs1   = d.uses_rs1;
    assign uses_rs2   = d.uses_rs2;
    assign writes_rd  = d.writes_rd;
    assign immediate  = d.immediate;
    assign alu_op     = d.alu_op;
    assign alu_a      = d.alu_a;
    assign alu_b      = d.alu_b;
    assign memory_op  = d.memory_op;
    assign branch_op  = d.branch_op;
    assign system_op  = d.system_op;
    assign csr_address = d.csr_address;
/* verilator lint_on DECLFILENAME */
endmodule

module archive_spade_sv_memory_dut (
    input  logic        clk,
    input  logic        rst,
    input  logic        fetch_valid,
    input  logic [31:0] fetch_address,
    output logic        fetch_ready,
    input  logic        data_valid,
    input  logic [31:0] data_address,
    input  logic [63:0] data_write_data,
    input  logic [3:0]  data_op,
    output logic        data_ready,
    input  logic        fetch_rsp_ready,
    output logic        fetch_rsp_valid,
    output logic [31:0] fetch_instruction,
    output logic        fetch_fault,
    input  logic        data_rsp_ready,
    output logic        data_rsp_valid,
    output logic [63:0] data_result,
    output logic        data_fault,
    input  logic        waitrequest,
    input  logic [63:0] readdata,
    input  logic        readdatavalid,
    output logic [31:0] address,
    output logic        read,
    output logic        write,
    output logic [63:0] writedata,
    output logic [7:0]  byteenable
);
    ingrid_sv_memory u_memory (
        .clk               (clk),
        .rst               (rst),
        .fetch_valid       (fetch_valid),
        .fetch_address     (fetch_address),
        .fetch_ready       (fetch_ready),
        .data_valid        (data_valid),
        .data_address      (data_address),
        .data_write_data   (data_write_data),
        .data_op           (data_op),
        .data_ready        (data_ready),
        .fetch_rsp_ready   (fetch_rsp_ready),
        .fetch_rsp_valid   (fetch_rsp_valid),
        .fetch_instruction (fetch_instruction),
        .fetch_fault       (fetch_fault),
        .data_rsp_ready    (data_rsp_ready),
        .data_rsp_valid    (data_rsp_valid),
        .data_result       (data_result),
        .data_fault        (data_fault),
        .waitrequest       (waitrequest),
        .readdata          (readdata),
        .readdatavalid     (readdatavalid),
        .address           (address),
        .read              (read),
        .write             (write),
        .writedata         (writedata),
        .byteenable        (byteenable)
    );
/* verilator lint_on DECLFILENAME */
endmodule
