// SCAFFOLD placeholder with the final port list; replaced by the mailbox
// workstream (platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv).
//
// Interface contract: docs/19-hps-boot-handoff.md section 4. This scaffold
// deliberately returns zeros so the manifest/qsys can be built while the
// implementation lands; it is NOT the boot path.
`default_nettype none
module ingrid_mailbox (
    input  logic        clk,
    input  logic        reset,

    input  logic [4:0]  s0_address,
    input  logic        s0_read,
    input  logic        s0_write,
    input  logic [63:0] s0_writedata,
    input  logic [7:0]  s0_byteenable,
    output logic [63:0] s0_readdata,

    input  logic [7:0]  s1_address,
    input  logic        s1_read,
    input  logic        s1_write,
    input  logic [31:0] s1_writedata,
    input  logic [3:0]  s1_byteenable,
    output logic [31:0] s1_readdata,

    output logic        irq
);
    always_ff @(posedge clk) begin
        if (reset) begin
            s0_readdata <= 64'b0;
            s1_readdata <= 32'b0;
            irq <= 1'b0;
        end else begin
            s0_readdata <= 64'b0;
            s1_readdata <= 32'b0;
            irq <= 1'b0;
        end
    end
endmodule
`default_nettype wire
