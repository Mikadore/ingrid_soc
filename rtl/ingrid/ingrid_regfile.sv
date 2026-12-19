// 32 x XLEN register file, with x0 hardwired to zero.

module ingrid_regfile #(
    parameter int XLEN = 64
) (
    input  logic              clk,
    input  logic              rst_n,
    input  logic [4:0]        a_addr,
    input  logic [4:0]        b_addr,
    output logic [XLEN-1:0]  a_data,
    output logic [XLEN-1:0]  b_data,
    input  logic [4:0]        w_addr,
    input  logic [XLEN-1:0]  w_data,
    input  logic              w_en
);
    logic [XLEN-1:0] registers [32];

    assign a_data = (a_addr == 5'd0) ? '0 : registers[a_addr];
    assign b_data = (b_addr == 5'd0) ? '0 : registers[b_addr];

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            for (int i = 0; i < 32; i++) begin
                registers[i] <= '0;
            end
        end else if (w_en && (w_addr != 5'd0)) begin
            registers[w_addr] <= w_data;
        end
    end
endmodule
