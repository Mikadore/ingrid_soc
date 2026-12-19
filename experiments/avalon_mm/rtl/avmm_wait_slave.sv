`timescale 1ns/1ps
// avmm_wait_slave.sv -- small Avalon-MM slave with deterministic wait-states and
// variable read latency. COMPLEMENTARY HAND-WRITTEN MOCK (not Altera IP): used
// only to exercise cocotbext-avalon waitrequest/readdatavalid/backpressure paths
// that the selected real OCM+bridge topology did not naturally produce.
module avmm_wait_slave #(
    parameter int ADDR_WIDTH = 10, // byte address (1 KiB)
    parameter int DATA_WIDTH = 32
) (
    input  logic                    clk,
    input  logic                    reset,
    input  logic [ADDR_WIDTH-1:0]   s_address,
    input  logic                    s_read,
    input  logic                    s_write,
    input  logic [DATA_WIDTH-1:0]   s_writedata,
    input  logic [DATA_WIDTH/8-1:0] s_byteenable,
    output logic [DATA_WIDTH-1:0]   s_readdata,
    output logic                    s_readdatavalid,
    output logic                    s_waitrequest
);
    localparam int WORDS = (1 << (ADDR_WIDTH - 2));
    localparam int BEW   = DATA_WIDTH / 8;

    logic [DATA_WIDTH-1:0] mem [0:WORDS-1];

    typedef enum logic [1:0] {S_IDLE, S_WS, S_RLAT} state_t;
    state_t state;

    logic [2:0]              ws_left;
    logic [2:0]              rlat_left;
    logic                    pending_write;
    logic [ADDR_WIDTH-1:0]   cap_addr;
    logic [DATA_WIDTH-1:0]   cap_wdata;
    logic [BEW-1:0]          cap_be;

    function automatic logic [DATA_WIDTH-1:0] apply_be(
        input logic [DATA_WIDTH-1:0] oldv,
        input logic [DATA_WIDTH-1:0] newv,
        input logic [BEW-1:0]        be
    );
        logic [DATA_WIDTH-1:0] r;
        r = oldv;
        for (int i = 0; i < BEW; i++) begin
            if (be[i]) r[(i*8) +: 8] = newv[(i*8) +: 8];
        end
        return r;
    endfunction

    wire [2:0] ws   = s_address[3:2]; // 0..3 wait states before accept
    wire [2:0] rlat = s_address[5:4]; // 0..3 read latency after accept

    always_ff @(posedge clk or posedge reset) begin
        if (reset) begin
            state           <= S_IDLE;
            ws_left         <= '0;
            rlat_left       <= '0;
            pending_write   <= 1'b0;
            cap_addr        <= '0;
            cap_wdata       <= '0;
            cap_be          <= '0;
            s_readdata      <= '0;
            s_readdatavalid <= 1'b0;
            s_waitrequest   <= 1'b0;
        end else begin
            s_readdatavalid <= 1'b0;
            unique case (state)
                S_IDLE: begin
                    s_waitrequest <= 1'b0;
                    if (s_write || s_read) begin
                        cap_addr      <= s_address;
                        cap_wdata     <= s_writedata;
                        cap_be        <= s_byteenable;
                        pending_write <= s_write;
                        if (ws != 3'd0) begin
                            ws_left       <= ws - 3'd1;
                            s_waitrequest <= 1'b1;
                            state         <= S_WS;
                        end else if (s_write) begin
                            // accept write immediately
                            mem[s_address[ADDR_WIDTH-1:2]] <= apply_be(
                                mem[s_address[ADDR_WIDTH-1:2]], s_writedata, s_byteenable);
                            state <= S_IDLE;
                        end else if (rlat == 3'd0) begin
                            // accept read immediately, return now
                            s_readdata      <= apply_be('0, mem[s_address[ADDR_WIDTH-1:2]], s_byteenable);
                            s_readdatavalid <= 1'b1;
                            state           <= S_IDLE;
                        end else begin
                            rlat_left <= rlat - 3'd1;
                            state     <= S_RLAT;
                        end
                    end
                end

                S_WS: begin
                    s_waitrequest <= 1'b1;
                    if (ws_left == 3'd0) begin
                        // accept command this cycle
                        s_waitrequest <= 1'b0;
                        if (pending_write) begin
                            mem[cap_addr[ADDR_WIDTH-1:2]] <= apply_be(
                                mem[cap_addr[ADDR_WIDTH-1:2]], cap_wdata, cap_be);
                            state <= S_IDLE;
                        end else if (cap_addr[5:4] == 2'd0) begin
                            s_readdata      <= apply_be('0, mem[cap_addr[ADDR_WIDTH-1:2]], cap_be);
                            s_readdatavalid <= 1'b1;
                            state           <= S_IDLE;
                        end else begin
                            rlat_left <= {1'b0, cap_addr[5:4]} - 3'd1;
                            state     <= S_RLAT;
                        end
                    end else begin
                        ws_left <= ws_left - 3'd1;
                    end
                end

                S_RLAT: begin
                    s_waitrequest <= 1'b0;
                    if (rlat_left == 3'd0) begin
                        s_readdata      <= apply_be('0, mem[cap_addr[ADDR_WIDTH-1:2]], cap_be);
                        s_readdatavalid <= 1'b1;
                        state           <= S_IDLE;
                    end else begin
                        rlat_left <= rlat_left - 3'd1;
                    end
                end

                default: state <= S_IDLE;
            endcase
        end
    end
endmodule
