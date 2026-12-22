// Minimal HPS-visible bring-up controls for the Ingrid Spade core.
//
// Register map (byte-addressed Avalon-MM slave, 32-bit data):
//   0x00 CONTROL      W1S bit 0 CORE_RELEASE (reset 0; write 0 has no effect)
//   0x04 STATUS       bit 0 HALTED, bit 1 CORE_RELEASED (reset 0)
//   0x08 HALT_REASON  bits [2:0] captured HaltReason enum index (reset 0)
//   0x0c HALT_PC_LO   low 32 bits of captured halt PC (reset 0)
//   0x10 HALT_PC_HI   high 32 bits of captured halt PC (reset 0)
//
// The control/status registers live in the 50 MHz HPS-facing clock domain.
// The core status inputs come from the 40 MHz core domain.  The wrapper
// latches halt/reason/PC together on the core clock and holds them stable
// until reset; this block synchronizes the halt bit and waits an extra
// destination cycle before capturing the stable payload.  The release bit is
// sticky until FPGA configuration/base reset so the HPS cannot assert a
// core-only reset while an Avalon request might be outstanding.
module ingrid_bringup (
    input  logic        clk,
    input  logic        reset,

    // Stable status conduit from the 40 MHz core wrapper.
    input  logic        halt,
    input  logic [2:0]  halt_reason,
    input  logic [63:0] halt_pc,
    input  logic        core_released,

    // Sticky 50 MHz release request to the core wrapper.
    output logic        core_release,

    // Byte-addressed Avalon-MM slave (readLatency=1, no waitrequest).
    input  logic [4:0]  s0_address,
    input  logic        s0_read,
    input  logic        s0_write,
    input  logic [31:0] s0_writedata,
    input  logic [3:0]  s0_byteenable,
    output logic [31:0] s0_readdata
);
    localparam logic [4:0] REG_CONTROL     = 5'h00;
    localparam logic [4:0] REG_STATUS      = 5'h04;
    localparam logic [4:0] REG_HALT_REASON = 5'h08;
    localparam logic [4:0] REG_HALT_PC_LO  = 5'h0c;
    localparam logic [4:0] REG_HALT_PC_HI  = 5'h10;

    // First-stage synchronizer attributes mirror altera_std_synchronizer_nocut
    // so Quartus identifies the chains and does not optimize them away.
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic halt_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic halt_sync;
    logic halt_sync_d;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic released_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic released_sync;

    logic        halted_capture;
    logic [2:0]  reason_capture;
    logic [31:0] pc_lo_capture;
    logic [31:0] pc_hi_capture;

    wire control_release_write =
        s0_write && (s0_address == REG_CONTROL) &&
        s0_byteenable[0] && s0_writedata[0];

    always @(posedge clk) begin
        if (reset) begin
            core_release     <= 1'b0;
            halt_meta        <= 1'b0;
            halt_sync        <= 1'b0;
            halt_sync_d      <= 1'b0;
            released_meta    <= 1'b0;
            released_sync    <= 1'b0;
            halted_capture   <= 1'b0;
            reason_capture   <= 3'b000;
            pc_lo_capture    <= 32'b0;
            pc_hi_capture    <= 32'b0;
            s0_readdata      <= 32'b0;
        end else begin
            if (control_release_write) begin
                core_release <= 1'b1;
            end

            // Synchronize the two level indications from the core domain.
            halt_meta     <= halt;
            halt_sync     <= halt_meta;
            halt_sync_d   <= halt_sync;
            released_meta <= core_released;
            released_sync <= released_meta;

            // The wrapper holds halt_reason/halt_pc stable from the core edge
            // that asserted halt.  Capture them only after halt has passed
            // through two synchronizer flops plus one extra destination cycle,
            // so all bits are safely stable and the snapshot is coherent.
            if (halt_sync_d && !halted_capture) begin
                halted_capture <= 1'b1;
                reason_capture <= halt_reason;
                pc_lo_capture  <= halt_pc[31:0];
                pc_hi_capture  <= halt_pc[63:32];
            end

            if (s0_read) begin
                case (s0_address)
                    REG_CONTROL:     s0_readdata <= {31'b0, core_release};
                    REG_STATUS:      s0_readdata <= {30'b0, released_sync, halted_capture};
                    REG_HALT_REASON: s0_readdata <= {29'b0, reason_capture};
                    REG_HALT_PC_LO:  s0_readdata <= pc_lo_capture;
                    REG_HALT_PC_HI:  s0_readdata <= pc_hi_capture;
                    default:         s0_readdata <= 32'b0;
                endcase
            end else begin
                s0_readdata <= 32'b0;
            end
        end
    end
endmodule
