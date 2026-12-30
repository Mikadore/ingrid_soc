// ingrid_mailbox -- HPS <-> core boot doorbell mailbox (docs/19 §4).
//
// One register file in a single clock domain behind two Avalon-MM slave
// views:
//
//   s0  core view: 64-bit data, WORDS addressing; `s0_address` is the
//       64-bit word index 0..31 (byte offset = word index << 3).  Writes
//       merge the byte-enabled lanes; readdata is registered, so a read
//       asserted in cycle N returns its data directly after the edge that
//       ends cycle N (readLatency = 1, readWaitTime = 0, no readdatavalid,
//       no waitrequest).
//   s1  HPS view:  32-bit data, SYMBOLS (byte) addressing; register index =
//       s1_address[7:3], 32-bit half = s1_address[2] (0 = low word at the
//       byte offset, 1 = high word at offset + 4).  Writes merge the
//       byte-enabled lanes within the selected half; readdata is registered
//       the same way.  The two halves of a 64-bit register are NOT an
//       atomic pair (docs/19 §4.2).
//
// Ownership rules (hardware-enforced; docs/19 §4.3):
//   - HPS owns the four STAGING registers (ENTRY_PC, IMG_BASE, IMG_LEN,
//     REQ_META), the DOORBELL, and the W1C diagnostics in IRQ_STATUS.
//   - The core reads SHADOW copies, latched atomically when a doorbell is
//     accepted, and owns CORE_STATUS, the seq-checked ACK, and the core-to-HPS
//     notification trigger in HPS_NOTIFY (offset 0x58).
//   - HPS_NOTIFY: bit 0 is the level-sensitive `hps_pending` flag (drives
//     `irq_hps` directly from the FF), bits [63:32] hold a 32-bit monotonic
//     `hps_notify_count` (RO from HPS, incremented on every valid core W1S).
//     Core W1S (`s0_byteenable[0] && s0_writedata[0]`) sets `hps_pending` and
//     increments `hps_notify_count`; HPS W1C (`!s1_high && s1_byteenable[0] &&
//     s1_writedata[0]`) clears `hps_pending`. Simultaneous same-edge core set
//     wins over HPS W1C so events are never lost.
//   - `soft_reset` (active-high, synchronous to `clk`, driven by
//     `ingrid_bringup` during warm core restart): clears all protocol state
//     (including `hps_pending` and `hps_notify_count`) and suppresses both
//     `s0_write` and `s1_write`, while keeping the HPS `s1` read path live
//     (never stalls; `ID`/`CAPS` remain valid, cleared protocol regs read 0).
//
// Register offsets are imported from the generated package
// `ingrid_mbox_map_pkg.sv` (rendered by pybuild.mapgen from build.py) --
// never duplicate them here.

