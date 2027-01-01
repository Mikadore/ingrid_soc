// Spike (`riscv-isa-sim` / `libriscv`) tandem lockstep co-simulation addon for
// the Ingrid Verilator HPS fabric simulator.
//
// The RTL DUT (`ingrid_spade_core`) exposes an RVFI-lite commit/trap bundle
// (`rvfi_*` in `src/main.spade`). `SpikeCosim` replays every committed RTL
// instruction or trap on a Spike `processor_t` configured to Ingrid's exact
// implementation and compares the architectural outcome:
//
//   * retired PC / next PC / raw instruction / instruction length
//   * rd write enable, rd index and rd value
//   * privilege level before and after the commit
//   * committed traps: cause, tval, epc, delegation target and trap vector
//   * M/S CSRs (mstatus, mtvec/mepc/mcause/mtval, mie/mip, delegation,
//     counter enables, stvec/sepc/scause/stval, sscratch, satp, PMP)
//
// Non-deterministic SoC inputs are synchronised instead of being compared:
//
//   * MMIO reads (mailbox/UART/CLINT/cache_ctrl `0x0002_0000..0x0002_03FF`)
//     are answered from the value the RTL actually loaded, so Spike performs
//     the exact same writeback and still checks decode/alignment/privilege.
//   * `cycle`/`time`/`instret` counter reads are pre-seeded with the RTL value.
//   * level-sensitive interrupt sources are injected into Spike's `mip` at the
//     instruction boundary where the RTL sampled them, so asynchronous
//     interrupts are taken by Spike itself (not synthesised by this checker).
//
// This header deliberately exposes no Spike/libriscv types: `spike_cosim.cpp`
// is the only translation unit that includes the pinned Spike headers, and it
// is compiled only when the simulator is configured with
// `-DINGRID_SIM_COSIM=ON`.

#pragma once

#include <array>
#include <cstdint>
#include <memory>
#include <optional>
#include <span>
#include <string>

