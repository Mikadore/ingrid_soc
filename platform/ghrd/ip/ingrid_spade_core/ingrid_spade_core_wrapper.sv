// Platform Designer wrapper for the sequential RV64IMACSU (+ Sv39/Zicbom/
// Zicboz/Zicond/Zba/Zbb/Zbs/Zcb/Zifencei) Spade core with:
//   1. Hardware-enforced core address routing & isolation pre-interconnect:
//        - 0x8000_0000..0x83FF_FFFF (64 MiB DDR) -> Spade `ingrid_cache_l1_v0`
//          -> direct 256-bit `avm_ddr` (`hps_0.f2h_sdram0_data`, WORDS),
//          hardwired to `27'h180_0000..27'h19F_FFFF` (phys `0x3000_0000..0x33FF_FFFF`).
//        - Valid low-bus windows (BRAM 0x0..0x7FFF, mailbox 0x20000..0x200FF,
//          UART 0x20100..0x201FF, CLINT 0x20200..0x202FF, cache_ctrl
//          0x20300..0x203FF, HDMI ctrl 0x20400..0x205FF, HDMI PLL reconfig
//          0x20600..0x206FF, HDMI font RAM 0x24000..0x24FFF, HDMI cell RAM
//          0x28000..0x2FFFF, PLIC 0x0C00_0000..0x0C3F_FFFF) ->
//          `avm` (`soc_system_mm_interconnect_0`).
//        - All other 32-bit addresses -> intercepted locally (read returns 0,
//          write dropped, `err_unmapped_pulse` pulsed; zero transactions reach
//          `avm` or `avm_ddr`).
//   2. Cyclone V multi-bank DDR ordering (`dirty_bank_mask[7:0]` on
//      `ddr_offset[14:12]`):
//        - Tracks every accepted 256-bit DDR write by Cyclone V SDRAM bank.
//        - Platform DDR drain executes `cache.drain_req -> drain_ack` followed
//          by a 1-beat 256-bit readback barrier to each dirty bank (or all 8
//          banks on `maint_drain_force`), proving SDRAM commit across banks
//          even with `sdr.ctrlcfg.REORDEREN=1` (`INTER_BANK`).
//        - Automatically runs platform DDR drain before forwarding any core
//          write to HPS-visible BRAM (`0x0..0x7FFF`) or mailbox (`0x20000..0x200FF`)
//          whenever `dirty_bank_mask != 0`.
//        - FENCE and both sides of each RAM atomic request seven low-bus
//          readback barriers followed by the same dirty-bank DDR drain.
//        - FENCE.I (Zifencei) requests those seven low-bus readback barriers
//          and dirty-bank DDR drain followed by `cache.inval` (1-cycle L1
//          valid-bit clear) before acknowledging the core.
//   3. Dual-clock `ingrid_cache_ctrl` maintenance conduit (`DRAIN`,
//      `DRAIN_FORCE`, `INVAL_ALL`) serviced cleanly in both `C_HELD` and `C_RUN`.
//   4. Repeatable HPS-requested warm core restart:
//        - Quiesces any in-flight low-bus or DDR command (preserving Avalon
//          command stability), runs 7 low-bus write-commit barrier reads
//          (BRAM, mailbox, UART, CLINT, cache_ctrl, PLIC, HDMI), runs platform
//          DDR drain (`cache.drain` + dirty-bank readbacks) and `cache.inval`,
//          then asserts `core_soft_rst` and `periph_soft_rst`
//          (`uart`/`clint`/`cache_ctrl`/`plic`/`hdmi`).
//        - `ingrid_cache_l1_v0` receives ONLY hard `rst` — never pulsed during
//          warm restart.

import ingrid_bringup_map_pkg::*;
import ingrid_cache_ctrl_map_pkg::*;

