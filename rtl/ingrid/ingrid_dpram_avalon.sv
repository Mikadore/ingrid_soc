// Avalon-MM slave adapter for one ingrid_dpram port-B flat interface.
//
// This file provides two synthesizable modules:
//
//   ingrid_dpram_avalon_adapter -- the standalone protocol converter.  One
//       side is a 32-bit Avalon-MM slave (the future `mm_bridge_0.m0`
//       connection), the other side is exactly the port-B flat interface
//       of an `ingrid_dpram` instance (b_* signals).  The RAM itself is
//       NOT inside this module: the system wrapper owns the RAM and the
//       port-arbitration policy (docs/11-dpram.md), so port A stays free
//       for the core side.
//
//   ingrid_dpram_avalon -- a thin wiring top that instantiates one
//       `ingrid_dpram` plus one `ingrid_dpram_avalon_adapter` and passes
//       RAM port A straight through for the core side.  It is the cocotb
//       DUT for sim/test/test_ingrid_dpram_avalon.py (the runner requires
//       a top module named like the fileset) and is the natural RAM-side
//       building block for the future integration wrapper.  It enforces
//       no port-arbitration policy by itself.
//
// Verified bridge facts (read from the owner's Platform Designer output,
// /home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19-
// ingrid-working-copy/soc_system.sopcinfo, module `mm_bridge_0`, 2026-12):
//   - DATA_WIDTH = 32, SYMBOL_WIDTH = 8  -> 32-bit readdata/writedata,
//     byteenable[3:0] on the m0 master interface.
//   - ADDRESS_UNITS = SYMBOLS, bitsPerSymbol = 8 on both s0 and m0 ->
//     addresses count symbols, i.e. byte addressing; consecutive 32-bit
//     words are 4 bytes apart.
//   - MAX_BURST_SIZE = 1, BURSTCOUNT_WIDTH = 1 -> single-beat transfers
//     only; no burstcount signal.
//   - SYSINFO_ADDR_WIDTH = HDL_ADDR_WIDTH = 18, s0 addressSpan = 262144
//     -> the bridge window is 256 KiB, byte-addressed.  This adapter only
//     sees its own window: address width = clog2(WORDS)+3 (11 bits for the
//     default 256 words = 2 KiB).  Decoding the bridge window onto this
//     slave (and any base address) is the integration's job; no base
//     address is chosen here.
//   - MAX_PENDING_RESPONSES = 4 on s0 -> the bridge supports pipelined
//     reads with readdatavalid; PIPELINE_COMMAND = PIPELINE_RESPONSE = 1;
//     USE_RESPONSE = 0 (no response signals).
//   - Reset: `clk_0.clk_reset -> mm_bridge_0.reset`, synchronousEdges =
//     DEASSERT.  This module takes a synchronous, active-high `rst`
//     (same style as ingrid_core_slot); polarity/adaptation is the
//     wrapper's job.
//
// Protocol references (Avalon Interface Specifications, Altera/Intel,
// "Avalon Interface Specifications" manual, chapter 3 "Avalon Memory-
// Mapped Interfaces"; text verified against the May 2011 revision,
// mnl_avalon_spec.pdf):
//   - waitrequest: "Asserted by the slave when it is unable to respond to
//     a read or write request" and "To avoid system lockup, a slave
//     device should assert waitrequest when in reset."  This adapter
//     asserts waitrequest exactly while rst is high and never when out of
//     reset: every single-beat transfer is accepted at the presentation
//     edge (zero wait states).
//   - readdatavalid: "A slave with readdatavalid must assert this signal
//     for one cycle for each read access it has received.  There must be
//     at least one cycle of latency between acceptance of the read and
//     assertion of readdatavalid."  This adapter has a FIXED latency of
//     one cycle (see timing below).
//   - Pipelined reads: "New pipelined read transfers can be started
//     before readdata for the previous transfers is returned."  Back-to-
//     back read accepts produce consecutive, in-order readdatavalid beats.
//   - byteenable: "Each bit in byteenable corresponds to a byte in
//     writedata and readdata.  During writes, byteenables specify which
//     bytes are being written to; other bytes should be ignored by the
//     slave.  During reads ... slaves ... are free to ignore byteenables
//     during reads."  This adapter applies byteenable to writes and
//     returns the full selected 32-bit half on reads.
//
// Address mapping (Avalon byte address inside this slave's window):
//   - address[ADDR_W+2:3] = RAM word index (ADDR_W = $clog2(WORDS)).
//   - address[2] selects the 32-bit half of the 64-bit RAM word: 0 = RAM
//     byte lanes [3:0], 1 = RAM byte lanes [7:4].
//   - address[1:0] are ignored by the adapter.  The master contract
//     requires 4-byte-aligned addresses (a 32-bit Avalon master with
//     byteenable naturally issues only aligned addresses; the aligned
//     low bits are always zero).
//   - Byte-enable mapping: Avalon byteenable[n] maps to RAM byte lane
//     n + 4*address[2] (lanes [3:0] for the low half, [7:4] for the high
//     half).  Writes write only the enabled lanes and preserve the rest.
//   - Read data returns the selected 32-bit half (readdata is 32 bits
//     wide); byteenable is ignored on reads per the spec.
//
// Timing (single-beat, one shared rising-edge clock):
//   - Write: completed at the acceptance edge.  At rising edge E the
//     adapter drives b_en/b_wen/b_addr/b_wdata/b_byte_en combinationally
//     from the Avalon inputs, so the RAM commits the write at E.  No
//     waitrequest, no readdatavalid for writes.
//   - Read: at rising edge E the adapter forwards b_en/b_addr
//     combinationally, so the RAM registers the read at E; readdatavalid
//     is asserted (and readdata holds the selected half) for the master
//     at edge E+1 -- fixed 1-cycle read latency.  The half-select bit is
//     registered at acceptance (the master may change the address on the
//     next cycle for a back-to-back read).
//   - readdata is driven from the registered RAM output every cycle; it
//     is only meaningful when readdatavalid is high.
//
// Reset and quiescence:
//   - rst is synchronous, active-high.  The RAM port enables are gated
//     with !rst: no write commits during reset and no read is sampled
//     into the RAM during reset.  waitrequest is asserted during reset so
//     no transfer is accepted while rst is high (per the Avalon spec
//     quote above).
//   - load_active is high from the edge a read is accepted until the
//     edge its readdatavalid beat is delivered.  It is an observation
//     aid only: the adapter alone does NOT enforce the docs/11
//     load-while-quiescent policy.  The future wrapper must combine it
//     with core-side quiescence (HPS loads only while the core is held
//     quiescent; release waits for accepted loads) and must prevent the
//     unsupported cross-port same-word write collision of ingrid_dpram
//     (the adapter does not arbitrate the two RAM ports).
//   - A reset that arrives while a read response is pending discards that
//     response (pending state clears).  The wrapper policy must not reset
//     the adapter between an accepted load and its delivery.
//
// Parameters and supported ranges (checked at elaboration, same idiom as
// ingrid_dpram.sv: plain `parameter` + initial-block $fatal, because the
// Quartus SV front end rejects localparam in the parameter port list and
// $fatal inside generate items -- docs/11-dpram.md):
//   WORDS   RAM word count, power of two, >= 2 (default 256 = 2 KiB).
//   ADDR_W  derived from WORDS; overriding it is not supported.

