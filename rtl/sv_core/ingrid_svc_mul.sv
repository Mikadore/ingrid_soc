`default_nettype none
import ingrid_svc_pkg::*;
// Skeleton placeholder; full implementation follows in milestone 3.
module ingrid_svc_mul (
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
    assign request_ready = 1'b0;
    assign response_valid = 1'b0;
    assign response_result = 64'b0;
endmodule
`default_nettype wire
