`default_nettype none
import ingrid_svc_pkg::DIV_OP_DIV;
import ingrid_svc_pkg::DIV_OP_DIVU;
import ingrid_svc_pkg::DIV_OP_DIVUW;
import ingrid_svc_pkg::DIV_OP_DIVW;
import ingrid_svc_pkg::DIV_OP_NONE;
import ingrid_svc_pkg::DIV_OP_REM;
import ingrid_svc_pkg::DIV_OP_REMU;
import ingrid_svc_pkg::DIV_OP_REMUW;
import ingrid_svc_pkg::DIV_OP_REMW;
import ingrid_svc_pkg::div_op_e;

// RV64M iterative radix-2 divider. One request slot (idle only); divide-by-
// zero and signed overflow take a no-iteration fast path. Normal operations
// run 32 iterations for W forms and 64 for 64-bit forms, then hold the
// response under backpressure until consumed. Reset clears mid-operation.
module ingrid_svc_div (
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
    typedef enum logic [1:0] {DIV_IDLE, DIV_CALC, DIV_RESP} div_state_e;
    div_state_e state_q;
    div_op_e    op_q;
    logic [63:0] dividend_q;
    logic [63:0] divisor_q;
    logic [64:0] remainder_q;
    logic [63:0] quotient_q;
    logic [6:0]  count_q;
    logic        dividend_negative_q;
    logic        quotient_negative_q;
    logic [63:0] result_q;

    div_op_e request_op_e;
    assign request_op_e = div_op_e'(request_op);

    logic request_accepted;
    logic [63:0] eff_a, eff_b, mag_a, mag_b;
    logic sign_a, sign_b, zero_divisor_v, overflow_v;
    logic [63:0] fast_result_v;
    logic word_calc_v, last_iteration_v, subtract_divisor_v, step_negative_v;
    logic [64:0] shifted_remainder_v, wide_divisor_v, step_remainder_v;
    logic [63:0] step_quotient_v, step_magnitude_v, step_signed_v, step_result_v;

    function automatic logic is_word_op(input div_op_e op);
        is_word_op = (op == DIV_OP_DIVW) || (op == DIV_OP_DIVUW)
                  || (op == DIV_OP_REMW) || (op == DIV_OP_REMUW);
    endfunction

    function automatic logic is_signed_op(input div_op_e op);
        is_signed_op = (op == DIV_OP_DIV) || (op == DIV_OP_REM)
                    || (op == DIV_OP_DIVW) || (op == DIV_OP_REMW);
    endfunction

    function automatic logic is_quotient_op(input div_op_e op);
        is_quotient_op = (op == DIV_OP_DIV) || (op == DIV_OP_DIVU)
                      || (op == DIV_OP_DIVW) || (op == DIV_OP_DIVUW);
    endfunction

    function automatic logic [63:0] sext32(input logic [31:0] value);
        sext32 = {{32{value[31]}}, value};
    endfunction

    function automatic logic [63:0] normalize_operand(
        input div_op_e op, input logic [63:0] value
    );
        priority case (op)
            DIV_OP_DIVW, DIV_OP_REMW: normalize_operand = sext32(value[31:0]);
            DIV_OP_DIVUW, DIV_OP_REMUW: normalize_operand = {32'b0, value[31:0]};
            default: normalize_operand = value;
        endcase
    endfunction

    function automatic logic [63:0] magnitude(
        input div_op_e op, input logic [63:0] value
    );
        if (is_signed_op(op) && value[63]) begin
            magnitude = 64'd0 - value;
        end else begin
            magnitude = value;
        end
    endfunction

    function automatic logic [63:0] zero_div_result(
        input div_op_e op, input logic [63:0] dividend
    );
        priority case (op)
            DIV_OP_DIV, DIV_OP_DIVU, DIV_OP_DIVW, DIV_OP_DIVUW:
                zero_div_result = 64'hffffffffffffffff;
            DIV_OP_REM, DIV_OP_REMU: zero_div_result = dividend;
            DIV_OP_REMW, DIV_OP_REMUW: zero_div_result = sext32(dividend[31:0]);
            default: zero_div_result = 64'd0;
        endcase
    endfunction

    function automatic logic [63:0] overflow_result(input div_op_e op);
        priority case (op)
            DIV_OP_DIV: overflow_result = 64'h8000000000000000;
            DIV_OP_DIVW: overflow_result = 64'hffffffff80000000;
            default: overflow_result = 64'd0;
        endcase
    endfunction

    assign request_ready = (state_q == DIV_IDLE) && !rst;
    assign request_accepted = request_valid && request_ready;
    assign response_valid = (state_q == DIV_RESP) && !rst;
    assign response_result = result_q;

    // Precompute normalized operands, signs and fast-path results from the
    // incoming request (sampled only on acceptance).
    always_comb begin
        eff_a = normalize_operand(request_op_e, request_a);
        eff_b = normalize_operand(request_op_e, request_b);
        sign_a = eff_a[63];
        sign_b = eff_b[63];
        mag_a = magnitude(request_op_e, eff_a);
        mag_b = magnitude(request_op_e, eff_b);
        zero_divisor_v = (eff_b == 64'd0);
        overflow_v = 1'b0;
        if (is_signed_op(request_op_e) && (eff_a == 64'h8000000000000000
            || (is_word_op(request_op_e) && eff_a == 64'hffffffff80000000))) begin
            overflow_v = (eff_b == 64'hffffffffffffffff);
        end
        fast_result_v = zero_divisor_v
            ? zero_div_result(request_op_e, request_a)
            : overflow_result(request_op_e);
    end

    // One radix-2 restoring step evaluated from the registered state.
    always_comb begin
        word_calc_v = is_word_op(op_q);
        last_iteration_v = (count_q == (word_calc_v ? 7'd31 : 7'd63));
        shifted_remainder_v = (remainder_q << 1) | {64'b0, dividend_q[63]};
        wide_divisor_v = {1'b0, divisor_q};
        subtract_divisor_v = (shifted_remainder_v >= wide_divisor_v);
        step_remainder_v = subtract_divisor_v
            ? (shifted_remainder_v - wide_divisor_v)
            : shifted_remainder_v;
        step_quotient_v = (quotient_q << 1)
            | (subtract_divisor_v ? 64'd1 : 64'd0);
        step_magnitude_v = is_quotient_op(op_q)
            ? step_quotient_v : step_remainder_v[63:0];
        step_negative_v = is_quotient_op(op_q)
            ? quotient_negative_q : dividend_negative_q;
        step_signed_v = step_negative_v
            ? (64'd0 - step_magnitude_v) : step_magnitude_v;
        step_result_v = word_calc_v
            ? sext32(step_signed_v[31:0]) : step_signed_v;
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            state_q <= DIV_IDLE;
            op_q <= DIV_OP_NONE;
            dividend_q <= 64'b0;
            divisor_q <= 64'b0;
            remainder_q <= 65'b0;
            quotient_q <= 64'b0;
            count_q <= 7'd0;
            dividend_negative_q <= 1'b0;
            quotient_negative_q <= 1'b0;
            result_q <= 64'b0;
        end else begin
            priority case (state_q)
                DIV_IDLE: if (request_accepted) begin
                    op_q <= request_op_e;
                    if (zero_divisor_v || overflow_v) begin
                        result_q <= fast_result_v;
                        state_q <= DIV_RESP;
                    end else begin
                        dividend_q <= is_word_op(request_op_e)
                            ? (mag_a << 32) : mag_a;
                        divisor_q <= mag_b;
                        remainder_q <= 65'b0;
                        quotient_q <= 64'b0;
                        count_q <= 7'd0;
                        dividend_negative_q <= is_signed_op(request_op_e) && sign_a;
                        quotient_negative_q <= is_signed_op(request_op_e)
                            && (sign_a != sign_b);
                        state_q <= DIV_CALC;
                    end
                end
                DIV_CALC: begin
                    dividend_q <= dividend_q << 1;
                    remainder_q <= step_remainder_v;
                    quotient_q <= step_quotient_v;
                    if (last_iteration_v) begin
                        result_q <= step_result_v;
                        state_q <= DIV_RESP;
                    end else begin
                        count_q <= count_q + 7'd1;
                    end
                end
                DIV_RESP: if (response_ready) state_q <= DIV_IDLE;
                default: state_q <= DIV_IDLE;
            endcase
        end
    end
endmodule

`default_nettype wire