module ingrid_dpram_avalon_adapter #(
    parameter int WORDS = 256,
    // Derived from WORDS; overriding it is not supported.  Plain parameter
    // for the Quartus SV front end (see header).
    parameter int ADDR_W = $clog2(WORDS)
) (
    input  logic                  clk,
    input  logic                  rst,      // synchronous, active-high

    // Avalon-MM slave (matches mm_bridge_0.m0: 32-bit data, byteenable,
    // single-beat, pipelined reads with fixed 1-cycle latency).
    input  logic [ADDR_W+2:0]     address,  // byte address in this window
    input  logic                  read,
    input  logic                  write,
    input  logic [31:0]           writedata,
    input  logic [3:0]            byteenable,
    output logic                  waitrequest,
    output logic [31:0]           readdata,
    output logic                  readdatavalid,

    // ingrid_dpram port B flat interface (the RAM is external).
    output logic                  b_en,
    output logic [ADDR_W-1:0]     b_addr,
    output logic                  b_wen,
    output logic [63:0]           b_wdata,
    output logic [7:0]            b_byte_en,
    input  logic [63:0]           b_rdata,

    // Quiescence observation: a read has been accepted but its
    // readdatavalid beat has not been delivered yet.
    output logic                  load_active
);

    // Elaboration-time parameter checks (same idiom as ingrid_dpram).
    initial begin
        if (WORDS < 2 || (WORDS & (WORDS - 1)) != 0)
            $fatal(1, "ingrid_dpram_avalon_adapter requires WORDS >= 2 and a power of two");
        if (ADDR_W != $clog2(WORDS))
            $fatal(1, "ingrid_dpram_avalon_adapter requires ADDR_W == $clog2(WORDS)");
    end

    // ---------------------------------------------------------------------------
    // Combinational forward to the RAM port B (sampled by the RAM at the
    // acceptance edge).
    //
    // read and write are mutually exclusive by the master contract (the
    // bridge never asserts both; checked in simulation below).  writedata
    // is replicated into both halves; only the byte lanes selected by the
    // mapped byte-enable commit, so the replication is invisible.
    // ---------------------------------------------------------------------------

    logic        half_sel_c;   // address[2]: 0 = RAM lanes [3:0], 1 = [7:4]
    logic        accept_read;  // read accepted at this edge
    logic        accept_write;

    assign half_sel_c   = address[2];
    assign accept_read  = !rst && read;
    assign accept_write = !rst && write;

    assign b_en      = accept_read || accept_write;
    assign b_addr    = address[ADDR_W+2:3];
    assign b_wen     = accept_write;
    assign b_wdata   = {2{writedata}};
    assign b_byte_en = half_sel_c ? {byteenable, 4'b0000} : {4'b0000, byteenable};

    // Read pipeline: one accepted read -> one readdatavalid beat one cycle
    // later.  The half-select is captured at acceptance because the master
    // may change the address on the next cycle (pipelined reads).
    logic       pending_rd;
    logic       rd_half;

    always_ff @(posedge clk) begin
        if (rst) begin
            pending_rd <= 1'b0;
            rd_half    <= 1'b0;
        end else begin
            pending_rd <= accept_read;
            rd_half    <= half_sel_c;
        end
    end

    assign readdatavalid = pending_rd;
    assign load_active   = pending_rd;
    assign readdata      = rd_half ? b_rdata[63:32] : b_rdata[31:0];

    // waitrequest: asserted only during reset so no transfer is accepted
    // while rst is high (Avalon spec: a slave should assert waitrequest
    // in reset to avoid system lockup).  Out of reset every single-beat
    // transfer is accepted immediately.
    assign waitrequest = rst;

