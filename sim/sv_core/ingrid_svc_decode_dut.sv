`default_nettype none
import ingrid_svc_pkg::alu_asrc_e;
import ingrid_svc_pkg::alu_bsrc_e;
import ingrid_svc_pkg::alu_op_e;
import ingrid_svc_pkg::branch_op_e;
import ingrid_svc_pkg::div_op_e;
import ingrid_svc_pkg::kind_e;
import ingrid_svc_pkg::mem_op_e;
import ingrid_svc_pkg::mul_op_e;
import ingrid_svc_pkg::sys_op_e;
import ingrid_svc_pkg::uop_t;

// Thin flat-port DUT for the internal decoder Cocotb suite. Enum outputs
// carry the typed package encoding values (same numeric mapping as
// sim/ref/reference.py) rather than compiler-chosen struct packing.
module ingrid_svc_decode_dut (
    input  wire logic [31:0] instr,
    output logic        illegal,
    output kind_e       kind,
    output logic [4:0]  rs1,
    output logic [4:0]  rs2,
    output logic [4:0]  rd,
    output logic        uses_rs1,
    output logic        uses_rs2,
    output logic        writes_rd,
    output logic [63:0] immediate,
    output alu_op_e     alu_op,
    output alu_asrc_e   alu_a,
    output alu_bsrc_e   alu_b,
    output mem_op_e     mem_op,
    output branch_op_e  branch_op,
    output sys_op_e     sys_op,
    output mul_op_e     mul_op,
    output div_op_e     div_op,
    output logic [11:0] csr_address
);

    uop_t decoded;

    ingrid_svc_decode u_decode (
        .instr   (instr),
        .decoded (decoded)
    );

    assign illegal = decoded.illegal;
    assign kind = decoded.kind;
    assign rs1 = decoded.rs1;
    assign rs2 = decoded.rs2;
    assign rd = decoded.rd;
    assign uses_rs1 = decoded.uses_rs1;
    assign uses_rs2 = decoded.uses_rs2;
    assign writes_rd = decoded.writes_rd;
    assign immediate = decoded.immediate;
    assign alu_op = decoded.alu_op;
    assign alu_a = decoded.alu_a;
    assign alu_b = decoded.alu_b;
    assign mem_op = decoded.mem_op;
    assign branch_op = decoded.branch_op;
    assign sys_op = decoded.sys_op;
    assign mul_op = decoded.mul_op;
    assign div_op = decoded.div_op;
    assign csr_address = decoded.csr_address;
endmodule

`default_nettype wire
