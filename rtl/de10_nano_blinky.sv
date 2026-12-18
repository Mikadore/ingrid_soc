// de10_nano_blinky.sv -- board-facing top for the Quartus smoke design.
//
// Port names match the constraints ported from the old ingrid-new project:
//   i_clk    -> PIN_V11   (50 MHz oscillator)
//   i_rst_n  -> PIN_AH17  (KEY[0])
//   q        -> PIN_W15   (user LED, pin taken from old project -- verify vs manual)
//   uart_txd -> PIN_Y15   (GPIO0 pin 1; tied off in this smoke design)
module de10_nano_blinky (
    input  logic i_clk,
    input  logic i_rst_n,
    output logic q,
    output logic uart_txd
);
    // KEY[0] is pressed-low; smoke_blinky expects active-low reset already.
    smoke_blinky #(.DIV(8)) u_blinky (
        .clk  (i_clk),
        .rst_n(i_rst_n),
        .led  (q)
    );

    // keep the unused UART pin defined and harmless
    assign uart_txd = 1'b1;
endmodule