`default_nettype none

// NOTE: under `default_nettype none` Questa's vlog treats a bare
// `input logic` port as an implicit net (error vlog-2892), so the inputs
// carry an explicit `wire` net type.  The outputs stay variables
// (`output logic`): the read-data ports are assigned procedurally and
// `irq` / `irq_hps` get single continuous assignments from FFs below.
import ingrid_mbox_map_pkg::*;

module ingrid_mailbox (
    input  wire logic        clk,
    input  wire logic        reset,
    // Synchronous warm-restart clear from ingrid_bringup (same clk_0 domain).
    input  wire logic        soft_reset,

    // Core view: 64-bit, WORDS addressing (word index 0..31).
    input  wire logic [4:0]  s0_address,
    input  wire logic        s0_read,
    input  wire logic        s0_write,
    input  wire logic [63:0] s0_writedata,
    input  wire logic [7:0]  s0_byteenable,
    output logic [63:0] s0_readdata,

    // HPS view: 32-bit, SYMBOLS (byte) addressing.
    input  wire logic [7:0]  s1_address,
    input  wire logic        s1_read,
    input  wire logic        s1_write,
    input  wire logic [31:0] s1_writedata,
    input  wire logic [3:0]  s1_byteenable,
    output logic [31:0] s1_readdata,

    // Level PENDING flag (HPS -> core); crossed by Platform Designer IRQ crosser.
    output logic        irq,
    // Level HPS_NOTIFY flag (core -> HPS); direct FF output to hps_0.f2h_irq0.
    output logic        irq_hps
);

    // 64-bit register index inside the 256-byte span.  The core word
    // address *is* this index; the HPS byte address decodes to it through
    // s1_address[7:3].
    localparam logic [4:0] REG_ID             = INGRID_MBOX_ID_OFFSET[7:3];
    localparam logic [4:0] REG_CAPS           = INGRID_MBOX_CAPS_OFFSET[7:3];
    localparam logic [4:0] REG_ENTRY_PC       = INGRID_MBOX_ENTRY_PC_OFFSET[7:3];
    localparam logic [4:0] REG_IMG_BASE       = INGRID_MBOX_IMG_BASE_OFFSET[7:3];
    localparam logic [4:0] REG_IMG_LEN        = INGRID_MBOX_IMG_LEN_OFFSET[7:3];
    localparam logic [4:0] REG_REQ_META       = INGRID_MBOX_REQ_META_OFFSET[7:3];
    localparam logic [4:0] REG_DOORBELL       = INGRID_MBOX_DOORBELL_OFFSET[7:3];
    localparam logic [4:0] REG_IRQ_STATUS     = INGRID_MBOX_IRQ_STATUS_OFFSET[7:3];
    localparam logic [4:0] REG_ACK            = INGRID_MBOX_ACK_OFFSET[7:3];
    localparam logic [4:0] REG_CORE_STATUS    = INGRID_MBOX_CORE_STATUS_OFFSET[7:3];
    localparam logic [4:0] REG_DOORBELL_COUNT = INGRID_MBOX_DOORBELL_COUNT_OFFSET[7:3];
    localparam logic [4:0] REG_HPS_NOTIFY     = INGRID_MBOX_HPS_NOTIFY_OFFSET[7:3];

    // HPS byte-address decode: which 64-bit register, which 32-bit half.
    wire [4:0]  s1_index    = s1_address[7:3];
    wire        s1_high     = s1_address[2];
    // The selected HPS half widened into the 64-bit data/byte-enable domain
    // so a half write is a normal byte-enabled merge of the staging value.
    wire [63:0] s1_wdata64  = s1_high ? {s1_writedata, 32'b0}
                                      : {32'b0, s1_writedata};
    wire [7:0]  s1_be64     = s1_high ? {s1_byteenable, 4'b0}
                                      : {4'b0, s1_byteenable};

    // Merge the byte-enabled lanes of `wdata` into `current`; disabled
    // lanes keep their value (Avalon-MM write byte enables).
    function automatic logic [63:0] merge_bytes (
        input logic [63:0] current,
        input logic [7:0]  byteen,
        input logic [63:0] wdata
    );
        logic [63:0] merged;
        for (int b = 0; b < 8; b++) begin
            merged[b*8 +: 8] = byteen[b] ? wdata[b*8 +: 8] : current[b*8 +: 8];
        end
        return merged;
    endfunction

    // ------------------------------------------------------------------
    // Protocol state (single clock domain; reset or soft_reset clears all).
    // ------------------------------------------------------------------
    // HPS-writable staging registers.
    logic [63:0] stage_entry_pc;
    logic [63:0] stage_img_base;
    logic [63:0] stage_img_len;
    logic [63:0] stage_req_meta;

    // Shadow copies the core reads; latched atomically on doorbell accept.
    logic [63:0] shadow_entry_pc;
    logic [63:0] shadow_img_base;
    logic [63:0] shadow_img_len;
    logic [63:0] shadow_req_meta;

    logic        pending;         // sticky request-pending flag; drives irq
    logic [31:0] pending_seq;     // seq latched by the last accepted doorbell
    logic        overrun;         // sticky diagnostic: doorbell while pending
    logic        ack_error;       // sticky diagnostic: ack mismatch/no request

    logic [63:0] core_status;     // core-owned status word
    logic [63:0] doorbell_count;  // accepted doorbells since reset

    // Core-to-HPS notification state (independent of HPS->core doorbell).
    logic        hps_pending;      // active-high level flag; drives irq_hps
    logic [31:0] hps_notify_count; // monotonic count of core W1S events

    // Explicit core-set and HPS-W1C conditions for HPS_NOTIFY (bit 0).
    wire core_hps_notify_set = s0_write && (s0_address == REG_HPS_NOTIFY)
        && s0_byteenable[0] && s0_writedata[INGRID_MBOX_HPS_NOTIFY_PENDING_BIT];
    wire hps_notify_clear = s1_write && (s1_index == REG_HPS_NOTIFY)
        && !s1_high && s1_byteenable[0]
        && s1_writedata[INGRID_MBOX_HPS_NOTIFY_PENDING_BIT[4:0]];

    // ------------------------------------------------------------------
    // Read data selection (registered in the sequential block below).
    // ------------------------------------------------------------------
    logic [63:0] s0_read_data;
    logic [31:0] s1_read_data;

    always_comb begin
        case (s0_address)
            REG_ID:             s0_read_data = INGRID_MBOX_ID_VALUE;
            REG_CAPS:           s0_read_data = INGRID_MBOX_CAPS_VALUE;
            REG_ENTRY_PC:       s0_read_data = shadow_entry_pc;
            REG_IMG_BASE:       s0_read_data = shadow_img_base;
            REG_IMG_LEN:        s0_read_data = shadow_img_len;
            REG_REQ_META:       s0_read_data = shadow_req_meta;
            REG_DOORBELL:       s0_read_data = 64'b0;
            REG_IRQ_STATUS:     s0_read_data = {pending_seq, 29'b0,
                                                ack_error, overrun, pending};
            REG_ACK:            s0_read_data = 64'b0;
            REG_CORE_STATUS:    s0_read_data = core_status;
            REG_DOORBELL_COUNT: s0_read_data = doorbell_count;
            REG_HPS_NOTIFY:     s0_read_data = {hps_notify_count, 31'b0, hps_pending};
            default:            s0_read_data = 64'b0;
        endcase
    end

    always_comb begin
        case (s1_index)
            REG_ID:             s1_read_data = s1_high ? INGRID_MBOX_ID_VALUE[63:32]
                                                       : INGRID_MBOX_ID_VALUE[31:0];
            REG_CAPS:           s1_read_data = s1_high ? INGRID_MBOX_CAPS_VALUE[63:32]
                                                       : INGRID_MBOX_CAPS_VALUE[31:0];
            REG_ENTRY_PC:       s1_read_data = s1_high ? stage_entry_pc[63:32]
                                                       : stage_entry_pc[31:0];
            REG_IMG_BASE:       s1_read_data = s1_high ? stage_img_base[63:32]
                                                       : stage_img_base[31:0];
            REG_IMG_LEN:        s1_read_data = s1_high ? stage_img_len[63:32]
                                                       : stage_img_len[31:0];
            REG_REQ_META:       s1_read_data = s1_high ? stage_req_meta[63:32]
                                                       : stage_req_meta[31:0];
            REG_DOORBELL:       s1_read_data = 32'b0;
            REG_IRQ_STATUS:     s1_read_data = s1_high ? pending_seq
                                                       : {29'b0, ack_error, overrun, pending};
            REG_ACK:            s1_read_data = 32'b0;
            REG_CORE_STATUS:    s1_read_data = s1_high ? core_status[63:32]
                                                       : core_status[31:0];
            REG_DOORBELL_COUNT: s1_read_data = s1_high ? doorbell_count[63:32]
                                                       : doorbell_count[31:0];
            REG_HPS_NOTIFY:     s1_read_data = s1_high ? hps_notify_count
                                                       : {31'b0, hps_pending};
            default:            s1_read_data = 32'b0;
        endcase
    end

    // ------------------------------------------------------------------
    // Register file, doorbell, acknowledgement, and HPS_NOTIFY logic.
    // ------------------------------------------------------------------
    always_ff @(posedge clk) begin
        if (reset) begin
            stage_entry_pc   <= 64'b0;
            stage_img_base   <= 64'b0;
            stage_img_len    <= 64'b0;
            stage_req_meta   <= 64'b0;
            shadow_entry_pc  <= 64'b0;
            shadow_img_base  <= 64'b0;
            shadow_img_len   <= 64'b0;
            shadow_req_meta  <= 64'b0;
            pending          <= 1'b0;
            pending_seq      <= 32'b0;
            overrun          <= 1'b0;
            ack_error        <= 1'b0;
            core_status      <= 64'b0;
            doorbell_count   <= 64'b0;
            hps_pending      <= 1'b0;
            hps_notify_count <= 32'b0;
            s0_readdata      <= 64'b0;
            s1_readdata      <= 32'b0;
        end else if (soft_reset) begin
            // Warm core restart: clear all protocol state and suppress all
            // writes on both ports, while keeping HPS s1 reads live so ID and
            // CAPS remain valid and cleared registers read 0 immediately.
            stage_entry_pc   <= 64'b0;
            stage_img_base   <= 64'b0;
            stage_img_len    <= 64'b0;
            stage_req_meta   <= 64'b0;
            shadow_entry_pc  <= 64'b0;
            shadow_img_base  <= 64'b0;
            shadow_img_len   <= 64'b0;
            shadow_req_meta  <= 64'b0;
            pending          <= 1'b0;
            pending_seq      <= 32'b0;
            overrun          <= 1'b0;
            ack_error        <= 1'b0;
            core_status      <= 64'b0;
            doorbell_count   <= 64'b0;
            hps_pending      <= 1'b0;
            hps_notify_count <= 32'b0;
            s0_readdata      <= 64'b0;
            if (s1_read) begin
                case (s1_index)
                    REG_ID, REG_CAPS: s1_readdata <= s1_read_data;
                    default:          s1_readdata <= 32'b0;
                endcase
            end
        end else begin
            // Registered read path: exactly one-cycle latency; the last read
            // value holds between reads (no readdatavalid).
            if (s0_read) s0_readdata <= s0_read_data;
            if (s1_read) s1_readdata <= s1_read_data;

            // ---------------- HPS view writes: staging, doorbell, W1C ----
            if (s1_write && (s1_byteenable != 4'b0)) begin
                case (s1_index)
                    REG_ENTRY_PC: stage_entry_pc <= merge_bytes(stage_entry_pc, s1_be64, s1_wdata64);
                    REG_IMG_BASE: stage_img_base <= merge_bytes(stage_img_base, s1_be64, s1_wdata64);
                    REG_IMG_LEN:  stage_img_len  <= merge_bytes(stage_img_len,  s1_be64, s1_wdata64);
                    REG_REQ_META: stage_req_meta <= merge_bytes(stage_req_meta, s1_be64, s1_wdata64);

                    REG_DOORBELL: begin
                        if (!pending) begin
                            shadow_entry_pc <= stage_entry_pc;
                            shadow_img_base <= stage_img_base;
                            shadow_img_len  <= stage_img_len;
                            shadow_req_meta <= stage_req_meta;
                            pending         <= 1'b1;
                            pending_seq     <= stage_req_meta[63:32];
                            doorbell_count  <= doorbell_count + 64'b1;
                        end else begin
                            overrun <= 1'b1;
                        end
                    end

                    REG_IRQ_STATUS: begin
                        if (!s1_high && s1_byteenable[0]) begin
                            if (s1_writedata[1]) overrun   <= 1'b0;
                            if (s1_writedata[2]) ack_error <= 1'b0;
                        end
                    end

                    default: ; // unmapped, RO, HPS_NOTIFY (handled below), or core-owned
                endcase
            end

            // ---------------- Core view writes: ACK, CORE_STATUS ---------
            if (s0_write && (s0_byteenable != 8'b0)) begin
                case (s0_address)
                    REG_ACK: begin
                        if (pending && (s0_writedata[63:32] == pending_seq)) begin
                            pending <= 1'b0;
                        end else begin
                            ack_error <= 1'b1;
                        end
                    end

                    REG_CORE_STATUS: begin
                        core_status <= merge_bytes(core_status, s0_byteenable, s0_writedata);
                    end

                    default: ; // staging, doorbell, W1C, HPS_NOTIFY (handled below), RO
                endcase
            end

            // ---------------- Core -> HPS notification (set wins W1C) ----
            if (core_hps_notify_set) begin
                hps_pending      <= 1'b1;
                hps_notify_count <= hps_notify_count + 32'd1;
            end else if (hps_notify_clear) begin
                hps_pending <= 1'b0;
            end
        end
    end

    // Direct glitch-free FF outputs for both level interrupts.
    assign irq     = pending;
    assign irq_hps = hps_pending;

endmodule

`default_nettype wire
