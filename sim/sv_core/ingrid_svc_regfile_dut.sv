`default_nettype none

// Thin flat-port DUT exercising both regfile styles in parallel. The caller
// selects which instance's combinational read outputs are exposed through
// style_mlab (0 = flops, 1 = replicated MLAB arrays + valid mask).
module ingrid_svc_regfile_dut (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic [4:0]  rs1,
    input  wire logic [4:0]  rs2,
    input  wire logic [4:0]  dbg_addr,
    input  wire logic        wr_valid,
    input  wire logic [4:0]  wr_rd,
    input  wire logic [63:0] wr_data,
    input  wire logic        style_mlab,
    output logic [63:0] rs1_data,
    output logic [63:0] rs2_data,
    output logic [63:0] dbg_data
);
    logic [63:0] f_rs1, f_rs2, f_dbg;
    logic [63:0] m_rs1, m_rs2, m_dbg;

    ingrid_svc_regfile #(.REGFILE_STYLE("flops")) u_flops (
        .clk (clk), .rst (rst), .rs1 (rs1), .rs2 (rs2), .dbg_addr (dbg_addr),
        .wr_valid (wr_valid), .wr_rd (wr_rd), .wr_data (wr_data),
        .rs1_data (f_rs1), .rs2_data (f_rs2), .dbg_data (f_dbg)
    );
    ingrid_svc_regfile #(.REGFILE_STYLE("mlab")) u_mlab (
        .clk (clk), .rst (rst), .rs1 (rs1), .rs2 (rs2), .dbg_addr (dbg_addr),
        .wr_valid (wr_valid), .wr_rd (wr_rd), .wr_data (wr_data),
        .rs1_data (m_rs1), .rs2_data (m_rs2), .dbg_data (m_dbg)
    );

    assign rs1_data = style_mlab ? m_rs1 : f_rs1;
    assign rs2_data = style_mlab ? m_rs2 : f_rs2;
    assign dbg_data = style_mlab ? m_dbg : f_dbg;
endmodule

`default_nettype wire
