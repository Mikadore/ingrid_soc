// smoke_axil_periph.sv -- minimal AXI4-Lite slave register block.
//
// Register map (word addressed, 4 registers):
//   0x00 ID      (read-only, fixed signature value)
//   0x04 SCRATCH (read/write)
//   0x08 COUNT   (read-only, increments on every write to 0x0C)
//   0x0C CTRL    (read/write, write COUNT increment)
//
// 32-bit data bus, no bursts. Deterministic, synthesizable style.
import smoke_axil_regs_pkg::*;

module smoke_axil_periph #(
    parameter logic [31:0] ID_VALUE = SMOKE_AXIL_ID_RESET_VALUE
) (
    input  logic        clk,
    input  logic        rst_n,

    // AW
    input  logic [3:0]  s_axil_awaddr,
    input  logic        s_axil_awvalid,
    output logic        s_axil_awready,
    // W
    input  logic [31:0] s_axil_wdata,
    input  logic        s_axil_wvalid,
    output logic        s_axil_wready,
    // B
    output logic [1:0]  s_axil_bresp,
    output logic        s_axil_bvalid,
    input  logic        s_axil_bready,
    // AR
    input  logic [3:0]  s_axil_araddr,
    input  logic        s_axil_arvalid,
    output logic        s_axil_arready,
    // R
    output logic [31:0] s_axil_rdata,
    output logic [1:0]  s_axil_rresp,
    output logic        s_axil_rvalid,
    input  logic        s_axil_rready
);
    localparam logic [1:0] RESP_OKAY = 2'b00;

    // Write path: collect AW+W, then issue B.
    logic [3:0]  aw_addr_q;
    logic [31:0] w_data_q;
    logic        aw_full, w_full;

    wire wr_fire = aw_full & w_full;
    logic        b_pending;

    assign s_axil_awready = ~aw_full;
    assign s_axil_wready  = ~w_full;
    assign s_axil_bresp   = RESP_OKAY;
    assign s_axil_bvalid  = b_pending;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            aw_full   <= 1'b0;
            w_full    <= 1'b0;
            b_pending <= 1'b0;
        end else begin
            if (s_axil_awvalid && s_axil_awready) begin
                aw_addr_q <= s_axil_awaddr;
                aw_full   <= 1'b1;
            end else if (wr_fire) begin
                aw_full <= 1'b0;
            end

            if (s_axil_wvalid && s_axil_wready) begin
                w_data_q <= s_axil_wdata;
                w_full   <= 1'b1;
            end else if (wr_fire) begin
                w_full <= 1'b0;
            end

            if (wr_fire) begin
                b_pending <= 1'b1;
            end else if (s_axil_bvalid && s_axil_bready) begin
                b_pending <= 1'b0;
            end
        end
    end

    // Register file
    logic [31:0] scratch_q;
    logic [31:0] count_q;
    logic [31:0] ctrl_q;

    wire wr_exec = wr_fire &&
        ((aw_addr_q == SMOKE_AXIL_ID_OFFSET) ||
         (aw_addr_q == SMOKE_AXIL_SCRATCH_OFFSET) ||
         (aw_addr_q == SMOKE_AXIL_COUNT_OFFSET) ||
         (aw_addr_q == SMOKE_AXIL_CTRL_OFFSET));

    wire wr_ctrl = wr_exec && (aw_addr_q == SMOKE_AXIL_CTRL_OFFSET);

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            scratch_q <= '0;
            count_q   <= '0;
            ctrl_q    <= '0;
        end else begin
            if (wr_exec) begin
                case (aw_addr_q)
                    SMOKE_AXIL_ID_OFFSET: ;  // read-only
                    SMOKE_AXIL_SCRATCH_OFFSET: scratch_q <= w_data_q;
                    SMOKE_AXIL_COUNT_OFFSET: ;  // read-only
                    SMOKE_AXIL_CTRL_OFFSET: ctrl_q <= w_data_q;
                    default: ;
                endcase
            end
            if (wr_ctrl) begin
                count_q <= count_q + 1'b1;
            end
        end
    end

    // Read path
    logic        ar_pending;
    logic [3:0]  ar_addr_q;
    logic [31:0] r_data_q;

    assign s_axil_arready = ~ar_pending;
    assign s_axil_rvalid  = ar_pending;
    assign s_axil_rresp   = RESP_OKAY;
    assign s_axil_rdata   = r_data_q;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            ar_pending <= 1'b0;
        end else begin
            if (s_axil_arvalid && s_axil_arready) begin
                ar_addr_q  <= s_axil_araddr;
                ar_pending <= 1'b1;
            end else if (s_axil_rvalid && s_axil_rready) begin
                ar_pending <= 1'b0;
            end
        end
    end

    always_comb begin
        case (ar_addr_q)
            SMOKE_AXIL_ID_OFFSET: r_data_q = ID_VALUE;
            SMOKE_AXIL_SCRATCH_OFFSET: r_data_q = scratch_q;
            SMOKE_AXIL_COUNT_OFFSET: r_data_q = count_q;
            SMOKE_AXIL_CTRL_OFFSET: r_data_q = ctrl_q;
            default: r_data_q = '0;
        endcase
    end
endmodule