namespace ingrid_sim {

// Raw instruction length reported for a retire event (2 = compressed).
inline constexpr std::uint8_t kRvfiInsnLen16 = 2U;
inline constexpr std::uint8_t kRvfiInsnLen32 = 4U;

// One committed architectural event sampled from the RVFI-lite tap.
// Fields capture the event *before* the retiring `clk_core` edge.
struct RvfiEvent {
    bool valid = false;      // one instruction retired
    bool trap = false;       // one trap (exception or interrupt) committed
    bool intr = false;       // committed trap is an asynchronous interrupt
    bool insn_valid = false; // `insn`/`insn_len` describe this event
    std::uint64_t pc = 0U;
    std::uint64_t next_pc = 0U;
    std::uint32_t insn = 0U;
    std::uint8_t insn_len = 0U;
    bool rd_wen = false;
    std::uint8_t rd_addr = 0U;
    std::uint64_t rd_wdata = 0U;
    std::uint64_t priv = 0U; // privilege before the commit
    std::uint64_t cause = 0U;
    std::uint64_t tval = 0U;
    std::uint64_t epc = 0U;
    bool trap_to_s = false;
    bool mem_valid = false;
    bool mem_write = false;
    std::uint8_t mem_size = 0U;
    std::uint32_t mem_addr = 0U;
    std::uint64_t mem_wdata = 0U;
    std::uint64_t mem_rdata = 0U;
    // Physical addresses of the low and high instruction halves. The high
    // half is distinct when a 32-bit instruction crosses a Sv39 page.
    std::uint32_t fetch_addr = 0U;
    std::uint32_t fetch_addr_plus_2 = 0U;
    // Live CLINT `mtime` presented to `ingrid_machine_csr` on this edge (used
    // to synchronize Sstc `time >= stimecmp` comparisons in Spike).
    std::uint64_t mtime = 0U;
    // Harness context (not part of the RVFI bundle): simulation time and
    // `clk_core` cycle count of the retiring edge, used for diagnostics.
    std::uint64_t core_cycles = 0U;
    std::uint64_t sim_time_ns = 0U;
};

// Live CSR/privilege snapshot of the RTL, sampled *after* the retiring
// `clk_core` edge so it holds post-commit values.
struct CosimCsrSnapshot {
    std::uint64_t priv = 0U;
    std::uint64_t mstatus = 0U;
    std::uint64_t mtvec = 0U;
    std::uint64_t mepc = 0U;
    std::uint64_t mcause = 0U;
    std::uint64_t mtval = 0U;
    std::uint64_t mie = 0U;
    std::uint64_t mip = 0U;
    std::uint64_t medeleg = 0U;
    std::uint64_t mideleg = 0U;
    std::uint64_t mcounteren = 0U;
    std::uint64_t mcountinhibit = 0U;
    std::uint64_t menvcfg = 0U;
    std::uint64_t senvcfg = 0U;
    std::uint64_t sscratch = 0U;
    std::uint64_t stvec = 0U;
    std::uint64_t sepc = 0U;
    std::uint64_t scause = 0U;
    std::uint64_t stval = 0U;
    std::uint64_t stimecmp = 0U;
    std::uint64_t satp = 0U;
    std::uint64_t pmpcfg0 = 0U;
    std::array<std::uint64_t, 8> pmpaddr{};
};

// Observation of the HDMI CSR controller, Cell/Font RAM port-A paths, and
// behavioral `altera_pll_reconfig` model sampled from the real RTL.
// Fields are ordered widest-first to minimize structure padding.
struct CosimHdmiState {
    std::uint64_t mode_timing_h = 0U;
    std::uint64_t mode_timing_v = 0U;
    std::uint64_t frame_count = 0U;
    std::uint64_t snap_timing_h = 0U;
    std::uint64_t snap_timing_v = 0U;
    std::uint64_t fb_q_a = 0U;
    std::uint64_t font_q_a = 0U;
    std::uint32_t cursor_shape = 0U;
    std::uint32_t border_rgb = 0U;
    std::uint32_t mode_config = 0U;
    std::uint32_t snap_cshp = 0U;
    std::uint32_t snap_border = 0U;
    std::uint32_t pll_n = 0U;
    std::uint32_t pll_m = 0U;
    std::uint32_t pll_c = 0U;
    std::uint32_t pll_k = 0U;
    std::uint32_t pll_bw = 0U;
    std::uint32_t pll_cp = 0U;
    std::uint32_t pll_vco = 0U;
    std::array<std::uint32_t, 16> palette{};
    std::array<std::uint32_t, 16> snap_palette{};
    std::uint16_t cursor_pos = 0U;
    std::uint16_t snap_cpos = 0U;
    std::uint16_t snap_mode_cfg = 0U;
    std::uint8_t ctrl = 0U;
    std::uint8_t scroll_row = 0U;
    std::uint8_t irq_enable = 0U;
    std::uint8_t irq_pending = 0U;
    bool cfg_req_tog = false;
    bool rearm_commit = false;
    bool prev_in_flight = false;
    bool i2c_cfg_req_tog = false;
    bool i2c_cfg_rearm = false;
    bool i2c_reinit_rearm = false;
    bool i2c_snap_hdmi_mode = false;
    bool i2c_snap_hsync_neg = false;
    bool i2c_snap_vsync_neg = false;
    bool i2c_snap_aspect_16_9 = false;
    std::uint8_t i2c_snap_avi_vic = 0U;
    bool i2c_snap_do_reinit = false;
    bool prev_hpd = false;
    std::uint8_t snap_ctrl = 0U;
    std::uint8_t snap_scroll = 0U;
    bool fb_rd_valid = false;
    bool font_rd_valid = false;
    bool pll_mode = false;
    std::uint8_t pll_relock_cnt = 0U;
};

// Synchronized pixel/I2C status inputs presented to the HDMI CSR block.
struct CosimHdmiInputs {
    bool vblank_sync = false;
    bool vsync_pulse = false;
    bool cfg_ack_sync = false;
    bool i2c_cfg_ack_sync = false;
    bool i2c_done_sync = false;
    bool hpd_sync = false;
    bool i2c_nack_sync = false;
    bool pll_locked_sync = false;
    std::uint16_t i2c_init_count = 0U;
};

// Observation of the PLIC's architectural state and interrupt outputs.
struct CosimPlicState {
    std::uint8_t prio1 = 0U;
    std::uint8_t prio2 = 0U;
    std::uint8_t prio3 = 0U;
    std::uint8_t prio4 = 0U;
    std::uint8_t enable_m = 0U;
    std::uint8_t enable_s = 0U;
    std::uint8_t thresh_m = 0U;
    std::uint8_t thresh_s = 0U;
    std::uint8_t claimed = 0U;
    bool irq_m_external = false;
    bool irq_s_external = false;
};

// Pre-edge observation for one `clk_core` rising edge: bus commands, raw
// combinational read data, live status inputs, and reset/soft-reset levels.
// Fields are ordered widest-first to minimize structure padding.
struct CosimPeripheralPreEdge {
    std::uint64_t core_cycles = 0U;
    std::uint64_t sim_time_ns = 0U;
    std::uint64_t hdmi_ctrl_writedata = 0U;
    std::uint64_t hdmi_ctrl_readdata = 0U;
    std::uint64_t hdmi_pll_writedata = 0U;
    std::uint64_t hdmi_pll_readdata = 0U;
    std::uint64_t hdmi_font_writedata = 0U;
    std::uint64_t hdmi_font_readdata = 0U;
    std::uint64_t hdmi_fb_writedata = 0U;
    std::uint64_t hdmi_fb_readdata = 0U;
    std::uint64_t plic_writedata = 0U;
    std::uint64_t plic_readdata = 0U;
    std::uint32_t plic_address = 0U;
    std::uint16_t hdmi_ctrl_address = 0U;
    std::uint16_t hdmi_font_address = 0U;
    std::uint16_t hdmi_fb_address = 0U;
    CosimHdmiInputs hdmi_inputs{};
    bool base_reset = false;
    bool bus_gated = false;
    bool hdmi_soft_rst = false;
    bool plic_soft_rst = false;
    bool hdmi_ctrl_read = false;
    bool hdmi_ctrl_write = false;
    std::uint8_t hdmi_ctrl_byteenable = 0U;
    bool hdmi_ctrl_waitrequest = false;
    bool hdmi_ctrl_readdatavalid = false;
    std::uint8_t hdmi_pll_address = 0U;
    bool hdmi_pll_read = false;
    bool hdmi_pll_write = false;
    std::uint8_t hdmi_pll_byteenable = 0U;
    bool hdmi_pll_waitrequest = false;
    bool hdmi_pll_readdatavalid = false;
    bool hdmi_font_read = false;
    bool hdmi_font_write = false;
    std::uint8_t hdmi_font_byteenable = 0U;
    bool hdmi_font_waitrequest = false;
    bool hdmi_font_readdatavalid = false;
    bool hdmi_fb_read = false;
    bool hdmi_fb_write = false;
    std::uint8_t hdmi_fb_byteenable = 0U;
    bool hdmi_fb_waitrequest = false;
    bool hdmi_fb_readdatavalid = false;
    bool plic_read = false;
    bool plic_write = false;
    std::uint8_t plic_byteenable = 0U;
    bool plic_waitrequest = false;
    bool plic_readdatavalid = false;
    std::uint8_t plic_irq_sources = 0U;
};

// Post-edge observation for the same edge: registered HDMI/PLIC state,
// interrupt outputs, and post-edge interrupt-source/reset levels.
struct CosimPeripheralPostEdge {
    std::uint64_t core_cycles = 0U;
    std::uint64_t sim_time_ns = 0U;
    bool base_reset = false;
    bool hdmi_soft_rst = false;
    bool plic_soft_rst = false;
    std::uint8_t plic_irq_sources = 0U;
    bool hdmi_irq = false;
    CosimHdmiState hdmi_state{};
    CosimPlicState plic_state{};
};

// Co-simulation progress counters exposed over IPC (`OP_GET_COSIM_STATS`).
struct CosimStats {
    std::uint64_t committed_insns = 0U;
    std::uint64_t traps = 0U;
    std::uint64_t interrupts = 0U;
    std::uint64_t mmio_reads = 0U;
    std::uint32_t mismatches = 0U;
    bool active = false;
};

// Lockstep tandem checker. One instance per simulator; `on_commit` is called
// exactly once per RVFI-lite retire/trap event.
class SpikeCosim {
public:
    SpikeCosim();
    ~SpikeCosim();

