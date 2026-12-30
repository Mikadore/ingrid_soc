// Standalone Verilator C++ harness for `ingrid_fabric_sim_top`.
//
// Models the HPS-facing side of the Ingrid FPGA fabric over a persistent
// multi-connection Unix domain socket (`AF_UNIX`, `SOCK_STREAM`):
//   - Dual-clock picosecond event scheduler (`clk_hps` at 50 MHz, `clk_core`
//     at `--core-hz` with `--core-phase-ps` phase offset).
//   - HPS Avalon-MM master helpers (`readLatency=1`, byte enables) for
//     BRAM (`0x20000`), mailbox (`0x100`), and bring-up (`0x40`).
//   - Linux `uio_pdrv_genirq` level-sensitive IRQ model (`IRQ_DISABLE_UNLAZY`
//     mask-on-delivery, immediate trigger on unmask when `mailbox_hps_irq` is
//     already high, toggleable `UIO_IRQ_NONE` simulation).
//   - 8N1 UART serial bridge clocked in `clk_core` cycles matching
//     `INGRID_UART_BAUD_DIVISOR * INGRID_UART_OVERSAMPLE`.
//   - Optional VCD waveform dump when compiled with `VM_TRACE`.

#include "Vingrid_fabric_sim_top.h"
#include "ingrid_platform.h"
#include "sim_protocol.hpp"

#include <verilated.h>
#if VM_TRACE
#include <verilated_vcd_c.h>
#endif

#include <algorithm>
#include <cerrno>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fstream>
#include <iostream>
#include <limits>
#include <memory>
#include <string>
#include <vector>

#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