`ifndef SYNTHESIS
    // pragma translate_off
    // Simulation-only boundary check for the unsupported input condition
    // of simultaneous read and write (the master contract requires them
    // to be mutually exclusive; the bridge never violates this).  Same
    // checked-contract idiom as the ingrid_dpram collision check: a plain
    // procedural $error so the project's Verilator flow handles it without
    // immediate-assertion compilation.
    always_ff @(posedge clk) begin
        if (!rst && read && write) begin
            $error(
                "INGRID_DPRAM_AVALON_RW: unsupported simultaneous read and write on the Avalon slave (address=0x%0h); the master contract requires read/write mutual exclusion",
                address
            );
        end
    end
    // pragma translate_on
`endif

endmodule

// -----------------------------------------------------------------------------
// Wiring top: one ingrid_dpram + one adapter; RAM port A passes straight
// through for the core side.  Cocotb DUT for
// sim/test/test_ingrid_dpram_avalon.py.  This module enforces no port
// policy: the system wrapper owns quiescence and the cross-port collision
// rule (docs/11-dpram.md).
// -----------------------------------------------------------------------------
module ingrid_dpram_avalon #(
    parameter int WORDS = 256,
    parameter int ADDR_W = $clog2(WORDS)
) (
    input  logic                  clk,
    input  logic                  rst,      // synchronous, active-high

    // Avalon-MM slave (32-bit, byte-addressed, single-beat, fixed
    // 1-cycle pipelined read latency).
    input  logic [ADDR_W+2:0]     address,
    input  logic                  read,
    input  logic                  write,
    input  logic [31:0]           writedata,
    input  logic [3:0]            byteenable,
    output logic                  waitrequest,
    output logic [31:0]           readdata,
    output logic                  readdatavalid,

    // RAM port A passthrough (core side of the future wrapper).
    input  logic                  a_en,
    input  logic [ADDR_W-1:0]     a_addr,
    input  logic                  a_wen,
    input  logic [63:0]           a_wdata,
    input  logic [7:0]            a_byte_en,
    output logic [63:0]           a_rdata,

    // Quiescence observation (see adapter header).
    output logic                  load_active
);

    logic              b_en;
    logic              b_wen;
    logic [ADDR_W-1:0] b_addr;
    logic [63:0]       b_wdata;
    logic [7:0]        b_byte_en;
    logic [63:0]       b_rdata;

    ingrid_dpram #(
        .WORDS   (WORDS),
        .ADDR_W  (ADDR_W)
    ) u_dpram (
        .clk       (clk),
        .a_en      (a_en),
        .a_addr    (a_addr),
        .a_wen     (a_wen),
        .a_wdata   (a_wdata),
        .a_byte_en (a_byte_en),
        .a_rdata   (a_rdata),
        .b_en      (b_en),
        .b_addr    (b_addr),
        .b_wen     (b_wen),
        .b_wdata   (b_wdata),
        .b_byte_en (b_byte_en),
        .b_rdata   (b_rdata)
    );

    ingrid_dpram_avalon_adapter #(
        .WORDS  (WORDS),
        .ADDR_W (ADDR_W)
    ) u_adapter (
        .clk           (clk),
        .rst           (rst),
        .address       (address),
        .read          (read),
        .write         (write),
        .writedata     (writedata),
        .byteenable    (byteenable),
        .waitrequest   (waitrequest),
        .readdata      (readdata),
        .readdatavalid (readdatavalid),
        .b_en          (b_en),
        .b_addr        (b_addr),
        .b_wen         (b_wen),
        .b_wdata       (b_wdata),
        .b_byte_en     (b_byte_en),
        .b_rdata       (b_rdata),
        .load_active   (load_active)
    );

endmodule