    SpikeCosim(const SpikeCosim&) = delete;
    SpikeCosim& operator=(const SpikeCosim&) = delete;
    SpikeCosim(SpikeCosim&&) = delete;
    SpikeCosim& operator=(SpikeCosim&&) = delete;

    // Bind the authoritative RTL memory views. `bram` is the 32 KiB
    // `0x0000_0000..0x0000_7FFF` byte array and `ddr` is the 64 MiB
    // `0x8000_0000..0x83FF_FFFF` behavioral SDRAM model storage. Both are
    // owned by the simulator and must outlive this object.
    void attach_memory(std::span<std::uint8_t> bram, std::span<std::uint8_t> ddr);

    // Reset Spike to the RTL's reset state (hard reset or warm core restart).
    // BRAM/DDR contents are intentionally preserved. Returns a diagnostic on
    // an unreconcilable reset-state difference.
    [[nodiscard]] std::optional<std::string> reset(const CosimCsrSnapshot& csr);

    // Optional commit/mismatch trace log (`--cosim-trace <PATH>`).
    void set_trace_path(std::string path);

    // Replay one committed RTL event on Spike. Returns a rich diagnostic
    // string on architectural divergence (and latches the failure).
    [[nodiscard]] std::optional<std::string> on_commit(const RvfiEvent& ev,
                                                       const CosimCsrSnapshot& post);

    // Advance the independent HDMI/PLIC shadow models across one `clk_core`
    // rising edge and strictly compare their bus/read data/state/IRQ
    // predictions with the pre/post-edge RTL observations.
    [[nodiscard]] std::optional<std::string> on_core_edge(const CosimPeripheralPreEdge& pre,
                                                          const CosimPeripheralPostEdge& post);

    [[nodiscard]] CosimStats stats() const noexcept;
    [[nodiscard]] bool failed() const noexcept;

    // True when this binary was compiled with `INGRID_SIM_COSIM=1`.
    [[nodiscard]] static bool compiled_in() noexcept;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace ingrid_sim
