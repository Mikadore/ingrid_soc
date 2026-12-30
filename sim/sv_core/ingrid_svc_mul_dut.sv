`default_nettype none
import ingrid_svc_pkg::*;

// Thin flat-port DUT for the internal RV64M multiplier unit suite.
module ingrid_svc_mul_dut (
    input  logic        clk,
    input  logic        rst,
    input  logic        request_valid,
    input  mul_op_e     request_op,
    input  logic [63:0] request_a,
    input  logic [63:0] request_b,
    input  logic        response_ready,
    output logic        request_ready,
    output logic        response_valid,
    output logic [63:0] response_result
);
    ingrid_svc_mul u_mul (
        .clk (clk), .rst (rst),
        .request_valid (request_valid), .request_op (request_op),
        .request_a (request_a), .request_b (request_b),
        .response_ready (response_ready),
        .request_ready (request_ready),
        .response_valid (response_valid), .response_result (response_result)
    );
endmodule

`default_nettype wire