namespace {

using namespace ingrid_sim;

constexpr uint64_t kHpsHalfPeriodPs      = 10000ULL;          // 50 MHz -> 20 ns period
constexpr uint64_t kDefaultCorePhasePs   = 3000ULL;           // 3 ns CDC offset
constexpr uint64_t kDefaultMaxIrqWaitNs  = 100000000ULL;      // 100 ms sim time cap for u64::MAX
constexpr uint32_t kMaxPayloadBytes      = 16u * 1024u * 1024u;
constexpr uint32_t kMaxUartPushBytes     = 64u * 1024u;

static volatile sig_atomic_t g_stop_requested = 0;

void handle_signal(int) {
    g_stop_requested = 1;
}

uint64_t add_ns_saturating_ps(uint64_t base_ps, uint64_t dur_ns) {
    constexpr uint64_t kMaxNs = std::numeric_limits<uint64_t>::max() / 1000ULL;
    if (dur_ns >= kMaxNs) {
        return std::numeric_limits<uint64_t>::max();
    }
    const uint64_t add_ps = dur_ns * 1000ULL;
    if (std::numeric_limits<uint64_t>::max() - base_ps <= add_ps) {
        return std::numeric_limits<uint64_t>::max();
    }
    return base_ps + add_ps;
}

bool read_exact(int fd, uint8_t* dst, size_t n, bool* clean_eof) {
    size_t got = 0;
    while (got < n) {
        if (g_stop_requested) {
            if (clean_eof) *clean_eof = (got == 0);
            return false;
        }
        const ssize_t r = ::read(fd, dst + got, n - got);
        if (r == 0) {
            if (clean_eof) *clean_eof = (got == 0);
            return false;
        }
        if (r < 0) {
            if (errno == EINTR) continue;
            if (clean_eof) *clean_eof = false;
            return false;
        }
        got += static_cast<size_t>(r);
    }
    if (clean_eof) *clean_eof = false;
    return true;
}

bool write_exact(int fd, const uint8_t* src, size_t n) {
    size_t sent = 0;
    while (sent < n) {
        const ssize_t w = ::write(fd, src + sent, n - sent);
        if (w < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (w == 0) {
            return false;
        }
        sent += static_cast<size_t>(w);
    }
    return true;
}

bool send_response(int fd, const ResponseHeader& hdr, const uint8_t* payload = nullptr) {
    uint8_t raw[kResponseHeaderBytes];
    encode_response(hdr, raw);
    if (!write_exact(fd, raw, kResponseHeaderBytes)) {
        return false;
    }
    if (hdr.data_len > 0 && payload != nullptr) {
        if (!write_exact(fd, payload, hdr.data_len)) {
            return false;
        }
    }
    return true;
}

bool load_binary_file(const std::string& path, std::vector<uint8_t>& out, std::string& err) {
    std::ifstream f(path, std::ios::binary | std::ios::ate);
    if (!f) {
        err = "failed to open file: " + path;
        return false;
    }
    const std::streamsize sz = f.tellg();
    if (sz < 0) {
        err = "failed to determine file size: " + path;
        return false;
    }
    if (static_cast<uint64_t>(sz) > static_cast<uint64_t>(INGRID_RAM_SIZE)) {
        err = "bootloader image exceeds BRAM size (" + std::to_string(sz) + " > " +
              std::to_string(static_cast<uint64_t>(INGRID_RAM_SIZE)) + "): " + path;
        return false;
    }
    out.resize(static_cast<size_t>(sz));
    f.seekg(0, std::ios::beg);
    if (sz > 0 && !f.read(reinterpret_cast<char*>(out.data()), sz)) {
        err = "failed to read file: " + path;
        return false;
    }
    return true;
}

struct SimOptions {
    std::string socket_path;
    std::string bootloader_path;
    std::string trace_path;
    uint64_t core_hz       = INGRID_CORE_CLOCK_HZ;
    uint64_t core_phase_ps = kDefaultCorePhasePs;
};

class FabricSimulator {
public:
    FabricSimulator(const SimOptions& opts, std::vector<uint8_t> bootloader, bool has_bootloader)
        : opts_(opts),
          bootloader_(std::move(bootloader)),
          has_bootloader_(has_bootloader) {
        // Compute core clock period in picoseconds (rounded to nearest ps).
        uint64_t period_ps = (1000000000000ULL + opts_.core_hz / 2ULL) / opts_.core_hz;
        if (period_ps < 2ULL) {
            period_ps = 2ULL;
        }
        core_low_ps_  = period_ps / 2ULL;
        core_high_ps_ = period_ps - core_low_ps_;

        // UART bit duration in clk_core cycles, matching ingrid_uart_wrapper.sv.
        const uint32_t eff_div = (INGRID_UART_BAUD_DIVISOR == 0u) ? 1u : INGRID_UART_BAUD_DIVISOR;
        uart_clocks_per_bit_ = eff_div * INGRID_UART_OVERSAMPLE;

        contextp_ = std::make_unique<VerilatedContext>();
        contextp_->randReset(0);
#if VM_TRACE
        if (!opts_.trace_path.empty()) {
            contextp_->traceEverOn(true);
        }
#endif
        dut_ = std::make_unique<Vingrid_fabric_sim_top>(contextp_.get(), "ingrid_fabric_sim_top");
#if VM_TRACE
        if (!opts_.trace_path.empty()) {
            tfp_ = std::make_unique<VerilatedVcdC>();
            dut_->trace(tfp_.get(), 99);
            tfp_->open(opts_.trace_path.c_str());
        }
#endif

        // Initial pin levels before first edge.
        dut_->clk_hps    = 0;
        dut_->clk_core   = 0;
        dut_->base_reset = 1;
        dut_->uart_rx    = 1;
        dut_->dbg_addr   = 0;
        idle_hps_buses();

        now_ps_ = 0;
        next_hps_edge_ps_ = kHpsHalfPeriodPs;
        const uint64_t phase = opts_.core_phase_ps % period_ps;
        next_core_edge_ps_ = (phase == 0ULL) ? core_low_ps_ : phase;

        eval_and_dump();

        // Execute initial hard reset, then preload bootloader if provided.
        hard_reset(/*reload_bootloader=*/has_bootloader_);
    }

    ~FabricSimulator() {
        if (dut_) {
            dut_->final();
        }
#if VM_TRACE
        if (tfp_) {
            tfp_->flush();
            tfp_->close();
        }
#endif
    }

    uint64_t sim_time_ns() const {
        return now_ps_ / 1000ULL;
    }

    bool irq_available() const { return irq_available_; }
    uint32_t irq_count() const { return irq_count_; }
    bool has_bootloader() const { return has_bootloader_; }

    // ------------------------------------------------------------------
    // Clock scheduler
    // ------------------------------------------------------------------
    void step_next_edge() {
        const uint64_t next_ps = std::min(next_hps_edge_ps_, next_core_edge_ps_);
        now_ps_ = next_ps;

        bool hps_posedge  = false;
        bool core_posedge = false;

        if (next_hps_edge_ps_ == next_ps) {
            const uint8_t next_val = dut_->clk_hps ? 0u : 1u;
            dut_->clk_hps = next_val;
            hps_posedge   = (next_val == 1u);
            next_hps_edge_ps_ += kHpsHalfPeriodPs;
        }
        if (next_core_edge_ps_ == next_ps) {
            const uint8_t next_val = dut_->clk_core ? 0u : 1u;
            dut_->clk_core = next_val;
            core_posedge   = (next_val == 1u);
            next_core_edge_ps_ += next_val ? core_high_ps_ : core_low_ps_;
        }

        eval_and_dump();

        if (hps_posedge) {
            check_irq_delivery();
        }
        if (core_posedge) {
            tick_uart_on_core_posedge();
        }
    }

    void step_ns(uint64_t duration_ns) {
        if (duration_ns == 0ULL) {
            return;
        }
        const uint64_t target_ps = add_ns_saturating_ps(now_ps_, duration_ns);
        while (!g_stop_requested &&
               std::min(next_hps_edge_ps_, next_core_edge_ps_) <= target_ps) {
            step_next_edge();
        }
        if (!g_stop_requested && target_ps > now_ps_) {
            now_ps_ = target_ps;
            contextp_->time(now_ps_);
        }
    }

    // ------------------------------------------------------------------
    // Hard reset (`base_reset`), preserving BRAM unless reload requested
    // ------------------------------------------------------------------
    void hard_reset(bool reload_bootloader) {
        idle_hps_buses();
        reset_uart_bridge();
        dut_->uart_rx    = 1;
        dut_->base_reset = 1;
        irq_enabled_     = false;
        eval_and_dump();

        // Hold reset across multiple cycles of both clocks.
        for (int i = 0; i < 8; ++i) {
            step_until_hps_posedge();
        }
        step_until_hps_low();
        dut_->base_reset = 0;
        eval_and_dump();
        for (int i = 0; i < 4; ++i) {
            step_until_hps_posedge();
        }

        if (reload_bootloader && !bootloader_.empty()) {
            load_bram_bytes(0u, bootloader_.data(), bootloader_.size());
        }
    }

    // ------------------------------------------------------------------
    // HPS Avalon-MM master operations (`clk_hps`, `readLatency=1`)
    // ------------------------------------------------------------------
    Status avmm_read(uint32_t space, uint32_t width, uint64_t offset, uint64_t& value_out) {
        const Status chk = validate_access(space, width, offset);
        if (chk != STATUS_OK) {
            return chk;
        }

        const uint32_t word_addr = static_cast<uint32_t>(offset & ~3ULL);
        const uint32_t lane      = static_cast<uint32_t>(offset & 3ULL);
        const uint8_t  be        = static_cast<uint8_t>(((1u << width) - 1u) << lane);
        const uint32_t mask      = (width == 4u) ? 0xFFFFFFFFu : ((1u << (8u * width)) - 1u);

        step_until_hps_low();
        idle_hps_buses();

        switch (space) {
            case SPACE_BRAM:
                dut_->bram_s1_address    = word_addr & 0x1FFFFu;
                dut_->bram_s1_byteenable = be;
                dut_->bram_s1_read       = 1;
                break;
            case SPACE_MBOX:
                dut_->mbox_address    = static_cast<uint8_t>(word_addr & 0xFFu);
                dut_->mbox_byteenable = be;
                dut_->mbox_read       = 1;
                break;
            case SPACE_BRINGUP:
                dut_->bu_address    = static_cast<uint8_t>(word_addr & 0x3Fu);
                dut_->bu_byteenable = be;
                dut_->bu_read       = 1;
                break;
            default:
                return STATUS_INVALID_ARG;
        }

        eval_and_dump();
        step_until_hps_posedge();

        uint32_t raw = 0u;
        switch (space) {
            case SPACE_BRAM:    raw = dut_->bram_s1_readdata; break;
            case SPACE_MBOX:    raw = dut_->mbox_readdata;    break;
            case SPACE_BRINGUP: raw = dut_->bu_readdata;      break;
            default: break;
        }

        idle_hps_buses();
        eval_and_dump();

        value_out = static_cast<uint64_t>((raw >> (8u * lane)) & mask);
        return STATUS_OK;
    }

    Status avmm_write(uint32_t space, uint32_t width, uint64_t offset, uint64_t write_val) {
        const Status chk = validate_access(space, width, offset);
        if (chk != STATUS_OK) {
            return chk;
        }

        const uint32_t word_addr = static_cast<uint32_t>(offset & ~3ULL);
        const uint32_t lane      = static_cast<uint32_t>(offset & 3ULL);
        const uint8_t  be        = static_cast<uint8_t>(((1u << width) - 1u) << lane);
        const uint32_t mask      = (width == 4u) ? 0xFFFFFFFFu : ((1u << (8u * width)) - 1u);
        const uint32_t wdata     = (static_cast<uint32_t>(write_val) & mask) << (8u * lane);

        avmm_write_word_raw(space, word_addr, wdata, be);
        return STATUS_OK;
    }

    void load_bram_bytes(uint64_t base_offset, const uint8_t* data, size_t len) {
        size_t pos = 0;
        while (pos < len) {
            const uint64_t cur_off   = base_offset + pos;
            const uint32_t word_addr = static_cast<uint32_t>(cur_off & ~3ULL);
            const uint32_t start_ln  = static_cast<uint32_t>(cur_off & 3ULL);
            uint8_t  be    = 0u;
            uint32_t wdata = 0u;
            for (uint32_t ln = start_ln; ln < 4u && pos < len; ++ln, ++pos) {
                be |= static_cast<uint8_t>(1u << ln);
                wdata |= static_cast<uint32_t>(data[pos]) << (8u * ln);
            }
            avmm_write_word_raw(SPACE_BRAM, word_addr, wdata, be);
        }
    }

    // ------------------------------------------------------------------
    // Linux `uio_pdrv_genirq` level-sensitive IRQ model
    // ------------------------------------------------------------------
    Status irq_set_enable(bool enable) {
        if (!irq_available_) {
            return STATUS_IRQ_NOT_AVAILABLE;
        }
        irq_enabled_ = enable;
        if (irq_enabled_) {
            // Level-sensitive IRQ: if mailbox_hps_irq is already asserted when
            // userspace unmasks the line, deliver and mask immediately (matches
            // ARM GIC IRQ_TYPE_LEVEL_HIGH + uio_pdrv_genirq IRQ_DISABLE_UNLAZY).
            check_irq_delivery();
        }
        return STATUS_OK;
    }

    Status irq_wait(uint32_t last_seen_count, uint64_t timeout_ns, uint32_t& count_out) {
        if (!irq_available_) {
            count_out = irq_count_;
            return STATUS_IRQ_NOT_AVAILABLE;
        }
        // Check if an event is already pending or deliverable right now.
        check_irq_delivery();
        if (irq_count_ != last_seen_count) {
            count_out = irq_count_;
            return STATUS_OK;
        }

        const uint64_t effective_timeout_ns =
            (timeout_ns == std::numeric_limits<uint64_t>::max())
                ? kDefaultMaxIrqWaitNs
                : timeout_ns;

        if (effective_timeout_ns == 0ULL) {
            count_out = irq_count_;
            return STATUS_IRQ_TIMEOUT;
        }

        const uint64_t deadline_ps = add_ns_saturating_ps(now_ps_, effective_timeout_ns);
        while (!g_stop_requested &&
               irq_count_ == last_seen_count &&
               std::min(next_hps_edge_ps_, next_core_edge_ps_) <= deadline_ps) {
            step_next_edge();
        }

        if (irq_count_ != last_seen_count) {
            count_out = irq_count_;
            return STATUS_OK;
        }

        if (!g_stop_requested && deadline_ps > now_ps_) {
            now_ps_ = deadline_ps;
            contextp_->time(now_ps_);
        }
        count_out = irq_count_;
        return STATUS_IRQ_TIMEOUT;
    }

    void set_irq_available(bool available) {
        irq_available_ = available;
        if (!irq_available_) {
            irq_enabled_ = false;
        }
    }

    // ------------------------------------------------------------------
    // UART host buffers
    // ------------------------------------------------------------------
    std::vector<uint8_t> uart_take_tx(uint32_t max_bytes, uint32_t& remaining_out) {
        const size_t take = (max_bytes == 0u)
                                ? uart_tx_buf_.size()
                                : std::min<size_t>(max_bytes, uart_tx_buf_.size());
        std::vector<uint8_t> out;
        out.reserve(take);
        for (size_t i = 0; i < take; ++i) {
            out.push_back(uart_tx_buf_.front());
            uart_tx_buf_.pop_front();
        }
        remaining_out = static_cast<uint32_t>(uart_tx_buf_.size());
        return out;
    }

    uint64_t uart_push_rx(const uint8_t* data, size_t len) {
        for (size_t i = 0; i < len; ++i) {
            uart_rx_queue_.push_back(data[i]);
        }
        return static_cast<uint64_t>(uart_rx_queue_.size());
    }

    // ------------------------------------------------------------------
    // Architectural register file observation (`dbg_addr` / `dbg_value`)
    // ------------------------------------------------------------------
    uint64_t dbg_read_reg(uint32_t reg_idx) {
        dut_->dbg_addr = static_cast<uint8_t>(reg_idx & 0x1Fu);
        eval_and_dump();
        return dut_->dbg_value;
    }

private:
    static uint64_t space_span(uint32_t space) {
        switch (space) {
            case SPACE_BRAM:    return static_cast<uint64_t>(INGRID_RAM_SIZE);
            case SPACE_MBOX:    return static_cast<uint64_t>(INGRID_MAILBOX_CORE_SPAN);
            case SPACE_BRINGUP: return static_cast<uint64_t>(INGRID_BRINGUP_HPS_SPAN);
            default:            return 0ULL;
        }
    }

    static Status validate_access(uint32_t space, uint32_t width, uint64_t offset) {
        const uint64_t span = space_span(space);
        if (span == 0ULL) {
            return STATUS_INVALID_ARG;
        }
        if (width != 1u && width != 2u && width != 4u) {
            return STATUS_INVALID_ARG;
        }
        if (offset > span || (span - offset) < static_cast<uint64_t>(width)) {
            return STATUS_OUT_OF_BOUNDS;
        }
        if ((offset % static_cast<uint64_t>(width)) != 0ULL) {
            return STATUS_INVALID_ARG;
        }
        return STATUS_OK;
    }

    void idle_hps_buses() {
        dut_->bu_address        = 0;
        dut_->bu_read           = 0;
        dut_->bu_write          = 0;
        dut_->bu_writedata      = 0;
        dut_->bu_byteenable     = 0;

        dut_->mbox_address      = 0;
        dut_->mbox_read         = 0;
        dut_->mbox_write        = 0;
        dut_->mbox_writedata    = 0;
        dut_->mbox_byteenable   = 0;

        dut_->bram_s1_address    = 0;
        dut_->bram_s1_read       = 0;
        dut_->bram_s1_write      = 0;
        dut_->bram_s1_writedata  = 0;
        dut_->bram_s1_byteenable = 0;
    }

    void avmm_write_word_raw(uint32_t space, uint32_t word_addr, uint32_t wdata, uint8_t be) {
        step_until_hps_low();
        idle_hps_buses();

        switch (space) {
            case SPACE_BRAM:
                dut_->bram_s1_address    = word_addr & 0x1FFFFu;
                dut_->bram_s1_writedata  = wdata;
                dut_->bram_s1_byteenable = be;
                dut_->bram_s1_write      = 1;
                break;
            case SPACE_MBOX:
                dut_->mbox_address    = static_cast<uint8_t>(word_addr & 0xFFu);
                dut_->mbox_writedata  = wdata;
                dut_->mbox_byteenable = be;
                dut_->mbox_write      = 1;
                break;
            case SPACE_BRINGUP:
                dut_->bu_address    = static_cast<uint8_t>(word_addr & 0x3Fu);
                dut_->bu_writedata  = wdata;
                dut_->bu_byteenable = be;
                dut_->bu_write      = 1;
                break;
            default:
                return;
        }

        eval_and_dump();
        step_until_hps_posedge();
        idle_hps_buses();
        eval_and_dump();
    }

    void step_until_hps_low() {
        while (dut_->clk_hps != 0u) {
            step_next_edge();
        }
    }

    void step_until_hps_posedge() {
        while (true) {
            const bool was_low = (dut_->clk_hps == 0u);
            step_next_edge();
            if (was_low && dut_->clk_hps == 1u) {
                break;
            }
        }
    }

    void eval_and_dump() {
        contextp_->time(now_ps_);
        dut_->eval();
#if VM_TRACE
        if (tfp_) {
            tfp_->dump(now_ps_);
        }
#endif
    }

    void check_irq_delivery() {
        if (irq_available_ && irq_enabled_ && dut_->mailbox_hps_irq != 0u) {
            ++irq_count_;
            irq_enabled_ = false;
        }
    }

    // ------------------------------------------------------------------
    // UART serial bridge state machines (8N1, LSB-first, idle high)
    // ------------------------------------------------------------------
    enum class UartLineState : uint8_t { Idle, Start, Data, Stop };

    void reset_uart_bridge() {
        uart_rx_from_dut_state_ = UartLineState::Idle;
        uart_rx_from_dut_cnt_   = 0u;
        uart_rx_from_dut_bit_   = 0u;
        uart_rx_from_dut_byte_  = 0u;
        uart_tx_buf_.clear();

        uart_tx_to_dut_state_ = UartLineState::Idle;
        uart_tx_to_dut_cnt_   = 0u;
        uart_tx_to_dut_bit_   = 0u;
        uart_tx_to_dut_byte_  = 0u;
        uart_rx_queue_.clear();
    }

    void tick_uart_on_core_posedge() {
        // 1) Decode bytes transmitted by DUT on `dut_->uart_tx`.
        const bool tx_pin = (dut_->uart_tx != 0u);
        if (dut_->base_reset) {
            uart_rx_from_dut_state_ = UartLineState::Idle;
            uart_rx_from_dut_cnt_   = 0u;
        } else {
            switch (uart_rx_from_dut_state_) {
                case UartLineState::Idle:
                    if (!tx_pin) {
                        uart_rx_from_dut_state_ = UartLineState::Start;
                        uart_rx_from_dut_cnt_   = std::max<uint32_t>(1u, uart_clocks_per_bit_ / 2u);
                    }
                    break;
                case UartLineState::Start:
                    if (--uart_rx_from_dut_cnt_ == 0u) {
                        if (!tx_pin) {
                            uart_rx_from_dut_byte_  = 0u;
                            uart_rx_from_dut_bit_   = 0u;
                            uart_rx_from_dut_cnt_   = uart_clocks_per_bit_;
                            uart_rx_from_dut_state_ = UartLineState::Data;
                        } else {
                            uart_rx_from_dut_state_ = UartLineState::Idle;
                        }
                    }
                    break;
                case UartLineState::Data:
                    if (--uart_rx_from_dut_cnt_ == 0u) {
                        if (tx_pin) {
                            uart_rx_from_dut_byte_ |= static_cast<uint8_t>(1u << uart_rx_from_dut_bit_);
                        }
                        ++uart_rx_from_dut_bit_;
                        uart_rx_from_dut_cnt_ = uart_clocks_per_bit_;
                        if (uart_rx_from_dut_bit_ == 8u) {
                            uart_rx_from_dut_state_ = UartLineState::Stop;
                        }
                    }
                    break;
                case UartLineState::Stop:
                    if (--uart_rx_from_dut_cnt_ == 0u) {
                        if (tx_pin) {
                            uart_tx_buf_.push_back(uart_rx_from_dut_byte_);
                        }
                        uart_rx_from_dut_state_ = UartLineState::Idle;
                    }
                    break;
            }
        }

        // 2) Drive host-queued RX bytes onto `dut_->uart_rx`.
        uint8_t desired_rx = dut_->uart_rx;
        if (dut_->base_reset) {
            uart_tx_to_dut_state_ = UartLineState::Idle;
            uart_tx_to_dut_cnt_   = 0u;
            desired_rx            = 1u;
        } else {
            switch (uart_tx_to_dut_state_) {
                case UartLineState::Idle:
                    desired_rx = 1u;
                    if (!uart_rx_queue_.empty()) {
                        uart_tx_to_dut_byte_  = uart_rx_queue_.front();
                        uart_rx_queue_.pop_front();
                        uart_tx_to_dut_bit_   = 0u;
                        uart_tx_to_dut_cnt_   = uart_clocks_per_bit_;
                        uart_tx_to_dut_state_ = UartLineState::Start;
                        desired_rx            = 0u;
                    }
                    break;
                case UartLineState::Start:
                    if (--uart_tx_to_dut_cnt_ == 0u) {
                        desired_rx            = static_cast<uint8_t>((uart_tx_to_dut_byte_ >> 0u) & 1u);
                        uart_tx_to_dut_bit_   = 0u;
                        uart_tx_to_dut_cnt_   = uart_clocks_per_bit_;
                        uart_tx_to_dut_state_ = UartLineState::Data;
                    }
                    break;
                case UartLineState::Data:
                    if (--uart_tx_to_dut_cnt_ == 0u) {
                        ++uart_tx_to_dut_bit_;
                        uart_tx_to_dut_cnt_ = uart_clocks_per_bit_;
                        if (uart_tx_to_dut_bit_ == 8u) {
                            desired_rx            = 1u;
                            uart_tx_to_dut_state_ = UartLineState::Stop;
                        } else {
                            desired_rx = static_cast<uint8_t>(
                                (uart_tx_to_dut_byte_ >> uart_tx_to_dut_bit_) & 1u);
                        }
                    }
                    break;
                case UartLineState::Stop:
                    if (--uart_tx_to_dut_cnt_ == 0u) {
                        desired_rx            = 1u;
                        uart_tx_to_dut_state_ = UartLineState::Idle;
                    }
                    break;
            }
        }

        if (dut_->uart_rx != desired_rx) {
            dut_->uart_rx = desired_rx;
            eval_and_dump();
        }
    }

    SimOptions opts_;
    std::vector<uint8_t> bootloader_;
    bool has_bootloader_ = false;

    uint64_t core_low_ps_       = 10000ULL;
    uint64_t core_high_ps_      = 10000ULL;
    uint64_t now_ps_            = 0ULL;
    uint64_t next_hps_edge_ps_  = kHpsHalfPeriodPs;
    uint64_t next_core_edge_ps_ = kDefaultCorePhasePs;

    bool     irq_available_ = true;
    bool     irq_enabled_   = false;
    uint32_t irq_count_     = 0u;

    uint32_t            uart_clocks_per_bit_    = 432u;
    UartLineState       uart_rx_from_dut_state_ = UartLineState::Idle;
    uint32_t            uart_rx_from_dut_cnt_   = 0u;
    uint8_t             uart_rx_from_dut_bit_   = 0u;
    uint8_t             uart_rx_from_dut_byte_  = 0u;
    std::deque<uint8_t> uart_tx_buf_;

    UartLineState       uart_tx_to_dut_state_ = UartLineState::Idle;
    uint32_t            uart_tx_to_dut_cnt_   = 0u;
    uint8_t             uart_tx_to_dut_bit_   = 0u;
    uint8_t             uart_tx_to_dut_byte_  = 0u;
    std::deque<uint8_t> uart_rx_queue_;

    std::unique_ptr<VerilatedContext>       contextp_;
    std::unique_ptr<Vingrid_fabric_sim_top> dut_;
#if VM_TRACE
    std::unique_ptr<VerilatedVcdC>          tfp_;
#endif
};

bool handle_client(int client_fd, FabricSimulator& sim, bool& shutdown_requested) {
    while (!g_stop_requested) {
        uint8_t hdr_buf[kRequestHeaderBytes];
        bool clean_eof = false;
        if (!read_exact(client_fd, hdr_buf, kRequestHeaderBytes, &clean_eof)) {
            return clean_eof;
        }

        const RequestHeader req = decode_request(hdr_buf);
        ResponseHeader resp;
        resp.magic    = kProtocolMagic;
        resp.status   = STATUS_OK;
        resp.reserved = 0u;
        resp.data_len = 0u;
        resp.extra    = 0u;
        resp.value    = 0ULL;

        if (req.magic != kProtocolMagic || req.version != kProtocolVersion) {
            resp.status = STATUS_INVALID_ARG;
            send_response(client_fd, resp);
            return false;
        }

        std::vector<uint8_t> req_payload;
        if (opcode_has_request_payload(req.opcode)) {
            if (req.width_or_len > kMaxPayloadBytes) {
                resp.status = STATUS_OUT_OF_BOUNDS;
                send_response(client_fd, resp);
                return false;
            }
            if (req.width_or_len > 0u) {
                req_payload.resize(req.width_or_len);
                if (!read_exact(client_fd, req_payload.data(), req.width_or_len, nullptr)) {
                    return false;
                }
            }
        }

        std::vector<uint8_t> resp_payload;

        switch (req.opcode) {
            case OP_PING:
                resp.value = sim.sim_time_ns();
                resp.extra = sim.irq_available() ? 1u : 0u;
                break;

            case OP_READ: {
                uint64_t val = 0ULL;
                resp.status = sim.avmm_read(req.space, req.width_or_len, req.arg0, val);
                resp.value  = val;
                break;
            }

            case OP_WRITE:
                resp.status = sim.avmm_write(req.space, req.width_or_len, req.arg0, req.arg1);
                break;

            case OP_STEP_NS:
                sim.step_ns(req.arg0);
                resp.value = sim.sim_time_ns();
                break;

            case OP_GET_TIME_NS:
                resp.value = sim.sim_time_ns();
                break;

            case OP_IRQ_OPEN:
            case OP_IRQ_INFO:
                resp.value = static_cast<uint64_t>(sim.irq_count());
                resp.extra = sim.irq_available() ? 1u : 0u;
                break;

            case OP_IRQ_SET_ENABLE:
                if (req.space != 0u && req.space != 1u) {
                    resp.status = STATUS_INVALID_ARG;
                } else {
                    resp.status = sim.irq_set_enable(req.space == 1u);
                    resp.value  = static_cast<uint64_t>(sim.irq_count());
                    resp.extra  = sim.irq_available() ? 1u : 0u;
                }
                break;

            case OP_IRQ_WAIT: {
                uint32_t new_count = 0u;
                resp.status = sim.irq_wait(static_cast<uint32_t>(req.arg0), req.arg1, new_count);
                resp.value  = static_cast<uint64_t>(new_count);
                resp.extra  = sim.irq_available() ? 1u : 0u;
                break;
            }

            case OP_SET_IRQ_AVAILABLE:
                if (req.space != 0u && req.space != 1u) {
                    resp.status = STATUS_INVALID_ARG;
                } else {
                    sim.set_irq_available(req.space == 1u);
                    resp.value = static_cast<uint64_t>(sim.irq_count());
                    resp.extra = sim.irq_available() ? 1u : 0u;
                }
                break;

            case OP_RESET:
                if (req.space != 0u && req.space != 1u) {
                    resp.status = STATUS_INVALID_ARG;
                } else if (req.space == 1u && !sim.has_bootloader()) {
                    resp.status = STATUS_INVALID_ARG;
                } else {
                    sim.hard_reset(req.space == 1u);
                    resp.value = sim.sim_time_ns();
                }
                break;

            case OP_LOAD_BRAM: {
                const uint64_t ram_size = static_cast<uint64_t>(INGRID_RAM_SIZE);
                if (req.arg0 > ram_size ||
                    (ram_size - req.arg0) < static_cast<uint64_t>(req.width_or_len)) {
                    resp.status = STATUS_OUT_OF_BOUNDS;
                } else {
                    if (!req_payload.empty()) {
                        sim.load_bram_bytes(req.arg0, req_payload.data(), req_payload.size());
                    }
                    resp.value = static_cast<uint64_t>(req_payload.size());
                }
                break;
            }

            case OP_UART_TAKE_TX: {
                uint32_t remaining = 0u;
                resp_payload  = sim.uart_take_tx(req.width_or_len, remaining);
                resp.data_len = static_cast<uint32_t>(resp_payload.size());
                resp.extra    = remaining;
                resp.value    = static_cast<uint64_t>(resp_payload.size());
                break;
            }

            case OP_UART_PUSH_RX:
                if (req_payload.size() > kMaxUartPushBytes) {
                    resp.status = STATUS_OUT_OF_BOUNDS;
                } else {
                    resp.value = sim.uart_push_rx(req_payload.data(), req_payload.size());
                }
                break;

            case OP_DBG_READ_REG:
                if (req.space >= 32u) {
                    resp.status = STATUS_INVALID_ARG;
                } else {
                    resp.value = sim.dbg_read_reg(req.space);
                }
                break;

            case OP_SHUTDOWN:
                resp.value = sim.sim_time_ns();
                send_response(client_fd, resp);
                shutdown_requested = true;
                return true;

            default:
                resp.status = STATUS_INVALID_ARG;
                break;
        }

        const uint8_t* payload_ptr = resp_payload.empty() ? nullptr : resp_payload.data();
        if (!send_response(client_fd, resp, payload_ptr)) {
            return false;
        }
    }
    return true;
}

void print_usage(const char* argv0) {
    std::cerr << "Usage: " << argv0 << " --socket <PATH> [options]\n"
              << "Options:\n"
              << "  --socket <PATH>          Unix domain socket path (required)\n"
              << "  --bootloader <BIN_PATH>  Preload raw binary into BRAM at offset 0\n"
              << "  --core-hz <HZ>           Core clock frequency in Hz (default: "
              << static_cast<unsigned long long>(INGRID_CORE_CLOCK_HZ) << ")\n"
              << "  --core-phase-ps <PS>     Core clock phase offset in ps (default: "
              << static_cast<unsigned long long>(kDefaultCorePhasePs) << ")\n"
              << "  --trace <VCD_PATH>       Dump VCD waveform (requires VM_TRACE build)\n"
              << "  -h, --help               Show this help\n";
}

bool parse_u64(const char* text, uint64_t& out) {
    if (text == nullptr || text[0] == '\0' || text[0] == '-') {
        return false;
    }
    char* end = nullptr;
    errno = 0;
    const unsigned long long v = std::strtoull(text, &end, 0);
    if (errno != 0 || end == text || *end != '\0') {
        return false;
    }
    out = static_cast<uint64_t>(v);
    return true;
}

struct SocketCleanup {
    int fd = -1;
    std::string path;
    bool bound = false;

    ~SocketCleanup() {
        if (fd >= 0) {
            ::close(fd);
        }
        if (bound && !path.empty()) {
            ::unlink(path.c_str());
        }
    }
};

}  // namespace

int main(int argc, char** argv) {
    SimOptions opts;

    for (int i = 1; i < argc; ++i) {
        const std::string arg = argv[i];
        auto need_val = [&](const char* flag) -> const char* {
            if (i + 1 >= argc) {
                std::cerr << "error: missing argument for " << flag << "\n";
                return nullptr;
            }
            return argv[++i];
        };

        if (arg == "-h" || arg == "--help") {
            print_usage(argv[0]);
            return 0;
        } else if (arg == "--socket") {
            const char* v = need_val("--socket");
            if (!v) return 2;
            opts.socket_path = v;
        } else if (arg == "--bootloader") {
            const char* v = need_val("--bootloader");
            if (!v) return 2;
            opts.bootloader_path = v;
        } else if (arg == "--core-hz") {
            const char* v = need_val("--core-hz");
            if (!v || !parse_u64(v, opts.core_hz) ||
                opts.core_hz == 0ULL || opts.core_hz > 500000000000ULL) {
                std::cerr << "error: invalid --core-hz value\n";
                return 2;
            }
        } else if (arg == "--core-phase-ps") {
            const char* v = need_val("--core-phase-ps");
            if (!v || !parse_u64(v, opts.core_phase_ps)) {
                std::cerr << "error: invalid --core-phase-ps value\n";
                return 2;
            }
        } else if (arg == "--trace") {
            const char* v = need_val("--trace");
            if (!v) return 2;
            opts.trace_path = v;
        } else {
            std::cerr << "error: unknown option: " << arg << "\n";
            print_usage(argv[0]);
            return 2;
        }
    }

    if (opts.socket_path.empty()) {
        std::cerr << "error: --socket <PATH> is required\n";
        print_usage(argv[0]);
        return 2;
    }

#if !VM_TRACE
    if (!opts.trace_path.empty()) {
        std::cerr << "error: --trace requested but simulator was compiled without VM_TRACE\n";
        return 2;
    }
#endif

    std::vector<uint8_t> bootloader;
    const bool has_bootloader = !opts.bootloader_path.empty();
    if (has_bootloader) {
        std::string err;
        if (!load_binary_file(opts.bootloader_path, bootloader, err)) {
            std::cerr << "error: " << err << "\n";
            return 1;
        }
    }

    sockaddr_un addr {};
    if (opts.socket_path.size() >= sizeof(addr.sun_path)) {
        std::cerr << "error: socket path too long (max " << (sizeof(addr.sun_path) - 1u)
                  << " bytes): " << opts.socket_path << "\n";
        return 2;
    }

    std::signal(SIGPIPE, SIG_IGN);
    struct sigaction sa {};
    sa.sa_handler = handle_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    sigaction(SIGINT, &sa, nullptr);
    sigaction(SIGTERM, &sa, nullptr);

    // Initialize DUT, complete hard reset, and preload bootloader BEFORE
    // binding the Unix socket so clients see a ready fabric immediately.
    FabricSimulator sim(opts, std::move(bootloader), has_bootloader);

    SocketCleanup sock;
    sock.path = opts.socket_path;
    sock.fd   = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (sock.fd < 0) {
        std::cerr << "error: socket(AF_UNIX) failed: " << std::strerror(errno) << "\n";
        return 1;
    }

    ::unlink(opts.socket_path.c_str());
    addr.sun_family = AF_UNIX;
    std::memcpy(addr.sun_path, opts.socket_path.c_str(), opts.socket_path.size() + 1u);

    if (::bind(sock.fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0) {
        std::cerr << "error: bind(" << opts.socket_path << ") failed: "
                  << std::strerror(errno) << "\n";
        return 1;
    }
    sock.bound = true;

    if (::listen(sock.fd, 16) < 0) {
        std::cerr << "error: listen() failed: " << std::strerror(errno) << "\n";
        return 1;
    }

    bool shutdown_requested = false;
    while (!g_stop_requested && !shutdown_requested) {
        pollfd pfd {};
        pfd.fd     = sock.fd;
        pfd.events = POLLIN;

        const int prc = ::poll(&pfd, 1, 100);
        if (prc < 0) {
            if (errno == EINTR) continue;
            std::cerr << "error: poll() failed: " << std::strerror(errno) << "\n";
            return 1;
        }
        if (prc == 0) {
            continue;
        }
        if ((pfd.revents & POLLIN) == 0) {
            continue;
        }

        const int client_fd = ::accept(sock.fd, nullptr, nullptr);
        if (client_fd < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
            std::cerr << "error: accept() failed: " << std::strerror(errno) << "\n";
            return 1;
        }

        handle_client(client_fd, sim, shutdown_requested);
        ::close(client_fd);
    }

    return 0;
}
