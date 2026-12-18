// smoke_axi_mem.sv -- minimal AXI4 slave RAM with configurable backpressure and
// variable read response latency, for exercising cocotbext-axi against a DUT.
//
// Features exercised by the smoke test:
//   * full AXI4 write+read burst flow (INCR bursts, arbitrary len up to 16)
//   * backpressure: W channel ready deasserts pseudo-randomly mid-burst
//   * variable RVALID latency: delay depends on AR address (deterministic per addr)
//
// Intentionally simple: single outstanding transaction per direction,
// OKAY responses only, 4 KiB memory, 32-bit bus.
module smoke_axi_mem #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned DATA_WIDTH = 32,
    parameter int unsigned MEM_BYTES  = 4096
) (
    input  logic clk,
    input  logic rst_n,

    // AW
    input  logic [3:0]            s_axi_awid,
    input  logic [ADDR_WIDTH-1:0] s_axi_awaddr,
    input  logic [7:0]            s_axi_awlen,
    input  logic [2:0]            s_axi_awsize,
    input  logic [1:0]            s_axi_awburst,
    input  logic                  s_axi_awvalid,
    output logic                  s_axi_awready,
    // W
    input  logic [DATA_WIDTH-1:0] s_axi_wdata,
    input  logic                  s_axi_wlast,
    input  logic                  s_axi_wvalid,
    output logic                  s_axi_wready,
    // B
    output logic [3:0]            s_axi_bid,
    output logic [1:0]            s_axi_bresp,
    output logic                  s_axi_bvalid,
    input  logic                  s_axi_bready,
    // AR
    input  logic [3:0]            s_axi_arid,
    input  logic [ADDR_WIDTH-1:0] s_axi_araddr,
    input  logic [7:0]            s_axi_arlen,
    input  logic [2:0]            s_axi_arsize,
    input  logic [1:0]            s_axi_arburst,
    input  logic                  s_axi_arvalid,
    output logic                  s_axi_arready,
    // R
    output logic [3:0]            s_axi_rid,
    output logic [DATA_WIDTH-1:0] s_axi_rdata,
    output logic [1:0]            s_axi_rresp,
    output logic                  s_axi_rlast,
    output logic                  s_axi_rvalid,
    input  logic                  s_axi_rready
);
    localparam logic [1:0] RESP_OKAY = 2'b00;

    logic [7:0] mem [MEM_BYTES];

    // Pseudo-random, deterministic LFSR (no simulator RNG dependence).
    logic [7:0] lfsr_q;
    wire [7:0] lfsr_d = {lfsr_q[6:0], lfsr_q[7] ^ lfsr_q[5] ^ lfsr_q[4] ^ lfsr_q[3]};
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) lfsr_q <= 8'hA5;
        else        lfsr_q <= lfsr_d;
    end

    // ------------------------------------------------------------------ write
    logic [ADDR_WIDTH-1:0] aw_addr_q;
    logic [3:0]            aw_id_q;
    logic                  aw_active_q, b_pending_q;

    assign s_axi_awready = ~aw_active_q;
    assign s_axi_wready  = aw_active_q && lfsr_q[0];  // backpressure via LFSR
    assign s_axi_bid     = aw_id_q;
    assign s_axi_bresp   = RESP_OKAY;
    assign s_axi_bvalid  = b_pending_q;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            aw_active_q <= 1'b0;
            b_pending_q <= 1'b0;
        end else begin
            if (s_axi_awvalid && s_axi_awready) begin
                aw_active_q <= 1'b1;
                aw_addr_q   <= s_axi_awaddr;
                aw_id_q     <= s_axi_awid;
            end
            if (aw_active_q && s_axi_wvalid && s_axi_wready) begin
                mem[aw_addr_q            % MEM_BYTES] <= s_axi_wdata[ 7: 0];
                mem[(aw_addr_q + 1)      % MEM_BYTES] <= s_axi_wdata[15: 8];
                mem[(aw_addr_q + 2)      % MEM_BYTES] <= s_axi_wdata[23:16];
                mem[(aw_addr_q + 3)      % MEM_BYTES] <= s_axi_wdata[31:24];
                if (s_axi_wlast) begin
                    aw_active_q <= 1'b0;
                    b_pending_q <= 1'b1;
                end else begin
                    aw_addr_q <= aw_addr_q + (DATA_WIDTH/8);
                end
            end
            if (b_pending_q && s_axi_bready) begin
                b_pending_q <= 1'b0;
            end
        end
    end

    // ------------------------------------------------------------------- read
    // AR latched, then `rd_delay_q` count-down before the first R beat.
    logic                  ar_active_q;
    logic [ADDR_WIDTH-1:0] ar_addr_q;
    logic [3:0]            ar_id_q;
    logic [7:0]            ar_len_q, ar_beat_q;
    logic [3:0]            rd_delay_q;

    assign s_axi_arready = ~ar_active_q;
    assign s_axi_rid     = ar_id_q;
    assign s_axi_rresp   = RESP_OKAY;
    assign s_axi_rlast   = ar_active_q && (ar_beat_q == ar_len_q);
    assign s_axi_rvalid  = ar_active_q && (rd_delay_q == 0);
    // combinational read from the memory array
    assign s_axi_rdata = {
        mem[(ar_addr_q + 3) % MEM_BYTES],
        mem[(ar_addr_q + 2) % MEM_BYTES],
        mem[(ar_addr_q + 1) % MEM_BYTES],
        mem[ ar_addr_q      % MEM_BYTES]
    };

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            ar_active_q <= 1'b0;
        end else begin
            if (s_axi_arvalid && s_axi_arready) begin
                ar_active_q <= 1'b1;
                ar_addr_q   <= s_axi_araddr;
                ar_id_q     <= s_axi_arid;
                ar_len_q    <= s_axi_arlen;
                ar_beat_q   <= '0;
                // variable latency: 0..7 extra cycles, derived from address
                rd_delay_q  <= {1'b0, lfsr_q[2:0]} ^ s_axi_araddr[6:3];
            end else if (ar_active_q && s_axi_rvalid && s_axi_rready) begin
                if (ar_beat_q == ar_len_q) begin
                    ar_active_q <= 1'b0;
                end else begin
                    ar_addr_q <= ar_addr_q + (DATA_WIDTH/8);
                    ar_beat_q <= ar_beat_q + 1'b1;
                end
            end
            if (ar_active_q && rd_delay_q != 0) begin
                rd_delay_q <= rd_delay_q - 1'b1;
            end
        end
    end
endmodule
