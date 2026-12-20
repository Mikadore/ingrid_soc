// Ingrid core slot v0: the flat valid/ready slot contract, implemented as a
// RAM-backed reference endpoint (docs/core-slot-v0.md).
//
// Two request channels share one 2 KiB ingrid_dpram behind port A:
//
//   imem  instruction fetch, 4 bytes, 4-byte aligned; addr[2] selects the
//         32-bit half of the 64-bit RAM word
//   dmem  load/store, 1/2/4/8 bytes at lane-aligned addresses; stores carry
//         the 8-byte lane data plus the contiguous write mask
//
// The payload bus carries full lane values: a store writes lane i to word
// byte i of the target word (wstrb selects the lanes), and a load returns
// the full 64-bit word with only the requested lanes kept.  Requests whose
// full zero-extended address misses the 0x000..0x7ff window, is
// misaligned, or carries a non-contiguous store mask produce exactly one
// fault completion with zero data and leave the RAM untouched; the checks
// run on the zero-extended address before any truncation, so high bits
// cannot alias into the window.
//
// Transaction rules: the transfer happens on the rising edge where
// valid && ready && !rst; senders hold payloads stable while stalled; one
// outstanding request per channel until its response; at most one request
// is accepted per cycle and the data channel wins a free-RAM tie; a
// response never transfers on the acceptance edge.  Reset is synchronous
// and active-high: it clears the protocol state and drops pending
// completions without reapplying them; committed stores survive it (the
// RAM has no reset).  Fabric IRQs are level-forwarded 1:1 to the
// core-side IRQ outputs (no latch, edge detection, mask, ack, or sync).

