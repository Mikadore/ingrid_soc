// ingrid_dpram.sv -- generic inferred true-dual-port SRAM with byte enables.
// STATUS: Verilator 5.054 lint-checked; Quartus RAM inference and
// read-during-write behavior are unverified.
//
// Provenance: replaces old-stuff/ingsoc/ip/bram/bram.v (Quartus 23.1std.1
// wizard-generated altsyncram, ported only as a black-box wrapper by
// ingsoc's ingrid_memory.sv). The old IP is tool-release-locked and
// simulator-hostile (needs altera_mf libraries); this module is plain
// synthesizable RTL targeting the same shape:
//   - port A: read/write with byte enables (data side)
//   - port B: read-only (instruction side)
// The byte-enable for-loop pattern is the standard inference idiom for
// Cyclone V M10K (matches the Quartus RAM coding guidelines).
//
// NOTES / caveats (details in README):
//   - Registered (synchronous) read on both ports -- one cycle of read
//     latency. Nothing in old-stuff ever accounted for this.
//   - Read-during-write on port A returns the OLD data (read-first);
//     verify this matches what Quartus infers for M10K.
//   - No array reset and no initialization: contents are zero in Verilator
//     by default but X in Questa; program loading needs a backdoor or an
//     initial $readmemh hook (deliberately not added yet).
//   - WORDS should be a power of two so address slicing is exact.

module ingrid_dpram #(
    parameter WORDS = 256,                      // depth in 32-bit words
    localparam ADDR_W = $clog2(WORDS)
) (
    input logic clk,

    // port A: data (read/write)
    input  logic [ADDR_W-1:0] a_addr,
    input  logic [31:0]        a_wdata,
    input  logic [3:0]         a_byte_en,
    input  logic               a_wen,
    output logic [31:0]        a_rdata,

    // port B: instruction (read-only)
    input  logic [ADDR_W-1:0] b_addr,
    output logic [31:0]       b_rdata
);
    logic [31:0] mem [WORDS];

    // port A
    always_ff @(posedge clk) begin
        if (a_wen) begin
            for (int i = 0; i < 4; i++) begin
                if (a_byte_en[i]) begin
                    mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
                end
            end
        end
        a_rdata <= mem[a_addr];
    end

    // port B
    always_ff @(posedge clk) begin
        b_rdata <= mem[b_addr];
    end

endmodule
