// Ingrid true dual-port RAM: portable, synthesizable, byte-enabled.
//
// Two symmetric read/write ports (A and B) on one shared rising-edge clock.
// This is the memory-side building block for the SoC: in the initial system
// design port A faces Ingrid and port B faces the future HPS-to-FPGA bridge
// adapter. It is deliberately NOT an Avalon agent; the Avalon-MM agent
// adapter and the system wrapper that arbitrates the two ports are separate
// future components (docs/11-dpram.md).
//
// Port contract (identical for A and B):
//   - `*_en`      port enable: the port samples a read at the rising edge
//                 when enabled; `*_rdata` holds its value while disabled.
//   - `*_addr`    word address (byte lane i of the word maps to
//                 `[8*i +: 8]`; addresses are word indices, not bytes).
//   - `*_wen`     write enable. A write occurs only when `*_en && *_wen`;
//                 byte lane i is written when `*_byte_en[i]` is high, all
//                 other bytes of the word are preserved.
//   - `*_rdata`   registered read data, valid in the cycle AFTER an enabled
//                 read (1-cycle synchronous read latency, read-first: on a
//                 read of a word this port also writes on the same edge,
//                 `*_rdata` shows the pre-write contents of that word).
//   - a write enable asserted without any byte lane is still a write for
//     the collision rule below; drivers should not assert `*_wen` with an
//     all-zero `*_byte_en`.
//
// Unsupported input condition (cross-port same-word write collision):
//   When both ports are enabled and access the same word on the same edge
//   with a write on either port (including disjoint byte writes), the
//   result is UNDEFINED. This contract does not define which port wins and
//   does not rely on simulator ordering. A simulation-only boundary check
//   (guarded below, not synthesized hardware arbitration) stops the
//   simulation with a clear message when the condition occurs; the
//   production system wrapper must prevent the condition in hardware
//   (docs/11-dpram.md). Simultaneous reads of the same word are always
//   allowed.
//
// Reset: the RAM has no reset and never initializes or clears its contents
// (simulation contents are X/0 until first written, depending on the
// simulator). The RAM has no knowledge of any core reset; the future
// wrapper must suppress disallowed core-side writes while the core is in
// reset and quiesce in-flight writes before loading through the other port
// (docs/11-dpram.md, "load while held in reset" policy).
//
// Parameters and supported ranges (checked at elaboration):
//   WORDS       word count, power of two, >= 2.
//   DATA_WIDTH  data width in bits, multiple of 8.
//   BYTE_LANES  byte lanes, must satisfy 8*BYTE_LANES == DATA_WIDTH.
//
// Synthesis: plain inferred behavioral SystemVerilog (no vendor primitives
// or technology packages). PULP `tech_cells_generic`/`tc_sram` was
// evaluated and rejected for this contract -- see docs/11-dpram.md for the
// specific gaps and the Quartus inference status.

module ingrid_dpram #(
    parameter int WORDS = 256,
    parameter int DATA_WIDTH = 64,
    parameter int BYTE_LANES = DATA_WIDTH / 8,
    // Derived from WORDS; overriding it is not supported.  A plain
    // parameter (not a localparam) because Quartus's SystemVerilog front
    // end rejects localparam in the parameter port list.
    parameter int ADDR_W = $clog2(WORDS)
) (
    input  logic                   clk,

    // Port A
    input  logic                   a_en,
    input  logic [ADDR_W-1:0]      a_addr,
    input  logic                   a_wen,
    input  logic [DATA_WIDTH-1:0]  a_wdata,
    input  logic [BYTE_LANES-1:0]  a_byte_en,
    output logic [DATA_WIDTH-1:0]  a_rdata,

    // Port B
    input  logic                   b_en,
    input  logic [ADDR_W-1:0]      b_addr,
    input  logic                   b_wen,
    input  logic [DATA_WIDTH-1:0]  b_wdata,
    input  logic [BYTE_LANES-1:0]  b_byte_en,
    output logic [DATA_WIDTH-1:0]  b_rdata
);

    // Elaboration-time parameter checks (same idiom as ingrid_core_slot).
    // An initial block keeps Quartus's SystemVerilog front end happy: it
    // rejects both an unlabeled module-scope if and $fatal inside a
    // generate item.  Every simulator evaluates initial blocks before any
    // clocked activity, so the checks still fire on elaboration in
    // simulation and in Verilator lint.
    initial begin
        if (WORDS < 2 || (WORDS & (WORDS - 1)) != 0)
            $fatal(1, "ingrid_dpram requires WORDS >= 2 and a power of two");
        if (ADDR_W != $clog2(WORDS))
            $fatal(1, "ingrid_dpram requires ADDR_W == $clog2(WORDS)");
        if (DATA_WIDTH < 8 || DATA_WIDTH % 8 != 0)
            $fatal(1, "ingrid_dpram requires DATA_WIDTH >= 8 and a multiple of 8");
        if (8 * BYTE_LANES != DATA_WIDTH)
            $fatal(1, "ingrid_dpram requires 8*BYTE_LANES == DATA_WIDTH");
    end

    logic [DATA_WIDTH-1:0] mem [WORDS];

    // One process drives the array: an always_ff variable may not be driven
    // by more than one process (Questa vopt enforces this even when Verilator
    // tolerates it).  Each enabled port reads (registered, read-first: the
    // nonblocking read samples the pre-edge array, which is exactly the
    // read-before-write value on this port's own same-edge write) and writes
    // (byte-enabled: lane i commits when byte_en[i] is high, all other bytes
    // of the word are preserved).
    always_ff @(posedge clk) begin
        if (a_en) begin
            a_rdata <= mem[a_addr];
            if (a_wen) begin
                for (int i = 0; i < BYTE_LANES; i++) begin
                    if (a_byte_en[i]) begin
                        mem[a_addr][8*i +: 8] <= a_wdata[8*i +: 8];
                    end
                end
            end
        end
        if (b_en) begin
            b_rdata <= mem[b_addr];
            if (b_wen) begin
                for (int i = 0; i < BYTE_LANES; i++) begin
                    if (b_byte_en[i]) begin
                        mem[b_addr][8*i +: 8] <= b_wdata[8*i +: 8];
                    end
                end
            end
        end
    end

`ifndef SYNTHESIS
    // pragma translate_off
    // Simulation-only boundary check for the unsupported same-word
    // cross-port write collision (see module header). This is a checked
    // contract, not hardware arbitration: synthesis sees neither this
    // process nor any arbitration. A plain procedural $error is used (not
    // an immediate assertion) because the project's Verilator flow does not
    // compile immediate assertions by default; Verilator stops the
    // simulation on it, Questa logs the error and continues, so the
    // dedicated expected-failure test (sim/test_ingrid_dpram_collision.py)
    // treats both outcomes as the boundary flagging the condition.
    always_ff @(posedge clk) begin
        if (a_en && b_en && (a_addr == b_addr) && (a_wen || b_wen)) begin
            $error(
                "INGRID_DPRAM_COLLISION: unsupported cross-port same-word write collision (a_addr=0x%0h a_wen=%b, b_addr=0x%0h b_wen=%b); a production wrapper must prevent this condition",
                a_addr, a_wen, b_addr, b_wen
            );
        end
    end
    // pragma translate_on
`endif

endmodule
