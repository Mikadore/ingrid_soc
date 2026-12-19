// Handwritten, portable Avalon-MM test fixture for cocotb.
// This module is not generated Altera/Intel Platform Designer IP.
module avalon_mm_fixture (
    input  logic        clk,
    input  logic        reset,
    input  logic [9:0]  s_address,
    input  logic        s_read,
    input  logic        s_write,
    input  logic [31:0] s_writedata,
    input  logic [3:0]  s_byteenable,
    output logic        s_waitrequest,
    output logic [31:0] s_readdata,
    output logic        s_readdatavalid
);
    typedef enum logic [2:0] {
        IDLE,
        BACKPRESSURE,
        READY,
        READ_DELAY,
        READ_VALID
    } state_t;

    state_t state;
    logic [1:0] stall_remaining;
    logic [1:0] read_remaining;
    logic [31:0] memory [0:255];
    logic [31:0] pending_data;
    logic request;
    logic accept;

    always_comb begin
        request = s_read || s_write;
        s_waitrequest = reset;
        if (!reset) begin
            case (state)
                IDLE: s_waitrequest = request && (s_address[3:2] != 0);
                BACKPRESSURE, READ_DELAY, READ_VALID: s_waitrequest = 1'b1;
                READY: s_waitrequest = 1'b0;
                default: s_waitrequest = 1'b1;
            endcase
        end

        accept = request && !s_waitrequest && ((state == IDLE) || (state == READY));
        s_readdatavalid = !reset && (state == READ_VALID);
        s_readdata = pending_data;
    end

    always_ff @(posedge clk) begin
        if (reset) begin
            state <= IDLE;
            stall_remaining <= '0;
            read_remaining <= '0;
            pending_data <= '0;
            // The storage array intentionally is not reset, like ordinary RAM.
        end else if (accept) begin
            if (s_write) begin
                for (int lane = 0; lane < 4; lane++) begin
                    if (s_byteenable[lane])
                        memory[s_address[9:2]][lane*8 +: 8]
                            <= s_writedata[lane*8 +: 8];
                end
                state <= IDLE;
            end else begin
                pending_data <= memory[s_address[9:2]];
                read_remaining <= s_address[5:4];
                if (s_address[5:4] == 0)
                    state <= READ_VALID;
                else
                    state <= READ_DELAY;
            end
        end else begin
            case (state)
                IDLE: begin
                    if (request && s_waitrequest) begin
                        // The first stalled edge is this IDLE edge. Count
                        // remaining stalled edges before the acceptance edge.
                        stall_remaining <= s_address[3:2] - 2'd1;
                        if (s_address[3:2] == 1)
                            state <= READY;
                        else
                            state <= BACKPRESSURE;
                    end
                end

                BACKPRESSURE: begin
                    if (stall_remaining == 1) begin
                        stall_remaining <= '0;
                        state <= READY;
                    end else begin
                        stall_remaining <= stall_remaining - 2'd1;
                    end
                end

                READY: begin
                    if (!request)
                        state <= IDLE;
                end

                READ_DELAY: begin
                    if (read_remaining == 1) begin
                        read_remaining <= '0;
                        state <= READ_VALID;
                    end else begin
                        read_remaining <= read_remaining - 2'd1;
                    end
                end

                READ_VALID: state <= IDLE;

                default: state <= IDLE;
            endcase
        end
    end
endmodule