module ingrid_core_slot #(
    parameter int ADDR_WIDTH = 32  // external byte-address width, 12..64
) (
    input  logic                  clk,
    input  logic                  rst,  // synchronous, active-high

    // Instruction memory channel: 4-byte aligned fetch.
    input  logic                  imem_req_valid,
    output logic                  imem_req_ready,
    input  logic [ADDR_WIDTH-1:0] imem_req_addr,
    output logic                  imem_rsp_valid,
    input  logic                  imem_rsp_ready,
    output logic [31:0]           imem_rsp_rdata,
    output logic                  imem_rsp_fault,

    // Data memory channel: 1/2/4/8-byte load/store (size = log2(bytes)).
    input  logic                  dmem_req_valid,
    output logic                  dmem_req_ready,
    input  logic [ADDR_WIDTH-1:0] dmem_req_addr,
    input  logic                  dmem_req_write,
    input  logic [1:0]            dmem_req_size,
    input  logic [63:0]           dmem_req_wdata,
    input  logic [7:0]            dmem_req_wstrb,
    output logic                  dmem_rsp_valid,
    input  logic                  dmem_rsp_ready,
    output logic [64-1:0]         dmem_rsp_rdata,
    output logic                  dmem_rsp_fault,

    // Fabric IRQs in, core-side IRQs out (level, 1:1, no sync).
    input  logic                  fabric_irq_software,
    input  logic                  fabric_irq_timer,
    input  logic                  fabric_irq_external,
    output logic                  irq_software,
    output logic                  irq_timer,
    output logic                  irq_external
);

    // Elaboration-time parameter check (IEEE 1800-2023 elaboration system
    // task): the 2 KiB window needs at least 11 address bits, and the
    // zero-extended full-width views assume the external width is no larger
    // than the 64-bit register-file width.
    if (ADDR_WIDTH < 12 || ADDR_WIDTH > 64)
        $fatal(1, "core slot contract requires 12 <= ADDR_WIDTH <= 64");

    localparam logic [63:0] RAM_WINDOW_END = 64'd2048;  // window extent in bytes
    localparam int          RAM_WORD_ADDR_W = 8;        // 256 x 64-bit words

    // ------------------------------------------------------------------
    // Full zero-extended request views.  All validity checks run on these
    // before any bits are truncated to the RAM word index.
    // ------------------------------------------------------------------
    logic [63:0] imem_aw;
    logic [63:0] dmem_aw;
    always_comb begin
        imem_aw = '0;
        dmem_aw = '0;
        imem_aw[ADDR_WIDTH-1:0] = imem_req_addr;
        dmem_aw[ADDR_WIDTH-1:0] = dmem_req_addr;
    end

    logic [7:0] dmem_start;      // byte offset within the 8-byte lane
    logic [7:0] dmem_bytes;      // 1, 2, 4, or 8
    logic [9:0] dmem_mask_base;  // (1 << bytes) - 1
    assign dmem_start     = {5'b00000, dmem_aw[2:0]};
    assign dmem_bytes     = 8'd1 << dmem_req_size;
    // (1 << bytes) - 1: the shift's *left* operand sets the result width, so
    // a narrow literal like 3'd1 would truncate 1<<3 to 0 and lose the
    // size=3 (8-byte) case.  dmem_bytes is 1 << size, widened for the shift.
    assign dmem_mask_base = (10'd1 << {2'b00, dmem_bytes}) - 10'd1;

    // Alignment and extent use subtraction/comparison only, so a full-width
    // address near 2**64 cannot wrap the extent test.
    logic imem_align_c;
    logic imem_oor_c;
    logic imem_fault_c;
    logic dmem_align_c;
    logic dmem_oor_c;
    logic dmem_mask_ok_c;
    logic dmem_fault_c;
    assign imem_align_c = (imem_aw[1:0] == 2'b00);
    assign imem_oor_c   = (imem_aw > RAM_WINDOW_END - 64'd4);
    assign imem_fault_c = !imem_align_c || imem_oor_c;
    assign dmem_align_c = (dmem_start & (dmem_bytes - 8'd1)) == 8'd0;
    assign dmem_oor_c   = (dmem_aw > RAM_WINDOW_END - {56'd0, dmem_bytes});
    assign dmem_mask_ok_c = ((dmem_mask_base << dmem_start) == {2'b00, dmem_req_wstrb});
    assign dmem_fault_c = !dmem_align_c || dmem_oor_c || (dmem_req_write && !dmem_mask_ok_c);

    // ------------------------------------------------------------------
    // Read-pipe state (declared before its first use; Questa's single-pass
    // vlog rejects forward module-variable references).  A valid read
    // accepted at edge E sets rd_active; the word appears on ram_a_rdata
    // during E+1 and is captured into the owner's response buffer at E+1.
    // ------------------------------------------------------------------
    logic       rd_active;
    logic       rd_owner_dmem_c;
    logic       rd_imem_half;
    logic [2:0] rd_start;
    logic [1:0] rd_size;

    // ------------------------------------------------------------------
    // Accepted-request arbitration: one outstanding request per channel
    // until its response has transferred; at most one acceptance per
    // cycle, data channel wins when the RAM bank is free.
    // ------------------------------------------------------------------
    logic imem_idle_c;
    logic dmem_idle_c;
    logic imem_accept_c;
    logic dmem_accept_c;
    assign imem_idle_c  = !imem_rsp_valid && !(rd_active && !rd_owner_dmem_c);
    assign dmem_idle_c  = !dmem_rsp_valid && !(rd_active && rd_owner_dmem_c);
    assign dmem_req_ready = dmem_idle_c && !rst;
    assign imem_req_ready = imem_idle_c && !(dmem_idle_c && dmem_req_valid) && !rst;
    assign dmem_accept_c  = dmem_req_valid && dmem_req_ready;
    assign imem_accept_c  = imem_req_valid && imem_req_ready;

    // ------------------------------------------------------------------
    // Port A drive.  The RAM samples port A on the next rising edge, so the
    // request accepted at that edge is driven here combinationally; a
    // faulted request never touches the RAM.  The write address is the
    // accepted store's word index and, per the lane contract, wdata/wstrb
    // are lane-aligned as presented (byte i of wdata targets word byte i).
    // ------------------------------------------------------------------
    logic dmem_ram_c;
    logic imem_ram_c;
    assign dmem_ram_c = dmem_accept_c && !dmem_fault_c;
    assign imem_ram_c = imem_accept_c && !imem_fault_c;

    logic ram_wen;
    logic [RAM_WORD_ADDR_W-1:0] ram_addr;
    logic [63:0] ram_wdata;
    logic [7:0]  ram_wbyte;
    assign ram_wen   = dmem_ram_c && dmem_req_write && !rst;
    assign ram_addr  = dmem_ram_c ? dmem_aw[10:3]
                                  : (imem_ram_c ? imem_aw[10:3]
                                                : '0);
    assign ram_wdata = dmem_req_wdata;
    assign ram_wbyte = dmem_ram_c ? dmem_req_wstrb : 8'd0;

    // Port A is enabled only on an accepted, non-faulted request: outside
    // those cycles ram_a_rdata holds the previous read, and no request is
    // accepted while rst is high, so a read can never be sampled under
    // reset.  Port B is fully disabled with tied-off write inputs (named
    // connections; the future HPS load path attaches here).  The RAM is
    // deliberately reset-free so a committed store survives reset while the
    // endpoint's protocol state does not.
    logic [63:0] ram_a_rdata;
    logic [63:0] ram_b_rdata_unused;
    ingrid_dpram #(
        .WORDS      (256),
        .DATA_WIDTH (64)
    ) u_dpram (
        .clk       (clk),
        .a_en      (dmem_ram_c || imem_ram_c),
        .a_addr    (ram_addr),
        .a_wdata   (ram_wdata),
        .a_byte_en (ram_wbyte),
        .a_wen     (ram_wen),
        .a_rdata   (ram_a_rdata),
        .b_en      (1'b0),
        .b_addr    (8'd0),
        .b_wdata   (64'd0),
        .b_byte_en (8'd0),
        .b_wen     (1'b0),
        .b_rdata   (ram_b_rdata_unused)
    );

    // ------------------------------------------------------------------
    // Read pipe.  A valid read accepted at a rising edge puts its word on
    // ram_a_rdata one cycle later (synchronous RAM read).  rd_active marks
    // that cycle and its capture edge; the other channel may accept its
    // own read on the same edge -- the capture reads the pre-edge register
    // and port A is read-first on same-word store hazards.
    // ------------------------------------------------------------------
    logic dmem_rd_c;
    logic imem_rd_c;
    assign dmem_rd_c = dmem_ram_c && !dmem_req_write;
    assign imem_rd_c = imem_ram_c;

    // The loaded payload keeps its lane position: lane i of rdata is byte i
    // of the word, so the low-aligned lane mask is shifted to the access's
    // byte offset (8 * start bits, not start).
    logic [63:0] rd_lane_mask;  // requested lanes only, low-aligned
    logic [5:0]  rd_lane_shift; // 8 * start bits
    always_comb begin
        case (rd_size)
            2'd0:    rd_lane_mask = 64'h0000_0000_0000_00FF;
            2'd1:    rd_lane_mask = 64'h0000_0000_0000_FFFF;
            2'd2:    rd_lane_mask = 64'h0000_0000_FFFF_FFFF;
            default: rd_lane_mask = 64'hFFFF_FFFF_FFFF_FFFF;
        endcase
    end
    assign rd_lane_shift = {rd_start, 3'b000};

    always_ff @(posedge clk) begin
        if (rst) begin
            rd_active        <= 1'b0;
            rd_owner_dmem_c  <= 1'b0;
            rd_imem_half     <= 1'b0;
            rd_start         <= 3'd0;
            rd_size          <= 2'd0;
            imem_rsp_valid   <= 1'b0;
            imem_rsp_rdata   <= 32'd0;
            imem_rsp_fault   <= 1'b0;
            dmem_rsp_valid   <= 1'b0;
            dmem_rsp_rdata   <= 64'd0;
            dmem_rsp_fault   <= 1'b0;
        end else begin
            // Read pipe: set by this edge's valid-read acceptance and
            // consumed by the capture at the next edge (where a new read
            // may be accepted and re-set the flag).
            rd_active <= imem_rd_c | dmem_rd_c;
            if (dmem_rd_c) begin
                rd_owner_dmem_c <= 1'b1;
                rd_start        <= dmem_aw[2:0];
                rd_size         <= dmem_req_size;
            end else if (imem_rd_c) begin
                rd_owner_dmem_c <= 1'b0;
                rd_imem_half    <= imem_aw[2];
            end

            // Response buffers.  A faulted or stored request completes at
            // its acceptance edge; a valid read completes at its capture
            // edge; a loaded buffer holds (data and fault stable) until its
            // response handshakes, so a stalled response never blocks the
            // other channel's buffer.
            if (imem_accept_c && imem_fault_c) begin
                {imem_rsp_valid, imem_rsp_rdata, imem_rsp_fault} <= {1'b1, 32'd0, 1'b1};
            end else if (rd_active && !rd_owner_dmem_c) begin
                {imem_rsp_valid, imem_rsp_rdata, imem_rsp_fault} <=
                    {1'b1, rd_imem_half ? ram_a_rdata[63:32] : ram_a_rdata[31:0], 1'b0};
            end else if (imem_rsp_valid && imem_rsp_ready) begin
                {imem_rsp_valid, imem_rsp_rdata, imem_rsp_fault} <= {1'b0, 32'd0, 1'b0};
            end

            if (dmem_accept_c && (dmem_fault_c || dmem_req_write)) begin
                {dmem_rsp_valid, dmem_rsp_rdata, dmem_rsp_fault} <=
                    {1'b1, 64'd0, dmem_fault_c};
            end else if (rd_active && rd_owner_dmem_c) begin
                {dmem_rsp_valid, dmem_rsp_rdata, dmem_rsp_fault} <=
                    {1'b1, ram_a_rdata & (rd_lane_mask << rd_lane_shift), 1'b0};
            end else if (dmem_rsp_valid && dmem_rsp_ready) begin
                {dmem_rsp_valid, dmem_rsp_rdata, dmem_rsp_fault} <= {1'b0, 64'd0, 1'b0};
            end
        end
    end

    // Interrupts: level, 1:1, no latch/edge/mask/ack/sync.
    assign irq_software = fabric_irq_software;
    assign irq_timer    = fabric_irq_timer;
    assign irq_external = fabric_irq_external;

endmodule