module ingrid_spade_core_wrapper (
    input  wire logic         clk,
    input  wire logic         rst,

    // Control conduit from ingrid_bringup (50 MHz clk_0 -> synchronized here).
    input  wire logic         core_release,
    input  wire logic         restart_req,
    input  wire logic         reset_phase_go,

    // External interrupts from ingrid_plic (core clock domain):
    // Context 0 (Hart 0 M-mode -> mip.MEIP) and Context 1 (Hart 0 S-mode -> mip.SEIP).
    input  wire logic         irq_m_external,
    input  wire logic         irq_s_external,
    // Machine software and timer interrupts from ingrid_clint (core clock domain).
    input  wire logic         irq_software,
    input  wire logic         irq_timer,
    // Live 64-bit mtime value from ingrid_clint (core clock domain) for Zicntr `time`.
    input  wire logic [63:0]  mtime_value,

    // Low-bus Avalon-MM master (`mm_interconnect_0`: BRAM + core peripherals).
    input  wire logic         avm_waitrequest,
    input  wire logic [63:0]  avm_readdata,
    input  wire logic         avm_readdatavalid,
    output logic [31:0]       avm_address,
    output logic              avm_read,
    output logic              avm_write,
    output logic [63:0]       avm_writedata,
    output logic [7:0]        avm_byteenable,

    // Direct 256-bit Avalon-MM DDR master (`hps_0.f2h_sdram0_data`, WORDS).
    // Hardware-bounded to `0x3000_0000 .. 0x33FF_FFFF` (27'h180_0000..27'h19F_FFFF).
    input  wire logic         avm_ddr_waitrequest,
    input  wire logic [255:0] avm_ddr_readdata,
    input  wire logic         avm_ddr_readdatavalid,
    output logic [26:0]       avm_ddr_address,
    output logic [7:0]        avm_ddr_burstcount,
    output logic              avm_ddr_read,
    output logic              avm_ddr_write,
    output logic [255:0]      avm_ddr_writedata,
    output logic [31:0]       avm_ddr_byteenable,

    // Status conduit to ingrid_bringup (core clock domain -> synchronized there).
    output logic              halt,
    output logic [2:0]        halt_reason,
    output logic [63:0]       halt_pc,
    output logic              core_released,
    output logic              drain_ack,
    output logic              reset_ack,
    output logic [3:0]        drain_stage_gray,

    // Synchronous active-high warm-restart conduits to core-domain peripherals
    // (separate 1-to-1 QSys conduits driven from the same registered flop).
    output logic              uart_soft_rst,
    output logic              clint_soft_rst,
    output logic              cache_ctrl_soft_rst,
    output logic              plic_soft_rst,
    output logic              hdmi_soft_rst,

    // Maintenance & diagnostic conduit to/from ingrid_cache_ctrl (core clock).
    input  wire logic         maint_drain_req,
    input  wire logic         maint_drain_force,
    input  wire logic         maint_inval_req,
    output logic              maint_ack,
    output logic              maint_busy,
    output logic              maint_err_timeout,
    output logic              ddr_dirty,
    output logic [7:0]        dirty_bank_mask,
    output logic              err_protocol_pulse,
    output logic              err_unmapped_pulse,

    // Debug observation of the architectural register file.
    input  wire logic [4:0]   dbg_addr,
    output logic [63:0]       dbg_value
);
    // ------------------------------------------------------------------
    // Synchronizers from 50 MHz clk_0 (ingrid_bringup) into core_pll.
    // ------------------------------------------------------------------
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic release_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic release_sync;

    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic restart_req_meta;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic restart_req_sync;

    // 3-FF synchronizer strictly matching altera_irq_clock_crosser depth 3.
    (* altera_attribute = {"-name ADV_NETLIST_OPT_ALLOWED NEVER_ALLOW; -name SYNCHRONIZER_IDENTIFICATION FORCED; -name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_phase_meta0;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_phase_meta1;
    (* altera_attribute = {"-name DONT_MERGE_REGISTER ON; -name PRESERVE_REGISTER ON"} *)
    logic reset_phase_sync;

    // ------------------------------------------------------------------
    // Wrapper FSM states and maintenance/drain ownership.
    // ------------------------------------------------------------------
    typedef enum logic [4:0] {
        C_HELD              = 5'd0,
        C_RUN               = 5'd1,
        C_QUIESCE_CMD       = 5'd2,
        C_WAIT_CORE_RD      = 5'd3,
        C_BARRIER_ISSUE     = 5'd4,
        C_BARRIER_WAIT      = 5'd5,
        C_DDR_DRAIN_CACHE   = 5'd6,
        C_DDR_DRAIN_DROP    = 5'd7,
        C_DDR_BANK_ISSUE    = 5'd8,
        C_DDR_BANK_WAIT     = 5'd9,
        C_INVAL_CACHE       = 5'd10,
        C_INVAL_DROP        = 5'd11,
        C_MAINT_ACK         = 5'd12,
        C_HOLD_RESET        = 5'd13,
        C_WAIT_COMPLETE     = 5'd14,
        C_CORE_ORDER_ACK    = 5'd15,
        C_INVAL_LINE_CACHE  = 5'd16,
        C_INVAL_LINE_DROP   = 5'd17,
        C_CORE_CBO_ACK      = 5'd18
    } shim_state_t;

    typedef enum logic [2:0] {
        OWNER_NONE    = 3'd0,
        OWNER_AUTO    = 3'd1,
        OWNER_MAINT   = 3'd2,
        OWNER_RESTART = 3'd3,
        OWNER_CORE    = 3'd4,
        OWNER_CBO     = 3'd5
    } op_owner_t;

    shim_state_t shim_state;
    op_owner_t   op_owner;
    logic        core_order_inval_q;
    logic        maint_from_held;
    logic        maint_is_inval;
    logic        drain_force_q;
    logic [1:0]  cbo_op_q;
    logic        cbo_is_ddr_q;
    logic [25:0] cbo_ddr_addr_q;

    logic        core_soft_rst;
    logic        periph_soft_rst;
    logic        bus_gated;
    // Dedicated duplicate of `bus_gated` driving only the low-bus Avalon
    // address/read muxes so high fanout from `avm_writedata`/cache/control
    // stays off the latency-0 peripheral read -> `saved_fetch` path at 80 MHz.
    (* preserve, dont_merge *) logic bus_gated_addr_q;
    logic        outstanding_low_read;
    logic [2:0]  barrier_idx;
    logic [1:0]  flush_cnt;
    logic        drain_ack_q;
    logic        reset_ack_q;
    logic [3:0]  drain_stage_gray_q;

    // DDR bank-reordering barrier state (Cyclone V banks 0..7 on offset[14:12]).
    logic [7:0]  dirty_bank_mask_q;
    logic        ddr_dirty_q;
    logic [7:0]  bank_todo_q;
    logic [2:0]  drain_bank_idx_q;
    logic        ddr_wrapper_own_q;

    // Cache maintenance handshake & ingrid_cache_ctrl ack outputs.
    logic        cache_drain_req_q;
    logic        cache_inval_req_q;
    logic        cache_inval_line_req_q;
    logic        maint_ack_q;

    logic        status_halt_q;
    logic [2:0]  status_reason_q;
    logic [63:0] status_pc_q;

    logic        core_halt;
    logic [2:0]  core_halt_reason;
    logic [63:0] core_halt_pc;

    logic [31:0] core_avm_address;
    logic        core_avm_read;
    logic        core_avm_write;
    logic [63:0] core_avm_writedata;
    logic [7:0]  core_avm_byteenable;
    logic [1:0]  core_avm_pbmt;
    logic        core_avm_waitrequest;
    logic [63:0] core_avm_readdata;
    logic        core_avm_readdatavalid;
    logic [31:0] core_amo_addr;
    logic        core_order_req;
    logic        core_fence_i_req;
    wire         core_order_ack = (shim_state == C_CORE_ORDER_ACK);
    logic        core_cbo_req;
    logic [1:0]  core_cbo_op;
    wire         core_cbo_ack = (shim_state == C_CORE_CBO_ACK);

    // Spade `ingrid_cache_l1_v0` internal connections.
    logic        cache_core_waitrequest;
    logic [63:0] cache_core_readdata;
    logic        cache_core_readdatavalid;
    logic [25:0] cache_ddr_address;
    logic        cache_ddr_read;
    logic        cache_ddr_write;
    logic [255:0] cache_ddr_writedata;
    logic [31:0] cache_ddr_byteenable;
    logic        cache_drain_ack;
    logic        cache_inval_ack;
    logic        cache_inval_line_ack;
    logic        cache_busy;
    logic        cache_err_protocol;

    wire core_rst = rst | core_soft_rst;

    // ------------------------------------------------------------------
    // Helper functions (4-bit Gray code, barrier table, bank priority).
    // ------------------------------------------------------------------
    function automatic logic [3:0] bin2gray4(input logic [3:0] b);
        return b ^ {1'b0, b[3:1]};
    endfunction

    function automatic logic [31:0] barrier_addr(input logic [2:0] idx);
        case (idx)
            3'd0:    return INGRID_BARRIER_ADDR_BRAM;
            3'd1:    return INGRID_BARRIER_ADDR_MBOX;
            3'd2:    return INGRID_BARRIER_ADDR_UART;
            3'd3:    return INGRID_BARRIER_ADDR_CLINT;
            3'd4:    return INGRID_BARRIER_ADDR_CACHE_CTRL;
            3'd5:    return INGRID_BARRIER_ADDR_PLIC;
            default: return INGRID_BARRIER_ADDR_HDMI;
        endcase
    endfunction

    function automatic logic [2:0] first_set_bank(input logic [7:0] mask);
        if (mask[0])      return 3'd0;
        else if (mask[1]) return 3'd1;
        else if (mask[2]) return 3'd2;
        else if (mask[3]) return 3'd3;
        else if (mask[4]) return 3'd4;
        else if (mask[5]) return 3'd5;
        else if (mask[6]) return 3'd6;
        else              return 3'd7;
    endfunction

    function automatic logic [3:0] stage_for_state(
        input shim_state_t st,
        input op_owner_t   owner,
        input logic [2:0]  bidx,
        input logic        restart_pending
    );
        // Report live stage whenever warm restart owns the FSM OR is waiting
        // behind an active OWNER_MAINT / OWNER_AUTO DDR drain or invalidation
        // so a wedged DDR bus latches FAULT_STAGE=DRAIN_DDR instead of IDLE.
        if ((owner != OWNER_RESTART) && !restart_pending) begin
            return INGRID_BRINGUP_DRAIN_STAGE_IDLE;
        end
        case (st)
            C_QUIESCE_CMD:  return INGRID_BRINGUP_DRAIN_STAGE_QUIESCE_CMD;
            C_WAIT_CORE_RD: return INGRID_BRINGUP_DRAIN_STAGE_WAIT_CORE_RD;
            C_BARRIER_ISSUE,
            C_BARRIER_WAIT: begin
                case (bidx)
                    3'd0:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_BRAM;
                    3'd1:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_MBOX;
                    3'd2:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_UART;
                    3'd3:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_CLINT;
                    3'd4:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_CACHE_CTRL;
                    3'd5:    return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_PLIC;
                    default: return INGRID_BRINGUP_DRAIN_STAGE_BARRIER_HDMI;
                endcase
            end
            C_DDR_DRAIN_CACHE,
            C_DDR_DRAIN_DROP,
            C_DDR_BANK_ISSUE,
            C_DDR_BANK_WAIT: return INGRID_BRINGUP_DRAIN_STAGE_DRAIN_DDR;
            C_INVAL_CACHE,
            C_INVAL_DROP,
            C_INVAL_LINE_CACHE,
            C_INVAL_LINE_DROP: return INGRID_BRINGUP_DRAIN_STAGE_INVAL_CACHE;
            C_HOLD_RESET,
            C_WAIT_COMPLETE: return INGRID_BRINGUP_DRAIN_STAGE_HOLD_RESET;
            default:         return INGRID_BRINGUP_DRAIN_STAGE_IDLE;
        endcase
    endfunction

    // ------------------------------------------------------------------
    // Core physical address decoding (strict pre-interconnect isolation).
    // ------------------------------------------------------------------
    wire is_ddr = (core_avm_address >= INGRID_DDR_CORE_BASE[31:0]) &&
                  (core_avm_address <  INGRID_DDR_CORE_END[31:0]);
    wire is_bram = (core_avm_address - INGRID_BRAM_BASE) < INGRID_BRAM_SIZE;
    wire is_mbox = (core_avm_address >= INGRID_CORE_MBOX_BASE) &&
                   (core_avm_address <  INGRID_CORE_MBOX_END);
    wire is_uart = (core_avm_address >= INGRID_CORE_UART_BASE) &&
                   (core_avm_address <  INGRID_CORE_UART_END);
    wire is_clint = (core_avm_address >= INGRID_CORE_CLINT_BASE) &&
                    (core_avm_address <  INGRID_CORE_CLINT_END);
    wire is_cache_ctrl = (core_avm_address >= INGRID_CACHE_CTRL_BASE) &&
                         (core_avm_address <  INGRID_CACHE_CTRL_END);
    wire is_plic = (core_avm_address >= INGRID_CORE_PLIC_BASE) &&
                   (core_avm_address <  INGRID_CORE_PLIC_END);
    wire is_hdmi_ctrl = (core_avm_address >= INGRID_CORE_HDMI_CTRL_BASE) &&
                        (core_avm_address <  INGRID_CORE_HDMI_CTRL_END);
    wire is_hdmi_pll = (core_avm_address >= INGRID_CORE_HDMI_PLL_BASE) &&
                       (core_avm_address <  INGRID_CORE_HDMI_PLL_END);
    wire is_hdmi_font = (core_avm_address >= INGRID_CORE_HDMI_FONT_BASE) &&
                        (core_avm_address <  INGRID_CORE_HDMI_FONT_END);
    wire is_hdmi_fb = (core_avm_address >= INGRID_CORE_HDMI_FB_BASE) &&
                      (core_avm_address <  INGRID_CORE_HDMI_FB_END);

    wire is_low_valid       = is_bram || is_mbox || is_uart || is_clint || is_cache_ctrl || is_plic || is_hdmi_ctrl || is_hdmi_pll || is_hdmi_font || is_hdmi_fb;
    wire is_hps_visible_low = is_bram || is_mbox;
    wire is_unmapped        = !is_ddr && !is_low_valid;

    // Pre-bus RAM-only atomic guard computed from the core's registered
    // data_addr_r (`core_amo_addr`): permits LR/SC/AMO in BRAM and DDR only,
    // rejecting peripheral MMIO (mailbox/UART/CLINT/cache_ctrl) and unmapped
    // ranges with zero combinational loop and zero bus transactions.
    wire amo_is_bram = (core_amo_addr - INGRID_BRAM_BASE) < INGRID_BRAM_SIZE;
    wire amo_is_ddr  = (core_amo_addr >= INGRID_DDR_CORE_BASE[31:0]) &&
                       (core_amo_addr <  INGRID_DDR_CORE_END[31:0]);
    wire core_amo_allowed = amo_is_bram || amo_is_ddr;

    wire core_cmd_present   = core_avm_read || core_avm_write;
    // Svpbmt v1.0 memory type sideband from core (`00`=PMA, `01`=NC, `10`=IO).
    wire core_pbmt_uncached = (core_avm_pbmt != 2'b00);
    wire core_pbmt_io       = (core_avm_pbmt == 2'b10);
    wire io_drain_block     = ddr_dirty_q && core_pbmt_io;

    // Trigger automatic Cyclone V DDR bank drain while any DDR bank has
    // unbarriered writes (`ddr_dirty_q`, 1-bit FF shadow of `|dirty_bank_mask_q`)
    // and L1 is idle (`!cache_busy`, so an in-flight IO DDR write retires
    // cleanly through `WriteAck` without re-triggering on its own dirty bit):
    //   1. Before any core write to HPS-visible BRAM or mailbox, OR
    //   2. Before any `PBMT == IO (2'b10)` read or write to DDR or low-bus.
    // All terms launch from registered FFs (zero combinational path from waitrequest).
    wire auto_drain_needed = !bus_gated && (shim_state == C_RUN) &&
                             ddr_dirty_q && !cache_busy &&
                             ((core_avm_write && is_hps_visible_low) ||
                              (core_pbmt_io && core_cmd_present && !is_unmapped));

    // Active command flags while core bus is ungated.
    wire low_cmd_active   = !bus_gated && is_low_valid && core_cmd_present && !auto_drain_needed;
    wire low_cmd_accepted = low_cmd_active && !avm_waitrequest;
    wire ddr_cmd_active   = !bus_gated && is_ddr && core_cmd_present && !auto_drain_needed;

    wire unmapped_cmd_accept = !rst && !bus_gated &&
                               ((shim_state == C_RUN) || (shim_state == C_QUIESCE_CMD)) &&
                               is_unmapped && core_cmd_present;

    wire next_outstanding_low_read = low_cmd_accepted
        ? (core_avm_read && !avm_readdatavalid)
        : (outstanding_low_read && !avm_readdatavalid);

    wire any_cmd_stalled = (low_cmd_active && avm_waitrequest) ||
                           (ddr_cmd_active && cache_core_waitrequest);

    // ------------------------------------------------------------------
    // Low-bus Avalon-MM master (`avm` -> `mm_interconnect_0`).
    // All control terms are FFs; avm_waitrequest never feeds back.
    // ------------------------------------------------------------------
    // Low-bus reads only stall for auto-drain when `PBMT == IO` and a DDR bank
    // is dirty (`io_drain_block = ddr_dirty_q && core_pbmt_io`, 1 LUT in
    // parallel with `is_low_valid`, keeping the 8-bit bank-mask reduction off
    // latency-0 peripheral read paths).
    wire barrier_read_en = (shim_state == C_BARRIER_ISSUE);
    assign avm_address    = bus_gated_addr_q ? barrier_addr(barrier_idx) : core_avm_address;
    assign avm_read       = bus_gated_addr_q ? barrier_read_en
                                             : (!io_drain_block && is_low_valid && core_avm_read);
    assign avm_write      = bus_gated ? 1'b0
                                      : (!auto_drain_needed && is_low_valid && core_avm_write);
    assign avm_writedata  = bus_gated ? 64'b0 : core_avm_writedata;
    assign avm_byteenable = bus_gated ? 8'hFF : core_avm_byteenable;

    // ------------------------------------------------------------------
    // Direct 256-bit DDR Avalon-MM master (`avm_ddr` -> `hps_0.f2h_sdram0`).
    // Prefix bits [26:21] are hardwired to INGRID_DDR_F2SDRAM_WORD_PREFIX
    // (6'h0C -> 0x3000_0000..0x33FF_FFFF, 64 MiB).
    // ------------------------------------------------------------------
    wire [26:0] cache_f2sdram_word_addr = {
        INGRID_DDR_F2SDRAM_WORD_PREFIX[5:0],
        cache_ddr_address[25:5]
    };
    wire [26:0] barrier_f2sdram_word_addr = {
        INGRID_DDR_F2SDRAM_WORD_PREFIX[5:0],
        11'b0,
        drain_bank_idx_q[2:0],
        7'b0
    };
    wire ddr_bank_read_en = ddr_wrapper_own_q && (shim_state == C_DDR_BANK_ISSUE);

    assign avm_ddr_address    = ddr_wrapper_own_q ? barrier_f2sdram_word_addr : cache_f2sdram_word_addr;
    assign avm_ddr_burstcount = 8'd1;
    assign avm_ddr_read       = ddr_wrapper_own_q ? ddr_bank_read_en : cache_ddr_read;
    assign avm_ddr_write      = ddr_wrapper_own_q ? 1'b0             : cache_ddr_write;
    assign avm_ddr_writedata  = ddr_wrapper_own_q ? 256'b0           : cache_ddr_writedata;
    assign avm_ddr_byteenable = ddr_wrapper_own_q ? 32'hFFFF_FFFF    : cache_ddr_byteenable;

    // Suppress DDR responses toward `ingrid_cache_l1_v0` during wrapper-owned
    // bank readbacks so `cache_err_protocol` never triggers.
    wire        cache_ddr_waitrequest_in   = ddr_wrapper_own_q ? 1'b1 : avm_ddr_waitrequest;
    wire        cache_ddr_readdatavalid_in = ddr_wrapper_own_q ? 1'b0 : avm_ddr_readdatavalid;
    wire [255:0] cache_ddr_readdata_in     = avm_ddr_readdata;

    // Track accepted DDR writes by Cyclone V bank (offset[14:12]).
    wire ddr_write_accepted = !rst && !ddr_wrapper_own_q && cache_ddr_write && !avm_ddr_waitrequest;
    wire [2:0] ddr_write_bank = cache_ddr_address[14:12];

    // Bank-drain completion helpers.
    wire [7:0] bank_clear_mask = 8'h01 << drain_bank_idx_q;
    wire [7:0] bank_todo_after = bank_todo_q & ~bank_clear_mask;
    wire       ddr_bank_rd_done = ((shim_state == C_DDR_BANK_ISSUE) && !avm_ddr_waitrequest && avm_ddr_readdatavalid)
                               || ((shim_state == C_DDR_BANK_WAIT) && avm_ddr_readdatavalid);
    wire [7:0] next_dirty_bank_mask =
        ddr_write_accepted ? (dirty_bank_mask_q | (8'h01 << ddr_write_bank)) :
        ddr_bank_rd_done   ? (dirty_bank_mask_q & ~bank_clear_mask) :
                             dirty_bank_mask_q;

    // ------------------------------------------------------------------
    // Core-facing Avalon-MM response & waitrequest mux.
    // ------------------------------------------------------------------
    wire core_bus_rsp_window = (shim_state == C_RUN) ||
                               (shim_state == C_QUIESCE_CMD) ||
                               (shim_state == C_WAIT_CORE_RD);

    assign core_avm_waitrequest = bus_gated         ? 1'b1 :
                                  auto_drain_needed ? 1'b1 :
                                  is_ddr            ? cache_core_waitrequest :
                                  is_low_valid      ? avm_waitrequest :
                                                      1'b0;

    wire low_rdv_to_core      = core_bus_rsp_window && avm_readdatavalid;
    wire cache_rdv_to_core     = core_bus_rsp_window && cache_core_readdatavalid;
    wire unmapped_rdv_to_core = unmapped_cmd_accept && core_avm_read;

    assign core_avm_readdatavalid = low_rdv_to_core || cache_rdv_to_core || unmapped_rdv_to_core;
    assign core_avm_readdata      = cache_rdv_to_core     ? cache_core_readdata :
                                    unmapped_rdv_to_core ? 64'b0 :
                                                           avm_readdata;

    // ------------------------------------------------------------------
    // Main wrapper sequencer FSM (`clk`, core_pll domain).
    // ------------------------------------------------------------------
    always_ff @(posedge clk) begin
        if (rst) begin
            release_meta       <= 1'b0;
            release_sync       <= 1'b0;
            restart_req_meta   <= 1'b0;
            restart_req_sync   <= 1'b0;
            reset_phase_meta0  <= 1'b0;
            reset_phase_meta1  <= 1'b0;
            reset_phase_sync   <= 1'b0;

            shim_state         <= C_HELD;
            op_owner           <= OWNER_NONE;
            core_order_inval_q <= 1'b0;
            maint_from_held    <= 1'b0;
            maint_is_inval     <= 1'b0;
            drain_force_q      <= 1'b0;
            cbo_op_q           <= 2'd0;
            cbo_is_ddr_q       <= 1'b0;
            cbo_ddr_addr_q     <= 26'd0;

            core_soft_rst      <= 1'b1;
            periph_soft_rst    <= 1'b0;
            bus_gated          <= 1'b1;
            bus_gated_addr_q   <= 1'b1;
            outstanding_low_read <= 1'b0;
            barrier_idx        <= 3'd0;
            flush_cnt          <= 2'd0;
            drain_ack_q        <= 1'b0;
            reset_ack_q        <= 1'b0;
            drain_stage_gray_q <= bin2gray4(INGRID_BRINGUP_DRAIN_STAGE_IDLE);

            dirty_bank_mask_q  <= 8'h00;
            ddr_dirty_q        <= 1'b0;
            bank_todo_q        <= 8'h00;
            drain_bank_idx_q   <= 3'd0;
            ddr_wrapper_own_q  <= 1'b0;
            cache_drain_req_q      <= 1'b0;
            cache_inval_req_q      <= 1'b0;
            cache_inval_line_req_q <= 1'b0;
            maint_ack_q            <= 1'b0;

            status_halt_q      <= 1'b0;
            status_reason_q    <= 3'b000;
            status_pc_q        <= 64'b0;
        end else begin
            // Synchronize clk_0 control levels into core_pll.
            release_meta      <= core_release;
            release_sync      <= release_meta;
            restart_req_meta  <= restart_req;
            restart_req_sync  <= restart_req_meta;
            reset_phase_meta0 <= reset_phase_go;
            reset_phase_meta1 <= reset_phase_meta0;
            reset_phase_sync  <= reset_phase_meta1;

            // Legacy coherent halt snapshot (cleared when entering reset).
            if (!core_soft_rst && !status_halt_q && core_halt) begin
                status_halt_q   <= 1'b1;
                status_reason_q <= core_halt_reason;
                status_pc_q     <= core_halt_pc;
            end

            // Track accepted DDR writes by Cyclone V SDRAM bank; clear on bank barrier completion.
            dirty_bank_mask_q <= next_dirty_bank_mask;
            ddr_dirty_q       <= |next_dirty_bank_mask;

            // Registered 4-bit Gray-coded warm-restart drain stage for clk_0 sampling.
            drain_stage_gray_q <= bin2gray4(
                stage_for_state(shim_state, op_owner, barrier_idx, restart_req_sync)
            );

            case (shim_state)
                C_HELD: begin
                    core_soft_rst        <= 1'b1;
                    periph_soft_rst      <= 1'b0;
                    bus_gated            <= 1'b1;
                    bus_gated_addr_q     <= 1'b1;
                    outstanding_low_read <= 1'b0;
                    drain_ack_q          <= 1'b0;
                    reset_ack_q          <= 1'b0;
                    ddr_wrapper_own_q      <= 1'b0;
                    cache_drain_req_q      <= 1'b0;
                    cache_inval_req_q      <= 1'b0;
                    cache_inval_line_req_q <= 1'b0;
                    maint_ack_q            <= 1'b0;
                    op_owner             <= OWNER_NONE;
                    core_order_inval_q   <= 1'b0;

                    if (restart_req_sync) begin
                        op_owner    <= OWNER_RESTART;
                        barrier_idx <= 3'd0;
                        shim_state  <= C_BARRIER_ISSUE;
                    end else if (maint_drain_req) begin
                        op_owner         <= OWNER_MAINT;
                        maint_from_held  <= 1'b1;
                        maint_is_inval   <= 1'b0;
                        drain_force_q    <= maint_drain_force;
                        cache_drain_req_q <= 1'b1;
                        shim_state       <= C_DDR_DRAIN_CACHE;
                    end else if (maint_inval_req) begin
                        op_owner         <= OWNER_MAINT;
                        maint_from_held  <= 1'b1;
                        maint_is_inval   <= 1'b1;
                        cache_inval_req_q <= 1'b1;
                        shim_state       <= C_INVAL_CACHE;
                    end else if (release_sync) begin
                        core_soft_rst    <= 1'b0;
                        bus_gated        <= 1'b0;
                        bus_gated_addr_q <= 1'b0;
                        shim_state       <= C_RUN;
                    end
                end

                C_RUN: begin
                    op_owner             <= OWNER_NONE;
                    core_order_inval_q     <= 1'b0;
                    ddr_wrapper_own_q      <= 1'b0;
                    cache_drain_req_q      <= 1'b0;
                    cache_inval_req_q      <= 1'b0;
                    cache_inval_line_req_q <= 1'b0;
                    maint_ack_q            <= 1'b0;
                    outstanding_low_read <= next_outstanding_low_read;

                    if (restart_req_sync) begin
                        op_owner <= OWNER_RESTART;
                        if (any_cmd_stalled) begin
                            bus_gated        <= 1'b0;
                            bus_gated_addr_q <= 1'b0;
                            shim_state       <= C_QUIESCE_CMD;
                        end else begin
                            bus_gated        <= 1'b1;
                            bus_gated_addr_q <= 1'b1;
                            if (next_outstanding_low_read) begin
                                shim_state <= C_WAIT_CORE_RD;
                            end else begin
                                barrier_idx <= 3'd0;
                                shim_state  <= C_BARRIER_ISSUE;
                            end
                        end
                    end else if (maint_drain_req || maint_inval_req) begin
                        op_owner        <= OWNER_MAINT;
                        maint_from_held <= 1'b0;
                        maint_is_inval  <= !maint_drain_req;
                        drain_force_q   <= maint_drain_req && maint_drain_force;
                        if (any_cmd_stalled) begin
                            bus_gated        <= 1'b0;
                            bus_gated_addr_q <= 1'b0;
                            shim_state       <= C_QUIESCE_CMD;
                        end else begin
                            bus_gated        <= 1'b1;
                            bus_gated_addr_q <= 1'b1;
                            if (next_outstanding_low_read) begin
                                shim_state <= C_WAIT_CORE_RD;
                            end else if (maint_drain_req) begin
                                cache_drain_req_q <= 1'b1;
                                shim_state       <= C_DDR_DRAIN_CACHE;
                            end else begin
                                cache_inval_req_q <= 1'b1;
                                shim_state       <= C_INVAL_CACHE;
                            end
                        end
                    end else if (core_order_req) begin
                        // The core is quiescent while requesting an ISA ordering
                        // barrier (`FENCE`, atomic, or `FENCE.I`). Complete all
                        // posted low-bus writes, then all dirty DDR banks, and
                        // (for `FENCE.I`, qualified by `core_fence_i_req`)
                        // invalidate L1 before acknowledging it.
                        op_owner           <= OWNER_CORE;
                        core_order_inval_q <= core_fence_i_req;
                        bus_gated          <= 1'b1;
                        bus_gated_addr_q   <= 1'b1;
                        barrier_idx        <= 3'd0;
                        shim_state         <= C_BARRIER_ISSUE;
                    end else if (core_cbo_req) begin
                        // Zicbom (v1.0) cache-block management (core_cbo_op:
                        // 1=inval, 2=clean, 3=flush; address pre-validated RAM).
                        op_owner         <= OWNER_CBO;
                        bus_gated        <= 1'b1;
                        bus_gated_addr_q <= 1'b1;
                        drain_force_q  <= 1'b0;
                        cbo_op_q       <= core_cbo_op;
                        cbo_is_ddr_q   <= amo_is_ddr;
                        cbo_ddr_addr_q <= {core_amo_addr[25:5], 5'b0};
                        if (amo_is_ddr) begin
                            if (core_cbo_op == 2'd1) begin
                                // DDR cbo.inval: targeted L1 line inval only (zero DDR traffic).
                                cache_inval_line_req_q <= 1'b1;
                                shim_state             <= C_INVAL_LINE_CACHE;
                            end else begin
                                // DDR cbo.clean (2) / cbo.flush (3): drain dirty DDR banks first;
                                // cbo.flush follows drain with targeted L1 line inval.
                                cache_drain_req_q <= 1'b1;
                                shim_state        <= C_DDR_DRAIN_CACHE;
                            end
                        end else begin
                            if (core_cbo_op == 2'd1) begin
                                // Uncached BRAM cbo.inval: L1 no-op.
                                shim_state <= C_CORE_CBO_ACK;
                            end else begin
                                // Uncached BRAM cbo.clean / cbo.flush: platform ordering barrier.
                                barrier_idx <= 3'd0;
                                shim_state  <= C_BARRIER_ISSUE;
                            end
                        end
                    end else if (auto_drain_needed) begin
                        // Core attempted a write to HPS-visible BRAM or mailbox
                        // while DDR banks have unbarriered writes: drain first.
                        op_owner          <= OWNER_AUTO;
                        drain_force_q     <= 1'b0;
                        bus_gated         <= 1'b1;
                        bus_gated_addr_q  <= 1'b1;
                        cache_drain_req_q <= 1'b1;
                        shim_state        <= C_DDR_DRAIN_CACHE;
                    end
                end

                C_QUIESCE_CMD: begin
                    outstanding_low_read <= next_outstanding_low_read;
                    // Upgrade pending maintenance quiesce to warm restart if requested.
                    if (restart_req_sync) begin
                        op_owner <= OWNER_RESTART;
                    end
                    if (!any_cmd_stalled) begin
                        bus_gated        <= 1'b1;
                        bus_gated_addr_q <= 1'b1;
                        if (next_outstanding_low_read) begin
                            shim_state <= C_WAIT_CORE_RD;
                        end else if (restart_req_sync || (op_owner == OWNER_RESTART)) begin
                            op_owner    <= OWNER_RESTART;
                            barrier_idx <= 3'd0;
                            shim_state  <= C_BARRIER_ISSUE;
                        end else if (maint_is_inval) begin
                            cache_inval_req_q <= 1'b1;
                            shim_state       <= C_INVAL_CACHE;
                        end else begin
                            cache_drain_req_q <= 1'b1;
                            shim_state       <= C_DDR_DRAIN_CACHE;
                        end
                    end
                end

                C_WAIT_CORE_RD: begin
                    if (restart_req_sync) begin
                        op_owner <= OWNER_RESTART;
                    end
                    if (avm_readdatavalid || !outstanding_low_read) begin
                        outstanding_low_read <= 1'b0;
                        if (restart_req_sync || (op_owner == OWNER_RESTART)) begin
                            op_owner    <= OWNER_RESTART;
                            barrier_idx <= 3'd0;
                            shim_state  <= C_BARRIER_ISSUE;
                        end else if (maint_is_inval) begin
                            cache_inval_req_q <= 1'b1;
                            shim_state       <= C_INVAL_CACHE;
                        end else begin
                            cache_drain_req_q <= 1'b1;
                            shim_state       <= C_DDR_DRAIN_CACHE;
                        end
                    end
                end

                // 7 sequential low-bus write-commit barrier reads (BRAM, MBOX, UART, CLINT, CACHE_CTRL, PLIC, HDMI).
                C_BARRIER_ISSUE: begin
                    if (!avm_waitrequest) begin
                        if (avm_readdatavalid) begin
                            if (barrier_idx == 3'd6) begin
                                drain_force_q    <= 1'b0;
                                cache_drain_req_q <= 1'b1;
                                shim_state       <= C_DDR_DRAIN_CACHE;
                            end else begin
                                barrier_idx <= barrier_idx + 3'd1;
                                shim_state  <= C_BARRIER_ISSUE;
                            end
                        end else begin
                            shim_state <= C_BARRIER_WAIT;
                        end
                    end
                end

                C_BARRIER_WAIT: begin
                    if (avm_readdatavalid) begin
                        if (barrier_idx == 3'd6) begin
                            drain_force_q    <= 1'b0;
                            cache_drain_req_q <= 1'b1;
                            shim_state       <= C_DDR_DRAIN_CACHE;
                        end else begin
                            barrier_idx <= barrier_idx + 3'd1;
                            shim_state  <= C_BARRIER_ISSUE;
                        end
                    end
                end

                // Shared Platform DDR Drain: (1) 4-phase cache.drain, (2) per-dirty-bank readbacks.
                C_DDR_DRAIN_CACHE: begin
                    cache_drain_req_q <= 1'b1;
                    if (cache_drain_ack) begin
                        cache_drain_req_q <= 1'b0;
                        bank_todo_q      <= drain_force_q ? 8'hFF : dirty_bank_mask_q;
                        shim_state       <= C_DDR_DRAIN_DROP;
                    end
                end

                C_DDR_DRAIN_DROP: begin
                    cache_drain_req_q <= 1'b0;
                    if (!cache_drain_ack) begin
                        if (bank_todo_q != 8'h00) begin
                            drain_bank_idx_q  <= first_set_bank(bank_todo_q);
                            ddr_wrapper_own_q <= 1'b1;
                            shim_state        <= C_DDR_BANK_ISSUE;
                        end else begin
                            ddr_wrapper_own_q <= 1'b0;
                            case (op_owner)
                                OWNER_RESTART: begin
                                    cache_inval_req_q <= 1'b1;
                                    shim_state       <= C_INVAL_CACHE;
                                end
                                OWNER_MAINT: begin
                                    maint_ack_q <= 1'b1;
                                    shim_state  <= C_MAINT_ACK;
                                end
                                OWNER_CORE: begin
                                    if (core_order_inval_q) begin
                                        cache_inval_req_q <= 1'b1;
                                        shim_state        <= C_INVAL_CACHE;
                                    end else begin
                                        shim_state        <= C_CORE_ORDER_ACK;
                                    end
                                end
                                OWNER_CBO: begin
                                    if (cbo_is_ddr_q && (cbo_op_q == 2'd3)) begin
                                        cache_inval_line_req_q <= 1'b1;
                                        shim_state             <= C_INVAL_LINE_CACHE;
                                    end else begin
                                        shim_state <= C_CORE_CBO_ACK;
                                    end
                                end
                                default: begin // OWNER_AUTO
                                    if (restart_req_sync) begin
                                        op_owner    <= OWNER_RESTART;
                                        barrier_idx <= 3'd0;
                                        shim_state  <= C_BARRIER_ISSUE;
                                    end else begin
                                        op_owner         <= OWNER_NONE;
                                        bus_gated        <= 1'b0;
                                        bus_gated_addr_q <= 1'b0;
                                        shim_state       <= C_RUN;
                                    end
                                end
                            endcase
                        end
                    end
                end

                C_DDR_BANK_ISSUE: begin
                    ddr_wrapper_own_q <= 1'b1;
                    if (!avm_ddr_waitrequest) begin
                        if (avm_ddr_readdatavalid) begin
                            bank_todo_q <= bank_todo_after;
                            if (bank_todo_after != 8'h00) begin
                                drain_bank_idx_q <= first_set_bank(bank_todo_after);
                                shim_state       <= C_DDR_BANK_ISSUE;
                            end else begin
                                ddr_wrapper_own_q <= 1'b0;
                                case (op_owner)
                                    OWNER_RESTART: begin
                                        cache_inval_req_q <= 1'b1;
                                        shim_state       <= C_INVAL_CACHE;
                                    end
                                    OWNER_MAINT: begin
                                        maint_ack_q <= 1'b1;
                                        shim_state  <= C_MAINT_ACK;
                                    end
                                    OWNER_CORE: begin
                                        if (core_order_inval_q) begin
                                            cache_inval_req_q <= 1'b1;
                                            shim_state        <= C_INVAL_CACHE;
                                        end else begin
                                            shim_state        <= C_CORE_ORDER_ACK;
                                        end
                                    end
                                    OWNER_CBO: begin
                                        if (cbo_is_ddr_q && (cbo_op_q == 2'd3)) begin
                                            cache_inval_line_req_q <= 1'b1;
                                            shim_state             <= C_INVAL_LINE_CACHE;
                                        end else begin
                                            shim_state <= C_CORE_CBO_ACK;
                                        end
                                    end
                                    default: begin // OWNER_AUTO
                                        if (restart_req_sync) begin
                                            op_owner    <= OWNER_RESTART;
                                            barrier_idx <= 3'd0;
                                            shim_state  <= C_BARRIER_ISSUE;
                                        end else begin
                                            op_owner         <= OWNER_NONE;
                                            bus_gated        <= 1'b0;
                                            bus_gated_addr_q <= 1'b0;
                                            shim_state       <= C_RUN;
                                        end
                                    end
                                endcase
                            end
                        end else begin
                            shim_state <= C_DDR_BANK_WAIT;
                        end
                    end
                end

                C_DDR_BANK_WAIT: begin
                    ddr_wrapper_own_q <= 1'b1;
                    if (avm_ddr_readdatavalid) begin
                        bank_todo_q <= bank_todo_after;
                        if (bank_todo_after != 8'h00) begin
                            drain_bank_idx_q <= first_set_bank(bank_todo_after);
                            shim_state       <= C_DDR_BANK_ISSUE;
                        end else begin
                            ddr_wrapper_own_q <= 1'b0;
                            case (op_owner)
                                OWNER_RESTART: begin
                                    cache_inval_req_q <= 1'b1;
                                    shim_state       <= C_INVAL_CACHE;
                                end
                                OWNER_MAINT: begin
                                    maint_ack_q <= 1'b1;
                                    shim_state  <= C_MAINT_ACK;
                                end
                                OWNER_CORE: begin
                                    if (core_order_inval_q) begin
                                        cache_inval_req_q <= 1'b1;
                                        shim_state        <= C_INVAL_CACHE;
                                    end else begin
                                        shim_state        <= C_CORE_ORDER_ACK;
                                    end
                                end
                                OWNER_CBO: begin
                                    if (cbo_is_ddr_q && (cbo_op_q == 2'd3)) begin
                                        cache_inval_line_req_q <= 1'b1;
                                        shim_state             <= C_INVAL_LINE_CACHE;
                                    end else begin
                                        shim_state <= C_CORE_CBO_ACK;
                                    end
                                end
                                default: begin // OWNER_AUTO
                                    if (restart_req_sync) begin
                                        op_owner    <= OWNER_RESTART;
                                        barrier_idx <= 3'd0;
                                        shim_state  <= C_BARRIER_ISSUE;
                                    end else begin
                                        op_owner         <= OWNER_NONE;
                                        bus_gated        <= 1'b0;
                                        bus_gated_addr_q <= 1'b0;
                                        shim_state       <= C_RUN;
                                    end
                                end
                            endcase
                        end
                    end
                end

                C_CORE_ORDER_ACK: begin
                    // Four-phase handshake: keep the bus gated until the core
                    // observes the acknowledgement and drops its request.
                    if (!core_order_req) begin
                        op_owner           <= OWNER_NONE;
                        core_order_inval_q <= 1'b0;
                        bus_gated          <= 1'b0;
                        bus_gated_addr_q   <= 1'b0;
                        shim_state         <= C_RUN;
                    end
                end

                // Targeted 4-phase L1 cache single-line invalidate (Zicbom).
                C_INVAL_LINE_CACHE: begin
                    cache_inval_line_req_q <= 1'b1;
                    if (cache_inval_line_ack) begin
                        cache_inval_line_req_q <= 1'b0;
                        shim_state             <= C_INVAL_LINE_DROP;
                    end
                end

                C_INVAL_LINE_DROP: begin
                    cache_inval_line_req_q <= 1'b0;
                    if (!cache_inval_line_ack) begin
                        shim_state <= C_CORE_CBO_ACK;
                    end
                end

                C_CORE_CBO_ACK: begin
                    // Four-phase handshake for Zicbom cbo.{inval,clean,flush}.
                    if (!core_cbo_req) begin
                        op_owner         <= OWNER_NONE;
                        bus_gated        <= 1'b0;
                        bus_gated_addr_q <= 1'b0;
                        shim_state       <= C_RUN;
                    end
                end

                // Shared 4-phase L1 cache invalidate-all handshake.
                C_INVAL_CACHE: begin
                    cache_inval_req_q <= 1'b1;
                    if (cache_inval_ack) begin
                        cache_inval_req_q <= 1'b0;
                        shim_state       <= C_INVAL_DROP;
                    end
                end

                C_INVAL_DROP: begin
                    cache_inval_req_q <= 1'b0;
                    if (!cache_inval_ack) begin
                        if (op_owner == OWNER_RESTART) begin
                            core_soft_rst   <= 1'b1;
                            periph_soft_rst <= 1'b1;
                            drain_ack_q     <= 1'b1;
                            flush_cnt       <= 2'd0;
                            status_halt_q   <= 1'b0;
                            status_reason_q <= 3'b000;
                            status_pc_q     <= 64'b0;
                            shim_state      <= C_HOLD_RESET;
                        end else if (op_owner == OWNER_CORE) begin
                            core_order_inval_q <= 1'b0;
                            shim_state         <= C_CORE_ORDER_ACK;
                        end else begin
                            maint_ack_q <= 1'b1;
                            shim_state  <= C_MAINT_ACK;
                        end
                    end
                end

                C_MAINT_ACK: begin
                    maint_ack_q <= 1'b1;
                    if ((!maint_is_inval && !maint_drain_req) ||
                        (maint_is_inval && !maint_inval_req)) begin
                        maint_ack_q <= 1'b0;
                        if (restart_req_sync) begin
                            op_owner    <= OWNER_RESTART;
                            barrier_idx <= 3'd0;
                            shim_state  <= C_BARRIER_ISSUE;
                        end else if (maint_from_held) begin
                            op_owner   <= OWNER_NONE;
                            shim_state <= C_HELD;
                        end else begin
                            op_owner         <= OWNER_NONE;
                            bus_gated        <= 1'b0;
                            bus_gated_addr_q <= 1'b0;
                            shim_state       <= C_RUN;
                        end
                    end
                end

                C_HOLD_RESET: begin
                    core_soft_rst    <= 1'b1;
                    periph_soft_rst  <= 1'b1;
                    bus_gated        <= 1'b1;
                    bus_gated_addr_q <= 1'b1;
                    drain_ack_q      <= 1'b1;
                    if (reset_phase_sync) begin
                        // 3-FF sync + 2 extra hold cycles (>= 5 core_pll edges
                        // after ingrid_mailbox.irq went 0 > 3-FF IRQ crosser).
                        if (flush_cnt == 2'd2) begin
                            periph_soft_rst <= 1'b0;
                            reset_ack_q     <= 1'b1;
                            shim_state      <= C_WAIT_COMPLETE;
                        end else begin
                            flush_cnt <= flush_cnt + 2'd1;
                        end
                    end else begin
                        flush_cnt <= 2'd0;
                    end
                end

                C_WAIT_COMPLETE: begin
                    core_soft_rst    <= 1'b1;
                    periph_soft_rst  <= 1'b0;
                    bus_gated        <= 1'b1;
                    bus_gated_addr_q <= 1'b1;
                    if (!restart_req_sync && !reset_phase_sync) begin
                        drain_ack_q <= 1'b0;
                        reset_ack_q <= 1'b0;
                        op_owner    <= OWNER_NONE;
                        if (release_sync) begin
                            core_soft_rst    <= 1'b0;
                            bus_gated        <= 1'b0;
                            bus_gated_addr_q <= 1'b0;
                            shim_state       <= C_RUN;
                        end else begin
                            core_soft_rst    <= 1'b1;
                            bus_gated        <= 1'b1;
                            bus_gated_addr_q <= 1'b1;
                            shim_state       <= C_HELD;
                        end
                    end
                end

                default: begin
                    shim_state <= C_HELD;
                end
            endcase
        end
    end

    assign halt                = status_halt_q;
    assign halt_reason         = status_reason_q;
    assign halt_pc             = status_pc_q;
    assign core_released       = ~core_soft_rst;
    assign drain_ack           = drain_ack_q;
    assign reset_ack           = reset_ack_q;
    assign drain_stage_gray    = drain_stage_gray_q;
    assign uart_soft_rst       = periph_soft_rst;
    assign clint_soft_rst      = periph_soft_rst;
    assign cache_ctrl_soft_rst = periph_soft_rst;
    assign plic_soft_rst       = periph_soft_rst;
    assign hdmi_soft_rst       = periph_soft_rst;

    assign maint_ack           = maint_ack_q;
    assign maint_busy          = (shim_state != C_HELD) && (shim_state != C_RUN);
    assign maint_err_timeout   = 1'b0;
    assign ddr_dirty           = ddr_dirty_q;
    assign dirty_bank_mask     = dirty_bank_mask_q;
    assign err_protocol_pulse  = cache_err_protocol;
    assign err_unmapped_pulse  = unmapped_cmd_accept;

    // ------------------------------------------------------------------
    // Spade RV64IM core + Spade unified L1 cache (`src/cache_l1_v0.spade`).
    // `ingrid_cache_l1_v0` receives ONLY hard `rst` — never warm-restart reset.
    //
    // The generated `ingrid_spade_core` also exposes an RVFI-lite commit/trap
    // observation bundle (`rvfi_*`) used only by the Verilator Spike lockstep
    // co-simulation top (`sim/verilator/ingrid_fabric_sim_top.sv`), which taps
    // it hierarchically. It is intentionally left unconnected here: this QSys
    // component interface (`ingrid_spade_core_hw.tcl`) is unchanged and Quartus
    // trims the whole bundle, so synthesis and Fmax are unaffected.
    // ------------------------------------------------------------------
    /* verilator lint_off PINMISSING */
    ingrid_spade_core u_ingrid_spade_core (
        .clk               (clk),
        .rst               (core_rst),
        .avm_waitrequest   (core_avm_waitrequest),
        .avm_readdata      (core_avm_readdata),
        .avm_readdatavalid (core_avm_readdatavalid),
        .irq_software      (irq_software),
        .irq_timer         (irq_timer),
        .irq_m_external    (irq_m_external),
        .irq_s_external    (irq_s_external),
        .mtime_value       (mtime_value),
        .amo_allowed       (core_amo_allowed),
        .order_ack         (core_order_ack),
        .cbo_ack           (core_cbo_ack),
        .dbg_addr          (dbg_addr),
        .avm_address       (core_avm_address),
        .avm_read          (core_avm_read),
        .avm_write         (core_avm_write),
        .avm_writedata     (core_avm_writedata),
        .avm_byteenable    (core_avm_byteenable),
        .avm_pbmt          (core_avm_pbmt),
        .amo_addr          (core_amo_addr),
        .order_req         (core_order_req),
        .cbo_req           (core_cbo_req),
        .cbo_op            (core_cbo_op),
        .fence_i_req       (core_fence_i_req),
        .halt              (core_halt),
        .halt_reason       (core_halt_reason),
        .halt_pc           (core_halt_pc),
        .dbg_value         (dbg_value)
    );
    /* verilator lint_on PINMISSING */

    ingrid_cache_l1_v0 u_ingrid_cache_l1_v0 (
        .clk                (clk),
        .rst                (rst),
        .core_address       (core_avm_address[25:0]),
        .core_read          (!bus_gated && !auto_drain_needed && is_ddr && core_avm_read),
        .core_write         (!bus_gated && !auto_drain_needed && is_ddr && core_avm_write),
        .core_writedata     (core_avm_writedata),
        .core_byteenable    (core_avm_byteenable),
        .core_uncached      (core_pbmt_uncached),
        .core_waitrequest   (cache_core_waitrequest),
        .core_readdata      (cache_core_readdata),
        .core_readdatavalid (cache_core_readdatavalid),
        .ddr_waitrequest    (cache_ddr_waitrequest_in),
        .ddr_readdata       (cache_ddr_readdata_in),
        .ddr_readdatavalid  (cache_ddr_readdatavalid_in),
        .ddr_address        (cache_ddr_address),
        .ddr_read           (cache_ddr_read),
        .ddr_write          (cache_ddr_write),
        .ddr_writedata      (cache_ddr_writedata),
        .ddr_byteenable     (cache_ddr_byteenable),
        .drain_req          (cache_drain_req_q),
        .drain_ack          (cache_drain_ack),
        .inval_req          (cache_inval_req_q),
        .inval_ack          (cache_inval_ack),
        .inval_line_req     (cache_inval_line_req_q),
        .inval_line_addr    (cbo_ddr_addr_q),
        .inval_line_ack     (cache_inval_line_ack),
        .busy               (cache_busy),
        .err_protocol       (cache_err_protocol)
    );
endmodule

// The Swim-generated spade.sv ends with an active `default_nettype none
// and never resets it. Platform Designer copies that file into the
// system's submodule list ahead of other components (for example
// hps_sdram_pll.sv), so the directive would leak into files that rely on
// implicit nets and fail Quartus Analysis & Synthesis with Error 10162.
// Reset it here: this wrapper sits directly after spade.sv in both the
// QUARTUS_SYNTH and SIM_VERILOG component filesets.
`default_nettype wire
