// Source/probe reset control used by the DE10-Nano GHRD.
// Parameters match the reviewed Quartus-generated hps_reset instance.
module hps_reset (
    input wire probe,
    input wire source_clk,
    output wire [2:0] source
);
    altsource_probe #(
        .enable_metastability("YES"),
        .instance_id("RST"),
        .probe_width(0),
        .sld_auto_instance_index("YES"),
        .sld_instance_index(0),
        .source_initial_value(" 0"),
        .source_width(3)
    ) source_probe (
        .probe(probe),
        .source_clk(source_clk),
        .source(source)
    );
endmodule
