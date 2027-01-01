// Standalone Verilator C++20 harness for `ingrid_fabric_sim_top`.
//
// Models the HPS-facing side of the Ingrid FPGA fabric and the shared 64 MiB
// DDR3 SDRAM carveout over a persistent multi-connection Unix domain socket
// (`AF_UNIX`, `SOCK_STREAM`):
//   - Dual-clock picosecond event scheduler (`clk_hps` at 50 MHz, `clk_core`
//     at `--core-hz` with `--core-phase-ps` phase offset).
//   - HPS Avalon-MM master helpers (`readLatency=1`, byte enables) for
//     32 KiB BRAM (`0x8000`), mailbox (`0x100`), bring-up (`0x40`), and
//     `ingrid_cache_ctrl` (`0x100`).
//   - Shared 64 MiB behavioral `DdrMemoryModel` (`0x3000_0000..0x33FF_FFFF`)
//     servicing BOTH core-side 256-bit `avm_ddr_*` (strictly validating
//     `0x0180_0000..0x019F_FFFF`, `burstcount == 1`, and Avalon command
//     stability under configurable waitrequest stalls & latency-0/latency-N
//     read responses) AND HPS-side `Space::Ddr` / `LoadDdr` / `ReadDdr`,
//     persisted across warm core restart.
//   - Linux `uio_pdrv_genirq` level-sensitive IRQ model (`IRQ_DISABLE_UNLAZY`
//     mask-on-delivery, immediate trigger on unmask when `mailbox_hps_irq` is
//     already high, toggleable `UIO_IRQ_NONE` simulation).
//   - 8N1 UART serial bridge clocked in `clk_core` cycles matching
//     `INGRID_UART_BAUD_DIVISOR * INGRID_UART_OVERSAMPLE`.
//   - Optional VCD waveform dump when compiled with `VM_TRACE`.

#include "Vingrid_fabric_sim_top.h"
#include "ingrid_platform.h"
#include "sim_protocol.hpp"

#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
#include "Vingrid_fabric_sim_top___024root.h"
#include "spike_cosim.hpp"
#endif

#include <fmt/core.h>
#include <fmt/format.h>
#include <verilated.h>
#if VM_TRACE
#include <verilated_vcd_c.h>
#endif

#include <algorithm>
#include <array>
#include <cerrno>
#include <charconv>
#include <csignal>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <deque>
#include <filesystem>
#include <iterator>
#include <limits>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <system_error>
#include <utility>
#include <vector>

#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

