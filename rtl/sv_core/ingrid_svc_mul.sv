`default_nettype none
import ingrid_svc_pkg::MUL_OP_MUL;
import ingrid_svc_pkg::MUL_OP_MULH;
import ingrid_svc_pkg::MUL_OP_MULHSU;
import ingrid_svc_pkg::MUL_OP_MULHU;
import ingrid_svc_pkg::MUL_OP_MULW;
import ingrid_svc_pkg::MUL_OP_NONE;
import ingrid_svc_pkg::mul_op_e;

// RV64M multiplier: pipelined signed 65 x 65 multiply with operand
// normalization selected by MulOp (sign/zero extend per MULH/MULHSU/MULHU),
// so no high-half correction adders exist. Register stages around the
// multiply allow Cyclone V DSP inference and response latency is 2 edges
// after request acceptance. One request slot: request_ready accepts when idle
// or in the cycle the current response is consumed; response_valid/result
// hold under backpressure; reset clears all state.
(* multstyle = "dsp" *)
module ingrid_svc_mul (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic        request_valid,
    input  wire logic [3:0] request_op,
    input  wire logic [63:0] request_a,
    input  wire logic [63:0] request_b,
    input  wire logic        response_ready,
    output logic        request_ready,
    output logic        response_valid,
    output logic [63:0] response_result
);
    logic               s0_valid_q;
    mul_op_e            s0_op_q;
    logic signed [64:0] s0_a_q;
    logic signed [64:0] s0_b_q;
    logic              s1_valid_q;
    mul_op_e           s1_op_q;
    logic signed [129:0] product_q;
    logic              response_valid_q;
    logic [63:0]       response_result_q;

    mul_op_e request_op_e;
    assign request_op_e = mul_op_e'(request_op);

    logic request_accepted;
    logic empty_slot;
    logic signed [64:0] norm_a;
    logic signed [64:0] norm_b;

    assign empty_slot = !s0_valid_q && !s1_valid_q && !response_valid_q;
    assign request_ready = !rst
        && (empty_slot || (response_valid_q && response_ready));
    assign request_accepted = request_valid && request_ready;
    assign response_valid = response_valid_q && !rst;
    assign response_result = response_result_q;

    function automatic logic [63:0] sext32(input logic [31:0] value);
        sext32 = {{32{value[31]}}, value};
    endfunction

    // Operands sign/zero-extended per operation. MUL low64 and MULW low32
    // are identical modulo the low bits under either extension.
    always_comb begin
        norm_a = 65'b0;
        norm_b = 65'b0;
        priority case (request_op_e)
            MUL_OP_MUL, MUL_OP_MULH: begin
                norm_a = {request_a[63], request_a};
                norm_b = {request_b[63], request_b};
            end
            MUL_OP_MULHU: begin
                norm_a = {1'b0, request_a};
                norm_b = {1'b0, request_b};
            end
            MUL_OP_MULHSU: begin
                norm_a = {request_a[63], request_a};
                norm_b = {1'b0, request_b};
            end
            MUL_OP_MULW: begin
                norm_a = {33'b0, request_a[31:0]};
                norm_b = {33'b0, request_b[31:0]};
            end
            default: begin
                norm_a = 65'b0;
                norm_b = 65'b0;
            end
        endcase
    end

    /* verilator lint_off UNUSEDSIGNAL */
    function automatic logic [63:0] extract_result(
        input mul_op_e op, input logic signed [129:0] product
    );
        priority case (op)
            MUL_OP_MUL: extract_result = product[63:0];
            MUL_OP_MULH, MUL_OP_MULHU, MUL_OP_MULHSU:
                extract_result = product[127:64];
            MUL_OP_MULW: extract_result = sext32(product[31:0]);
            default: extract_result = 64'b0;
        endcase
    endfunction
    /* verilator lint_on UNUSEDSIGNAL */

    always_ff @(posedge clk) begin
        if (rst) begin
            s0_valid_q <= 1'b0;
            s0_op_q <= MUL_OP_NONE;
            s0_a_q <= 65'b0;
            s0_b_q <= 65'b0;
            s1_valid_q <= 1'b0;
            s1_op_q <= MUL_OP_NONE;
            product_q <= 130'b0;
            response_valid_q <= 1'b0;
            response_result_q <= 64'b0;
        end else begin
            if (response_valid_q && response_ready) begin
                response_valid_q <= 1'b0;
            end
            if (s1_valid_q) begin
                response_valid_q <= 1'b1;
                response_result_q <= extract_result(s1_op_q, product_q);
            end

            s1_valid_q <= s0_valid_q;
            if (s0_valid_q) begin
                s1_op_q <= s0_op_q;
                product_q <= s0_a_q * s0_b_q;
            end

            s0_valid_q <= request_accepted;
            if (request_accepted) begin
                s0_op_q <= request_op_e;
                s0_a_q <= norm_a;
                s0_b_q <= norm_b;
            end
        end
    end
endmodule

`default_nettype wire
