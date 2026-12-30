// Portable open-source Verilator fabric top-level for Ingrid HPS-to-fabric
// end-to-end simulation (`ingrid_fabric_sim_top`).
//
// Exposes the same HPS-facing Avalon-MM slave boundaries as
// `sim/bringup/ingrid_restart_qsys_sim.sv` without any proprietary Quartus /
// Platform Designer simulation IP:
//   - `ingrid_spade_core_wrapper` (`clk_core`)
//   - `ingrid_bringup`            (`clk_hps`)
//   - `ingrid_mailbox`            (`clk_hps`, core s0 bridged from `clk_core`)
//   - `ingrid_uart_wrapper`       (`clk_core`, latency-0 Avalon-MM)
//   - `ingrid_clint_wrapper`      (`clk_core`, latency-0 Avalon-MM)
//   - 128 KiB dual-port BRAM (`bram_mem[0:16383]` x 64-bit, single `clk_hps`
//     process serving HPS `s1` directly and core `s2` via the 2-clock bridge;
//     contents retained across both warm core restart and hard `base_reset`)
//   - 3-FF `mailbox_irq` synchronizer (`clk_hps` -> `clk_core`, matching
//     `altera_irq_clock_crosser` depth 3)
//
// Hardware invariants preserved from `soc_system.qsys`:
//   - The core-side interconnect, 2-clock `clk_core` <-> `clk_hps` handshake
//     bridge, and 3-FF IRQ synchronizer receive ONLY hard `base_reset`, never
//     warm-restart soft resets (`mbox_soft_rst`/`uart_soft_rst`/`clint_soft_rst`).
//   - All 4 core-side slaves respond cleanly to normal transactions and to
//     `ingrid_spade_core_wrapper`'s 4 sequential warm-restart barrier reads
//     (`0x0000_0000`, `0x0002_0000`, `0x0002_0108`, `0x0002_0200`).
//   - Read response routing (`avm_readdatavalid`/`avm_readdata`) is driven by
//     slave response valids, never live `avm_address`.
`default_nettype none

module ingrid_fabric_sim_top (
    input  wire logic        clk_hps,
    input  wire logic        clk_core,
    input  wire logic        base_reset,

    // HPS Avalon-MM slave port to ingrid_bringup (clk_hps, 64-byte span, readLatency=1).
    input  wire logic [5:0]  bu_address,
    input  wire logic        bu_read,
    input  wire logic        bu_write,
    input  wire logic [31:0] bu_writedata,
    input  wire logic [3:0]  bu_byteenable,
    output logic [31:0]      bu_readdata,

    // HPS Avalon-MM slave port to ingrid_mailbox.s1 (clk_hps, 256-byte span, readLatency=1).
    input  wire logic [7:0]  mbox_address,
    input  wire logic        mbox_read,
    input  wire logic        mbox_write,
    input  wire logic [31:0] mbox_writedata,
    input  wire logic [3:0]  mbox_byteenable,
    output logic [31:0]      mbox_readdata,

    // HPS Avalon-MM slave port to dual-port BRAM s1 (clk_hps, 128 KiB byte-addressed, readLatency=1).
    input  wire logic [16:0] bram_s1_address,
    input  wire logic        bram_s1_read,
    input  wire logic        bram_s1_write,
    input  wire logic [31:0] bram_s1_writedata,
    input  wire logic [3:0]  bram_s1_byteenable,
    output logic [31:0]      bram_s1_readdata,

    // UART serial pins.
    input  wire logic        uart_rx,
    output logic             uart_tx,

    // Architectural register debug port on ingrid_spade_core.
    input  wire logic [4:0]  dbg_addr,
    output logic [63:0]      dbg_value,

    // Interrupt and warm-restart observation outputs.
    output logic             mailbox_irq,
    output logic             mailbox_hps_irq,
    output logic             uart_irq,
    output logic             clint_irq_software,
    output logic             clint_irq_timer,
    output logic             core_released,
    output logic             mbox_soft_rst,
    output logic             uart_soft_rst,
    output logic             clint_soft_rst
);
    // ------------------------------------------------------------------
    // Bring-up <-> Core wrapper conduits and 3-FF mailbox IRQ crosser.
    // ------------------------------------------------------------------
    logic        core_release;
    logic        restart_req;
    logic        reset_phase_go;
    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;
    logic        drain_ack;
    logic        reset_ack;
    logic [2:0]  drain_stage_gray;

    logic [2:0]  mbox_irq_sync_pipe;
    wire         mbox_irq_sync       = mbox_irq_sync_pipe[2];
    wire  [1:0]  irq_external_vector = {uart_irq, mbox_irq_sync};

    always_ff @(posedge clk_core) begin
        if (base_reset) begin
            mbox_irq_sync_pipe <= 3'b000;
        end else begin
            mbox_irq_sync_pipe <= {mbox_irq_sync_pipe[1:0], mailbox_irq};
        end
    end

    // ------------------------------------------------------------------
    // Core Avalon-MM master wires (`clk_core` domain).
    // ------------------------------------------------------------------
    logic [31:0] avm_address;
    logic        avm_read;
    logic        avm_write;
    logic [63:0] avm_writedata;
    logic [7:0]  avm_byteenable;
    logic        avm_waitrequest;
    logic [63:0] avm_readdata;
    logic        avm_readdatavalid;

    // Address map decode:
    //   0x0000_0000 .. 0x0001_FFFF : BRAM s2            (clk_hps via bridge)
    //   0x0002_0000 .. 0x0002_00FF : ingrid_mailbox.s0  (clk_hps via bridge)
    //   0x0002_0100 .. 0x0002_01FF : ingrid_uart        (clk_core direct)
    //   0x0002_0200 .. 0x0002_02FF : ingrid_clint       (clk_core direct)
    wire sel_bram       = (avm_address[31:17] == 15'd0);
    wire sel_mbox       = (avm_address[31:8]  == 24'h0002_00);
    wire sel_uart       = (avm_address[31:8]  == 24'h0002_01);
    wire sel_clint      = (avm_address[31:8]  == 24'h0002_02);
    wire sel_hps_domain = sel_bram || sel_mbox;
    wire sel_unmapped   = !(sel_bram || sel_mbox || sel_uart || sel_clint);

    // ------------------------------------------------------------------
    // 2-clock Avalon-MM toggle-handshake bridge (`clk_core` <-> `clk_hps`)
    // serving BRAM s2 and ingrid_mailbox.s0.
    //
    // Reset ONLY on hard `base_reset` (never during warm core restart).
    // Holds `avm_waitrequest=1` while the transaction crosses to `clk_hps`,
    // executes against the registered `readLatency=1` slave, captures the
    // read data on the next `clk_hps` edge (for reads), and syncs the
    // completion toggle back to `clk_core`. On the completion edge,
    // `avm_waitrequest=0` and (for reads) `avm_readdatavalid=1` simultaneously.
    // ------------------------------------------------------------------
    logic        bridge_busy;
    logic        bridge_req_tog;
    logic        bridge_ack_meta;
    logic        bridge_ack_sync;
    logic        bridge_is_mbox;
    logic        bridge_is_read;
    logic        bridge_is_write;
    logic [13:0] bridge_word_addr;
    logic [63:0] bridge_wdata;
    logic [7:0]  bridge_be;

    logic        hps_req_meta;
    logic        hps_req_sync;
    logic        hps_ack_tog;
    logic        hps_read_wait;
    logic [63:0] hps_rdata_hold;

    wire bridge_done = bridge_busy && (bridge_ack_sync == bridge_req_tog);

    always_ff @(posedge clk_core) begin
        if (base_reset) begin
            bridge_busy      <= 1'b0;
            bridge_req_tog   <= 1'b0;
            bridge_ack_meta  <= 1'b0;
            bridge_ack_sync  <= 1'b0;
            bridge_is_mbox   <= 1'b0;
            bridge_is_read   <= 1'b0;
            bridge_is_write  <= 1'b0;
            bridge_word_addr <= 14'd0;
            bridge_wdata     <= 64'd0;
            bridge_be        <= 8'd0;
        end else begin
            bridge_ack_meta <= hps_ack_tog;
            bridge_ack_sync <= bridge_ack_meta;

            if (!bridge_busy) begin
                if (sel_hps_domain && (avm_read || avm_write)) begin
                    bridge_busy      <= 1'b1;
                    bridge_req_tog   <= ~bridge_req_tog;
                    bridge_is_mbox   <= sel_mbox;
                    bridge_is_read   <= avm_read;
                    bridge_is_write  <= avm_write;
                    bridge_word_addr <= avm_address[16:3];
                    bridge_wdata     <= avm_writedata;
                    bridge_be        <= avm_byteenable;
                end
            end else if (bridge_done) begin
                bridge_busy <= 1'b0;
            end
        end
    end

    // `clk_hps` side of the handshake bridge.
    wire        hps_fire      = !base_reset && !hps_read_wait && (hps_req_sync != hps_ack_tog);
    wire        bram_s2_read  = hps_fire && !bridge_is_mbox && bridge_is_read;
    wire        bram_s2_write = hps_fire && !bridge_is_mbox && bridge_is_write;
    wire [13:0] bram_s2_addr  = bridge_word_addr;
    wire [63:0] bram_s2_wdata = bridge_wdata;
    wire [7:0]  bram_s2_be    = bridge_be;
    logic [63:0] bram_s2_readdata;

    wire [4:0]  mbox_s0_address    = bridge_word_addr[4:0];
    wire        mbox_s0_read       = hps_fire && bridge_is_mbox && bridge_is_read;
    wire        mbox_s0_write      = hps_fire && bridge_is_mbox && bridge_is_write;
    wire [63:0] mbox_s0_writedata  = bridge_wdata;
    wire [7:0]  mbox_s0_byteenable = bridge_be;
    logic [63:0] mbox_s0_readdata;

    always_ff @(posedge clk_hps) begin
        if (base_reset) begin
            hps_req_meta   <= 1'b0;
            hps_req_sync   <= 1'b0;
            hps_ack_tog    <= 1'b0;
            hps_read_wait  <= 1'b0;
            hps_rdata_hold <= 64'd0;
        end else begin
            hps_req_meta <= bridge_req_tog;
            hps_req_sync <= hps_req_meta;

            if (hps_read_wait) begin
                // `readLatency=1`: registered s0/s2 readdata is valid on the
                // cycle after the read pulse. Capture and acknowledge.
                hps_rdata_hold <= bridge_is_mbox ? mbox_s0_readdata : bram_s2_readdata;
                hps_ack_tog    <= hps_req_sync;
                hps_read_wait  <= 1'b0;
            end else if (hps_req_sync != hps_ack_tog) begin
                if (bridge_is_read) begin
                    hps_read_wait <= 1'b1;
                end else begin
                    // Write commits on this rising edge; acknowledge immediately.
                    hps_ack_tog <= hps_req_sync;
                end
            end
        end
    end

    // ------------------------------------------------------------------
    // Dual-port 128 KiB BRAM on `clk_hps` (16384 x 64-bit).
    // Retained across both warm core restart and hard `base_reset`.
    // ------------------------------------------------------------------
    logic [63:0] bram_mem [0:16383];

    initial begin
        for (int i = 0; i < 16384; i++) begin
            bram_mem[i] = 64'd0;
        end
    end

    wire [13:0] bram_s1_word_idx = bram_s1_address[16:3];
    wire        bram_s1_high     = bram_s1_address[2];
    /* verilator lint_off UNUSEDSIGNAL */
    wire [1:0]  bram_s1_unused_low = bram_s1_address[1:0];
    /* verilator lint_on UNUSEDSIGNAL */

    always_ff @(posedge clk_hps) begin
        // Core s2 port (64-bit word-addressed, byte-enabled).
        if (bram_s2_write && (bram_s2_be != 8'b0)) begin
            for (int b = 0; b < 8; b++) begin
                if (bram_s2_be[b]) begin
                    bram_mem[bram_s2_addr][8*b +: 8] <= bram_s2_wdata[8*b +: 8];
                end
            end
        end
        if (bram_s2_read) begin
            bram_s2_readdata <= bram_mem[bram_s2_addr];
        end

        // HPS s1 port (32-bit byte-addressed, byte-enabled).
        if (bram_s1_write && (bram_s1_byteenable != 4'b0)) begin
            for (int b = 0; b < 4; b++) begin
                if (bram_s1_byteenable[b]) begin
                    if (bram_s1_high) begin
                        bram_mem[bram_s1_word_idx][32 + 8*b +: 8] <= bram_s1_writedata[8*b +: 8];
                    end else begin
                        bram_mem[bram_s1_word_idx][8*b +: 8] <= bram_s1_writedata[8*b +: 8];
                    end
                end
            end
        end
        if (bram_s1_read) begin
            bram_s1_readdata <= bram_s1_high
                              ? bram_mem[bram_s1_word_idx][63:32]
                              : bram_mem[bram_s1_word_idx][31:0];
        end
    end

    // ------------------------------------------------------------------
    // Core-domain direct slaves: UART (0x0002_0100) and CLINT (0x0002_0200).
    // Both have readLatency=0 (same-edge combinational readdatavalid/readdata).
    // ------------------------------------------------------------------
    wire [7:0]  uart_s_address    = avm_address[7:0];
    wire        uart_s_read       = !base_reset && !bridge_busy && sel_uart && avm_read;
    wire        uart_s_write      = !base_reset && !bridge_busy && sel_uart && avm_write;
    wire [63:0] uart_s_writedata  = avm_writedata;
    wire [7:0]  uart_s_byteenable = avm_byteenable;
    logic [63:0] uart_s_readdata;
    logic        uart_s_waitrequest;
    logic        uart_s_readdatavalid;

    wire [7:0]  clint_s_address    = avm_address[7:0];
    wire        clint_s_read       = !base_reset && !bridge_busy && sel_clint && avm_read;
    wire        clint_s_write      = !base_reset && !bridge_busy && sel_clint && avm_write;
    wire [63:0] clint_s_writedata  = avm_writedata;
    wire [7:0]  clint_s_byteenable = avm_byteenable;
    logic [63:0] clint_s_readdata;
    logic        clint_s_waitrequest;
    logic        clint_s_readdatavalid;

    // ------------------------------------------------------------------
    // Core Avalon-MM waitrequest & response mux.
    // Read responses are muxed strictly by slave `*_rdv` signals (never live
    // `avm_address`) so in-flight responses survive bus gating during restart.
    // ------------------------------------------------------------------
    wire hps_bridge_rdv = !base_reset && bridge_done && bridge_is_read;
    wire uart_rdv       = !base_reset && uart_s_readdatavalid;
    wire clint_rdv      = !base_reset && clint_s_readdatavalid;
    wire unmapped_rdv   = !base_reset && !bridge_busy && sel_unmapped && avm_read;

    assign avm_readdatavalid = hps_bridge_rdv || uart_rdv || clint_rdv || unmapped_rdv;

    always_comb begin
        if (hps_bridge_rdv) begin
            avm_readdata = hps_rdata_hold;
        end else if (uart_rdv) begin
            avm_readdata = uart_s_readdata;
        end else if (clint_rdv) begin
            avm_readdata = clint_s_readdata;
        end else begin
            avm_readdata = 64'd0;
        end
    end

    always_comb begin
        if (base_reset) begin
            avm_waitrequest = 1'b1;
        end else if (bridge_busy) begin
            avm_waitrequest = !bridge_done;
        end else if (sel_hps_domain) begin
            avm_waitrequest = avm_read || avm_write;
        end else if (sel_uart) begin
            avm_waitrequest = uart_s_waitrequest;
        end else if (sel_clint) begin
            avm_waitrequest = clint_s_waitrequest;
        end else begin
            avm_waitrequest = 1'b0;
        end
    end

    // ------------------------------------------------------------------
    // Ingrid SoC IP instances.
    // ------------------------------------------------------------------
    ingrid_spade_core_wrapper u_wrapper (
        .clk               (clk_core),
        .rst               (base_reset),
        .core_release      (core_release),
        .restart_req       (restart_req),
        .reset_phase_go    (reset_phase_go),
        .irq_external      (irq_external_vector),
        .irq_software      (clint_irq_software),
        .irq_timer         (clint_irq_timer),
        .avm_waitrequest   (avm_waitrequest),
        .avm_readdata      (avm_readdata),
        .avm_readdatavalid (avm_readdatavalid),
        .avm_address       (avm_address),
        .avm_read          (avm_read),
        .avm_write         (avm_write),
        .avm_writedata     (avm_writedata),
        .avm_byteenable    (avm_byteenable),
        .halt              (core_halt),
        .halt_reason       (core_halt_reason),
        .halt_pc           (core_halt_pc),
        .core_released     (core_released),
        .drain_ack         (drain_ack),
        .reset_ack         (reset_ack),
        .drain_stage_gray  (drain_stage_gray),
        .uart_soft_rst     (uart_soft_rst),
        .clint_soft_rst    (clint_soft_rst),
        .dbg_addr          (dbg_addr),
        .dbg_value         (dbg_value)
    );

    ingrid_bringup u_bringup (
        .clk              (clk_hps),
        .reset            (base_reset),
        .halt             (core_halt),
        .halt_reason      (core_halt_reason),
        .halt_pc          (core_halt_pc),
        .core_released    (core_released),
        .drain_ack        (drain_ack),
        .reset_ack        (reset_ack),
        .drain_stage_gray (drain_stage_gray),
        .core_release     (core_release),
        .restart_req      (restart_req),
        .reset_phase_go   (reset_phase_go),
        .mbox_soft_rst    (mbox_soft_rst),
        .s0_address       (bu_address),
        .s0_read          (bu_read),
        .s0_write         (bu_write),
        .s0_writedata     (bu_writedata),
        .s0_byteenable    (bu_byteenable),
        .s0_readdata      (bu_readdata)
    );

    ingrid_mailbox u_mailbox (
        .clk           (clk_hps),
        .reset         (base_reset),
        .soft_reset    (mbox_soft_rst),
        .s0_address    (mbox_s0_address),
        .s0_read       (mbox_s0_read),
        .s0_write      (mbox_s0_write),
        .s0_writedata  (mbox_s0_writedata),
        .s0_byteenable (mbox_s0_byteenable),
        .s0_readdata   (mbox_s0_readdata),
        .s1_address    (mbox_address),
        .s1_read       (mbox_read),
        .s1_write      (mbox_write),
        .s1_writedata  (mbox_writedata),
        .s1_byteenable (mbox_byteenable),
        .s1_readdata   (mbox_readdata),
        .irq           (mailbox_irq),
        .irq_hps       (mailbox_hps_irq)
    );

    ingrid_uart_wrapper u_uart (
        .clk             (clk_core),
        .reset           (base_reset),
        .soft_reset      (uart_soft_rst),
        .s_address       (uart_s_address),
        .s_read          (uart_s_read),
        .s_write         (uart_s_write),
        .s_writedata     (uart_s_writedata),
        .s_byteenable    (uart_s_byteenable),
        .s_readdata      (uart_s_readdata),
        .s_waitrequest   (uart_s_waitrequest),
        .s_readdatavalid (uart_s_readdatavalid),
        .tx              (uart_tx),
        .rx              (uart_rx),
        .irq             (uart_irq)
    );

    ingrid_clint_wrapper u_clint (
        .clk             (clk_core),
        .reset           (base_reset),
        .soft_reset      (clint_soft_rst),
        .s_address       (clint_s_address),
        .s_read          (clint_s_read),
        .s_write         (clint_s_write),
        .s_writedata     (clint_s_writedata),
        .s_byteenable    (clint_s_byteenable),
        .s_readdata      (clint_s_readdata),
        .s_waitrequest   (clint_s_waitrequest),
        .s_readdatavalid (clint_s_readdatavalid),
        .irq_software    (clint_irq_software),
        .irq_timer       (clint_irq_timer)
    );
endmodule

`default_nettype wire