namespace {

using ingrid_sim::decode_request;
using ingrid_sim::encode_response;
using ingrid_sim::kProtocolMagic;
using ingrid_sim::kProtocolVersion;
using ingrid_sim::kRequestHeaderBytes;
using ingrid_sim::Opcode;
using ingrid_sim::opcode_has_request_payload;
using ingrid_sim::parse_opcode;
using ingrid_sim::parse_space;
using ingrid_sim::RequestBuffer;
using ingrid_sim::RequestHeader;
using ingrid_sim::ResponseBuffer;
using ingrid_sim::ResponseHeader;
using ingrid_sim::Space;
using ingrid_sim::Status;

constexpr std::uint64_t kHpsHalfPeriodPs = 10000ULL;         // 50 MHz -> 20 ns period
constexpr std::uint64_t kPixHalfPeriodPs = 6734ULL;          // ~74.25 MHz -> 13.468 ns period
constexpr std::uint64_t kDefaultCorePhasePs = 3000ULL;       // 3 ns CDC offset
constexpr std::uint64_t kDefaultPixPhasePs = 1000ULL;        // 1 ns CDC offset
constexpr std::uint64_t kDefaultMaxIrqWaitNs = 100000000ULL; // 100 ms sim time cap for u64::MAX
constexpr std::uint64_t kMaxCoreHz = 500000000000ULL;
constexpr std::uint32_t kMaxPayloadBytes = 16U * 1024U * 1024U;
constexpr std::uint32_t kMaxUartPushBytes = 64U * 1024U;
constexpr std::uint32_t kDefaultDdrWaitCycles = 0U;
constexpr std::uint32_t kDefaultDdrReadLatency = 1U;
constexpr std::uint32_t kMaxDdrWaitCycles = 1024U;
constexpr std::uint32_t kMaxDdrReadLatency = 1024U;

constexpr std::uint32_t kDdrLineBytes = 32U;
constexpr std::uint32_t kDdrLineWords = 8U;
constexpr std::uint32_t kDdrWordBase = INGRID_DDR_F2SDRAM_WORD_BASE;
constexpr std::uint32_t kDdrWordCount =
    static_cast<std::uint32_t>(INGRID_DDR_SIZE / static_cast<std::uint64_t>(kDdrLineBytes));
constexpr std::uint32_t kDdrWordEnd = kDdrWordBase + kDdrWordCount;

volatile std::sig_atomic_t g_stop_requested = 0;

void handle_signal(int /*signum*/) noexcept { g_stop_requested = 1; }

[[nodiscard]] bool stop_requested() noexcept { return g_stop_requested != 0; }

[[nodiscard]] std::string errno_message(int err_num) {
    return std::error_code(err_num, std::generic_category()).message();
}

[[nodiscard]] constexpr std::uint64_t add_ns_saturating_ps(std::uint64_t base_ps,
                                                           std::uint64_t dur_ns) noexcept {
    constexpr std::uint64_t kMaxNs = std::numeric_limits<std::uint64_t>::max() / 1000ULL;
    if (dur_ns >= kMaxNs) {
        return std::numeric_limits<std::uint64_t>::max();
    }
    const std::uint64_t add_ps = dur_ns * 1000ULL;
    if (std::numeric_limits<std::uint64_t>::max() - base_ps <= add_ps) {
        return std::numeric_limits<std::uint64_t>::max();
    }
    return base_ps + add_ps;
}

[[nodiscard]] bool read_exact(int fd, std::span<std::uint8_t> dst, bool* clean_eof = nullptr) {
    std::size_t got = 0U;
    std::span<std::uint8_t> remaining = dst;
    while (!remaining.empty()) {
        if (stop_requested()) {
            if (clean_eof != nullptr) {
                *clean_eof = (got == 0U);
            }
            return false;
        }
        const ssize_t bytes_read = ::read(fd, remaining.data(), remaining.size());
        if (bytes_read == 0) {
            if (clean_eof != nullptr) {
                *clean_eof = (got == 0U);
            }
            return false;
        }
        if (bytes_read < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (clean_eof != nullptr) {
                *clean_eof = false;
            }
            return false;
        }
        const auto count = static_cast<std::size_t>(bytes_read);
        got += count;
        remaining = remaining.subspan(count);
    }
    if (clean_eof != nullptr) {
        *clean_eof = false;
    }
    return true;
}

[[nodiscard]] bool write_exact(int fd, std::span<const std::uint8_t> src) {
    std::span<const std::uint8_t> remaining = src;
    while (!remaining.empty()) {
        const ssize_t bytes_sent = ::send(fd, remaining.data(), remaining.size(), MSG_NOSIGNAL);
        if (bytes_sent < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        if (bytes_sent == 0) {
            return false;
        }
        remaining = remaining.subspan(static_cast<std::size_t>(bytes_sent));
    }
    return true;
}

[[nodiscard]] bool send_response(int fd, const ResponseHeader& hdr,
                                 std::span<const std::uint8_t> payload = {}) {
    const ResponseBuffer raw = encode_response(hdr);
    if (!write_exact(fd, raw)) {
        return false;
    }
    if (!payload.empty()) {
        return write_exact(fd, payload);
    }
    return true;
}

// Opcodes still served after a Spike cosim divergence so tests can read the
// mismatch diagnostics and shut the simulator down deterministically.
[[nodiscard]] constexpr bool opcode_allowed_after_cosim_failure(Opcode opcode) noexcept {
    return opcode == Opcode::Ping || opcode == Opcode::GetTimeNs ||
           opcode == Opcode::GetCosimStats || opcode == Opcode::Shutdown;
}

void store_le64(std::span<std::uint8_t> dst, std::uint64_t value) noexcept {
    auto* const bytes = dst.data();
    for (std::size_t i = 0U; i < 8U; ++i) {
        bytes[i] = static_cast<std::uint8_t>((value >> (8U * i)) & 0xFFU);
    }
}

struct FileCloser {
    void operator()(std::FILE* fp) const noexcept {
        if (fp != nullptr) {
            (void)std::fclose(fp);
        }
    }
};

[[nodiscard]] bool load_binary_file(const std::filesystem::path& path,
                                    std::vector<std::uint8_t>& out, std::string& err) {
    std::error_code size_ec;
    const std::uintmax_t file_bytes = std::filesystem::file_size(path, size_ec);
    if (size_ec) {
        err = fmt::format("failed to stat file {}: {}", path.string(), size_ec.message());
        return false;
    }
    const auto bram_size = static_cast<std::uint64_t>(INGRID_BRAM_SIZE);
    if (file_bytes > bram_size) {
        err = fmt::format("bootloader image exceeds 32 KiB BRAM size ({} > {}): {}", file_bytes,
                          bram_size, path.string());
        return false;
    }

    const std::unique_ptr<std::FILE, FileCloser> file(std::fopen(path.c_str(), "rb"));
    if (!file) {
        err = fmt::format("failed to open file {}: {}", path.string(), errno_message(errno));
        return false;
    }

    const auto byte_count = static_cast<std::size_t>(file_bytes);
    out.resize(byte_count);
    if (byte_count > 0U && std::fread(out.data(), 1U, byte_count, file.get()) != byte_count) {
        err = fmt::format("failed to read file: {}", path.string());
        return false;
    }
    return true;
}

// Shared 64 MiB behavioral DDR3 SDRAM model servicing both HPS-side IPC
// (`Space::Ddr`, `LoadDdr`, `ReadDdr`) and core-side 256-bit `avm_ddr_*`
// transactions (strictly verifying window bounds, burstcount == 1, and Avalon
// command stability under configurable waitrequest stalls and read latency).
class DdrMemoryModel {
public:
    using LineWords = std::array<std::uint32_t, kDdrLineWords>;

    struct Stats {
        std::uint32_t core_reads = 0U;
        std::uint32_t core_writes = 0U;
        std::uint32_t violation_count = 0U;
    };

    DdrMemoryModel(std::uint32_t wait_cycles, std::uint32_t read_latency)
        : mem_(static_cast<std::size_t>(INGRID_DDR_SIZE), 0U), wait_cycles_(wait_cycles),
          read_latency_(read_latency) {}

    [[nodiscard]] std::uint32_t wait_cycles() const noexcept { return wait_cycles_; }

    [[nodiscard]] std::uint32_t read_latency() const noexcept { return read_latency_; }

    // Canonical 64 MiB SDRAM storage (byte-addressable). The Spike co-simulation
    // addon maps `0x8000_0000..0x83FF_FFFF` directly onto it, so both the RTL
    // DDR model and Spike observe the same bytes with no shadow copy.
    [[nodiscard]] std::span<std::uint8_t> storage() noexcept {
        return std::span<std::uint8_t>{mem_.data(), mem_.size()};
    }

    [[nodiscard]] Stats stats(bool reset_counters) noexcept {
        const Stats snap = stats_;
        if (reset_counters) {
            stats_ = Stats{};
        }
        return snap;
    }

    void set_timing(std::uint32_t wait_cycles, std::uint32_t read_latency) noexcept {
        wait_cycles_ = wait_cycles;
        read_latency_ = read_latency;
    }

    // Resets bus protocol tracking on hard `base_reset` while preserving
    // 64 MiB SDRAM contents (matching real SDRAM persistence across reset).
    void reset_bus_state() noexcept {
        cmd_tracking_ = false;
        stall_remaining_ = 0U;
        pending_reads_.clear();
    }

    // HPS-side validated 8/16/32-bit reads and writes.
    [[nodiscard]] Status hps_read(std::uint32_t width, std::uint64_t offset,
                                  std::uint64_t& value_out) const {
        if (width != 1U && width != 2U && width != 4U) {
            return Status::InvalidArg;
        }
        if (offset > mem_.size() || (mem_.size() - offset) < static_cast<std::uint64_t>(width)) {
            return Status::OutOfBounds;
        }
        if ((offset % static_cast<std::uint64_t>(width)) != 0ULL) {
            return Status::InvalidArg;
        }
        std::uint64_t acc = 0ULL;
        const auto base = static_cast<std::size_t>(offset);
        for (std::uint32_t i = 0U; i < width; ++i) {
            acc |= static_cast<std::uint64_t>(mem_.at(base + i)) << (8U * i);
        }
        value_out = acc;
        return Status::Ok;
    }

    [[nodiscard]] Status hps_write(std::uint32_t width, std::uint64_t offset, std::uint64_t value) {
        if (width != 1U && width != 2U && width != 4U) {
            return Status::InvalidArg;
        }
        if (offset > mem_.size() || (mem_.size() - offset) < static_cast<std::uint64_t>(width)) {
            return Status::OutOfBounds;
        }
        if ((offset % static_cast<std::uint64_t>(width)) != 0ULL) {
            return Status::InvalidArg;
        }
        const auto base = static_cast<std::size_t>(offset);
        for (std::uint32_t i = 0U; i < width; ++i) {
            mem_.at(base + i) = static_cast<std::uint8_t>((value >> (8U * i)) & 0xFFU);
        }
        return Status::Ok;
    }

    [[nodiscard]] Status hps_load(std::uint64_t offset,
                                  std::span<const std::uint8_t> data) noexcept {
        if (offset > mem_.size() || (mem_.size() - offset) < data.size()) {
            return Status::OutOfBounds;
        }
        if (!data.empty()) {
            const auto base = static_cast<std::ptrdiff_t>(offset);
            std::ranges::copy(data, std::next(mem_.begin(), base));
        }
        return Status::Ok;
    }

    [[nodiscard]] Status hps_read_bulk(std::uint64_t offset, std::uint32_t len,
                                       std::vector<std::uint8_t>& out) const {
        if (offset > mem_.size() || (mem_.size() - offset) < static_cast<std::uint64_t>(len)) {
            return Status::OutOfBounds;
        }
        out.resize(len);
        if (len > 0U) {
            const auto begin = std::next(mem_.begin(), static_cast<std::ptrdiff_t>(offset));
            std::copy_n(begin, len, out.begin());
        }
        return Status::Ok;
    }

    // Called RIGHT BEFORE a `clk_core` rising edge (`0 -> 1`). Processes the
    // transaction the DUT is about to see accepted (or stalled) on this edge.
    void on_before_core_posedge(Vingrid_fabric_sim_top& dut) {
        if (dut.base_reset != 0U) {
            reset_bus_state();
            return;
        }

        const bool read = (dut.avm_ddr_read != 0U);
        const bool write = (dut.avm_ddr_write != 0U);
        const bool cmd_active = read || write;
        const bool waitreq = (dut.avm_ddr_waitrequest != 0U);

        if (!cmd_active) {
            if (cmd_tracking_) {
                flag_violation("avm_ddr command dropped while waitrequest=1");
                cmd_tracking_ = false;
                stall_remaining_ = 0U;
            }
            return;
        }

        if (read && write) {
            flag_violation("avm_ddr asserted read and write simultaneously");
            cmd_tracking_ = false;
            stall_remaining_ = 0U;
            return;
        }

        const std::uint32_t word_addr = dut.avm_ddr_address;
        const std::uint8_t burst = dut.avm_ddr_burstcount;
        const std::uint32_t be = dut.avm_ddr_byteenable;
        const LineWords wdata = read_dut_writedata(dut);

        if (cmd_tracking_ &&
            (read != tracked_read_ || write != tracked_write_ || word_addr != tracked_addr_ ||
             burst != tracked_burst_ || be != tracked_be_ || (write && wdata != tracked_wdata_))) {
            flag_violation("avm_ddr command changed illegally while waitrequest=1");
        }

        if (waitreq) {
            if (stall_remaining_ > 0U) {
                --stall_remaining_;
            }
            return;
        }

        // Command accepted on this rising edge!
        cmd_tracking_ = false;
        stall_remaining_ = 0U;

        const bool addr_ok = (word_addr >= kDdrWordBase && word_addr < kDdrWordEnd);
        const bool burst_ok = (burst == 1U);
        if (!addr_ok) {
            flag_violation(fmt::format("out-of-window avm_ddr_address 0x{:07x} (allowed "
                                       "0x{:07x}..0x{:07x})",
                                       word_addr, kDdrWordBase, kDdrWordEnd - 1U));
        }
        if (!burst_ok) {
            flag_violation(fmt::format("illegal avm_ddr_burstcount {} (expected 1)", burst));
        }

        if (write) {
            if (stats_.core_writes < std::numeric_limits<std::uint32_t>::max()) {
                ++stats_.core_writes;
            }
            if (addr_ok && burst_ok) {
                write_line(word_addr - kDdrWordBase, wdata, be);
            }
        } else if (read) {
            if (stats_.core_reads < std::numeric_limits<std::uint32_t>::max()) {
                ++stats_.core_reads;
            }
            // For latency-0 reads, the response was already driven before this
            // posedge and is being sampled right now; for latency >= 1, enqueue.
            if (read_latency_ > 0U) {
                const LineWords line =
                    (addr_ok && burst_ok) ? read_line(word_addr - kDdrWordBase) : LineWords{};
                pending_reads_.push_back(PendingRead{
                    .cycles_left = read_latency_,
                    .data = line,
                });
            }
        }
    }

    // Called IMMEDIATELY AFTER a `clk_core` rising edge has evaluated (and on
    // reset transitions). Updates `avm_ddr_waitrequest`, `avm_ddr_readdatavalid`,
    // and `avm_ddr_readdata` for the upcoming `clk_core` posedge.
    void update_outputs_after_core_posedge(Vingrid_fabric_sim_top& dut) {
        if (dut.base_reset != 0U) {
            reset_bus_state();
            dut.avm_ddr_waitrequest = 1U;
            dut.avm_ddr_readdatavalid = 0U;
            write_dut_readdata(dut, LineWords{});
            return;
        }

        // Advance any queued delayed read responses.
        bool drive_rdv = false;
        LineWords rdata_out{};
        for (PendingRead& pr : pending_reads_) {
            if (pr.cycles_left > 0U) {
                --pr.cycles_left;
            }
        }
        if (!pending_reads_.empty() && pending_reads_.front().cycles_left == 0U) {
            drive_rdv = true;
            rdata_out = pending_reads_.front().data;
            pending_reads_.pop_front();
        }

        const bool read = (dut.avm_ddr_read != 0U);
        const bool write = (dut.avm_ddr_write != 0U);
        const bool cmd_active = read || write;

        bool drive_waitreq = false;
        if (cmd_active) {
            if (!cmd_tracking_) {
                cmd_tracking_ = true;
                tracked_read_ = read;
                tracked_write_ = write;
                tracked_addr_ = dut.avm_ddr_address;
                tracked_burst_ = dut.avm_ddr_burstcount;
                tracked_be_ = dut.avm_ddr_byteenable;
                tracked_wdata_ = read_dut_writedata(dut);
                stall_remaining_ = wait_cycles_;
            }

            // Avoid colliding a latency-0 read response with an older delayed
            // read response that happens to mature on the exact same cycle.
            const bool latency0_collision = (read && !write && read_latency_ == 0U && drive_rdv);
            if (stall_remaining_ > 0U || latency0_collision) {
                drive_waitreq = true;
            } else {
                drive_waitreq = false;
                if (read && !write && read_latency_ == 0U) {
                    const std::uint32_t word_addr = dut.avm_ddr_address;
                    const bool ok = (word_addr >= kDdrWordBase && word_addr < kDdrWordEnd &&
                                     dut.avm_ddr_burstcount == 1U);
                    drive_rdv = true;
                    rdata_out = ok ? read_line(word_addr - kDdrWordBase) : LineWords{};
                }
            }
        } else {
            cmd_tracking_ = false;
            stall_remaining_ = 0U;
            drive_waitreq = false;
        }

        dut.avm_ddr_waitrequest = drive_waitreq ? 1U : 0U;
        dut.avm_ddr_readdatavalid = drive_rdv ? 1U : 0U;
        write_dut_readdata(dut, rdata_out);
    }

private:
    struct PendingRead {
        std::uint32_t cycles_left = 0U;
        LineWords data{};
    };

    [[nodiscard]] static LineWords read_dut_writedata(const Vingrid_fabric_sim_top& dut) {
        LineWords words{};
        for (std::uint32_t w = 0U; w < kDdrLineWords; ++w) {
            words.at(w) = dut.avm_ddr_writedata.at(w);
        }
        return words;
    }

    static void write_dut_readdata(Vingrid_fabric_sim_top& dut, const LineWords& words) {
        for (std::uint32_t w = 0U; w < kDdrLineWords; ++w) {
            dut.avm_ddr_readdata.at(w) = words.at(w);
        }
    }

    [[nodiscard]] LineWords read_line(std::uint32_t line_idx) const {
        LineWords words{};
        const std::size_t base = static_cast<std::size_t>(line_idx) * kDdrLineBytes;
        for (std::uint32_t w = 0U; w < kDdrLineWords; ++w) {
            const std::size_t off = base + (static_cast<std::size_t>(w) * 4U);
            words.at(w) = static_cast<std::uint32_t>(mem_.at(off)) |
                          (static_cast<std::uint32_t>(mem_.at(off + 1U)) << 8U) |
                          (static_cast<std::uint32_t>(mem_.at(off + 2U)) << 16U) |
                          (static_cast<std::uint32_t>(mem_.at(off + 3U)) << 24U);
        }
        return words;
    }

    void write_line(std::uint32_t line_idx, const LineWords& words, std::uint32_t be) {
        const std::size_t base = static_cast<std::size_t>(line_idx) * kDdrLineBytes;
        for (std::uint32_t b = 0U; b < kDdrLineBytes; ++b) {
            if ((be & (1U << b)) != 0U) {
                const std::uint32_t word = words.at(b / 4U);
                mem_.at(base + b) = static_cast<std::uint8_t>((word >> (8U * (b % 4U))) & 0xFFU);
            }
        }
    }

    void flag_violation(std::string_view detail) {
        if (stats_.violation_count < std::numeric_limits<std::uint32_t>::max()) {
            ++stats_.violation_count;
        }
        fmt::print(stderr, "DDR protocol violation #{}: {}\n", stats_.violation_count, detail);
    }

    std::vector<std::uint8_t> mem_;
    std::uint32_t wait_cycles_ = 0U;
    std::uint32_t read_latency_ = 1U;
    Stats stats_{};

    bool cmd_tracking_ = false;
    bool tracked_read_ = false;
    bool tracked_write_ = false;
    std::uint32_t tracked_addr_ = 0U;
    std::uint8_t tracked_burst_ = 0U;
    std::uint32_t tracked_be_ = 0U;
    LineWords tracked_wdata_{};
    std::uint32_t stall_remaining_ = 0U;
    std::deque<PendingRead> pending_reads_;
};

struct SimOptions {
    std::string socket_path;
    std::filesystem::path bootloader_path;
    std::string trace_path;
    std::string cosim_trace_path;
    std::uint64_t core_hz = INGRID_CORE_CLOCK_HZ;
    std::uint64_t core_phase_ps = kDefaultCorePhasePs;
    std::uint32_t ddr_wait_cycles = kDefaultDdrWaitCycles;
    std::uint32_t ddr_read_latency = kDefaultDdrReadLatency;
    bool cosim = false;
    // Diagnostic self-test for the Spike checker: perturb the observation
    // handed to Spike once, so an architectural divergence must be detected.
    std::string cosim_inject;
};

class FabricSimulator {
public:
    FabricSimulator(SimOptions opts, std::vector<std::uint8_t> bootloader, bool has_bootloader)
        : opts_(std::move(opts)), bootloader_(std::move(bootloader)),
          has_bootloader_(has_bootloader), ddr_(opts_.ddr_wait_cycles, opts_.ddr_read_latency),
          core_low_ps_(compute_core_period_ps(opts_.core_hz) / 2ULL),
          core_high_ps_(compute_core_period_ps(opts_.core_hz) - core_low_ps_),
          next_core_edge_ps_(compute_initial_core_edge_ps(opts_.core_hz, opts_.core_phase_ps)),
          uart_clocks_per_bit_(kUartClocksPerBit), contextp_(std::make_unique<VerilatedContext>()) {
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
        dut_->clk_hps = 0U;
        dut_->clk_core = 0U;
        dut_->clk_pix = 0U;
        dut_->base_reset = 1U;
        dut_->uart_rx = 1U;
        dut_->hdmi_tx_int = 1U;
        dut_->hdmi_i2c_sda_in = 1U;
        dut_->dbg_addr = 0U;
        idle_hps_buses();
        ddr_.update_outputs_after_core_posedge(*dut_);

        eval_and_dump();

#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
        if (opts_.cosim) {
            // Attach before the initial hard reset/preload so the peripheral
            // shadow models observe every core edge from the RTL reset state
            // through bootloader preloading instead of starting mid-flight.
            cosim_ = std::make_unique<ingrid_sim::SpikeCosim>();
            cosim_->attach_memory(bram_bytes(), ddr_bytes());
            if (!opts_.cosim_trace_path.empty()) {
                cosim_->set_trace_path(opts_.cosim_trace_path);
            }
            cosim_core_released_ = false;
        }
#endif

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

    FabricSimulator(const FabricSimulator&) = delete;
    FabricSimulator& operator=(const FabricSimulator&) = delete;
    FabricSimulator(FabricSimulator&&) = delete;
    FabricSimulator& operator=(FabricSimulator&&) = delete;

    [[nodiscard]] std::uint64_t sim_time_ns() const noexcept { return now_ps_ / 1000ULL; }

    [[nodiscard]] bool irq_available() const noexcept { return irq_available_; }

    [[nodiscard]] std::uint32_t irq_count() const noexcept { return irq_count_; }

    [[nodiscard]] bool has_bootloader() const noexcept { return has_bootloader_; }

    // ------------------------------------------------------------------
    // Spike tandem co-simulation status (IPC `OP_GET_COSIM_STATS`)
    // ------------------------------------------------------------------
    struct CosimStatus {
        std::uint64_t committed_insns = 0U;
        std::uint64_t traps = 0U;
        std::uint64_t interrupts = 0U;
        std::uint64_t mmio_reads = 0U;
        std::uint32_t mismatches = 0U;
        bool active = false;
    };

#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
    [[nodiscard]] bool cosim_active() const noexcept { return cosim_ != nullptr && !cosim_failed_; }

    [[nodiscard]] bool cosim_failed() const noexcept { return cosim_failed_; }

    [[nodiscard]] CosimStatus cosim_status() const noexcept {
        CosimStatus out{};
        if (cosim_ != nullptr) {
            const ingrid_sim::CosimStats stats = cosim_->stats();
            out.committed_insns = stats.committed_insns;
            out.traps = stats.traps;
            out.interrupts = stats.interrupts;
            out.mmio_reads = stats.mmio_reads;
            out.mismatches = stats.mismatches;
            out.active = stats.active && !cosim_failed_;
        }
        return out;
    }
#endif

    // ------------------------------------------------------------------
    // Clock scheduler (3 asynchronous domains: clk_hps, clk_core, clk_pix)
    // ------------------------------------------------------------------
    void step_next_edge() {
        const std::uint64_t next_ps =
            std::min({next_hps_edge_ps_, next_core_edge_ps_, next_pix_edge_ps_});
        const bool hps_edge = (next_hps_edge_ps_ == next_ps);
        const bool core_edge = (next_core_edge_ps_ == next_ps);
        const bool pix_edge = (next_pix_edge_ps_ == next_ps);
        const bool hps_posedge = hps_edge && (dut_->clk_hps == 0U);
        const bool core_posedge = core_edge && (dut_->clk_core == 0U);

        if (core_posedge) {
            ddr_.on_before_core_posedge(*dut_);
#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
            if (cosim_ != nullptr) {
                // The RVFI-lite event identity is combinational over the
                // pre-edge architectural state: capture it before the clock.
                rvfi_pending_ = sample_rvfi_event();
                peripheral_pre_ = sample_peripheral_pre();
            }
#endif
        }

        now_ps_ = next_ps;

        if (hps_edge) {
            const std::uint8_t next_val = (dut_->clk_hps != 0U) ? 0U : 1U;
            dut_->clk_hps = next_val;
            next_hps_edge_ps_ += kHpsHalfPeriodPs;
        }
        if (core_edge) {
            const std::uint8_t next_val = (dut_->clk_core != 0U) ? 0U : 1U;
            dut_->clk_core = next_val;
            next_core_edge_ps_ += (next_val != 0U) ? core_high_ps_ : core_low_ps_;
        }
        if (pix_edge) {
            const std::uint8_t next_val = (dut_->clk_pix != 0U) ? 0U : 1U;
            dut_->clk_pix = next_val;
            next_pix_edge_ps_ += kPixHalfPeriodPs;
        }

        eval_and_dump();

        if (hps_posedge) {
            check_irq_delivery();
        }
        if (core_posedge) {
            ++core_cycles_;
            ddr_.update_outputs_after_core_posedge(*dut_);
            eval_and_dump();
#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
            service_cosim_core_cycle();
#endif
            tick_uart_on_core_posedge();
        }
    }

    void step_ns(std::uint64_t duration_ns) {
        if (duration_ns == 0ULL) {
            return;
        }
        const std::uint64_t target_ps = add_ns_saturating_ps(now_ps_, duration_ns);
        while (!stop_requested() &&
               std::min({next_hps_edge_ps_, next_core_edge_ps_, next_pix_edge_ps_}) <= target_ps) {
            step_next_edge();
        }
        if (!stop_requested() && target_ps > now_ps_) {
            now_ps_ = target_ps;
            contextp_->time(now_ps_);
        }
    }

    // ------------------------------------------------------------------
    // Hard reset (`base_reset`), preserving BRAM/DDR unless reload requested
    // ------------------------------------------------------------------
    void hard_reset(bool reload_bootloader) {
        idle_hps_buses();
        reset_uart_bridge();
        dut_->uart_rx = 1U;
        dut_->base_reset = 1U;
        irq_enabled_ = false;
        ddr_.update_outputs_after_core_posedge(*dut_);
        eval_and_dump();

        // Hold reset across multiple cycles of both clocks.
        for (int i = 0; i < 8; ++i) {
            step_until_hps_posedge();
        }
        step_until_hps_low();
        dut_->base_reset = 0U;
        ddr_.update_outputs_after_core_posedge(*dut_);
        eval_and_dump();
        for (int i = 0; i < 4; ++i) {
            step_until_hps_posedge();
        }

        if (reload_bootloader && !bootloader_.empty()) {
            load_bram_bytes(0ULL, bootloader_);
        }
    }

    // ------------------------------------------------------------------
    // HPS Avalon-MM master operations (`clk_hps`, `readLatency=1`) + DDR
    // ------------------------------------------------------------------
    [[nodiscard]] Status avmm_read(std::uint32_t raw_space, std::uint32_t width,
                                   std::uint64_t offset, std::uint64_t& value_out) {
        const std::optional<Space> space = parse_space(raw_space);
        if (!space.has_value()) {
            return Status::InvalidArg;
        }
        if (*space == Space::Ddr) {
            return ddr_.hps_read(width, offset, value_out);
        }
        const Status chk = validate_access(*space, width, offset);
        if (chk != Status::Ok) {
            return chk;
        }

        const auto word_addr = static_cast<std::uint32_t>(offset & ~3ULL);
        const auto lane = static_cast<std::uint32_t>(offset & 3ULL);
        const auto be = static_cast<std::uint8_t>(((1U << width) - 1U) << lane);
        const std::uint32_t mask = (width == 4U) ? 0xFFFFFFFFU : ((1U << (8U * width)) - 1U);

        step_until_hps_low();
        idle_hps_buses();

        switch (*space) {
        case Space::Bram:
            dut_->bram_s1_address = static_cast<std::uint16_t>(word_addr & 0x7FFFU);
            dut_->bram_s1_byteenable = be;
            dut_->bram_s1_read = 1U;
            break;
        case Space::Mbox:
            dut_->mbox_address = static_cast<std::uint8_t>(word_addr & 0xFFU);
            dut_->mbox_byteenable = be;
            dut_->mbox_read = 1U;
            break;
        case Space::Bringup:
            dut_->bu_address = static_cast<std::uint8_t>(word_addr & 0x3FU);
            dut_->bu_byteenable = be;
            dut_->bu_read = 1U;
            break;
        case Space::CacheCtrl:
            dut_->cache_address = static_cast<std::uint8_t>(word_addr & 0xFFU);
            dut_->cache_byteenable = be;
            dut_->cache_read = 1U;
            break;
        case Space::Ddr:
            return Status::InternalError;
        }

        eval_and_dump();
        step_until_hps_posedge();

        std::uint32_t raw = 0U;
        switch (*space) {
        case Space::Bram:
            raw = dut_->bram_s1_readdata;
            break;
        case Space::Mbox:
            raw = dut_->mbox_readdata;
            break;
        case Space::Bringup:
            raw = dut_->bu_readdata;
            break;
        case Space::CacheCtrl:
            raw = dut_->cache_readdata;
            break;
        case Space::Ddr:
            return Status::InternalError;
        }

        idle_hps_buses();
        eval_and_dump();

        value_out = static_cast<std::uint64_t>((raw >> (8U * lane)) & mask);
        return Status::Ok;
    }

    [[nodiscard]] Status avmm_write(std::uint32_t raw_space, std::uint32_t width,
                                    std::uint64_t offset, std::uint64_t write_val) {
        const std::optional<Space> space = parse_space(raw_space);
        if (!space.has_value()) {
            return Status::InvalidArg;
        }
        if (*space == Space::Ddr) {
            return ddr_.hps_write(width, offset, write_val);
        }
        const Status chk = validate_access(*space, width, offset);
        if (chk != Status::Ok) {
            return chk;
        }

        const auto word_addr = static_cast<std::uint32_t>(offset & ~3ULL);
        const auto lane = static_cast<std::uint32_t>(offset & 3ULL);
        const auto be = static_cast<std::uint8_t>(((1U << width) - 1U) << lane);
        const std::uint32_t mask = (width == 4U) ? 0xFFFFFFFFU : ((1U << (8U * width)) - 1U);
        const std::uint32_t wdata = (static_cast<std::uint32_t>(write_val) & mask) << (8U * lane);

        avmm_write_word_raw(*space, word_addr, wdata, be);
        return Status::Ok;
    }

    void load_bram_bytes(std::uint64_t base_offset, std::span<const std::uint8_t> data) {
        std::uint64_t cur_off = base_offset;
        std::span<const std::uint8_t> remaining = data;
        while (!remaining.empty()) {
            const auto word_addr = static_cast<std::uint32_t>(cur_off & ~3ULL);
            const auto start_ln = static_cast<std::uint32_t>(cur_off & 3ULL);
            const std::size_t chunk_len = std::min<std::size_t>(4U - start_ln, remaining.size());
            std::uint8_t be = 0U;
            std::uint32_t wdata = 0U;
            std::uint32_t ln = start_ln;
            for (const std::uint8_t byte : remaining.first(chunk_len)) {
                be |= static_cast<std::uint8_t>(1U << ln);
                wdata |= static_cast<std::uint32_t>(byte) << (8U * ln);
                ++ln;
            }
            avmm_write_word_raw(Space::Bram, word_addr, wdata, be);
            cur_off += static_cast<std::uint64_t>(chunk_len);
            remaining = remaining.subspan(chunk_len);
        }
    }

    [[nodiscard]] Status load_ddr_bytes(std::uint64_t base_offset,
                                        std::span<const std::uint8_t> data) noexcept {
        return ddr_.hps_load(base_offset, data);
    }

    [[nodiscard]] Status read_ddr_bytes(std::uint64_t base_offset, std::uint32_t len,
                                        std::vector<std::uint8_t>& out) const {
        return ddr_.hps_read_bulk(base_offset, len, out);
    }

    // Authoritative 64 MiB DDR storage view (Spike `addr_to_mem` backing).
    [[nodiscard]] std::span<std::uint8_t> ddr_bytes() noexcept {
        return std::span<std::uint8_t>{ddr_.storage()};
    }

    [[nodiscard]] Status set_ddr_config(std::uint64_t wait_cycles, std::uint64_t read_latency,
                                        std::uint64_t& packed_out,
                                        std::uint32_t& violations_out) noexcept {
        if (wait_cycles > kMaxDdrWaitCycles || read_latency > kMaxDdrReadLatency) {
            return Status::InvalidArg;
        }
        ddr_.set_timing(static_cast<std::uint32_t>(wait_cycles),
                        static_cast<std::uint32_t>(read_latency));
        packed_out = static_cast<std::uint64_t>(ddr_.wait_cycles()) |
                     (static_cast<std::uint64_t>(ddr_.read_latency()) << 32U);
        violations_out = ddr_.stats(/*reset_counters=*/false).violation_count;
        return Status::Ok;
    }

    [[nodiscard]] DdrMemoryModel::Stats get_ddr_stats(bool reset_counters) noexcept {
        return ddr_.stats(reset_counters);
    }

    // ------------------------------------------------------------------
    // Linux `uio_pdrv_genirq` level-sensitive IRQ model
    // ------------------------------------------------------------------
    [[nodiscard]] Status irq_set_enable(bool enable) {
        if (!irq_available_) {
            return Status::IrqNotAvailable;
        }
        irq_enabled_ = enable;
        if (irq_enabled_) {
            check_irq_delivery();
        }
        return Status::Ok;
    }

    [[nodiscard]] Status irq_wait(std::uint32_t last_seen_count, std::uint64_t timeout_ns,
                                  std::uint32_t& count_out) {
        if (!irq_available_) {
            count_out = irq_count_;
            return Status::IrqNotAvailable;
        }
        check_irq_delivery();
        if (irq_count_ != last_seen_count) {
            count_out = irq_count_;
            return Status::Ok;
        }

        const std::uint64_t effective_timeout_ns =
            (timeout_ns == std::numeric_limits<std::uint64_t>::max()) ? kDefaultMaxIrqWaitNs
                                                                      : timeout_ns;

        if (effective_timeout_ns == 0ULL) {
            count_out = irq_count_;
            return Status::IrqTimeout;
        }

        const std::uint64_t deadline_ps = add_ns_saturating_ps(now_ps_, effective_timeout_ns);
        while (!stop_requested() && irq_count_ == last_seen_count &&
               std::min({next_hps_edge_ps_, next_core_edge_ps_, next_pix_edge_ps_}) <=
                   deadline_ps) {
            step_next_edge();
        }

        if (irq_count_ != last_seen_count) {
            count_out = irq_count_;
            return Status::Ok;
        }

        if (!stop_requested() && deadline_ps > now_ps_) {
            now_ps_ = deadline_ps;
            contextp_->time(now_ps_);
        }
        count_out = irq_count_;
        return Status::IrqTimeout;
    }

    void set_irq_available(bool available) noexcept {
        irq_available_ = available;
        if (!irq_available_) {
            irq_enabled_ = false;
        }
    }

    // ------------------------------------------------------------------
    // UART host buffers
    // ------------------------------------------------------------------
    [[nodiscard]] std::vector<std::uint8_t> uart_take_tx(std::uint32_t max_bytes,
                                                         std::uint32_t& remaining_out) {
        const std::size_t take = (max_bytes == 0U)
                                     ? uart_tx_buf_.size()
                                     : std::min<std::size_t>(max_bytes, uart_tx_buf_.size());
        std::vector<std::uint8_t> out;
        out.reserve(take);
        for (std::size_t i = 0U; i < take; ++i) {
            out.push_back(uart_tx_buf_.front());
            uart_tx_buf_.pop_front();
        }
        remaining_out = static_cast<std::uint32_t>(uart_tx_buf_.size());
        return out;
    }

    [[nodiscard]] std::uint64_t uart_push_rx(std::span<const std::uint8_t> data) {
        for (const std::uint8_t byte : data) {
            uart_rx_queue_.push_back(byte);
        }
        return static_cast<std::uint64_t>(uart_rx_queue_.size());
    }

    // ------------------------------------------------------------------
    // Architectural register file observation (`dbg_addr` / `dbg_value`)
    // ------------------------------------------------------------------
    [[nodiscard]] std::uint64_t dbg_read_reg(std::uint32_t reg_idx) {
        dut_->dbg_addr = static_cast<std::uint8_t>(reg_idx & 0x1FU);
        eval_and_dump();
        return dut_->dbg_value;
    }

private:
    static constexpr std::uint32_t kEffectiveUartDiv =
        (INGRID_UART_BAUD_DIVISOR == 0U) ? 1U : INGRID_UART_BAUD_DIVISOR;
    static constexpr std::uint32_t kUartClocksPerBit = kEffectiveUartDiv * INGRID_UART_OVERSAMPLE;

    [[nodiscard]] static constexpr std::uint64_t
    compute_core_period_ps(std::uint64_t core_hz) noexcept {
        return std::max<std::uint64_t>((1000000000000ULL + (core_hz / 2ULL)) / core_hz, 2ULL);
    }

    [[nodiscard]] static constexpr std::uint64_t
    compute_initial_core_edge_ps(std::uint64_t core_hz, std::uint64_t core_phase_ps) noexcept {
        const std::uint64_t period_ps = compute_core_period_ps(core_hz);
        const std::uint64_t phase = core_phase_ps % period_ps;
        return (phase == 0ULL) ? (period_ps / 2ULL) : phase;
    }

    [[nodiscard]] static constexpr std::uint64_t space_span(Space space) noexcept {
        switch (space) {
        case Space::Bram:
            return static_cast<std::uint64_t>(INGRID_BRAM_SIZE);
        case Space::Mbox:
            return static_cast<std::uint64_t>(INGRID_MAILBOX_CORE_SPAN);
        case Space::Bringup:
            return static_cast<std::uint64_t>(INGRID_BRINGUP_HPS_SPAN);
        case Space::Ddr:
            return static_cast<std::uint64_t>(INGRID_DDR_SIZE);
        case Space::CacheCtrl:
            return static_cast<std::uint64_t>(INGRID_CACHE_CTRL_CORE_SPAN);
        }
        return 0ULL;
    }

    [[nodiscard]] static constexpr Status validate_access(Space space, std::uint32_t width,
                                                          std::uint64_t offset) noexcept {
        const std::uint64_t span = space_span(space);
        if (span == 0ULL) {
            return Status::InvalidArg;
        }
        if (width != 1U && width != 2U && width != 4U) {
            return Status::InvalidArg;
        }
        if (offset > span || (span - offset) < static_cast<std::uint64_t>(width)) {
            return Status::OutOfBounds;
        }
        if ((offset % static_cast<std::uint64_t>(width)) != 0ULL) {
            return Status::InvalidArg;
        }
        return Status::Ok;
    }

    void idle_hps_buses() {
        dut_->bu_address = 0U;
        dut_->bu_read = 0U;
        dut_->bu_write = 0U;
        dut_->bu_writedata = 0U;
        dut_->bu_byteenable = 0U;

        dut_->mbox_address = 0U;
        dut_->mbox_read = 0U;
        dut_->mbox_write = 0U;
        dut_->mbox_writedata = 0U;
        dut_->mbox_byteenable = 0U;

        dut_->cache_address = 0U;
        dut_->cache_read = 0U;
        dut_->cache_write = 0U;
        dut_->cache_writedata = 0U;
        dut_->cache_byteenable = 0U;

        dut_->bram_s1_address = 0U;
        dut_->bram_s1_read = 0U;
        dut_->bram_s1_write = 0U;
        dut_->bram_s1_writedata = 0U;
        dut_->bram_s1_byteenable = 0U;
    }

    void avmm_write_word_raw(Space space, std::uint32_t word_addr, std::uint32_t wdata,
                             std::uint8_t be) {
        step_until_hps_low();
        idle_hps_buses();

        switch (space) {
        case Space::Bram:
            dut_->bram_s1_address = static_cast<std::uint16_t>(word_addr & 0x7FFFU);
            dut_->bram_s1_writedata = wdata;
            dut_->bram_s1_byteenable = be;
            dut_->bram_s1_write = 1U;
            break;
        case Space::Mbox:
            dut_->mbox_address = static_cast<std::uint8_t>(word_addr & 0xFFU);
            dut_->mbox_writedata = wdata;
            dut_->mbox_byteenable = be;
            dut_->mbox_write = 1U;
            break;
        case Space::Bringup:
            dut_->bu_address = static_cast<std::uint8_t>(word_addr & 0x3FU);
            dut_->bu_writedata = wdata;
            dut_->bu_byteenable = be;
            dut_->bu_write = 1U;
            break;
        case Space::CacheCtrl:
            dut_->cache_address = static_cast<std::uint8_t>(word_addr & 0xFFU);
            dut_->cache_writedata = wdata;
            dut_->cache_byteenable = be;
            dut_->cache_write = 1U;
            break;
        case Space::Ddr:
            return;
        }

        eval_and_dump();
        step_until_hps_posedge();
        idle_hps_buses();
        eval_and_dump();
    }

    void step_until_hps_low() {
        while (dut_->clk_hps != 0U) {
            step_next_edge();
        }
    }

    void step_until_hps_posedge() {
        while (true) {
            const bool was_low = (dut_->clk_hps == 0U);
            step_next_edge();
            if (was_low && dut_->clk_hps == 1U) {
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
        if (irq_available_ && irq_enabled_ && dut_->mailbox_hps_irq != 0U) {
            ++irq_count_;
            irq_enabled_ = false;
        }
    }

    // ------------------------------------------------------------------
    // UART serial bridge state machines (8N1, LSB-first, idle high)
    // ------------------------------------------------------------------
    enum class UartLineState : std::uint8_t { Idle, Start, Data, Stop };

    void reset_uart_bridge() {
        uart_rx_from_dut_state_ = UartLineState::Idle;
        uart_rx_from_dut_cnt_ = 0U;
        uart_rx_from_dut_bit_ = 0U;
        uart_rx_from_dut_byte_ = 0U;
        uart_tx_buf_.clear();

        uart_tx_to_dut_state_ = UartLineState::Idle;
        uart_tx_to_dut_cnt_ = 0U;
        uart_tx_to_dut_bit_ = 0U;
        uart_tx_to_dut_byte_ = 0U;
        uart_rx_queue_.clear();
    }

    void tick_uart_on_core_posedge() {
        // 1) Decode bytes transmitted by DUT on `dut_->uart_tx`.
        const bool tx_pin = (dut_->uart_tx != 0U);
        if (dut_->base_reset != 0U) {
            uart_rx_from_dut_state_ = UartLineState::Idle;
            uart_rx_from_dut_cnt_ = 0U;
        } else {
            switch (uart_rx_from_dut_state_) {
            case UartLineState::Idle:
                if (!tx_pin) {
                    uart_rx_from_dut_state_ = UartLineState::Start;
                    uart_rx_from_dut_cnt_ = std::max<std::uint32_t>(1U, uart_clocks_per_bit_ / 2U);
                }
                break;
            case UartLineState::Start:
                if (--uart_rx_from_dut_cnt_ == 0U) {
                    if (!tx_pin) {
                        uart_rx_from_dut_byte_ = 0U;
                        uart_rx_from_dut_bit_ = 0U;
                        uart_rx_from_dut_cnt_ = uart_clocks_per_bit_;
                        uart_rx_from_dut_state_ = UartLineState::Data;
                    } else {
                        uart_rx_from_dut_state_ = UartLineState::Idle;
                    }
                }
                break;
            case UartLineState::Data:
                if (--uart_rx_from_dut_cnt_ == 0U) {
                    if (tx_pin) {
                        uart_rx_from_dut_byte_ |=
                            static_cast<std::uint8_t>(1U << uart_rx_from_dut_bit_);
                    }
                    ++uart_rx_from_dut_bit_;
                    uart_rx_from_dut_cnt_ = uart_clocks_per_bit_;
                    if (uart_rx_from_dut_bit_ == 8U) {
                        uart_rx_from_dut_state_ = UartLineState::Stop;
                    }
                }
                break;
            case UartLineState::Stop:
                if (--uart_rx_from_dut_cnt_ == 0U) {
                    if (tx_pin) {
                        uart_tx_buf_.push_back(uart_rx_from_dut_byte_);
                    }
                    uart_rx_from_dut_state_ = UartLineState::Idle;
                }
                break;
            }
        }

        // 2) Drive host-queued RX bytes onto `dut_->uart_rx`.
        std::uint8_t desired_rx = dut_->uart_rx;
        if (dut_->base_reset != 0U) {
            uart_tx_to_dut_state_ = UartLineState::Idle;
            uart_tx_to_dut_cnt_ = 0U;
            desired_rx = 1U;
        } else {
            switch (uart_tx_to_dut_state_) {
            case UartLineState::Idle:
                desired_rx = 1U;
                if (!uart_rx_queue_.empty()) {
                    uart_tx_to_dut_byte_ = uart_rx_queue_.front();
                    uart_rx_queue_.pop_front();
                    uart_tx_to_dut_bit_ = 0U;
                    uart_tx_to_dut_cnt_ = uart_clocks_per_bit_;
                    uart_tx_to_dut_state_ = UartLineState::Start;
                    desired_rx = 0U;
                }
                break;
            case UartLineState::Start:
                if (--uart_tx_to_dut_cnt_ == 0U) {
                    desired_rx = static_cast<std::uint8_t>(uart_tx_to_dut_byte_ & 1U);
                    uart_tx_to_dut_bit_ = 0U;
                    uart_tx_to_dut_cnt_ = uart_clocks_per_bit_;
                    uart_tx_to_dut_state_ = UartLineState::Data;
                }
                break;
            case UartLineState::Data:
                if (--uart_tx_to_dut_cnt_ == 0U) {
                    ++uart_tx_to_dut_bit_;
                    uart_tx_to_dut_cnt_ = uart_clocks_per_bit_;
                    if (uart_tx_to_dut_bit_ == 8U) {
                        desired_rx = 1U;
                        uart_tx_to_dut_state_ = UartLineState::Stop;
                    } else {
                        desired_rx = static_cast<std::uint8_t>(
                            (static_cast<std::uint32_t>(uart_tx_to_dut_byte_) >>
                             uart_tx_to_dut_bit_) &
                            1U);
                    }
                }
                break;
            case UartLineState::Stop:
                if (--uart_tx_to_dut_cnt_ == 0U) {
                    desired_rx = 1U;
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
    std::vector<std::uint8_t> bootloader_;
    bool has_bootloader_ = false;
    DdrMemoryModel ddr_;
    std::uint64_t core_cycles_ = 0U;

    std::uint64_t core_low_ps_ = 10000ULL;
    std::uint64_t core_high_ps_ = 10000ULL;
    std::uint64_t now_ps_ = 0ULL;
    std::uint64_t next_hps_edge_ps_ = kHpsHalfPeriodPs;
    std::uint64_t next_core_edge_ps_ = kDefaultCorePhasePs;
    std::uint64_t next_pix_edge_ps_ = kDefaultPixPhasePs;

    bool irq_available_ = true;
    bool irq_enabled_ = false;
    std::uint32_t irq_count_ = 0U;

    std::uint32_t uart_clocks_per_bit_ = 432U;
    UartLineState uart_rx_from_dut_state_ = UartLineState::Idle;
    std::uint32_t uart_rx_from_dut_cnt_ = 0U;
    std::uint8_t uart_rx_from_dut_bit_ = 0U;
    std::uint8_t uart_rx_from_dut_byte_ = 0U;
    std::deque<std::uint8_t> uart_tx_buf_;

    UartLineState uart_tx_to_dut_state_ = UartLineState::Idle;
    std::uint32_t uart_tx_to_dut_cnt_ = 0U;
    std::uint8_t uart_tx_to_dut_bit_ = 0U;
    std::uint8_t uart_tx_to_dut_byte_ = 0U;
    std::deque<std::uint8_t> uart_rx_queue_;

    std::unique_ptr<VerilatedContext> contextp_;
    std::unique_ptr<Vingrid_fabric_sim_top> dut_;
#if VM_TRACE
    std::unique_ptr<VerilatedVcdC> tfp_;
#endif

#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
    // ------------------------------------------------------------------
    // Spike tandem lockstep co-simulation (`--cosim`)
    // ------------------------------------------------------------------
    // The RVFI-lite tap is exported from the Verilator top as `rvfi_*`.
    static constexpr std::uint64_t kCosimInjectAfterRetires = 64U;

    [[nodiscard]] ingrid_sim::RvfiEvent sample_rvfi_event() const {
        ingrid_sim::RvfiEvent ev{};
        ev.valid = dut_->rvfi_valid != 0U;
        ev.trap = dut_->rvfi_trap != 0U;
        ev.intr = dut_->rvfi_intr != 0U;
        ev.insn_valid = dut_->rvfi_insn_valid != 0U;
        ev.pc = dut_->rvfi_pc;
        ev.next_pc = dut_->rvfi_next_pc;
        ev.insn = dut_->rvfi_insn;
        ev.insn_len = dut_->rvfi_insn_len;
        ev.rd_wen = dut_->rvfi_rd_wen != 0U;
        ev.rd_addr = dut_->rvfi_rd_addr;
        ev.rd_wdata = dut_->rvfi_rd_wdata;
        ev.priv = dut_->rvfi_priv;
        ev.cause = dut_->rvfi_cause;
        ev.tval = dut_->rvfi_tval;
        ev.epc = dut_->rvfi_epc;
        ev.trap_to_s = dut_->rvfi_trap_to_s != 0U;
        ev.mem_valid = dut_->rvfi_mem_valid != 0U;
        ev.mem_write = dut_->rvfi_mem_write != 0U;
        ev.mem_size = dut_->rvfi_mem_size;
        ev.mem_addr = dut_->rvfi_mem_addr;
        ev.mem_wdata = dut_->rvfi_mem_wdata;
        ev.mem_rdata = dut_->rvfi_mem_rdata;
        ev.fetch_addr = dut_->rvfi_fetch_addr;
        ev.fetch_addr_plus_2 = dut_->rvfi_fetch_addr_plus_2;
        ev.mtime = dut_->rvfi_mtime;
        ev.core_cycles = core_cycles_;
        ev.sim_time_ns = sim_time_ns();
        return ev;
    }

    // Live CSR/privilege bundle sampled *after* the retiring edge.
    [[nodiscard]] ingrid_sim::CosimCsrSnapshot sample_csr_snapshot() const {
        ingrid_sim::CosimCsrSnapshot csr{};
        csr.priv = dut_->rvfi_priv;
        csr.mstatus = dut_->rvfi_csr_mstatus;
        csr.mtvec = dut_->rvfi_csr_mtvec;
        csr.mepc = dut_->rvfi_csr_mepc;
        csr.mcause = dut_->rvfi_csr_mcause;
        csr.mtval = dut_->rvfi_csr_mtval;
        csr.mie = dut_->rvfi_csr_mie;
        csr.mip = dut_->rvfi_csr_mip;
        csr.medeleg = dut_->rvfi_csr_medeleg;
        csr.mideleg = dut_->rvfi_csr_mideleg;
        csr.mcounteren = dut_->rvfi_csr_mcounteren;
        csr.mcountinhibit = dut_->rvfi_csr_mcountinhibit;
        csr.menvcfg = dut_->rvfi_csr_menvcfg;
        csr.senvcfg = dut_->rvfi_csr_senvcfg;
        csr.sscratch = dut_->rvfi_csr_sscratch;
        csr.stvec = dut_->rvfi_csr_stvec;
        csr.sepc = dut_->rvfi_csr_sepc;
        csr.scause = dut_->rvfi_csr_scause;
        csr.stval = dut_->rvfi_csr_stval;
        csr.stimecmp = dut_->rvfi_csr_stimecmp;
        csr.satp = dut_->rvfi_csr_satp;
        csr.pmpcfg0 = dut_->rvfi_csr_pmpcfg0;
        csr.pmpaddr.at(0U) = dut_->rvfi_csr_pmpaddr0;
        csr.pmpaddr.at(1U) = dut_->rvfi_csr_pmpaddr1;
        csr.pmpaddr.at(2U) = dut_->rvfi_csr_pmpaddr2;
        csr.pmpaddr.at(3U) = dut_->rvfi_csr_pmpaddr3;
        csr.pmpaddr.at(4U) = dut_->rvfi_csr_pmpaddr4;
        csr.pmpaddr.at(5U) = dut_->rvfi_csr_pmpaddr5;
        csr.pmpaddr.at(6U) = dut_->rvfi_csr_pmpaddr6;
        csr.pmpaddr.at(7U) = dut_->rvfi_csr_pmpaddr7;
        return csr;
    }

    // The authoritative 32 KiB BRAM byte array inside the Verilator model.
    // Verilator keeps unpacked byte arrays as a contiguous `VlUnpacked<CData>`
    // member, so Spike's `addr_to_mem` can point straight at it.
    [[nodiscard]] std::span<std::uint8_t> bram_bytes() noexcept {
        auto* root = static_cast<Vingrid_fabric_sim_top___024root*>(dut_->rootp);
        return std::span<std::uint8_t>{root->ingrid_fabric_sim_top__DOT__bram_mem.data(),
                                       static_cast<std::size_t>(INGRID_BRAM_SIZE)};
    }

    [[nodiscard]] static std::array<std::uint32_t, 16>
    palette_from_wide(const VlWide<12>& wide) noexcept {
        std::array<std::uint32_t, 16> out{};
        for (std::size_t i = 0U; i < out.size(); ++i) {
            const std::size_t bit = i * 24U;
            const std::size_t word = bit / 32U;
            const std::size_t shift = bit % 32U;
            std::uint64_t value = static_cast<std::uint64_t>(wide.data()[word]) >> shift;
            if (shift != 0U) {
                value |= static_cast<std::uint64_t>(wide.data()[word + 1U]) << (32U - shift);
            }
            out.at(i) = static_cast<std::uint32_t>(value & 0xFFFFFFULL);
        }
        return out;
    }

    [[nodiscard]] ingrid_sim::CosimHdmiState sample_hdmi_state() const {
        ingrid_sim::CosimHdmiState state{};
        state.ctrl = dut_->cosim_hdmi_ctrl_reg;
        state.scroll_row = dut_->cosim_hdmi_scroll_row_reg;
        state.cursor_pos = dut_->cosim_hdmi_cursor_pos_reg;
        state.cursor_shape = dut_->cosim_hdmi_cursor_shape_reg;
        state.border_rgb = dut_->cosim_hdmi_border_rgb_reg;
        state.palette = palette_from_wide(dut_->cosim_hdmi_palette_reg);
        state.mode_timing_h = dut_->cosim_hdmi_mode_timing_h_reg;
        state.mode_timing_v = dut_->cosim_hdmi_mode_timing_v_reg;
        state.mode_config = dut_->cosim_hdmi_mode_config_reg;
        state.frame_count = dut_->cosim_hdmi_frame_count_reg;
        state.irq_enable = dut_->cosim_hdmi_irq_enable_reg;
        state.irq_pending = dut_->cosim_hdmi_irq_pending_reg;
        state.cfg_req_tog = dut_->cosim_hdmi_cfg_req_tog != 0U;
        state.rearm_commit = dut_->cosim_hdmi_rearm_commit != 0U;
        state.prev_in_flight = dut_->cosim_hdmi_prev_in_flight != 0U;
        state.i2c_cfg_req_tog = dut_->cosim_hdmi_i2c_cfg_req_tog != 0U;
        state.i2c_cfg_rearm = dut_->cosim_hdmi_i2c_cfg_rearm != 0U;
        state.i2c_reinit_rearm = dut_->cosim_hdmi_i2c_reinit_rearm != 0U;
        state.i2c_snap_hdmi_mode = dut_->cosim_hdmi_i2c_snap_hdmi_mode != 0U;
        state.i2c_snap_hsync_neg = dut_->cosim_hdmi_i2c_snap_hsync_neg != 0U;
        state.i2c_snap_vsync_neg = dut_->cosim_hdmi_i2c_snap_vsync_neg != 0U;
        state.i2c_snap_aspect_16_9 = dut_->cosim_hdmi_i2c_snap_aspect_16_9 != 0U;
        state.i2c_snap_avi_vic = dut_->cosim_hdmi_i2c_snap_avi_vic;
        state.i2c_snap_do_reinit = dut_->cosim_hdmi_i2c_snap_do_reinit != 0U;
        state.prev_hpd = dut_->cosim_hdmi_prev_hpd != 0U;
        state.snap_ctrl = dut_->cosim_hdmi_snap_ctrl;
        state.snap_scroll = dut_->cosim_hdmi_snap_scroll;
        state.snap_cpos = dut_->cosim_hdmi_snap_cpos;
        state.snap_cshp = dut_->cosim_hdmi_snap_cshp;
        state.snap_border = dut_->cosim_hdmi_snap_border;
        state.snap_palette = palette_from_wide(dut_->cosim_hdmi_snap_palette);
        state.snap_timing_h = dut_->cosim_hdmi_snap_timing_h;
        state.snap_timing_v = dut_->cosim_hdmi_snap_timing_v;
        state.snap_mode_cfg = dut_->cosim_hdmi_snap_mode_cfg;
        state.fb_q_a = dut_->cosim_hdmi_fb_q_a;
        state.fb_rd_valid = dut_->cosim_hdmi_fb_rd_valid != 0U;
        state.font_q_a = dut_->cosim_hdmi_font_q_a;
        state.font_rd_valid = dut_->cosim_hdmi_font_rd_valid != 0U;
        state.pll_mode = dut_->cosim_hdmi_pll_mode_q != 0U;
        state.pll_n = dut_->cosim_hdmi_pll_n_q;
        state.pll_m = dut_->cosim_hdmi_pll_m_q;
        state.pll_c = dut_->cosim_hdmi_pll_c_q;
        state.pll_k = dut_->cosim_hdmi_pll_k_q;
        state.pll_bw = dut_->cosim_hdmi_pll_bw_q;
        state.pll_cp = dut_->cosim_hdmi_pll_cp_q;
        state.pll_vco = dut_->cosim_hdmi_pll_vco_q;
        state.pll_relock_cnt = dut_->cosim_hdmi_pll_relock_cnt_q;
        return state;
    }

    [[nodiscard]] ingrid_sim::CosimPlicState sample_plic_state() const {
        ingrid_sim::CosimPlicState state{};
        state.prio1 = dut_->cosim_plic_prio1;
        state.prio2 = dut_->cosim_plic_prio2;
        state.prio3 = dut_->cosim_plic_prio3;
        state.prio4 = dut_->cosim_plic_prio4;
        state.enable_m = dut_->cosim_plic_enable_m;
        state.enable_s = dut_->cosim_plic_enable_s;
        state.thresh_m = dut_->cosim_plic_thresh_m;
        state.thresh_s = dut_->cosim_plic_thresh_s;
        state.claimed = dut_->cosim_plic_claimed;
        state.irq_m_external = dut_->cosim_plic_irq_m_external != 0U;
        state.irq_s_external = dut_->cosim_plic_irq_s_external != 0U;
        return state;
    }

    [[nodiscard]] ingrid_sim::CosimPeripheralPreEdge sample_peripheral_pre() const {
        ingrid_sim::CosimPeripheralPreEdge pre{};
        pre.core_cycles = core_cycles_;
        pre.sim_time_ns = sim_time_ns();
        pre.base_reset = dut_->base_reset != 0U;
        pre.bus_gated = dut_->cosim_bus_gated != 0U;
        pre.hdmi_soft_rst = dut_->hdmi_soft_rst != 0U;
        pre.plic_soft_rst = dut_->cosim_plic_soft_rst != 0U;

        pre.hdmi_ctrl_address = dut_->cosim_hdmi_ctrl_address;
        pre.hdmi_ctrl_read = dut_->cosim_hdmi_ctrl_read != 0U;
        pre.hdmi_ctrl_write = dut_->cosim_hdmi_ctrl_write != 0U;
        pre.hdmi_ctrl_writedata = dut_->cosim_hdmi_ctrl_writedata;
        pre.hdmi_ctrl_byteenable = dut_->cosim_hdmi_ctrl_byteenable;
        pre.hdmi_ctrl_readdata = dut_->cosim_hdmi_ctrl_readdata;
        pre.hdmi_ctrl_waitrequest = dut_->cosim_hdmi_ctrl_waitrequest != 0U;
        pre.hdmi_ctrl_readdatavalid = dut_->cosim_hdmi_ctrl_readdatavalid != 0U;

        pre.hdmi_pll_address = dut_->cosim_hdmi_pll_address;
        pre.hdmi_pll_read = dut_->cosim_hdmi_pll_read != 0U;
        pre.hdmi_pll_write = dut_->cosim_hdmi_pll_write != 0U;
        pre.hdmi_pll_writedata = dut_->cosim_hdmi_pll_writedata;
        pre.hdmi_pll_byteenable = dut_->cosim_hdmi_pll_byteenable;
        pre.hdmi_pll_readdata = dut_->cosim_hdmi_pll_readdata;
        pre.hdmi_pll_waitrequest = dut_->cosim_hdmi_pll_waitrequest != 0U;
        pre.hdmi_pll_readdatavalid = dut_->cosim_hdmi_pll_readdatavalid != 0U;

        pre.hdmi_font_address = dut_->cosim_hdmi_font_address;
        pre.hdmi_font_read = dut_->cosim_hdmi_font_read != 0U;
        pre.hdmi_font_write = dut_->cosim_hdmi_font_write != 0U;
        pre.hdmi_font_writedata = dut_->cosim_hdmi_font_writedata;
        pre.hdmi_font_byteenable = dut_->cosim_hdmi_font_byteenable;
        pre.hdmi_font_readdata = dut_->cosim_hdmi_font_readdata;
        pre.hdmi_font_waitrequest = dut_->cosim_hdmi_font_waitrequest != 0U;
        pre.hdmi_font_readdatavalid = dut_->cosim_hdmi_font_readdatavalid != 0U;

        pre.hdmi_fb_address = dut_->cosim_hdmi_fb_address;
        pre.hdmi_fb_read = dut_->cosim_hdmi_fb_read != 0U;
        pre.hdmi_fb_write = dut_->cosim_hdmi_fb_write != 0U;
        pre.hdmi_fb_writedata = dut_->cosim_hdmi_fb_writedata;
        pre.hdmi_fb_byteenable = dut_->cosim_hdmi_fb_byteenable;
        pre.hdmi_fb_readdata = dut_->cosim_hdmi_fb_readdata;
        pre.hdmi_fb_waitrequest = dut_->cosim_hdmi_fb_waitrequest != 0U;
        pre.hdmi_fb_readdatavalid = dut_->cosim_hdmi_fb_readdatavalid != 0U;

        pre.hdmi_inputs.vblank_sync = dut_->cosim_hdmi_vblank_sync != 0U;
        pre.hdmi_inputs.vsync_pulse = dut_->cosim_hdmi_vsync_pulse != 0U;
        pre.hdmi_inputs.cfg_ack_sync = dut_->cosim_hdmi_cfg_ack_sync != 0U;
        pre.hdmi_inputs.i2c_cfg_ack_sync = dut_->cosim_hdmi_i2c_cfg_ack_sync != 0U;
        pre.hdmi_inputs.i2c_done_sync = dut_->cosim_hdmi_i2c_done_sync != 0U;
        pre.hdmi_inputs.hpd_sync = dut_->cosim_hdmi_hpd_sync != 0U;
        pre.hdmi_inputs.i2c_nack_sync = dut_->cosim_hdmi_i2c_nack_sync != 0U;
        pre.hdmi_inputs.pll_locked_sync = dut_->cosim_hdmi_pll_locked_sync != 0U;
        pre.hdmi_inputs.i2c_init_count = dut_->cosim_hdmi_i2c_init_count;

        pre.plic_address = dut_->cosim_plic_address;
        pre.plic_read = dut_->cosim_plic_read != 0U;
        pre.plic_write = dut_->cosim_plic_write != 0U;
        pre.plic_writedata = dut_->cosim_plic_writedata;
        pre.plic_byteenable = dut_->cosim_plic_byteenable;
        pre.plic_readdata = dut_->cosim_plic_readdata;
        pre.plic_waitrequest = dut_->cosim_plic_waitrequest != 0U;
        pre.plic_readdatavalid = dut_->cosim_plic_readdatavalid != 0U;
        pre.plic_irq_sources = dut_->cosim_plic_irq_sources;
        return pre;
    }

    [[nodiscard]] ingrid_sim::CosimPeripheralPostEdge sample_peripheral_post() const {
        ingrid_sim::CosimPeripheralPostEdge post{};
        post.core_cycles = core_cycles_;
        post.sim_time_ns = sim_time_ns();
        post.base_reset = dut_->base_reset != 0U;
        post.hdmi_soft_rst = dut_->hdmi_soft_rst != 0U;
        post.plic_soft_rst = dut_->cosim_plic_soft_rst != 0U;
        post.plic_irq_sources = dut_->cosim_plic_irq_sources;
        post.hdmi_irq = dut_->hdmi_irq != 0U;
        post.hdmi_state = sample_hdmi_state();
        post.plic_state = sample_plic_state();
        return post;
    }

    void report_cosim_failure(const std::string& detail) {
        cosim_failed_ = true;
        fmt::print(stderr, "spike-cosim: {}\n", detail);
    }

    // Called after every `clk_core` rising edge has been evaluated.
    void service_cosim_core_cycle() {
        if (cosim_ == nullptr) {
            return;
        }
        if (!cosim_failed_) {
            if (auto diag = cosim_->on_core_edge(peripheral_pre_, sample_peripheral_post());
                diag.has_value()) {
                report_cosim_failure(*diag);
            }
        }
        const bool released = (dut_->core_released != 0U);
        if (released && !cosim_core_released_ && !cosim_failed_) {
            // Hard reset or `ingrid_bringup` warm restart released the core:
            // Spike restarts at PC=0 with the RTL's reset CSR image while
            // BRAM/DDR contents persist exactly like the hardware.
            if (auto diag = cosim_->reset(sample_csr_snapshot()); diag.has_value()) {
                report_cosim_failure(*diag);
            }
        }
        cosim_core_released_ = released;
        if (!released || cosim_failed_) {
            return;
        }
        if (!rvfi_pending_.valid && !rvfi_pending_.trap) {
            return;
        }
        maybe_inject_cosim_divergence(rvfi_pending_);
        if (auto diag = cosim_->on_commit(rvfi_pending_, sample_csr_snapshot()); diag.has_value()) {
            report_cosim_failure(*diag);
        }
    }

    // Negative self-test: perturb the *observation* (not the RTL) once, exactly
    // like a buggy RVFI tap would, so the checker must report a divergence.
    void maybe_inject_cosim_divergence(ingrid_sim::RvfiEvent& ev) {
        if (cosim_injected_ || opts_.cosim_inject.empty()) {
            return;
        }
        if (ev.valid) {
            ++cosim_retire_events_;
        }
        if (ev.trap) {
            ++cosim_trap_events_;
        }
        const bool armed = cosim_retire_events_ > kCosimInjectAfterRetires;
        const std::string& kind = opts_.cosim_inject;
        bool fire = false;
        if (kind == "rd") {
            fire = ev.valid && ev.rd_wen && ev.rd_addr != 0U && armed;
        } else if (kind == "next-pc") {
            fire = ev.valid && armed;
        } else if (kind == "trap-cause") {
            fire = ev.trap && cosim_trap_events_ > 1U;
        }
        if (!fire) {
            return;
        }
        cosim_injected_ = true;
        if (kind == "rd") {
            ev.rd_wdata ^= 0x1ULL;
        } else if (kind == "next-pc") {
            ev.next_pc += 4U;
        } else {
            ev.cause ^= 0x1ULL;
        }
        fmt::print(stderr,
                   "spike-cosim: injected '{}' divergence at cycle {} pc=0x{:016x} "
                   "(negative self-test)\n",
                   kind, ev.core_cycles, ev.pc);
    }

    std::unique_ptr<ingrid_sim::SpikeCosim> cosim_;
    ingrid_sim::RvfiEvent rvfi_pending_;
    ingrid_sim::CosimPeripheralPreEdge peripheral_pre_;
    bool cosim_core_released_ = false;
    bool cosim_failed_ = false;
    bool cosim_injected_ = false;
    std::uint64_t cosim_retire_events_ = 0U;
    std::uint64_t cosim_trap_events_ = 0U;
#endif
};

// Baseline builds have no Spike dependency: the additive IPC query is still
// available and reports an inactive addon.
[[nodiscard]] bool fabric_cosim_failed(const FabricSimulator& sim) {
#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
    return sim.cosim_failed();
#else
    (void)sim;
    return false;
#endif
}

[[nodiscard]] bool fabric_cosim_active(const FabricSimulator& sim) {
#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
    return sim.cosim_active();
#else
    (void)sim;
    return false;
#endif
}

[[nodiscard]] FabricSimulator::CosimStatus fabric_cosim_status(const FabricSimulator& sim) {
#if defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM
    return sim.cosim_status();
#else
    (void)sim;
    return FabricSimulator::CosimStatus{};
#endif
}

bool handle_client(int client_fd, FabricSimulator& sim, bool& shutdown_requested) {
    while (!stop_requested()) {
        RequestBuffer hdr_buf{};
        bool clean_eof = false;
        if (!read_exact(client_fd, hdr_buf, &clean_eof)) {
            return clean_eof;
        }

        const RequestHeader req = decode_request(hdr_buf);
        ResponseHeader resp{};
        resp.magic = kProtocolMagic;
        resp.status = Status::Ok;

        if (req.magic != kProtocolMagic || req.version != kProtocolVersion) {
            resp.status = Status::InvalidArg;
            (void)send_response(client_fd, resp);
            return false;
        }

        const std::optional<Opcode> opcode = parse_opcode(req.opcode);
        if (!opcode.has_value()) {
            resp.status = Status::InvalidArg;
            if (!send_response(client_fd, resp)) {
                return false;
            }
            continue;
        }

        std::vector<std::uint8_t> req_payload;
        if (opcode_has_request_payload(*opcode)) {
            if (req.width_or_len > kMaxPayloadBytes) {
                resp.status = Status::OutOfBounds;
                (void)send_response(client_fd, resp);
                return false;
            }
            if (req.width_or_len > 0U) {
                req_payload.resize(req.width_or_len);
                if (!read_exact(client_fd, req_payload)) {
                    return false;
                }
            }
        }

        std::vector<std::uint8_t> resp_payload;

        if (fabric_cosim_failed(sim) && !opcode_allowed_after_cosim_failure(*opcode)) {
            resp.status = Status::InternalError;
            if (!send_response(client_fd, resp)) {
                return false;
            }
            continue;
        }

        switch (*opcode) {
        case Opcode::Ping:
            resp.value = sim.sim_time_ns();
            resp.extra = sim.irq_available() ? 1U : 0U;
            break;

        case Opcode::Read: {
            std::uint64_t val = 0ULL;
            resp.status = sim.avmm_read(req.space, req.width_or_len, req.arg0, val);
            resp.value = val;
            break;
        }

        case Opcode::Write:
            resp.status = sim.avmm_write(req.space, req.width_or_len, req.arg0, req.arg1);
            break;

        case Opcode::StepNs:
            sim.step_ns(req.arg0);
            resp.value = sim.sim_time_ns();
            break;

        case Opcode::GetTimeNs:
            resp.value = sim.sim_time_ns();
            break;

        case Opcode::IrqOpen:
        case Opcode::IrqInfo:
            resp.value = static_cast<std::uint64_t>(sim.irq_count());
            resp.extra = sim.irq_available() ? 1U : 0U;
            break;

        case Opcode::IrqSetEnable:
            if (req.space != 0U && req.space != 1U) {
                resp.status = Status::InvalidArg;
            } else {
                resp.status = sim.irq_set_enable(req.space == 1U);
                resp.value = static_cast<std::uint64_t>(sim.irq_count());
                resp.extra = sim.irq_available() ? 1U : 0U;
            }
            break;

        case Opcode::IrqWait: {
            std::uint32_t new_count = 0U;
            resp.status = sim.irq_wait(static_cast<std::uint32_t>(req.arg0), req.arg1, new_count);
            resp.value = static_cast<std::uint64_t>(new_count);
            resp.extra = sim.irq_available() ? 1U : 0U;
            break;
        }

        case Opcode::SetIrqAvailable:
            if (req.space != 0U && req.space != 1U) {
                resp.status = Status::InvalidArg;
            } else {
                sim.set_irq_available(req.space == 1U);
                resp.value = static_cast<std::uint64_t>(sim.irq_count());
                resp.extra = sim.irq_available() ? 1U : 0U;
            }
            break;

        case Opcode::Reset:
            if ((req.space != 0U && req.space != 1U) ||
                (req.space == 1U && !sim.has_bootloader())) {
                resp.status = Status::InvalidArg;
            } else {
                sim.hard_reset(req.space == 1U);
                resp.value = sim.sim_time_ns();
            }
            break;

        case Opcode::LoadBram: {
            const auto bram_size = static_cast<std::uint64_t>(INGRID_BRAM_SIZE);
            if (req.arg0 > bram_size ||
                (bram_size - req.arg0) < static_cast<std::uint64_t>(req.width_or_len)) {
                resp.status = Status::OutOfBounds;
            } else {
                if (!req_payload.empty()) {
                    sim.load_bram_bytes(req.arg0, req_payload);
                }
                resp.value = static_cast<std::uint64_t>(req_payload.size());
            }
            break;
        }

        case Opcode::LoadDdr:
            resp.status = sim.load_ddr_bytes(req.arg0, req_payload);
            if (resp.status == Status::Ok) {
                resp.value = static_cast<std::uint64_t>(req_payload.size());
            }
            break;

        case Opcode::ReadDdr:
            if (req.width_or_len > kMaxPayloadBytes) {
                resp.status = Status::OutOfBounds;
            } else {
                resp.status = sim.read_ddr_bytes(req.arg0, req.width_or_len, resp_payload);
                if (resp.status == Status::Ok) {
                    resp.data_len = static_cast<std::uint32_t>(resp_payload.size());
                    resp.value = static_cast<std::uint64_t>(resp_payload.size());
                }
            }
            break;

        case Opcode::SetDdrConfig: {
            std::uint64_t packed = 0ULL;
            std::uint32_t violations = 0U;
            resp.status = sim.set_ddr_config(req.arg0, req.arg1, packed, violations);
            resp.value = packed;
            resp.extra = violations;
            break;
        }

        case Opcode::GetDdrStats:
            if (req.space != 0U && req.space != 1U) {
                resp.status = Status::InvalidArg;
            } else {
                const DdrMemoryModel::Stats stats = sim.get_ddr_stats(req.space == 1U);
                resp.value = static_cast<std::uint64_t>(stats.core_reads) |
                             (static_cast<std::uint64_t>(stats.core_writes) << 32U);
                resp.extra = stats.violation_count;
            }
            break;

        case Opcode::GetCosimStats: {
            // Additive, backward-compatible status query. Always succeeds:
            // baselines built without INGRID_SIM_COSIM report `active = 0` and
            // all-zero counters. Payload: u64 traps, u64 interrupts,
            // u64 MMIO reads (little-endian).
            const FabricSimulator::CosimStatus stats = fabric_cosim_status(sim);
            resp.value = stats.committed_insns;
            resp.extra = stats.mismatches;
            resp.reserved = stats.active ? 1U : 0U;
            resp_payload.resize(24U);
            store_le64(std::span<std::uint8_t>{resp_payload}.subspan(0U, 8U), stats.traps);
            store_le64(std::span<std::uint8_t>{resp_payload}.subspan(8U, 8U), stats.interrupts);
            store_le64(std::span<std::uint8_t>{resp_payload}.subspan(16U, 8U), stats.mmio_reads);
            resp.data_len = static_cast<std::uint32_t>(resp_payload.size());
            break;
        }

        case Opcode::UartTakeTx: {
            std::uint32_t remaining = 0U;
            resp_payload = sim.uart_take_tx(req.width_or_len, remaining);
            resp.data_len = static_cast<std::uint32_t>(resp_payload.size());
            resp.extra = remaining;
            resp.value = static_cast<std::uint64_t>(resp_payload.size());
            break;
        }

        case Opcode::UartPushRx:
            if (req_payload.size() > kMaxUartPushBytes) {
                resp.status = Status::OutOfBounds;
            } else {
                resp.value = sim.uart_push_rx(req_payload);
            }
            break;

        case Opcode::DbgReadReg:
            if (req.space >= 32U) {
                resp.status = Status::InvalidArg;
            } else {
                resp.value = sim.dbg_read_reg(req.space);
            }
            break;

        case Opcode::Shutdown:
            resp.value = sim.sim_time_ns();
            (void)send_response(client_fd, resp);
            shutdown_requested = true;
            return true;
        }

        if (!send_response(client_fd, resp, resp_payload)) {
            return false;
        }
    }
    return true;
}

void print_usage(std::string_view argv0) {
    fmt::print(stderr,
               "Usage: {} --socket <PATH> [options]\n"
               "Options:\n"
               "  --socket <PATH>            Unix domain socket path (required)\n"
               "  --bootloader <BIN_PATH>    Preload raw binary into 32 KiB BRAM at offset 0\n"
               "  --core-hz <HZ>             Core clock frequency in Hz (default: {})\n"
               "  --core-phase-ps <PS>       Core clock phase offset in ps (default: {})\n"
               "  --ddr-wait-cycles <N>      DDR avm_ddr waitrequest stall cycles (default: {})\n"
               "  --ddr-read-latency <N>     DDR avm_ddr read latency cycles, 0=same-edge "
               "(default: {})\n"
               "  --trace <VCD_PATH>         Dump VCD waveform (requires VM_TRACE build)\n"
               "  --cosim                    Enable Spike tandem lockstep checking "
               "(requires an INGRID_SIM_COSIM build)\n"
               "  --cosim-trace <PATH>       Write a commit/mismatch trace log "
               "(requires --cosim)\n"
               "  --cosim-inject-mismatch <KIND>  Checker self-test: perturb one observed\n"
               "                             commit (rd|next-pc|trap-cause)\n"
               "  -h, --help                 Show this help\n",
               argv0, static_cast<std::uint64_t>(INGRID_CORE_CLOCK_HZ), kDefaultCorePhasePs,
               kDefaultDdrWaitCycles, kDefaultDdrReadLatency);
}

[[nodiscard]] std::optional<std::uint64_t> parse_u64(std::string_view text) noexcept {
    if (text.empty()) {
        return std::nullopt;
    }
    int base = 10;
    if (text.starts_with("0x") || text.starts_with("0X")) {
        base = 16;
        text.remove_prefix(2U);
        if (text.empty()) {
            return std::nullopt;
        }
    }
    std::uint64_t value = 0ULL;
    const char* const begin = text.data();
    const char* const end = std::next(begin, static_cast<std::ptrdiff_t>(text.size()));
    const auto [ptr, ec] = std::from_chars(begin, end, value, base);
    if (ec != std::errc{} || ptr != end) {
        return std::nullopt;
    }
    return value;
}

class SocketCleanup {
public:
    SocketCleanup() = default;

    ~SocketCleanup() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
        if (bound_ && !path_.empty()) {
            ::unlink(path_.c_str());
        }
    }

    SocketCleanup(const SocketCleanup&) = delete;
    SocketCleanup& operator=(const SocketCleanup&) = delete;
    SocketCleanup(SocketCleanup&&) = delete;
    SocketCleanup& operator=(SocketCleanup&&) = delete;

    [[nodiscard]] int fd() const noexcept { return fd_; }

    void set_fd(int new_fd) noexcept { fd_ = new_fd; }

    void set_path(std::string new_path) { path_ = std::move(new_path); }

    void mark_bound() noexcept { bound_ = true; }

private:
    int fd_ = -1;
    std::string path_;
    bool bound_ = false;
};

} // namespace

int main(int argc, char** argv) {
    const std::span<char*> args(argv, static_cast<std::size_t>(std::max(argc, 0)));
    const std::string_view program_name = args.empty() ? "ingrid_fabric_sim" : args.front();

    SimOptions opts;

    auto arg_it = args.empty() ? args.end() : std::next(args.begin());
    while (arg_it != args.end()) {
        const std::string_view arg = *arg_it;
        ++arg_it;
        auto need_val = [&](std::string_view flag) -> std::optional<std::string_view> {
            if (arg_it == args.end()) {
                fmt::print(stderr, "error: missing argument for {}\n", flag);
                return std::nullopt;
            }
            const std::string_view val = *arg_it;
            ++arg_it;
            return val;
        };

        if (arg == "-h" || arg == "--help") {
            print_usage(program_name);
            return 0;
        }
        if (arg == "--socket") {
            const auto val = need_val("--socket");
            if (!val.has_value()) {
                return 2;
            }
            opts.socket_path = std::string{*val};
        } else if (arg == "--bootloader") {
            const auto val = need_val("--bootloader");
            if (!val.has_value()) {
                return 2;
            }
            opts.bootloader_path = std::filesystem::path{*val};
        } else if (arg == "--core-hz") {
            const auto val = need_val("--core-hz");
            const auto parsed = val.has_value() ? parse_u64(*val) : std::nullopt;
            if (!parsed.has_value() || *parsed == 0ULL || *parsed > kMaxCoreHz) {
                fmt::print(stderr, "error: invalid --core-hz value\n");
                return 2;
            }
            opts.core_hz = *parsed;
        } else if (arg == "--core-phase-ps") {
            const auto val = need_val("--core-phase-ps");
            const auto parsed = val.has_value() ? parse_u64(*val) : std::nullopt;
            if (!parsed.has_value()) {
                fmt::print(stderr, "error: invalid --core-phase-ps value\n");
                return 2;
            }
            opts.core_phase_ps = *parsed;
        } else if (arg == "--ddr-wait-cycles") {
            const auto val = need_val("--ddr-wait-cycles");
            const auto parsed = val.has_value() ? parse_u64(*val) : std::nullopt;
            if (!parsed.has_value() || *parsed > kMaxDdrWaitCycles) {
                fmt::print(stderr, "error: invalid --ddr-wait-cycles value\n");
                return 2;
            }
            opts.ddr_wait_cycles = static_cast<std::uint32_t>(*parsed);
        } else if (arg == "--ddr-read-latency") {
            const auto val = need_val("--ddr-read-latency");
            const auto parsed = val.has_value() ? parse_u64(*val) : std::nullopt;
            if (!parsed.has_value() || *parsed > kMaxDdrReadLatency) {
                fmt::print(stderr, "error: invalid --ddr-read-latency value\n");
                return 2;
            }
            opts.ddr_read_latency = static_cast<std::uint32_t>(*parsed);
        } else if (arg == "--trace") {
            const auto val = need_val("--trace");
            if (!val.has_value()) {
                return 2;
            }
            opts.trace_path = std::string{*val};
        } else if (arg == "--cosim") {
            opts.cosim = true;
        } else if (arg == "--cosim-trace") {
            const auto val = need_val("--cosim-trace");
            if (!val.has_value()) {
                return 2;
            }
            opts.cosim_trace_path = std::string{*val};
            opts.cosim = true;
        } else if (arg == "--cosim-inject-mismatch") {
            const auto val = need_val("--cosim-inject-mismatch");
            if (!val.has_value() || (*val != "rd" && *val != "next-pc" && *val != "trap-cause")) {
                fmt::print(stderr,
                           "error: --cosim-inject-mismatch expects rd|next-pc|trap-cause\n");
                return 2;
            }
            opts.cosim_inject = std::string{*val};
            opts.cosim = true;
        } else {
            fmt::print(stderr, "error: unknown option: {}\n", arg);
            print_usage(program_name);
            return 2;
        }
    }

    if (opts.socket_path.empty()) {
        fmt::print(stderr, "error: --socket <PATH> is required\n");
        print_usage(program_name);
        return 2;
    }

#if !VM_TRACE
    if (!opts.trace_path.empty()) {
        fmt::print(stderr,
                   "error: --trace requested but simulator was compiled without VM_TRACE\n");
        return 2;
    }
#endif

#if !(defined(INGRID_SIM_COSIM) && INGRID_SIM_COSIM)
    if (opts.cosim) {
        fmt::print(stderr, "error: --cosim requested but this simulator was built without "
                           "INGRID_SIM_COSIM\n"
                           "       build the addon with: uv run ingrid build hps-sim-cosim "
                           "(toolchain/install-spike.sh)\n");
        return 2;
    }
#endif

    std::vector<std::uint8_t> bootloader;
    const bool has_bootloader = !opts.bootloader_path.empty();
    if (has_bootloader) {
        std::string err;
        if (!load_binary_file(opts.bootloader_path, bootloader, err)) {
            fmt::print(stderr, "error: {}\n", err);
            return 1;
        }
    }

    sockaddr_un addr{};
    if (opts.socket_path.size() >= sizeof(addr.sun_path)) {
        fmt::print(stderr, "error: socket path too long (max {} bytes): {}\n",
                   sizeof(addr.sun_path) - 1U, opts.socket_path);
        return 2;
    }

    struct sigaction sa{};
    sa.sa_handler = handle_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    sigaction(SIGINT, &sa, nullptr);
    sigaction(SIGTERM, &sa, nullptr);

    // Initialize DUT, complete hard reset, and preload bootloader BEFORE
    // binding the Unix socket so clients see a ready fabric immediately.
    FabricSimulator sim(opts, std::move(bootloader), has_bootloader);

    SocketCleanup sock;
    sock.set_path(opts.socket_path);
    sock.set_fd(::socket(AF_UNIX, SOCK_STREAM, 0));
    if (sock.fd() < 0) {
        fmt::print(stderr, "error: socket(AF_UNIX) failed: {}\n", errno_message(errno));
        return 1;
    }

    ::unlink(opts.socket_path.c_str());
    addr.sun_family = AF_UNIX;
    std::ranges::copy(opts.socket_path, std::begin(addr.sun_path));

    if (::bind(sock.fd(), reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) < 0) {
        fmt::print(stderr, "error: bind({}) failed: {}\n", opts.socket_path, errno_message(errno));
        return 1;
    }
    sock.mark_bound();

    if (::listen(sock.fd(), 16) < 0) {
        fmt::print(stderr, "error: listen() failed: {}\n", errno_message(errno));
        return 1;
    }

    bool shutdown_requested = false;
    while (!stop_requested() && !shutdown_requested) {
        pollfd pfd{};
        pfd.fd = sock.fd();
        pfd.events = POLLIN;

        const int prc = ::poll(&pfd, 1, 100);
        if (prc < 0) {
            if (errno == EINTR) {
                continue;
            }
            fmt::print(stderr, "error: poll() failed: {}\n", errno_message(errno));
            return 1;
        }
        if (prc == 0) {
            continue;
        }
        if ((static_cast<std::uint32_t>(pfd.revents) & static_cast<std::uint32_t>(POLLIN)) == 0U) {
            continue;
        }

        const int client_fd = ::accept(sock.fd(), nullptr, nullptr);
        if (client_fd < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
                continue;
            }
            fmt::print(stderr, "error: accept() failed: {}\n", errno_message(errno));
            return 1;
        }

        (void)handle_client(client_fd, sim, shutdown_requested);
        ::close(client_fd);
    }

    if (fabric_cosim_active(sim) || fabric_cosim_failed(sim)) {
        const FabricSimulator::CosimStatus stats = fabric_cosim_status(sim);
        fmt::print(stderr,
                   "spike-cosim: committed={} traps={} interrupts={} mmio_reads={} mismatches={}\n",
                   stats.committed_insns, stats.traps, stats.interrupts, stats.mmio_reads,
                   stats.mismatches);
    }
    if (fabric_cosim_failed(sim)) {
        fmt::print(stderr, "spike-cosim: simulation ended with architectural divergence(s)\n");
        return 1;
    }
    return 0;
}
