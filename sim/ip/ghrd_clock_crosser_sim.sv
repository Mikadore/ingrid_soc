// Simulation-only wrapper around the exact generated GHRD handshake clock
// crosser module (139-bit Avalon-ST payload, matching both crosser instances
// in soc_system_mm_interconnect_0).  Used to characterize reset behavior when
// only one side of the crossing is reset while a transaction is outstanding.
module ghrd_clock_crosser_sim (
    input  logic         in_clk,
    input  logic         in_reset,
    input  logic         out_clk,
    input  logic         out_reset,

    input  logic         in_valid,
    input  logic [138:0] in_data,
    input  logic         in_startofpacket,
    input  logic         in_endofpacket,
    input  logic         in_channel,
    input  logic         in_empty,
    input  logic         in_error,
    output logic         in_ready,

    input  logic         out_ready,
    output logic         out_valid,
    output logic [138:0] out_data,
    output logic         out_startofpacket,
    output logic         out_endofpacket,
    output logic         out_channel,
    output logic         out_empty,
    output logic         out_error
);
    altera_avalon_st_handshake_clock_crosser #(
        .DATA_WIDTH          (139),
        .BITS_PER_SYMBOL     (139),
        .USE_PACKETS         (1),
        .USE_CHANNEL         (1),
        .CHANNEL_WIDTH       (1),
        .USE_ERROR           (0),
        .ERROR_WIDTH         (1),
        .VALID_SYNC_DEPTH    (2),
        .READY_SYNC_DEPTH    (2),
        .USE_OUTPUT_PIPELINE (0)
    ) u_crosser (
        .in_clk            (in_clk),
        .in_reset          (in_reset),
        .out_clk           (out_clk),
        .out_reset         (out_reset),
        .in_ready          (in_ready),
        .in_valid          (in_valid),
        .in_data           (in_data),
        .in_channel        (in_channel),
        .in_error          (in_error),
        .in_startofpacket  (in_startofpacket),
        .in_endofpacket    (in_endofpacket),
        .in_empty          (in_empty),
        .out_ready         (out_ready),
        .out_valid         (out_valid),
        .out_data          (out_data),
        .out_channel       (out_channel),
        .out_error         (out_error),
        .out_startofpacket (out_startofpacket),
        .out_endofpacket   (out_endofpacket),
        .out_empty         (out_empty)
    );
endmodule
