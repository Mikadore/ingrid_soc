// Spike (`riscv-isa-sim` / `libriscv`) tandem lockstep checker implementation.
//
// This is the only translation unit that includes the pinned Spike headers.
// They are pulled in through `SYSTEM` include directories from
// `sim/verilator/CMakeLists.txt`, so strict project warnings never fire on
// Spike's own sources.
//
// Ingrid platform model encoded below (see also `sim/verilator/README.md`):
//
//   address map  0x0000_0000..0x0000_7FFF  32 KiB shared BRAM (canonical RTL
//                                           array, zero-copy `addr_to_mem`)
//                0x0002_0000..0x0002_00FF  mailbox
//                0x0002_0100..0x0002_01FF  UART
//                0x0002_0200..0x0002_02FF  CLINT
//                0x0002_0300..0x0002_03FF  cache control
//                0x0002_0400..0x0002_05FF  HDMI control/mode CSRs (shadowed)
//                0x0002_0600..0x0002_06FF  HDMI PLL reconfig (shadowed)
//                0x0002_4000..0x0002_4FFF  4 KiB HDMI Font RAM (shadowed)
//                0x0002_8000..0x0002_FFFF  32 KiB HDMI Cell RAM (shadowed)
//                0x0C00_0000..0x0C3F_FFFF  PLIC (shadowed)
//                0x8000_0000..0x83FF_FFFF  64 MiB DDR (canonical behavioral
//                                           SDRAM model storage, zero-copy)
//   ISA          RV64IMACSU + Zicsr + Zicntr + Zbb + Zba + Zbs + Zcb +
//                Zicbom + Zicboz + Zicond + Zifencei + Zihintntl + Zicbop +
//                Zihintpause + Zimop + Zcmop + Zihpm (hardwired-zero) +
//                Svpbmt v1.0 + Sstc v1.0.
//                Ingrid intentionally leaves the `B` bit clear in `misa`, so
//                `misa` itself is reconciled against the RTL constant;
//                `senvcfg` implements CBIE/CBCFE/CBZE, `menvcfg` additionally
//                implements PBMTE[62]/STCE[63], `stimecmp` (0x14D) drives
//                direct supervisor timer interrupts when STCE=1, and the HPM
//                counters are RAZ/WI.
//   privilege    M, S, U with Bare/Sv39 (`ASIDLEN=0`, software A/D).
//   PMP          8 entries, `pmpcfg0` only, 4-byte granule (G=0), physical
//                address bits [31:2] in `pmpaddr` (upper bits WARL zero).
//   reset        PC=0, M-mode, `mstatus=0x0000_000A_0000_1800`, PMP off.
//   WFI          Spike runs with `wfi_as_nop = true`. The RTL retires a WFI
//                only when a pending interrupt wakes it (and reports the
//                interrupt one cycle later with `epc = pc + 4`), so the
//                checker retires the WFI on Spike first and then lets Spike
//                take the interrupt at the following instruction boundary.
//
// Out-of-window accesses: the RTL wrapper deliberately swallows 32-bit
// low-bus/DDR accesses outside the windows above (reads return 0, writes are
// dropped, `err_unmapped_pulse` fires, no bus error), and verified firmware
// (`ddr-proof` stage 11) probes exactly that at `0x8400_0000`. The cosim
// therefore models read-zero/dropped-write for every 32-bit address outside
// the decoded windows, while physical addresses above 32 bits still fault
// because the RTL core rejects them itself (`data_in_range`/`pc_in_range`).

#define INGRID_DEFINE_HDMI_DEFAULT_FONT
#include "spike_cosim.hpp"
#include "ingrid_platform.h"

// fmt must be parsed before Spike's `riscv/common.h`, which defines a C++
// `assume(x)` macro (GCC/Clang `[[assume]]`) that would otherwise break fmt's
// own `assume` declaration. This ordering is purely an include hygiene issue.
#include <fmt/core.h>
#include <fmt/format.h>

#include <riscv/cfg.h>
#include <riscv/csrs.h>
#include <riscv/mmu.h>
#include <riscv/processor.h>
#include <riscv/simif.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <map>
#include <memory>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace ingrid_sim {

namespace {

constexpr std::uint64_t kBramLimit = 0x0000'8000ULL;
constexpr std::uint64_t kLegacyMmioBase = 0x0002'0000ULL;
constexpr std::uint64_t kLegacyMmioLimit = 0x0002'0400ULL;
constexpr std::uint64_t kHdmiCtrlBase = 0x0002'0400ULL;
constexpr std::uint64_t kHdmiCtrlLimit = 0x0002'0600ULL;
constexpr std::uint64_t kHdmiPllBase = 0x0002'0600ULL;
constexpr std::uint64_t kHdmiPllLimit = 0x0002'0700ULL;
constexpr std::uint64_t kHdmiFontBase = 0x0002'4000ULL;
constexpr std::uint64_t kHdmiFontLimit = 0x0002'5000ULL;
constexpr std::uint64_t kHdmiFbBase = 0x0002'8000ULL;
constexpr std::uint64_t kHdmiFbLimit = 0x0003'0000ULL;
constexpr std::uint64_t kPlicBase = 0x0C00'0000ULL;
constexpr std::uint64_t kPlicLimit = 0x0C40'0000ULL;
constexpr std::uint64_t kDdrBase = 0x8000'0000ULL;

enum class MmioWindow : std::uint8_t {
    None = 0U,
    Legacy = 1U,
    HdmiCtrl = 2U,
    HdmiPll = 3U,
    HdmiFont = 4U,
    HdmiFb = 5U,
    Plic = 6U,
};

[[nodiscard]] constexpr MmioWindow mmio_window(std::uint64_t addr) noexcept {
    if (addr >= kLegacyMmioBase && addr < kLegacyMmioLimit) {
        return MmioWindow::Legacy;
    }
    if (addr >= kHdmiCtrlBase && addr < kHdmiCtrlLimit) {
        return MmioWindow::HdmiCtrl;
    }
    if (addr >= kHdmiPllBase && addr < kHdmiPllLimit) {
        return MmioWindow::HdmiPll;
    }
    if (addr >= kHdmiFontBase && addr < kHdmiFontLimit) {
        return MmioWindow::HdmiFont;
    }
    if (addr >= kHdmiFbBase && addr < kHdmiFbLimit) {
        return MmioWindow::HdmiFb;
    }
    if (addr >= kPlicBase && addr < kPlicLimit) {
        return MmioWindow::Plic;
    }
    return MmioWindow::None;
}

[[nodiscard]] constexpr bool in_mmio(std::uint64_t addr) noexcept {
    return mmio_window(addr) != MmioWindow::None;
}

// Interrupt bits implemented by `ingrid_machine_csr` (SSIP, MSIP, STIP, MTIP,
// SEIP, MEIP) and the RTL WARL masks for the interrupt CSRs.
constexpr std::uint64_t kInterruptMask = 0x0000'0AAAULL;
// `medeleg` bit 0 (instruction-address-misaligned) is writable in Ingrid but
// hardwired zero in Spike because IALIGN=16 (compressed instructions) makes
// that exception unreachable (`medeleg_csr_t::unlogged_write`). Ingrid stores
// the bit as written; the difference is architecturally unobservable, so the
// comparison masks it out. Verified firmware writes 0x1FF and never reads the
// CSR back.
constexpr std::uint64_t kMedelegMask = 0x0000'B3FEULL;
constexpr std::uint64_t kMidelegMask = 0x0000'0222ULL;
constexpr std::uint64_t kCounterenMask = 0x7ULL;
constexpr std::uint64_t kCountinhibitMask = 0x5ULL;

// mstatus fields implemented by `src/csr.spade`: SIE/SPIE/SPP/MIE/MPIE/MPP,
// MPRV/SUM/MXR/TVM/TW/TSR, plus the fixed SXL/UXL values. FS/XS and the
// hypervisor fields remain outside the comparison.
constexpr std::uint64_t kMstatusMask = 0x0000'000A'007E'19AAULL;
constexpr std::uint64_t kSstatusMask = 0x000C'0122ULL;
constexpr std::uint64_t kSstatusUxl = 0x0000'0002'0000'0000ULL;
constexpr std::uint64_t kPmpAddrMask = 0x3FFF'FFFFULL;
// `senvcfg` implements CBIE[5:4] (reserved 2'b10 -> 00), CBCFE[6], and
// CBZE[7]; `menvcfg` additionally implements PBMTE[62] (Svpbmt v1.0) and
// STCE[63] (Sstc v1.0). All other unsupported bits (FIOM, ADUE, etc.) are 0.
constexpr std::uint64_t kSenvcfgMask = 0x0000'0000'0000'00F0ULL;
constexpr std::uint64_t kMenvcfgMask = 0xC000'0000'0000'00F0ULL;
constexpr std::uint64_t kMenvcfgStceBit = 0x8000'0000'0000'0000ULL;
constexpr std::uint64_t kMcountinhibitIrBit = 0x4ULL;

[[nodiscard]] constexpr std::uint64_t envcfg_warl_with_mask(std::uint64_t raw,
                                                            std::uint64_t mask) noexcept {
    std::uint64_t value = raw & mask;
    if ((value & 0x30ULL) == 0x20ULL) {
        value &= ~0x30ULL;
    }
    return value;
}

[[nodiscard]] constexpr std::uint64_t menvcfg_warl_value(std::uint64_t raw) noexcept {
    return envcfg_warl_with_mask(raw, kMenvcfgMask);
}

[[nodiscard]] constexpr std::uint64_t senvcfg_warl_value(std::uint64_t raw) noexcept {
    return envcfg_warl_with_mask(raw, kSenvcfgMask);
}

constexpr std::string_view kIsaString =
    "rv64imac_zicsr_zicntr_zbb_zba_zbs_zcb_zicbom_zicboz_zicond_zifencei_zihintntl_zicbop_"
    "zihintpause_zimop_zcmop_zihpm_svpbmt_sstc_svvptc";
constexpr std::string_view kPrivString = "MSU";

constexpr int kCsrSstatus = 0x100;
constexpr int kCsrStvec = 0x105;
constexpr int kCsrSscratch = 0x140;
constexpr int kCsrSepc = 0x141;
constexpr int kCsrScause = 0x142;
constexpr int kCsrStval = 0x143;
constexpr int kCsrSip = 0x144;
constexpr int kCsrStimecmp = 0x14D;
constexpr int kCsrSatp = 0x180;
constexpr int kCsrMstatus = 0x300;
constexpr int kCsrMedeleg = 0x302;
constexpr int kCsrMideleg = 0x303;
constexpr int kCsrMie = 0x304;
constexpr int kCsrMtvec = 0x305;
constexpr int kCsrMcounteren = 0x306;
constexpr int kCsrSenvcfg = 0x10A;
constexpr int kCsrMenvcfg = 0x30A;
constexpr int kCsrMcountinhibit = 0x320;
constexpr int kCsrMepc = 0x341;
constexpr int kCsrMcause = 0x342;
constexpr int kCsrMtval = 0x343;
constexpr int kCsrMip = 0x344;
constexpr int kCsrPmpcfg0 = 0x3A0;
constexpr int kCsrPmpaddr0 = 0x3B0;
constexpr int kCsrMcycle = 0xB00;
constexpr int kCsrMinstret = 0xB02;
constexpr int kCsrCycle = 0xC00;
constexpr int kCsrTime = 0xC01;
constexpr int kCsrInstret = 0xC02;
constexpr int kCsrMisa = 0x301;
constexpr int kCsrMvendorid = 0xF11;
constexpr int kCsrMarchid = 0xF12;
constexpr int kCsrMimpid = 0xF13;
constexpr int kCsrMhartid = 0xF14;
constexpr int kCsrMconfigptr = 0xF15;

constexpr std::uint64_t kRtlMisa = 0x8000'0000'0014'1105ULL;
constexpr std::uint64_t kRtlMimpid = 0x0000'0000'0001'0000ULL;

[[nodiscard]] constexpr std::optional<std::uint64_t> fixed_csr_value(int addr) noexcept {
    switch (addr) {
    case kCsrMisa:
        return kRtlMisa;
    case kCsrMimpid:
        return kRtlMimpid;
    case kCsrMvendorid:
    case kCsrMarchid:
    case kCsrMhartid:
    case kCsrMconfigptr:
        return 0ULL;
    default:
        return std::nullopt;
    }
}

constexpr std::uint32_t kInsnWfi = 0x1050'0073U;
constexpr std::uint32_t kInsnOpcodeSystem = 0x73U;
constexpr std::uint32_t kInsnOpcodeAmo = 0x2FU;
constexpr std::uint64_t kCauseMask = 0x7FFF'FFFF'FFFF'FFFFULL;

constexpr std::size_t kTraceRing = 24U;

// Bounds-checked byte access into the shared RTL memory views. Callers verify
// the range first; `std::span` has no `.at()` before C++26.
[[nodiscard]] inline std::uint8_t span_byte(std::span<const std::uint8_t> mem,
                                            std::size_t idx) noexcept {
    // NOLINTNEXTLINE(cppcoreguidelines-pro-bounds-avoid-unchecked-container-access)
    return mem[idx];
}

inline void set_span_byte(std::span<std::uint8_t> mem, std::size_t idx,
                          std::uint8_t value) noexcept {
    // NOLINTNEXTLINE(cppcoreguidelines-pro-bounds-avoid-unchecked-container-access)
    mem[idx] = value;
}

[[nodiscard]] constexpr bool be_has_lane(std::uint8_t be, std::uint32_t lane) noexcept {
    return ((static_cast<std::uint32_t>(be) >> lane) & 1U) != 0U;
}

[[nodiscard]] constexpr std::uint64_t be_mask64(std::uint8_t be) noexcept {
    std::uint64_t mask = 0U;
    for (std::uint32_t lane = 0U; lane < 8U; ++lane) {
        if (be_has_lane(be, lane)) {
            mask |= static_cast<std::uint64_t>(0xFFU) << (8U * lane);
        }
    }
    return mask;
}

[[nodiscard]] constexpr std::uint64_t
merge_byteenable(std::uint64_t old_value, std::uint64_t new_value, std::uint8_t be) noexcept {
    const std::uint64_t mask = be_mask64(be);
    return (old_value & ~mask) | (new_value & mask);
}

[[nodiscard]] constexpr std::uint8_t expected_be(std::uint32_t addr, std::uint8_t size) noexcept {
    if (size == 0U || size > 8U) {
        return 0U;
    }
    const std::uint32_t offset = addr & 7U;
    if (offset + static_cast<std::uint32_t>(size) > 8U) {
        return 0U;
    }
    const std::uint32_t raw_mask = (size == 8U) ? 0xFFU : ((1U << size) - 1U);
    return static_cast<std::uint8_t>(raw_mask << offset);
}

[[nodiscard]] constexpr std::uint8_t be_lane_offset(std::uint8_t be) noexcept {
    for (std::uint32_t lane = 0U; lane < 8U; ++lane) {
        if (be_has_lane(be, lane)) {
            return static_cast<std::uint8_t>(lane);
        }
    }
    return 0U;
}

// Spike's `regfile_t` intentionally offers only an unchecked `operator[]`.
[[nodiscard]] inline std::uint64_t xpr_read(const state_t& st, std::size_t idx) noexcept {
    // NOLINTNEXTLINE(cppcoreguidelines-pro-bounds-avoid-unchecked-container-access)
    return st.XPR[idx];
}

// Decoded Zicsr access needed for counter synchronisation and mip handling.
struct CsrInsn {
    bool valid = false;
    std::uint32_t addr = 0U;
    std::uint32_t rd = 0U;
    std::uint32_t source_field = 0U;
    std::uint32_t funct3 = 0U;

    // Matches `ingrid_machine_csr`'s `write_enabled` for every Zicsr form.
    [[nodiscard]] bool writes() const noexcept {
        if (!valid) {
            return false;
        }
        if (funct3 == 1U || funct3 == 5U) {
            return true;
        }
        return source_field != 0U;
    }
};

[[nodiscard]] CsrInsn decode_csr(std::uint32_t insn) noexcept {
    CsrInsn out{};
    if ((insn & 0x7FU) != kInsnOpcodeSystem) {
        return out;
    }
    const std::uint32_t funct3 = (insn >> 12U) & 0x7U;
    if (funct3 == 0U) {
        return out;
    }
    out.valid = true;
    out.addr = insn >> 20U;
    out.rd = (insn >> 7U) & 0x1FU;
    out.source_field = (insn >> 15U) & 0x1FU;
    out.funct3 = funct3;
    return out;
}

// Value presented to the CSR write logic for the decoded Zicsr form. The
// source is the register value for register forms and the zero-extended rs1
// field for immediate forms. This is used only to identify Ingrid's
// unsupported-satp-mode whole-value preservation rule.
[[nodiscard]] std::uint64_t csr_write_value(const CsrInsn& csr, std::uint64_t old_value,
                                            std::uint64_t source) noexcept {
    switch (csr.funct3) {
    case 1U:
    case 5U:
        return source;
    case 2U:
    case 6U:
        return old_value | source;
    case 3U:
    case 7U:
        return old_value & ~source;
    default:
        return old_value;
    }
}

[[nodiscard]] constexpr bool is_zihpm_csr(std::uint32_t addr) noexcept {
    const std::uint32_t hi7 = (addr >> 5U) & 0x7FU;
    const std::uint32_t lo5 = addr & 0x1FU;
    const bool hpm_index = lo5 >= 3U;
    const bool mhpmevent = hi7 == 0x19U && hpm_index;
    const bool mhpmcounter = hi7 == 0x58U && hpm_index;
    const bool hpmcounter = hi7 == 0x60U && hpm_index;
    return mhpmevent || mhpmcounter || hpmcounter;
}

// Interrupt cause code -> `mip` bit for the six implemented interrupt sources.
[[nodiscard]] constexpr std::uint64_t interrupt_cause_bit(std::uint64_t cause) noexcept {
    switch (cause & kCauseMask) {
    case 1U: // supervisor software
        return 0x2U;
    case 3U: // machine software
        return 0x8U;
    case 5U: // supervisor timer
        return 0x20U;
    case 7U: // machine timer
        return 0x80U;
    case 9U: // supervisor external
        return 0x200U;
    case 11U: // machine external
        return 0x800U;
    default:
        return 0U;
    }
}

[[nodiscard]] constexpr bool is_counter_csr(std::uint32_t addr) noexcept {
    return addr == static_cast<std::uint32_t>(kCsrMcycle) ||
           addr == static_cast<std::uint32_t>(kCsrMinstret) ||
           addr == static_cast<std::uint32_t>(kCsrCycle) ||
           addr == static_cast<std::uint32_t>(kCsrTime) ||
           addr == static_cast<std::uint32_t>(kCsrInstret);
}

[[nodiscard]] constexpr bool is_amo_insn(std::uint32_t insn) noexcept {
    return (insn & 0x7FU) == kInsnOpcodeAmo;
}

[[nodiscard]] std::string_view trap_kind(const RvfiEvent& ev) noexcept {
    if (ev.trap) {
        return ev.intr ? "interrupt" : "trap";
    }
    return "retire";
}

[[nodiscard]] std::string format_event(const RvfiEvent& ev) {
    std::string out = fmt::format("cycle={} t={}ns pc=0x{:016x} -> 0x{:016x} insn=0x{:08x} "
                                  "len={} priv={} kind={}",
                                  ev.core_cycles, ev.sim_time_ns, ev.pc, ev.next_pc, ev.insn,
                                  static_cast<unsigned>(ev.insn_len), ev.priv, trap_kind(ev));
    if (ev.trap) {
        out += fmt::format(" cause=0x{:x} epc=0x{:016x} tval=0x{:016x} to_s={}", ev.cause, ev.epc,
                           ev.tval, ev.trap_to_s);
    }
    return out;
}

// Spike `simif_t` backed directly by the RTL memories: the 32 KiB BRAM byte
// array and the 64 MiB behavioral SDRAM model storage, both owned by the
// Verilator harness. No shadow copies exist.
class SpikeMemory final : public simif_t {
public:
    struct ReadOverride {
        std::uint64_t addr = 0U;
        std::size_t len = 0U;
        std::uint64_t value = 0U;
    };

    SpikeMemory(const cfg_t& cfg, std::map<std::size_t, processor_t*>& harts)
        : cfg_(&cfg), harts_(&harts) {
        debug_mmu = nullptr;
    }

    void set_memory(std::span<std::uint8_t> bram, std::span<std::uint8_t> ddr) {
        bram_ = bram;
        ddr_ = ddr;
    }

    [[nodiscard]] std::span<std::uint8_t> bram() const noexcept { return bram_; }

    [[nodiscard]] std::span<std::uint8_t> ddr() const noexcept { return ddr_; }

    char* addr_to_mem(reg_t paddr) override {
        if (paddr < bram_.size()) {
            return reinterpret_cast<char*>(bram_.data() + paddr);
        }
        if (paddr >= kDdrBase) {
            const std::uint64_t offset = paddr - kDdrBase;
            if (offset < ddr_.size()) {
                return reinterpret_cast<char*>(ddr_.data() + offset);
            }
        }
        return nullptr;
    }

    bool reservable(reg_t paddr) override { return addr_to_mem(paddr) != nullptr; }

    bool mmio_load(reg_t paddr, std::size_t len, std::uint8_t* bytes) override {
        if (read_override_.has_value() && read_override_->addr == paddr &&
            read_override_->len == len) {
            const std::uint64_t value = read_override_->value;
            const auto out = std::span<std::uint8_t>{bytes, len};
            for (std::size_t i = 0U; i < len; ++i) {
                set_span_byte(out, i, static_cast<std::uint8_t>((value >> (8U * i)) & 0xFFU));
            }
            read_override_.reset();
            return true;
        }
        if (amo_fault_addr_.has_value() && *amo_fault_addr_ == paddr) {
            // An AMO to the MMIO window must raise the RTL's store/AMO access
            // fault. Spike probes with a load first, so the load has to
            // "succeed" and the following store is rejected.
            const auto out = std::span<std::uint8_t>{bytes, len};
            for (std::size_t i = 0U; i < len; ++i) {
                set_span_byte(out, i, 0U);
            }
            return true;
        }
        if ((paddr >> 32U) != 0U) {
            // Physical addresses above Ingrid's 32-bit PA space are rejected
            // by the RTL core itself (`data_in_range`/`pc_in_range`), which
            // raises a matching load/store/fetch access fault.
            return false;
        }
        // Any other 32-bit address is outside Ingrid's decoded windows
        // (BRAM / mailbox / UART / CLINT / cache_ctrl / DDR). The platform
        // wrapper deliberately treats those accesses as read-zero (writes are
        // dropped and `ERR_UNMAPPED` pulses), and verified firmware probes
        // exactly that behaviour at `DDR_END` (0x8400_0000). Model it.
        const auto out = std::span<std::uint8_t>{bytes, len};
        for (std::size_t i = 0U; i < len; ++i) {
            set_span_byte(out, i, 0U);
        }
        return true;
    }

    bool mmio_store(reg_t paddr, std::size_t len, const std::uint8_t* bytes) override {
        (void)len;
        (void)bytes;
        if (amo_fault_addr_.has_value() && *amo_fault_addr_ == paddr) {
            amo_fault_addr_.reset();
            return false;
        }
        if ((paddr >> 32U) != 0U) {
            return false;
        }
        // Every other core-side store was already performed (or deliberately
        // dropped by the wrapper for out-of-window addresses) by the RTL DUT;
        // `mmio_store` only validates the address it is handed.
        return true;
    }

    void proc_reset(unsigned id) override { (void)id; }

    [[nodiscard]] const cfg_t& get_cfg() const override { return *cfg_; }

    [[nodiscard]] const std::map<std::size_t, processor_t*>& get_harts() const override {
        return *harts_;
    }

    const char* get_symbol(std::uint64_t paddr) override {
        (void)paddr;
        return nullptr;
    }

    void set_read_override(ReadOverride override_value) { read_override_ = override_value; }

    void clear_read_override() { read_override_.reset(); }

    [[nodiscard]] bool read_override_pending() const noexcept { return read_override_.has_value(); }

    void set_amo_fault(std::uint64_t addr) { amo_fault_addr_ = addr; }

    void clear_amo_fault() { amo_fault_addr_.reset(); }

    [[nodiscard]] bool amo_fault_pending() const noexcept { return amo_fault_addr_.has_value(); }

private:
    const cfg_t* cfg_;
    std::map<std::size_t, processor_t*>* harts_;
    std::span<std::uint8_t> bram_;
    std::span<std::uint8_t> ddr_;
    std::optional<ReadOverride> read_override_;
    std::optional<std::uint64_t> amo_fault_addr_;
};

[[nodiscard]] constexpr std::array<std::uint32_t, 16> default_vga_palette() noexcept {
    return std::array<std::uint32_t, 16>{
        0x000000U, 0x0000AAU, 0x00AA00U, 0x00AAAAU, 0xAA0000U, 0xAA00AAU, 0xAA5500U, 0xAAAAAAU,
        0x555555U, 0x5555FFU, 0x55FF55U, 0x55FFFFU, 0xFF5555U, 0xFF55FFU, 0xFFFF55U, 0xFFFFFFU,
    };
}

[[nodiscard]] constexpr std::array<std::uint64_t, 512> default_hdmi_font() noexcept {
    return std::array<std::uint64_t, 512>{INGRID_HDMI_DEFAULT_FONT_WORDS};
}

struct HdmiModePreset {
    std::uint64_t timing_h = 0U;
    std::uint64_t timing_v = 0U;
    std::uint32_t mode_cfg = 0U;
};

[[nodiscard]] constexpr HdmiModePreset hdmi_mode_preset_values(std::uint8_t preset) noexcept {
    switch (preset & 0x07U) {
    case 0U: // 720p60 (1280x720, VIC 4, +H/+V, 16:9)
        return HdmiModePreset{
            .timing_h = 0x0672'0596'056E'0500ULL,
            .timing_v = 0x02EE'02DA'02D5'02D0ULL,
            .mode_cfg = 0x00404U,
        };
    case 1U: // 480p60 (640x480, VIC 1, -H/-V, 4:3)
        return HdmiModePreset{
            .timing_h = 0x0320'02F0'0290'0280ULL,
            .timing_v = 0x020D'01EC'01EA'01E0ULL,
            .mode_cfg = 0x10103U,
        };
    case 2U: // SVGA (800x600, +H/+V, 4:3)
        return HdmiModePreset{
            .timing_h = 0x0420'03C8'0348'0320ULL,
            .timing_v = 0x0274'025D'0259'0258ULL,
            .mode_cfg = 0x20000U,
        };
    case 3U: // XGA (1024x768, -H/-V, 4:3)
        return HdmiModePreset{
            .timing_h = 0x0540'04A0'0418'0400ULL,
            .timing_v = 0x0326'0309'0303'0300ULL,
            .mode_cfg = 0x30003U,
        };
    default: // 1080p60 (1920x1080, VIC 16, +H/+V, 16:9)
        return HdmiModePreset{
            .timing_h = 0x0898'0804'07D8'0780ULL,
            .timing_v = 0x0465'0441'043C'0438ULL,
            .mode_cfg = 0x41004U,
        };
    }
}

// Independent C++ shadow of `ingrid_hdmi_ctrl` + the wrapper's Cell/Font RAM
// port-A paths + the behavioral `altera_pll_reconfig` slave. It is advanced
// from accepted bus commands and observed status/CDC inputs using the exact
// RTL equations; all reads and post-edge state are checked against the RTL
// rather than copied from it. Fields are ordered widest-first to avoid padding.
struct HdmiShadow {
    std::uint64_t mode_timing_h = 0x0672'0596'056E'0500ULL;
    std::uint64_t mode_timing_v = 0x02EE'02DA'02D5'02D0ULL;
    std::uint64_t frame_count = 0U;
    std::uint64_t snap_timing_h = 0x0672'0596'056E'0500ULL;
    std::uint64_t snap_timing_v = 0x02EE'02DA'02D5'02D0ULL;
    std::uint64_t fb_q_a = 0U;
    std::uint64_t font_q_a = 0U;
    std::array<std::uint64_t, 512> font_mem = default_hdmi_font();
    std::array<std::uint64_t, 4096> cell_mem{};
    std::uint32_t cursor_shape = 0x30F0EU;
    std::uint32_t border_rgb = 0U;
    std::uint32_t mode_config = 0x00404U;
    std::uint32_t snap_cshp = 0x30F0EU;
    std::uint32_t snap_border = 0U;
    std::uint32_t pll_n = 0x0001'0101U;
    std::uint32_t pll_m = 0x0000'0404U;
    std::uint32_t pll_c = 0x0000'0303U;
    std::uint32_t pll_k = 0xE8F5'C28FU;
    std::uint32_t pll_bw = 0U;
    std::uint32_t pll_cp = 0U;
    std::uint32_t pll_vco = 1U;
    std::array<std::uint32_t, 16> palette = default_vga_palette();
    std::array<std::uint32_t, 16> snap_palette = default_vga_palette();
    std::uint16_t cursor_pos = 0U;
    std::uint16_t snap_cpos = 0U;
    std::uint16_t snap_mode_cfg = 0x0404U;
    std::uint8_t ctrl = 0x0DU;
    std::uint8_t scroll_row = 0U;
    std::uint8_t irq_enable = 0U;
    std::uint8_t irq_pending = 0U;
    bool cfg_req_tog = false;
    bool rearm_commit = true;
    bool prev_in_flight = false;
    bool i2c_cfg_req_tog = false;
    bool i2c_cfg_rearm = false;
    bool i2c_reinit_rearm = false;
    bool i2c_snap_hdmi_mode = false;
    bool i2c_snap_hsync_neg = false;
    bool i2c_snap_vsync_neg = false;
    bool i2c_snap_aspect_16_9 = true;
    std::uint8_t i2c_snap_avi_vic = 4U;
    bool i2c_snap_do_reinit = false;
    bool prev_hpd = false;
    std::uint8_t snap_ctrl = 0x0DU;
    std::uint8_t snap_scroll = 0U;
    bool fb_rd_valid = false;
    bool font_rd_valid = false;
    bool pll_mode = false;
    std::uint8_t pll_relock_cnt = 0U;

    void hard_reset() {
        ctrl = 0x0DU;
        scroll_row = 0U;
        cursor_pos = 0U;
        cursor_shape = 0x30F0EU;
        border_rgb = 0U;
        palette = default_vga_palette();
        mode_timing_h = 0x0672'0596'056E'0500ULL;
        mode_timing_v = 0x02EE'02DA'02D5'02D0ULL;
        mode_config = 0x00404U;
        frame_count = 0U;
        irq_enable = 0U;
        irq_pending = 0U;
        cfg_req_tog = false;
        rearm_commit = true;
        prev_in_flight = false;
        i2c_cfg_req_tog = false;
        i2c_cfg_rearm = false;
        i2c_reinit_rearm = false;
        i2c_snap_hdmi_mode = false;
        i2c_snap_hsync_neg = false;
        i2c_snap_vsync_neg = false;
        i2c_snap_aspect_16_9 = true;
        i2c_snap_avi_vic = 4U;
        i2c_snap_do_reinit = false;
        prev_hpd = false;
        snap_ctrl = 0x0DU;
        snap_scroll = 0U;
        snap_cpos = 0U;
        snap_cshp = 0x30F0EU;
        snap_border = 0U;
        snap_palette = default_vga_palette();
        snap_timing_h = 0x0672'0596'056E'0500ULL;
        snap_timing_v = 0x02EE'02DA'02D5'02D0ULL;
        snap_mode_cfg = 0x0404U;
        pll_mode = false;
        pll_n = 0x0001'0101U;
        pll_m = 0x0000'0404U;
        pll_c = 0x0000'0303U;
        pll_k = 0xE8F5'C28FU;
        pll_bw = 0U;
        pll_cp = 0U;
        pll_vco = 1U;
        pll_relock_cnt = 0U;
    }

    [[nodiscard]] CosimHdmiState state() const {
        CosimHdmiState out{};
        out.ctrl = ctrl;
        out.scroll_row = scroll_row;
        out.cursor_pos = cursor_pos;
        out.cursor_shape = cursor_shape;
        out.border_rgb = border_rgb;
        out.palette = palette;
        out.mode_timing_h = mode_timing_h;
        out.mode_timing_v = mode_timing_v;
        out.mode_config = mode_config;
        out.frame_count = frame_count;
        out.irq_enable = irq_enable;
        out.irq_pending = irq_pending;
        out.cfg_req_tog = cfg_req_tog;
        out.rearm_commit = rearm_commit;
        out.prev_in_flight = prev_in_flight;
        out.i2c_cfg_req_tog = i2c_cfg_req_tog;
        out.i2c_cfg_rearm = i2c_cfg_rearm;
        out.i2c_reinit_rearm = i2c_reinit_rearm;
        out.i2c_snap_hdmi_mode = i2c_snap_hdmi_mode;
        out.i2c_snap_hsync_neg = i2c_snap_hsync_neg;
        out.i2c_snap_vsync_neg = i2c_snap_vsync_neg;
        out.i2c_snap_aspect_16_9 = i2c_snap_aspect_16_9;
        out.i2c_snap_avi_vic = i2c_snap_avi_vic;
        out.i2c_snap_do_reinit = i2c_snap_do_reinit;
        out.prev_hpd = prev_hpd;
        out.snap_ctrl = snap_ctrl;
        out.snap_scroll = snap_scroll;
        out.snap_cpos = snap_cpos;
        out.snap_cshp = snap_cshp;
        out.snap_border = snap_border;
        out.snap_palette = snap_palette;
        out.snap_timing_h = snap_timing_h;
        out.snap_timing_v = snap_timing_v;
        out.snap_mode_cfg = snap_mode_cfg;
        out.fb_q_a = fb_q_a;
        out.fb_rd_valid = fb_rd_valid;
        out.font_q_a = font_q_a;
        out.font_rd_valid = font_rd_valid;
        out.pll_mode = pll_mode;
        out.pll_n = pll_n;
        out.pll_m = pll_m;
        out.pll_c = pll_c;
        out.pll_k = pll_k;
        out.pll_bw = pll_bw;
        out.pll_cp = pll_cp;
        out.pll_vco = pll_vco;
        out.pll_relock_cnt = pll_relock_cnt;
        return out;
    }

    [[nodiscard]] std::uint64_t read_value(std::uint16_t address, const CosimHdmiInputs& in) const {
        const std::uint32_t addr_w = (static_cast<std::uint32_t>(address) >> 3U) & 0x3FU;
        const std::uint32_t pal_idx = addr_w & 0x0FU;
        if ((addr_w & 0x30U) == 0x10U) {
            return palette.at(pal_idx);
        }
        switch (addr_w) {
        case 0U: // ID
            return 0x494E'4752'4844'4D49ULL;
        case 1U: // CAPS
            return 0x0000'0000'007D'0001ULL;
        case 2U: { // GEOMETRY (dynamic)
            const auto h_act = static_cast<std::uint32_t>(mode_timing_h & 0xFFFULL);
            const auto v_act = static_cast<std::uint32_t>(mode_timing_v & 0x7FFULL);
            const std::uint32_t vis_cols = std::min<std::uint32_t>(h_act >> 3U, 256U);
            const std::uint32_t vis_rows = std::min<std::uint32_t>(v_act >> 4U, 64U);
            return (64ULL << 48U) | (256ULL << 32U) |
                   (static_cast<std::uint64_t>(vis_rows) << 16U) |
                   static_cast<std::uint64_t>(vis_cols);
        }
        case 3U: // CTRL
            return ctrl;
        case 4U: // SCROLL_ROW
            return scroll_row;
        case 5U: // CURSOR_POS
            return cursor_pos;
        case 6U: // CURSOR_SHAPE
            return cursor_shape & 0x3FFFFU;
        case 7U: // BORDER_RGB
            return border_rgb & 0xFFFFFFU;
        case 9U: { // STATUS
            const bool commit_in_flight = in.pll_locked_sync && (cfg_req_tog != in.cfg_ack_sync);
            const bool commit_pending = commit_in_flight || rearm_commit;
            std::uint64_t value = 0U;
            if (in.vblank_sync) {
                value |= 0x01U;
            }
            if (commit_pending) {
                value |= 0x02U;
            }
            if (in.i2c_done_sync) {
                value |= 0x04U;
            }
            if (in.hpd_sync) {
                value |= 0x08U;
            }
            if (in.i2c_nack_sync) {
                value |= 0x10U;
            }
            if (in.pll_locked_sync) {
                value |= 0x20U;
            }
            value |= static_cast<std::uint64_t>(in.i2c_init_count) << 16U;
            return value;
        }
        case 10U: // FRAME_COUNT
            return frame_count;
        case 11U: // IRQ_ENABLE
            return irq_enable & 0x07U;
        case 12U: // IRQ_PENDING
            return irq_pending & 0x07U;
        case 32U: // MODE_TIMING_H
            return mode_timing_h;
        case 33U: // MODE_TIMING_V
            return mode_timing_v;
        case 34U: // MODE_CONFIG
            return mode_config & 0x7FFFFU;
        case 35U: // MODE_PRESET
            return (mode_config >> 16U) & 0x07U;
        default:
            return 0U;
        }
    }

    [[nodiscard]] std::uint64_t pll_read_value(std::uint8_t address,
                                               std::uint8_t be) const noexcept {
        const bool hi_lane =
            ((address & 0x04U) != 0U) || (((be & 0xF0U) != 0U) && ((be & 0x0FU) == 0U));
        const std::uint32_t reg_idx =
            ((static_cast<std::uint32_t>(address) >> 3U) << 1U) | (hi_lane ? 1U : 0U);
        std::uint32_t rdata32 = 0U;
        switch (reg_idx) {
        case 0U:
            rdata32 = pll_mode ? 1U : 0U;
            break;
        case 1U:
            rdata32 = (pll_relock_cnt == 0U) ? 1U : 0U;
            break;
        case 3U:
            rdata32 = pll_n;
            break;
        case 4U:
            rdata32 = pll_m;
            break;
        case 5U:
            rdata32 = pll_c;
            break;
        case 7U:
            rdata32 = pll_k;
            break;
        case 8U:
            rdata32 = pll_bw;
            break;
        case 9U:
            rdata32 = pll_cp;
            break;
        case 28U:
            rdata32 = pll_vco;
            break;
        default:
            rdata32 = 0U;
            break;
        }
        return (static_cast<std::uint64_t>(rdata32) << 32U) | static_cast<std::uint64_t>(rdata32);
    }
};

// Independent C++ shadow of `ingrid_plic` (4 sources, 2 contexts, 3-bit
// priorities/thresholds, claimed gateway state).
struct PlicShadow {
    std::array<std::uint8_t, 4> prio{};
    std::uint8_t enable_m = 0U;
    std::uint8_t enable_s = 0U;
    std::uint8_t thresh_m = 0U;
    std::uint8_t thresh_s = 0U;
    std::uint8_t claimed = 0U;

    void reset() noexcept {
        prio.fill(0U);
        enable_m = 0U;
        enable_s = 0U;
        thresh_m = 0U;
        thresh_s = 0U;
        claimed = 0U;
    }

    [[nodiscard]] CosimPlicState state() const {
        CosimPlicState out{};
        out.prio1 = prio.at(0U) & 0x07U;
        out.prio2 = prio.at(1U) & 0x07U;
        out.prio3 = prio.at(2U) & 0x07U;
        out.prio4 = prio.at(3U) & 0x07U;
        out.enable_m = enable_m & 0x0FU;
        out.enable_s = enable_s & 0x0FU;
        out.thresh_m = thresh_m & 0x07U;
        out.thresh_s = thresh_s & 0x07U;
        out.claimed = claimed & 0x0FU;
        return out;
    }
};

[[nodiscard]] constexpr std::uint8_t plic_source_bit(std::uint8_t id) noexcept {
    if (id >= 1U && id <= 4U) {
        return static_cast<std::uint8_t>(1U << (id - 1U));
    }
    return 0U;
}

[[nodiscard]] constexpr std::uint8_t plic_pending(const PlicShadow& plic,
                                                  std::uint8_t irq_sources) noexcept {
    return static_cast<std::uint8_t>(static_cast<std::uint32_t>(irq_sources) &
                                     (~static_cast<std::uint32_t>(plic.claimed) & 0x0FU));
}

[[nodiscard]] constexpr std::uint8_t plic_select_best(const PlicShadow& plic, std::uint8_t pending,
                                                      std::uint8_t enable,
                                                      std::uint8_t thresh) noexcept {
    std::uint8_t best_id = 0U;
    std::uint8_t best_prio = 0U;
    for (std::uint8_t id = 1U; id <= 4U; ++id) {
        const std::uint8_t bit = plic_source_bit(id);
        const std::uint8_t prio = plic.prio.at(static_cast<std::size_t>(id - 1U)) & 0x07U;
        if ((pending & bit) != 0U && (enable & bit) != 0U && prio > (thresh & 0x07U) &&
            (best_id == 0U || prio > best_prio)) {
            best_id = id;
            best_prio = prio;
        }
    }
    return best_id;
}

[[nodiscard]] std::uint32_t plic_mask_u32_by_be(std::uint32_t value, std::uint8_t be) noexcept {
    std::uint32_t mask = 0U;
    for (std::uint32_t byte = 0U; byte < 4U; ++byte) {
        if (be_has_lane(be, byte)) {
            mask |= 0xFFU << (8U * byte);
        }
    }
    return value & mask;
}

[[nodiscard]] constexpr std::uint8_t plic_source_bit_from_u32(std::uint32_t id) noexcept {
    switch (id) {
    case 1U:
        return 0x01U;
    case 2U:
        return 0x02U;
    case 3U:
        return 0x04U;
    case 4U:
        return 0x08U;
    default:
        return 0x00U;
    }
}

[[nodiscard]] std::uint64_t plic_read_value(const PlicShadow& plic, std::uint32_t address,
                                            std::uint8_t be, std::uint8_t irq_sources) noexcept {
    const std::uint32_t word_addr = address & 0x003F'FFF8U;
    const bool lo_en = (be & 0x0FU) != 0U;
    const bool hi_en = (be & 0xF0U) != 0U;
    const std::uint8_t pending = plic_pending(plic, irq_sources);
    const std::uint8_t best_m = plic_select_best(plic, pending, plic.enable_m, plic.thresh_m);
    const std::uint8_t best_s = plic_select_best(plic, pending, plic.enable_s, plic.thresh_s);

    const bool is_prio_0_1 = word_addr == 0x000000U;
    const bool is_prio_2_3 = word_addr == 0x000008U;
    const bool is_prio_4_5 = word_addr == 0x000010U;
    const bool is_pending = word_addr == 0x001000U;
    const bool is_enable_m = word_addr == 0x002000U;
    const bool is_enable_s = word_addr == 0x002080U;
    const bool is_ctx_m = word_addr == 0x200000U;
    const bool is_ctx_s = word_addr == 0x201000U;

    std::uint32_t lo_word = 0U;
    if (is_prio_2_3) {
        lo_word = plic.prio.at(1U) & 0x07U;
    } else if (is_prio_4_5) {
        lo_word = plic.prio.at(3U) & 0x07U;
    } else if (is_pending) {
        lo_word = static_cast<std::uint32_t>(pending) << 1U;
    } else if (is_enable_m) {
        lo_word = static_cast<std::uint32_t>(plic.enable_m & 0x0FU) << 1U;
    } else if (is_enable_s) {
        lo_word = static_cast<std::uint32_t>(plic.enable_s & 0x0FU) << 1U;
    } else if (is_ctx_m) {
        lo_word = plic.thresh_m & 0x07U;
    } else if (is_ctx_s) {
        lo_word = plic.thresh_s & 0x07U;
    }

    std::uint32_t hi_word = 0U;
    if (is_prio_0_1) {
        hi_word = plic.prio.at(0U) & 0x07U;
    } else if (is_prio_2_3) {
        hi_word = plic.prio.at(2U) & 0x07U;
    } else if (is_ctx_m) {
        hi_word = best_m;
    } else if (is_ctx_s) {
        hi_word = best_s;
    }

    const std::uint32_t lo_rdata = lo_en ? lo_word : 0U;
    const std::uint32_t hi_rdata = hi_en ? hi_word : 0U;
    return (static_cast<std::uint64_t>(hi_rdata) << 32U) | lo_rdata;
}

} // namespace

struct SpikeCosim::Impl {
    struct TraceEntry {
        std::uint64_t core_cycles = 0U;
        std::uint64_t pc = 0U;
        std::uint32_t insn = 0U;
        std::uint64_t priv = 0U;
        bool trap = false;
        bool intr = false;
        std::uint64_t cause = 0U;
    };

    struct PendingMmioRead {
        MmioWindow window = MmioWindow::None;
        std::uint64_t word_base = 0U;
        std::uint8_t be = 0U;
        std::uint64_t raw_word = 0U;
    };

    struct PendingMmioWrite {
        MmioWindow window = MmioWindow::None;
        std::uint64_t word_base = 0U;
        std::uint8_t be = 0U;
        std::uint64_t wdata = 0U;
    };

    Impl() : memory(cfg, harts) {}

    void ensure_initialized(std::span<std::uint8_t> bram, std::span<std::uint8_t> ddr) {
        if (proc != nullptr) {
            return;
        }
        memory.set_memory(bram, ddr);

        cfg.isa = kIsaString.data();
        cfg.priv = kPrivString.data();
        cfg.pmpregions = 8U;
        cfg.pmpgranularity = 4U;
        cfg.wfi_as_nop = true;
        cfg.trigger_count = 0U;
        cfg.cache_blocksz = 64U;
        cfg.hartids = std::vector<std::size_t>{0U};
        cfg.start_pc.set_global(0U);

        proc = std::make_unique<processor_t>(kIsaString.data(), kPrivString.data(), &cfg, &memory,
                                             0U, false, nullptr, log_stream);
        harts[0U] = proc.get();
        // The constructor initializes CSRs while `max_vaddr_bits == 0`.
        // Reconfigure paging before resetting/reconstructing them so Spike's
        // mstatus SUM/MXR masks and satp implementation see Sv39 support.
        proc->set_max_vaddr_bits(39U);
        proc->set_impl(IMPL_MMU_ASID, false);
        proc->reset();
        prune_unsupported_csrs();
        spike_misa = get_csr(kCsrMisa);
        initialized = true;
    }

    [[nodiscard]] state_t* state() const noexcept { return proc->get_state(); }

    // Restrict Spike's CSR map to exactly the CSRs implemented by
    // `src/csr.spade`. Spike instantiates many extra CSRs (including all 64
    // possible PMP address entries and debug trigger CSRs) that read zero or
    // ignore writes instead of trapping for unimplemented numbers; Ingrid
    // raises illegal-instruction for every CSR outside its implemented set.
    [[nodiscard]] static bool rtl_csr_implemented(reg_t addr) noexcept {
        if (addr >= 0x323U && addr <= 0x33FU) {
            return true; // mhpmevent3..31 (Zihpm hardwired-zero subset)
        }
        if (addr >= 0xB03U && addr <= 0xB1FU) {
            return true; // mhpmcounter3..31
        }
        if (addr >= 0xC03U && addr <= 0xC1FU) {
            return true; // hpmcounter3..31
        }
        if (addr >= 0x3B0U && addr <= 0x3B7U) {
            return true; // pmpaddr0..7
        }
        switch (addr) {
        case 0x100U: // sstatus
        case 0x104U: // sie
        case 0x105U: // stvec
        case 0x106U: // scounteren
        case 0x10AU: // senvcfg
        case 0x140U: // sscratch
        case 0x141U: // sepc
        case 0x142U: // scause
        case 0x143U: // stval
        case 0x144U: // sip
        case 0x14DU: // stimecmp
        case 0x180U: // satp
        case 0x300U: // mstatus
        case 0x301U: // misa
        case 0x302U: // medeleg
        case 0x303U: // mideleg
        case 0x304U: // mie
        case 0x305U: // mtvec
        case 0x306U: // mcounteren
        case 0x30AU: // menvcfg
        case 0x320U: // mcountinhibit
        case 0x340U: // mscratch
        case 0x341U: // mepc
        case 0x342U: // mcause
        case 0x343U: // mtval
        case 0x344U: // mip
        case 0x3A0U: // pmpcfg0
        case 0xB00U: // mcycle
        case 0xB02U: // minstret
        case 0xC00U: // cycle
        case 0xC01U: // time
        case 0xC02U: // instret
        case 0xF11U: // mvendorid
        case 0xF12U: // marchid
        case 0xF13U: // mimpid
        case 0xF14U: // mhartid
        case 0xF15U: // mconfigptr
            return true;
        default:
            return false;
        }
    }

    void prune_unsupported_csrs() const {
        state_t* st = state();
        for (auto it = st->csrmap.begin(); it != st->csrmap.end();) {
            if (rtl_csr_implemented(it->first)) {
                ++it;
            } else {
                it = st->csrmap.erase(it);
            }
        }
    }

    [[nodiscard]] std::uint64_t get_csr(int addr) const { return proc->get_csr(addr); }

    void put_csr(int addr, std::uint64_t value) const { proc->put_csr(addr, value); }

    void set_mip(std::uint64_t value) const {
        // `mip` bits are normally driven by external devices through the
        // backdoor path; the checker reproduces the RTL's exact pending bits.
        state()->mip->backdoor_write_with_mask(kInterruptMask, value & kInterruptMask);
    }

    // Spike's generic satp WARL logic preserves the old mode but can still
    // update PPN/ASID bits for an unsupported mode. Ingrid instead preserves
    // the complete old satp value. Reconcile only that unsupported-mode case;
    // valid Bare/Sv39 writes remain subject to strict comparison below.
    void reconcile_satp_warl(const CsrInsn& csr, std::uint64_t old_satp, std::uint64_t write_value,
                             bool retired) const {
        if (!retired || !csr.valid || csr.addr != static_cast<std::uint32_t>(kCsrSatp) ||
            !csr.writes()) {
            return;
        }
        const std::uint64_t mode = write_value >> 60U;
        if (mode != 0U && mode != 8U) {
            put_csr(kCsrSatp, old_satp);
            proc->get_mmu()->flush_tlb();
        }
    }

    // Enabling paging also makes Spike's FIOM field writable, while Ingrid
    // hardwires all envcfg bits outside its implemented subset (CBIE/CBCFE/
    // CBZE in senvcfg; plus PBMTE[62] and STCE[63] in menvcfg) to zero. Clear
    // unsupported fields after a committed write so they cannot affect a later
    // page walk or interrupt/timing behavior. Implemented fields remain
    // strictly checked against the RTL snapshot.
    void enforce_envcfg_warl(const CsrInsn& csr, bool retired) const {
        if (!retired || !csr.valid || !csr.writes()) {
            return;
        }
        if (csr.addr == static_cast<std::uint32_t>(kCsrMenvcfg)) {
            put_csr(kCsrMenvcfg, menvcfg_warl_value(get_csr(kCsrMenvcfg)));
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrSenvcfg)) {
            put_csr(kCsrSenvcfg, senvcfg_warl_value(get_csr(kCsrSenvcfg)));
        }
    }

    // Enforce the remaining Ingrid CSR WARL masks on Spike after a committed
    // write so Spike's internal state (and therefore later reads/behavior)
    // matches the RTL exactly instead of retaining unsupported bits.
    void enforce_csr_warl(const CsrInsn& csr, bool retired) const {
        if (retired && csr.valid && csr.writes()) {
            switch (csr.addr) {
            case static_cast<std::uint32_t>(kCsrMcounteren):
                put_csr(kCsrMcounteren, get_csr(kCsrMcounteren) & kCounterenMask);
                break;
            case 0x106: // scounteren
                put_csr(0x106, get_csr(0x106) & kCounterenMask);
                break;
            case static_cast<std::uint32_t>(kCsrMcountinhibit):
                put_csr(kCsrMcountinhibit, get_csr(kCsrMcountinhibit) & kCountinhibitMask);
                break;
            case static_cast<std::uint32_t>(kCsrMie):
                put_csr(kCsrMie, get_csr(kCsrMie) & kInterruptMask);
                break;
            case static_cast<std::uint32_t>(kCsrMideleg):
                put_csr(kCsrMideleg, get_csr(kCsrMideleg) & kMidelegMask);
                break;
            default:
                break;
            }
        }
        // Spike tracks FS/XS/SD and other unsupported mstatus fields; keep
        // only Ingrid's implemented fields after every step (including traps,
        // MRET/SRET) so readbacks and later state cannot diverge.
        const std::uint64_t mstatus = get_csr(kCsrMstatus);
        const std::uint64_t mstatus_masked = mstatus & kMstatusMask;
        if (mstatus_masked != mstatus) {
            put_csr(kCsrMstatus, mstatus_masked);
        }
    }

    // Ingrid maps `mhpmevent3..31`, `mhpmcounter3..31`, and `hpmcounter3..31`
    // to hardwired zero (Zihpm v0: RAZ/WI in M, traps elsewhere). Spike models
    // real HPM CSRs, so any write is reconciled back to zero immediately after
    // the instruction (the read-back, CSR legality and privilege checks all
    // still come from Spike).
    void enforce_zihpm_warl(const CsrInsn& csr) const {
        if (!csr.valid) {
            return;
        }
        if (is_zihpm_csr(csr.addr)) {
            put_csr(static_cast<int>(csr.addr), 0U);
        }
    }

    // Execute exactly one architectural event on Spike and report how many
    // instructions retired (`std::nullopt` when the guest instruction writes
    // `minstret`/`instret`, which makes the delta unobservable).
    [[nodiscard]] std::optional<std::size_t> step_one(const CsrInsn& csr) const {
        state_t* st = state();
        const std::uint64_t inhibit = st->mcountinhibit->read();
        const bool ir_inhibited = (inhibit & kMcountinhibitIrBit) != 0U;
        const bool touches_inhibit =
            csr.valid && csr.addr == static_cast<std::uint32_t>(kCsrMcountinhibit);
        if (ir_inhibited && !touches_inhibit) {
            st->mcountinhibit->write(inhibit & ~kMcountinhibitIrBit);
        }
        const std::uint64_t before = st->minstret->read();
        proc->step(1);
        const std::uint64_t after = st->minstret->read();
        if (ir_inhibited && !touches_inhibit) {
            st->mcountinhibit->write(inhibit);
        }
        const bool touches_minstret =
            csr.valid && (csr.addr == static_cast<std::uint32_t>(kCsrMinstret) ||
                          csr.addr == static_cast<std::uint32_t>(kCsrInstret));
        if (touches_inhibit || touches_minstret) {
            return std::nullopt;
        }
        return static_cast<std::size_t>(after - before);
    }

    // Byte-granular access to the shared RTL memory views.
    [[nodiscard]] std::optional<std::uint64_t> read_memory(std::uint64_t addr,
                                                           std::uint8_t size) const {
        const std::span<const std::uint8_t> bram = memory.bram();
        const std::span<const std::uint8_t> ddr = memory.ddr();
        std::uint64_t value = 0U;
        for (std::uint8_t i = 0U; i < size; ++i) {
            const std::uint64_t byte_addr = addr + i;
            std::uint8_t byte = 0U;
            if (byte_addr < bram.size()) {
                byte = span_byte(bram, byte_addr);
            } else if (byte_addr >= kDdrBase && (byte_addr - kDdrBase) < ddr.size()) {
                byte = span_byte(ddr, byte_addr - kDdrBase);
            } else {
                return std::nullopt;
            }
            value |= static_cast<std::uint64_t>(byte) << (8U * i);
        }
        return value;
    }

    [[nodiscard]] bool write_memory(std::uint64_t addr, std::uint64_t value,
                                    std::uint8_t size) const {
        const std::span<std::uint8_t> bram = memory.bram();
        const std::span<std::uint8_t> ddr = memory.ddr();
        for (std::uint8_t i = 0U; i < size; ++i) {
            const std::uint64_t byte_addr = addr + i;
            const auto byte = static_cast<std::uint8_t>((value >> (8U * i)) & 0xFFU);
            if (byte_addr < bram.size()) {
                set_span_byte(bram, byte_addr, byte);
            } else if (byte_addr >= kDdrBase && (byte_addr - kDdrBase) < ddr.size()) {
                set_span_byte(ddr, byte_addr - kDdrBase, byte);
            } else {
                return false;
            }
        }
        return true;
    }

    void trace(const RvfiEvent& ev) {
        ring.push_back(TraceEntry{
            .core_cycles = ev.core_cycles,
            .pc = ev.pc,
            .insn = ev.insn,
            .priv = ev.priv,
            .trap = ev.trap,
            .intr = ev.intr,
            .cause = ev.cause,
        });
        if (ring.size() > kTraceRing) {
            ring.pop_front();
        }
        if (trace_file != nullptr) {
            fmt::print(trace_file, "{}\n", format_event(ev));
            if (ev.rd_wen && ev.rd_addr != 0U) {
                fmt::print(trace_file, "  x{} = 0x{:016x}\n", static_cast<unsigned>(ev.rd_addr),
                           ev.rd_wdata);
            }
        }
    }

    [[nodiscard]] std::string fail(const RvfiEvent& ev, std::string_view what) {
        ++mismatches;
        failed = true;
        std::string detail = fmt::format("Spike cosim MISMATCH #{}\n  {}\n  {}",
                                         static_cast<unsigned>(mismatches), format_event(ev), what);
        detail += "\n  last commits:";
        for (const TraceEntry& entry : ring) {
            detail += fmt::format("\n    cycle={} pc=0x{:016x} insn=0x{:08x} priv={} {}",
                                  entry.core_cycles, entry.pc, entry.insn, entry.priv,
                                  trap_kind(RvfiEvent{.trap = entry.trap, .intr = entry.intr}));
            if (entry.trap) {
                detail += fmt::format(" cause=0x{:x}", entry.cause);
            }
        }
        if (trace_file != nullptr) {
            fmt::print(trace_file, "{}\n", detail);
            (void)std::fflush(trace_file);
        }
        return detail;
    }

    [[nodiscard]] std::string fail_cycle(const CosimPeripheralPreEdge& pre, std::string_view what) {
        ++mismatches;
        failed = true;
        std::string detail =
            fmt::format("Spike cosim MISMATCH #{}\n  cycle={} t={}ns peripheral shadow",
                        static_cast<unsigned>(mismatches), pre.core_cycles, pre.sim_time_ns);
        detail += fmt::format("\n  {}", what);
        detail += "\n  last commits:";
        for (const TraceEntry& entry : ring) {
            detail += fmt::format("\n    cycle={} pc=0x{:016x} insn=0x{:08x} priv={} {}",
                                  entry.core_cycles, entry.pc, entry.insn, entry.priv,
                                  trap_kind(RvfiEvent{.trap = entry.trap, .intr = entry.intr}));
            if (entry.trap) {
                detail += fmt::format(" cause=0x{:x}", entry.cause);
            }
        }
        if (trace_file != nullptr) {
            fmt::print(trace_file, "{}\n", detail);
            (void)std::fflush(trace_file);
        }
        return detail;
    }

    cfg_t cfg;
    std::ostringstream log_stream;
    std::map<std::size_t, processor_t*> harts;
    SpikeMemory memory;
    std::unique_ptr<processor_t> proc;
    bool initialized = false;
    bool failed = false;
    std::uint32_t mismatches = 0U;
    std::uint64_t committed_insns = 0U;
    std::uint64_t traps = 0U;
    std::uint64_t interrupts = 0U;
    std::uint64_t mmio_reads = 0U;
    std::uint64_t mip_next = 0U;
    std::uint64_t spike_misa = 0U;
    bool mip_next_valid = false;
    HdmiShadow hdmi_shadow;
    PlicShadow plic_shadow;
    std::deque<PendingMmioRead> pending_reads;
    std::deque<PendingMmioWrite> pending_writes;
    std::deque<TraceEntry> ring;
    std::FILE* trace_file = nullptr;
    std::string trace_path;
};

namespace {

[[nodiscard]] std::optional<std::uint32_t>
fetch_instruction(std::span<std::uint8_t> bram, std::span<std::uint8_t> ddr,
                  std::uint32_t fetch_addr, std::uint32_t fetch_addr_plus_2, std::uint8_t& len) {
    std::array<std::uint8_t, 4> bytes{};
    const auto read_byte = [&](std::uint64_t addr, std::size_t idx) -> bool {
        if (addr < bram.size()) {
            bytes.at(idx) = span_byte(bram, addr);
            return true;
        }
        if (addr >= kDdrBase) {
            const std::uint64_t offset = addr - kDdrBase;
            if (offset < ddr.size()) {
                bytes.at(idx) = span_byte(ddr, offset);
                return true;
            }
        }
        return false;
    };
    if (!read_byte(fetch_addr, 0U) || !read_byte(fetch_addr + 1U, 1U)) {
        return std::nullopt;
    }
    const bool compressed = (bytes.at(0U) & 0x3U) != 0x3U;
    len = compressed ? kRvfiInsnLen16 : kRvfiInsnLen32;
    std::uint32_t insn =
        static_cast<std::uint32_t>(bytes.at(0U)) | (static_cast<std::uint32_t>(bytes.at(1U)) << 8U);
    if (!compressed) {
        if (!read_byte(fetch_addr_plus_2, 2U) || !read_byte(fetch_addr_plus_2 + 1U, 3U)) {
            return std::nullopt;
        }
        insn |= static_cast<std::uint32_t>(bytes.at(2U)) << 16U;
        insn |= static_cast<std::uint32_t>(bytes.at(3U)) << 24U;
    }
    return insn;
}

} // namespace

SpikeCosim::SpikeCosim() : impl_(std::make_unique<Impl>()) {}

SpikeCosim::~SpikeCosim() {
    if (impl_ != nullptr && impl_->trace_file != nullptr) {
        (void)std::fclose(impl_->trace_file);
        impl_->trace_file = nullptr;
    }
}

bool SpikeCosim::compiled_in() noexcept { return true; }

void SpikeCosim::attach_memory(std::span<std::uint8_t> bram, std::span<std::uint8_t> ddr) {
    impl_->ensure_initialized(bram, ddr);
}

void SpikeCosim::set_trace_path(std::string path) {
    if (path.empty()) {
        return;
    }
    impl_->trace_path = std::move(path);
    impl_->trace_file = std::fopen(impl_->trace_path.c_str(), "w");
    if (impl_->trace_file == nullptr) {
        fmt::print(stderr, "spike-cosim: cannot open trace file {}: {}\n", impl_->trace_path,
                   std::strerror(errno));
        impl_->trace_path.clear();
        return;
    }
    fmt::print(impl_->trace_file, "# ingrid Spike tandem cosim trace\n");
}

std::optional<std::string> SpikeCosim::reset(const CosimCsrSnapshot& csr) {
    Impl& im = *impl_;
    if (!im.initialized) {
        return std::string{"Spike cosim reset before attach_memory"};
    }

    im.proc->reset();
    im.prune_unsupported_csrs();
    im.spike_misa = im.get_csr(kCsrMisa);
    state_t* st = im.state();
    st->pc = 0U;
    st->prv = csr.priv;
    st->prev_prv = csr.priv;

    im.put_csr(kCsrMstatus, csr.mstatus);
    im.put_csr(kCsrMtvec, csr.mtvec);
    im.put_csr(kCsrMepc, csr.mepc);
    im.put_csr(kCsrMcause, csr.mcause);
    im.put_csr(kCsrMtval, csr.mtval);
    im.put_csr(kCsrMie, csr.mie);
    im.put_csr(kCsrMedeleg, csr.medeleg);
    im.put_csr(kCsrMideleg, csr.mideleg);
    im.put_csr(kCsrMcounteren, csr.mcounteren);
    im.put_csr(kCsrMcountinhibit, csr.mcountinhibit);
    im.put_csr(kCsrMenvcfg, csr.menvcfg & kMenvcfgMask);
    im.put_csr(kCsrSenvcfg, csr.senvcfg & kSenvcfgMask);
    im.put_csr(kCsrStvec, csr.stvec);
    im.put_csr(kCsrSscratch, csr.sscratch);
    im.put_csr(kCsrSepc, csr.sepc);
    im.put_csr(kCsrScause, csr.scause);
    im.put_csr(kCsrStval, csr.stval);
    im.put_csr(kCsrStimecmp, csr.stimecmp);
    im.put_csr(kCsrSatp, csr.satp);
    im.put_csr(kCsrPmpcfg0, csr.pmpcfg0);
    for (std::size_t i = 0U; i < csr.pmpaddr.size(); ++i) {
        im.put_csr(kCsrPmpaddr0 + static_cast<int>(i), csr.pmpaddr.at(i));
    }
    im.set_mip(csr.mip);
    im.mip_next = csr.mip;
    im.mip_next_valid = true;
    im.failed = false;
    im.mismatches = 0U;
    im.committed_insns = 0U;
    im.traps = 0U;
    im.interrupts = 0U;
    im.mmio_reads = 0U;
    im.ring.clear();
    im.memory.clear_read_override();
    im.memory.clear_amo_fault();
    im.pending_reads.clear();
    im.pending_writes.clear();
    im.proc->get_mmu()->flush_tlb();

    // The RTL reset state is the reference: Spike must reproduce it exactly
    // for the bits Ingrid implements, otherwise the first lockstep step would
    // report a spurious divergence.
    std::string diffs;
    const auto note = [&](std::string_view name, std::uint64_t rtl, std::uint64_t spike) {
        if (rtl != spike) {
            diffs += fmt::format("\n  {}: rtl=0x{:016x} spike=0x{:016x}", name, rtl, spike);
        }
    };
    note("pc", 0U, st->pc);
    note("priv", csr.priv, st->prv);
    note("mstatus", csr.mstatus & kMstatusMask, im.get_csr(kCsrMstatus) & kMstatusMask);
    note("mtvec", csr.mtvec, im.get_csr(kCsrMtvec));
    note("mie", csr.mie & kInterruptMask, im.get_csr(kCsrMie) & kInterruptMask);
    note("medeleg", csr.medeleg & kMedelegMask, im.get_csr(kCsrMedeleg) & kMedelegMask);
    note("mideleg", csr.mideleg & kMidelegMask, im.get_csr(kCsrMideleg) & kMidelegMask);
    note("mcounteren", csr.mcounteren & kCounterenMask,
         im.get_csr(kCsrMcounteren) & kCounterenMask);
    note("menvcfg", csr.menvcfg & kMenvcfgMask, im.get_csr(kCsrMenvcfg) & kMenvcfgMask);
    note("senvcfg", csr.senvcfg & kSenvcfgMask, im.get_csr(kCsrSenvcfg) & kSenvcfgMask);
    note("stimecmp", csr.stimecmp, im.get_csr(kCsrStimecmp));
    note("pmpcfg0", csr.pmpcfg0, im.get_csr(kCsrPmpcfg0));
    for (std::size_t i = 0U; i < csr.pmpaddr.size(); ++i) {
        note(fmt::format("pmpaddr{}", i), csr.pmpaddr.at(i) & kPmpAddrMask,
             im.get_csr(kCsrPmpaddr0 + static_cast<int>(i)) & kPmpAddrMask);
    }
    if (!diffs.empty()) {
        im.mismatches = 1U;
        im.failed = true;
        return "Spike cosim reset-state mismatch (core release):" + diffs;
    }
    return std::nullopt;
}

std::optional<std::string> SpikeCosim::on_commit(const RvfiEvent& ev,
                                                 const CosimCsrSnapshot& post) {
    Impl& im = *impl_;
    if (!im.initialized) {
        return std::string{"Spike cosim event before attach_memory"};
    }
    if (im.failed) {
        return fmt::format("Spike cosim already failed after {} mismatch(es)",
                           static_cast<unsigned>(im.mismatches));
    }
    if (!im.mip_next_valid) {
        return std::string{"Spike cosim event before reset"};
    }

    state_t* st = im.state();
    im.trace(ev);

    // --- pre-step checks -------------------------------------------------
    if (ev.valid == ev.trap) {
        return im.fail(ev, "RVFI event must be exactly one of retire/trap");
    }
    if (ev.priv != st->prv) {
        return im.fail(ev,
                       fmt::format("privilege before commit: rtl={} spike={}", ev.priv, st->prv));
    }
    const MmioWindow mem_window = mmio_window(ev.mem_addr);
    if (ev.mem_valid && !ev.mem_write) {
        const auto access_len = static_cast<std::size_t>(ev.mem_size == 0U ? 1U : ev.mem_size);
        if (mem_window == MmioWindow::Legacy) {
            im.memory.set_read_override(SpikeMemory::ReadOverride{
                .addr = ev.mem_addr,
                .len = access_len,
                .value = ev.mem_rdata,
            });
        } else if (mem_window != MmioWindow::None) {
            // HDMI/PLIC reads are driven by the independent shadow result
            // captured at bus acceptance, not by the RTL's `mem_rdata`.
            if (im.pending_reads.empty()) {
                return im.fail(ev,
                               fmt::format("peripheral read at 0x{:08x} has no accepted bus record",
                                           ev.mem_addr));
            }
            const Impl::PendingMmioRead record = im.pending_reads.front();
            if (record.window != mem_window) {
                return im.fail(ev, fmt::format("peripheral read at 0x{:08x} record window mismatch "
                                               "(record={}, access={})",
                                               ev.mem_addr, static_cast<unsigned>(record.window),
                                               static_cast<unsigned>(mem_window)));
            }
            const std::uint8_t lane = be_lane_offset(record.be);
            const std::uint64_t recorded_addr = record.word_base + lane;
            const std::uint8_t expected_mask = expected_be(ev.mem_addr, ev.mem_size);
            if (recorded_addr != ev.mem_addr) {
                return im.fail(ev, fmt::format("peripheral read address: access=0x{:08x} "
                                               "bus=0x{:016x} be=0x{:02x}",
                                               ev.mem_addr, recorded_addr,
                                               static_cast<unsigned>(record.be)));
            }
            if (record.be != expected_mask) {
                return im.fail(ev,
                               fmt::format("peripheral read byte-enable at 0x{:08x}: bus=0x{:02x} "
                                           "expected=0x{:02x}",
                                           ev.mem_addr, static_cast<unsigned>(record.be),
                                           static_cast<unsigned>(expected_mask)));
            }
            const std::uint32_t shift = (ev.mem_addr & 7U) * 8U;
            std::uint64_t value = record.raw_word >> shift;
            if (ev.mem_size < 8U) {
                value &= (1ULL << (8U * static_cast<std::uint32_t>(ev.mem_size))) - 1ULL;
            }
            im.memory.set_read_override(SpikeMemory::ReadOverride{
                .addr = ev.mem_addr,
                .len = access_len,
                .value = value,
            });
            im.pending_reads.pop_front();
        }
    } else if (ev.mem_valid && ev.mem_write && mem_window != MmioWindow::None &&
               mem_window != MmioWindow::Legacy) {
        // Stores to HDMI/PLIC already took effect in the shadow at bus
        // acceptance. Correlate the RVFI commit with exactly that transaction.
        if (im.pending_writes.empty()) {
            return im.fail(ev,
                           fmt::format("peripheral write at 0x{:08x} has no accepted bus record",
                                       ev.mem_addr));
        }
        const Impl::PendingMmioWrite record = im.pending_writes.front();
        if (record.window != mem_window) {
            return im.fail(ev, fmt::format("peripheral write at 0x{:08x} record window mismatch "
                                           "(record={}, access={})",
                                           ev.mem_addr, static_cast<unsigned>(record.window),
                                           static_cast<unsigned>(mem_window)));
        }
        const std::uint8_t lane = be_lane_offset(record.be);
        const std::uint64_t recorded_addr = record.word_base + lane;
        const std::uint8_t expected_mask = expected_be(ev.mem_addr, ev.mem_size);
        if (recorded_addr != ev.mem_addr || record.be != expected_mask) {
            return im.fail(ev, fmt::format("peripheral write @0x{:08x} size={}: bus_addr=0x{:016x} "
                                           "be=0x{:02x} expected_be=0x{:02x}",
                                           ev.mem_addr, static_cast<unsigned>(ev.mem_size),
                                           recorded_addr, static_cast<unsigned>(record.be),
                                           static_cast<unsigned>(expected_mask)));
        }
        const std::uint64_t mask = be_mask64(record.be);
        const std::uint64_t expected_wdata =
            (lane == 0U) ? ev.mem_wdata : (ev.mem_wdata << (8U * lane));
        if ((record.wdata & mask) != (expected_wdata & mask)) {
            return im.fail(ev, fmt::format("peripheral write data at 0x{:08x}: bus=0x{:016x} "
                                           "expected=0x{:016x} mask=0x{:016x}",
                                           ev.mem_addr, record.wdata & mask, expected_wdata & mask,
                                           mask));
        }
        im.pending_writes.pop_front();
    }
    const bool trapping_amo_mmio =
        ev.trap && is_amo_insn(ev.insn) && (ev.cause & kCauseMask) == 7U && in_mmio(ev.tval);
    if (trapping_amo_mmio) {
        im.memory.set_amo_fault(ev.tval);
    }

    // `mip` for this instruction's interrupt decision is the value the RTL
    // sampled at the preceding instruction boundary (captured after the
    // previous commit edge). When the RTL committed an asynchronous trap,
    // the corresponding pending bit is injected explicitly: the source may
    // have asserted while a multi-cycle instruction (or WFI) was in flight,
    // which is precisely the case the boundary sample cannot observe.
    std::uint64_t step_mip = im.mip_next;
    if (ev.trap && ev.intr) {
        const std::uint64_t bit = interrupt_cause_bit(ev.cause);
        if (bit == 0U) {
            return im.fail(ev, fmt::format("unsupported interrupt cause 0x{:x}", ev.cause));
        }
        step_mip |= bit;
    }
    // Synchronize Spike's `time` shadow with the RTL's live `mtime` presented
    // to `ingrid_machine_csr` on this edge so Sstc `csrw stimecmp` / `menvcfg`
    // comparisons evaluate identically to RTL. Apply `im.set_mip(step_mip)`
    // *after* `time->sync()` so updating `time` cannot spuriously inject STIP
    // before the instruction boundary when the RTL did not take an interrupt.
    st->time->sync(ev.mtime);
    im.set_mip(step_mip);

    const CsrInsn csr = decode_csr(ev.insn);

    // --- WFI woken by a taken interrupt --------------------------------
    // The RTL reports the WFI retire (`minstret`) in the Wait state and the
    // interrupt one cycle later with `epc = pc + insn_len`. Spike retires the
    // WFI as a NOP with all interrupts masked, then takes the interrupt at
    // `pc + insn_len`, exactly matching the RTL sequence.
    const bool wfi_interrupt_sequence = ev.trap && ev.intr && ev.insn_valid &&
                                        ev.insn == kInsnWfi &&
                                        ev.epc == ev.pc + static_cast<std::uint64_t>(ev.insn_len);
    if (wfi_interrupt_sequence) {
        im.set_mip(0U);
        const std::optional<std::size_t> retired_wfi = im.step_one(csr);
        if ((retired_wfi.has_value() && *retired_wfi != 1U) || st->pc != ev.epc) {
            return im.fail(ev, fmt::format("WFI retire before interrupt: retired={} "
                                           "pc=0x{:016x} expected=0x{:016x}",
                                           retired_wfi.value_or(0U), st->pc, ev.epc));
        }
        im.set_mip(step_mip);
    }

    // --- counter synchronisation ---------------------------------------
    if (csr.valid && csr.rd != 0U && !csr.writes()) {
        if (csr.addr == static_cast<std::uint32_t>(kCsrMcycle) ||
            csr.addr == static_cast<std::uint32_t>(kCsrCycle)) {
            st->mcycle->write(ev.rd_wdata);
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMinstret) ||
                   csr.addr == static_cast<std::uint32_t>(kCsrInstret)) {
            st->minstret->write(ev.rd_wdata);
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrTime)) {
            st->time->sync(ev.rd_wdata);
            im.set_mip(step_mip);
        }
    }

    // --- read-modify-write pre-state -----------------------------------
    // Ingrid's L1 cache is write-through and updates a write hit, so the RTL's
    // AMO store has already reached the shared DDR/BRAM model by the time this
    // commit is replayed on Spike. Restore the pre-AMO bytes reported by the
    // RVFI tap so Spike's read-modify-write starts from the architectural
    // pre-state, then verify Spike produces the RTL's post-state below.
    const std::uint32_t funct5 = ev.insn >> 27U;
    const bool amo_rmw = ev.valid && is_amo_insn(ev.insn) && funct5 != 2U && funct5 != 3U &&
                         ev.mem_valid && ev.mem_write && ev.mem_size != 0U;
    if (amo_rmw && !im.write_memory(ev.mem_addr, ev.mem_rdata, ev.mem_size)) {
        return im.fail(ev, fmt::format("AMO at unmapped address 0x{:08x}", ev.mem_addr));
    }

    // --- instruction fetch consistency ---------------------------------
    if (ev.insn_valid) {
        std::uint8_t fetched_len = 0U;
        const auto fetched = fetch_instruction(im.memory.bram(), im.memory.ddr(), ev.fetch_addr,
                                               ev.fetch_addr_plus_2, fetched_len);
        if (!fetched.has_value()) {
            return im.fail(ev, fmt::format("RTL fetched at unmapped pc 0x{:016x}", ev.pc));
        }
        if (*fetched != ev.insn) {
            return im.fail(ev, fmt::format("memory instruction 0x{:08x} != RVFI insn 0x{:08x}",
                                           *fetched, ev.insn));
        }
        if (fetched_len != ev.insn_len) {
            return im.fail(ev, fmt::format("instruction length {} != RVFI length {}",
                                           static_cast<unsigned>(fetched_len),
                                           static_cast<unsigned>(ev.insn_len)));
        }
    }

    std::array<std::uint64_t, 32> xpr_before{};
    for (std::size_t i = 0U; i < xpr_before.size(); ++i) {
        xpr_before.at(i) = xpr_read(*st, i);
    }
    const std::uint64_t pc_before = st->pc;
    const std::uint64_t satp_before = im.get_csr(kCsrSatp);
    std::uint64_t satp_write_value = satp_before;
    if (csr.valid && csr.addr == static_cast<std::uint32_t>(kCsrSatp) && csr.writes()) {
        const std::uint64_t source = csr.funct3 >= 5U ? static_cast<std::uint64_t>(csr.source_field)
                                                      : xpr_before.at(csr.source_field);
        satp_write_value = csr_write_value(csr, satp_before, source);
    }

    // --- replay the commit on Spike ------------------------------------
    const std::optional<std::size_t> retired = im.step_one(csr);
    const bool commit_retired = ev.valid && !ev.trap;
    im.reconcile_satp_warl(csr, satp_before, satp_write_value, commit_retired);
    im.enforce_envcfg_warl(csr, commit_retired);
    im.enforce_zihpm_warl(csr);
    im.enforce_csr_warl(csr, commit_retired);

    // Platform/WARL readback reconciliation for CSRs whose implemented field
    // set is narrower in Ingrid than in Spike. The comparable bits are still
    // checked strictly against the RTL-read value; only documented
    // unimplemented bits are reconciled in the rd writeback.
    if (ev.valid && !ev.trap && csr.valid && csr.rd != 0U) {
        if (!ev.rd_wen || ev.rd_addr != csr.rd) {
            return im.fail(ev, fmt::format("CSR 0x{:03x} did not report rd x{}", csr.addr,
                                           static_cast<unsigned>(csr.rd)));
        }
        const std::uint64_t spike_rd = xpr_read(*st, csr.rd);
        bool reconciled = false;
        std::uint64_t compare_mask = 0U;
        std::uint64_t rtl_allowed_mask = ~0ULL;
        if (is_zihpm_csr(csr.addr)) {
            if (ev.rd_wdata != 0ULL) {
                return im.fail(ev, fmt::format("RTL Zihpm CSR 0x{:03x} read: got 0x{:016x} "
                                               "expected zero",
                                               csr.addr, ev.rd_wdata));
            }
            st->XPR.write(csr.rd, 0ULL);
            reconciled = true;
            compare_mask = 0U;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMedeleg)) {
            compare_mask = kMedelegMask;
            rtl_allowed_mask = 0xB3FFULL;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMstatus)) {
            compare_mask = kMstatusMask;
            rtl_allowed_mask = kMstatusMask;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrSstatus)) {
            compare_mask = kSstatusUxl | kSstatusMask;
            rtl_allowed_mask = compare_mask;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMie)) {
            compare_mask = kInterruptMask;
            rtl_allowed_mask = kInterruptMask;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMip) ||
                   csr.addr == static_cast<std::uint32_t>(kCsrSip)) {
            // Hardware-driven IRQ bits (MSIP/MTIP/MEIP, external PLIC SEIP,
            // and Sstc STIP when menvcfg.STCE == 1) can toggle asynchronously
            // between the previous commit boundary and Compute. Strictly check
            // software-controlled bits (SSIP, and STIP when STCE == 0) plus
            // allowed-bit bounds, and reconcile async hardware bits in rd.
            const bool stce = (im.get_csr(kCsrMenvcfg) & kMenvcfgStceBit) != 0ULL;
            const std::uint64_t sw_bits = stce ? 0x0002ULL : 0x0022ULL;
            const std::uint64_t deleg = (csr.addr == static_cast<std::uint32_t>(kCsrSip))
                                            ? im.get_csr(kCsrMideleg)
                                            : kInterruptMask;
            rtl_allowed_mask = kInterruptMask & deleg;
            if ((ev.rd_wdata & ~rtl_allowed_mask) != 0ULL) {
                return im.fail(ev, fmt::format("RTL CSR 0x{:03x} read has unsupported bits: "
                                               "got 0x{:016x} allowed=0x{:016x}",
                                               csr.addr, ev.rd_wdata, rtl_allowed_mask));
            }
            const std::uint64_t sw_mask = sw_bits & deleg;
            if ((ev.rd_wdata & sw_mask) != (spike_rd & sw_mask)) {
                return im.fail(ev, fmt::format("CSR 0x{:03x} read mismatch: rtl=0x{:016x} "
                                               "spike=0x{:016x} sw_mask=0x{:016x}",
                                               csr.addr, ev.rd_wdata, spike_rd, sw_mask));
            }
            st->XPR.write(csr.rd, ev.rd_wdata);
            reconciled = true;
            compare_mask = 0U;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMideleg)) {
            compare_mask = kMidelegMask;
            rtl_allowed_mask = kMidelegMask;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMcounteren) || csr.addr == 0x106U) {
            compare_mask = kCounterenMask;
            rtl_allowed_mask = kCounterenMask;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMcountinhibit)) {
            compare_mask = kCountinhibitMask;
            rtl_allowed_mask = kCountinhibitMask;
            reconciled = true;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrMenvcfg)) {
            const std::uint64_t expected = menvcfg_warl_value(spike_rd);
            if (ev.rd_wdata != expected) {
                return im.fail(ev, fmt::format("menvcfg CSR 0x{:03x} read: rtl=0x{:016x} "
                                               "spike=0x{:016x} expected=0x{:016x}",
                                               csr.addr, ev.rd_wdata, spike_rd, expected));
            }
            st->XPR.write(csr.rd, ev.rd_wdata);
            reconciled = true;
            compare_mask = 0U;
        } else if (csr.addr == static_cast<std::uint32_t>(kCsrSenvcfg)) {
            const std::uint64_t expected = senvcfg_warl_value(spike_rd);
            if (ev.rd_wdata != expected) {
                return im.fail(ev, fmt::format("senvcfg CSR 0x{:03x} read: rtl=0x{:016x} "
                                               "spike=0x{:016x} expected=0x{:016x}",
                                               csr.addr, ev.rd_wdata, spike_rd, expected));
            }
            st->XPR.write(csr.rd, ev.rd_wdata);
            reconciled = true;
            compare_mask = 0U;
        }
        if (reconciled && compare_mask != 0U) {
            if ((ev.rd_wdata & ~rtl_allowed_mask) != 0ULL) {
                return im.fail(ev, fmt::format("RTL CSR 0x{:03x} read has unsupported bits: "
                                               "got 0x{:016x}",
                                               csr.addr, ev.rd_wdata));
            }
            if ((ev.rd_wdata & compare_mask) != (spike_rd & compare_mask)) {
                return im.fail(ev, fmt::format("CSR 0x{:03x} read mismatch: rtl=0x{:016x} "
                                               "spike=0x{:016x} mask=0x{:016x}",
                                               csr.addr, ev.rd_wdata, spike_rd, compare_mask));
            }
            st->XPR.write(csr.rd, ev.rd_wdata);
        }
    }

    // Fixed identification/misa CSRs are documented platform differences.
    // Still require the RTL read to equal its exact constant, verify Spike
    // produced its own fixed value, and reconcile only the writeback/read
    // value so the rest of lockstep stays strict. `misa` writes are ignored
    // by Ingrid, so restore Spike's internal `misa` after a legal write.
    if (ev.valid && !ev.trap && csr.valid) {
        const auto rtl_fixed = fixed_csr_value(static_cast<int>(csr.addr));
        if (rtl_fixed.has_value()) {
            const int addr = static_cast<int>(csr.addr);
            if (addr == kCsrMisa && csr.writes()) {
                im.put_csr(kCsrMisa, im.spike_misa);
            }
            if (csr.rd != 0U) {
                if (!ev.rd_wen || ev.rd_addr != csr.rd) {
                    return im.fail(ev, fmt::format("fixed CSR 0x{:03x} did not report rd x{}",
                                                   csr.addr, static_cast<unsigned>(csr.rd)));
                }
                if (ev.rd_wdata != *rtl_fixed) {
                    return im.fail(ev, fmt::format("RTL fixed CSR 0x{:03x} read: got 0x{:016x} "
                                                   "expected 0x{:016x}",
                                                   csr.addr, ev.rd_wdata, *rtl_fixed));
                }
                const std::uint64_t spike_val = xpr_read(*st, csr.rd);
                const std::uint64_t expected_spike =
                    (addr == kCsrMisa) ? im.spike_misa : im.get_csr(addr);
                if (spike_val != expected_spike) {
                    return im.fail(ev, fmt::format("Spike fixed CSR 0x{:03x} read: got "
                                                   "0x{:016x} expected 0x{:016x}",
                                                   csr.addr, spike_val, expected_spike));
                }
                st->XPR.write(csr.rd, *rtl_fixed);
            }
        } else if (csr.addr >= 0x3B0U && csr.addr <= 0x3B7U && csr.rd != 0U) {
            // Ingrid's PMP addresses are 30-bit (physical address bits
            // [31:2]); Spike models 54+ bits and sets upper NAPOT bits on
            // read. Compare the implemented low bits and reconcile only the
            // unimplemented upper readback bits.
            if (!ev.rd_wen || ev.rd_addr != csr.rd) {
                return im.fail(ev, fmt::format("PMP CSR 0x{:03x} did not report rd x{}", csr.addr,
                                               static_cast<unsigned>(csr.rd)));
            }
            const std::uint64_t spike_val = xpr_read(*st, csr.rd);
            const std::uint64_t masked = spike_val & kPmpAddrMask;
            if (ev.rd_wdata != masked) {
                return im.fail(ev, fmt::format("RTL PMP CSR 0x{:03x} read: got 0x{:016x} "
                                               "expected 0x{:016x}",
                                               csr.addr, ev.rd_wdata, masked));
            }
            st->XPR.write(csr.rd, masked);
        }
    }

    if (ev.trap) {
        ++im.traps;
        if (ev.intr) {
            ++im.interrupts;
        }
        if (retired.value_or(0U) != 0U) {
            return im.fail(ev, fmt::format("RTL committed a trap but Spike retired {} "
                                           "instruction(s) (pc_before=0x{:016x} pc=0x{:016x} "
                                           "wfi_seq={} mip=0x{:x})",
                                           *retired, pc_before, st->pc,
                                           wfi_interrupt_sequence ? 1 : 0, im.mip_next));
        }
        const bool spike_to_s = st->prv == 1U;
        if (spike_to_s != ev.trap_to_s) {
            return im.fail(ev, fmt::format("trap delegation: rtl_to_s={} spike_to_s={}",
                                           ev.trap_to_s, spike_to_s));
        }
        const std::uint64_t cause = spike_to_s ? im.get_csr(kCsrScause) : im.get_csr(kCsrMcause);
        const std::uint64_t epc = spike_to_s ? im.get_csr(kCsrSepc) : im.get_csr(kCsrMepc);
        const std::uint64_t tval = spike_to_s ? im.get_csr(kCsrStval) : im.get_csr(kCsrMtval);
        if (cause != ev.cause) {
            return im.fail(ev, fmt::format("trap cause: rtl=0x{:x} spike=0x{:x}", ev.cause, cause));
        }
        if (epc != ev.epc) {
            return im.fail(ev, fmt::format("trap epc: rtl=0x{:016x} spike=0x{:016x}", ev.epc, epc));
        }
        if (tval != ev.tval) {
            return im.fail(ev,
                           fmt::format("trap tval: rtl=0x{:016x} spike=0x{:016x}", ev.tval, tval));
        }
        if (st->pc != ev.next_pc) {
            return im.fail(
                ev, fmt::format("trap target: rtl=0x{:016x} spike=0x{:016x}", ev.next_pc, st->pc));
        }
    } else {
        ++im.committed_insns;
        if (retired.has_value() && *retired != 1U) {
            return im.fail(ev,
                           fmt::format("RTL retired an instruction but Spike retired {} "
                                       "(pc_before=0x{:016x} pc=0x{:016x} prv={} "
                                       "mcause=0x{:x} mepc=0x{:016x} mtval=0x{:016x})",
                                       *retired, pc_before, st->pc, st->prv, im.get_csr(kCsrMcause),
                                       im.get_csr(kCsrMepc), im.get_csr(kCsrMtval)));
        }
        if (pc_before != ev.pc) {
            return im.fail(
                ev, fmt::format("retire pc: rtl=0x{:016x} spike=0x{:016x}", ev.pc, pc_before));
        }
        if (st->pc != ev.next_pc) {
            return im.fail(
                ev, fmt::format("next pc: rtl=0x{:016x} spike=0x{:016x}", ev.next_pc, st->pc));
        }
        const bool effective_write = ev.rd_wen && ev.rd_addr != 0U;
        if (effective_write && xpr_read(*st, ev.rd_addr) != ev.rd_wdata) {
            return im.fail(ev, fmt::format("x{} writeback: rtl=0x{:016x} spike=0x{:016x}",
                                           static_cast<unsigned>(ev.rd_addr), ev.rd_wdata,
                                           xpr_read(*st, ev.rd_addr)));
        }
        for (std::size_t i = 1U; i < xpr_before.size(); ++i) {
            const std::uint64_t after = xpr_read(*st, i);
            if (xpr_before.at(i) == after) {
                continue;
            }
            const bool expected = effective_write && i == static_cast<std::size_t>(ev.rd_addr);
            if (!expected) {
                return im.fail(ev, fmt::format("unexpected x{} write 0x{:016x} -> 0x{:016x}", i,
                                               xpr_before.at(i), after));
            }
        }
    }

    if (amo_rmw) {
        const std::uint64_t mask =
            (ev.mem_size >= 8U) ? 0xFFFF'FFFF'FFFF'FFFFULL : ((1ULL << (8U * ev.mem_size)) - 1ULL);
        const std::optional<std::uint64_t> after = im.read_memory(ev.mem_addr, ev.mem_size);
        if (!after.has_value() || (*after & mask) != (ev.mem_wdata & mask)) {
            return im.fail(ev, fmt::format("AMO memory effect at 0x{:08x}: rtl=0x{:016x} "
                                           "spike=0x{:016x}",
                                           ev.mem_addr, ev.mem_wdata & mask,
                                           after.value_or(0U) & mask));
        }
    }

    // --- privilege after commit ----------------------------------------
    if (st->prv != post.priv) {
        return im.fail(ev,
                       fmt::format("privilege after commit: rtl={} spike={}", post.priv, st->prv));
    }

    // --- CSR comparison ------------------------------------------------
    // `mip` is level-sensitive and can change while a multi-cycle RTL
    // instruction executes, so resynchronise it unless this instruction is an
    // explicit `mip`/`sip` write (whose WARL write semantics must be checked,
    // including Sstc read-only `STIP` when `menvcfg.STCE == 1`).
    const bool explicit_mip_write = commit_retired && csr.valid && csr.writes() &&
                                    (csr.addr == static_cast<std::uint32_t>(kCsrMip) ||
                                     csr.addr == static_cast<std::uint32_t>(kCsrSip));
    if (!explicit_mip_write) {
        im.set_mip(post.mip);
    } else {
        // On an explicit mip/sip write, external hardware lines (MSIP/MTIP/
        // MEIP) may still change asynchronously; update Sstc STIP from the
        // synced `ev.mtime >= stimecmp` (when STCE == 1) and sync only the
        // external read-only lines from `post.mip` while strictly checking
        // software-writable SSIP/SEIP and STIP (RO when STCE=1, RW when 0).
        st->time->sync();
        constexpr std::uint64_t kExternalRoIrqMask = 0x0888ULL;
        st->mip->backdoor_write_with_mask(kExternalRoIrqMask, post.mip & kExternalRoIrqMask);
    }

    struct CsrCheck {
        std::string name;
        std::uint64_t rtl;
        std::uint64_t spike;
    };
    std::vector<CsrCheck> checks{};
    const auto add = [&](std::string_view name, std::uint64_t rtl, std::uint64_t spike) {
        checks.push_back(CsrCheck{.name = std::string{name}, .rtl = rtl, .spike = spike});
    };
    add("mstatus", post.mstatus & kMstatusMask, im.get_csr(kCsrMstatus) & kMstatusMask);
    add("mtvec", post.mtvec, im.get_csr(kCsrMtvec));
    add("mepc", post.mepc, im.get_csr(kCsrMepc));
    add("mcause", post.mcause, im.get_csr(kCsrMcause));
    add("mtval", post.mtval, im.get_csr(kCsrMtval));
    add("mie", post.mie & kInterruptMask, im.get_csr(kCsrMie) & kInterruptMask);
    add("mip", post.mip & kInterruptMask, im.get_csr(kCsrMip) & kInterruptMask);
    add("medeleg", post.medeleg & kMedelegMask, im.get_csr(kCsrMedeleg) & kMedelegMask);
    add("mideleg", post.mideleg & kMidelegMask, im.get_csr(kCsrMideleg) & kMidelegMask);
    add("mcounteren", post.mcounteren & kCounterenMask,
        im.get_csr(kCsrMcounteren) & kCounterenMask);
    add("mcountinhibit", post.mcountinhibit & kCountinhibitMask,
        im.get_csr(kCsrMcountinhibit) & kCountinhibitMask);
    add("menvcfg", post.menvcfg & kMenvcfgMask, im.get_csr(kCsrMenvcfg) & kMenvcfgMask);
    add("senvcfg", post.senvcfg & kSenvcfgMask, im.get_csr(kCsrSenvcfg) & kSenvcfgMask);
    add("sstatus", kSstatusUxl | (post.mstatus & kSstatusMask),
        im.get_csr(kCsrSstatus) & (kSstatusUxl | kSstatusMask));
    add("stvec", post.stvec, im.get_csr(kCsrStvec));
    add("sscratch", post.sscratch, im.get_csr(kCsrSscratch));
    add("sepc", post.sepc, im.get_csr(kCsrSepc));
    add("scause", post.scause, im.get_csr(kCsrScause));
    add("stval", post.stval, im.get_csr(kCsrStval));
    add("stimecmp", post.stimecmp, im.get_csr(kCsrStimecmp));
    add("satp", post.satp, im.get_csr(kCsrSatp));
    add("pmpcfg0", post.pmpcfg0, im.get_csr(kCsrPmpcfg0));
    for (std::size_t i = 0U; i < post.pmpaddr.size(); ++i) {
        add(fmt::format("pmpaddr{}", i), post.pmpaddr.at(i) & kPmpAddrMask,
            im.get_csr(kCsrPmpaddr0 + static_cast<int>(i)) & kPmpAddrMask);
    }
    std::string csr_diffs;
    for (const CsrCheck& check : checks) {
        if (check.rtl != check.spike) {
            csr_diffs += fmt::format("\n  {}: rtl=0x{:016x} spike=0x{:016x}", check.name, check.rtl,
                                     check.spike);
        }
    }
    if (!csr_diffs.empty()) {
        return im.fail(ev, "CSR state:" + csr_diffs);
    }

    // --- MMIO side-channel accounting ---------------------------------
    if (im.memory.read_override_pending()) {
        return im.fail(
            ev, fmt::format("MMIO read at 0x{:08x} was not performed by Spike", ev.mem_addr));
    }
    if (im.memory.amo_fault_pending()) {
        return im.fail(
            ev, fmt::format("MMIO AMO fault at 0x{:08x} was not produced by Spike", ev.tval));
    }
    if (ev.mem_valid && !ev.mem_write && in_mmio(ev.mem_addr)) {
        ++im.mmio_reads;
    }

    // `mip` for the next instruction is the RTL value sampled after this
    // commit edge (the exact value the RTL uses at the next instruction
    // boundary).
    im.mip_next = post.mip;
    return std::nullopt;
}

std::optional<std::string> SpikeCosim::on_core_edge(const CosimPeripheralPreEdge& pre,
                                                    const CosimPeripheralPostEdge& post) {
    Impl& im = *impl_;
    if (im.failed) {
        return std::nullopt;
    }

    // ------------------------------------------------------------------
    // HDMI CSR/PLL/Font/FB shadow: validate pre-edge bus/read data, advance
    // the independent model across this edge, then compare post-edge state/IRQ.
    // ------------------------------------------------------------------
    HdmiShadow& hdmi = im.hdmi_shadow;
    const bool hdmi_any_rst_pre = pre.base_reset || pre.hdmi_soft_rst;

    const bool ctrl_bus_active = !pre.bus_gated;
    if (ctrl_bus_active && pre.hdmi_ctrl_waitrequest != hdmi_any_rst_pre) {
        return im.fail_cycle(pre, fmt::format("HDMI CTRL waitrequest: rtl={} expected={}",
                                              pre.hdmi_ctrl_waitrequest, hdmi_any_rst_pre));
    }
    const bool ctrl_read_valid =
        ctrl_bus_active && !hdmi_any_rst_pre && pre.hdmi_ctrl_read && !pre.hdmi_ctrl_waitrequest;
    const bool ctrl_write_valid =
        ctrl_bus_active && !hdmi_any_rst_pre && pre.hdmi_ctrl_write && !pre.hdmi_ctrl_waitrequest;
    const std::uint64_t expected_ctrl_read =
        hdmi.read_value(pre.hdmi_ctrl_address, pre.hdmi_inputs);
    if (ctrl_bus_active) {
        if (pre.hdmi_ctrl_readdatavalid != ctrl_read_valid) {
            return im.fail_cycle(pre, fmt::format("HDMI CTRL readdatavalid: rtl={} expected={}",
                                                  pre.hdmi_ctrl_readdatavalid, ctrl_read_valid));
        }
        // `ingrid_hdmi_ctrl` drives `s_readdata = read_value` un-gated by
        // `s_read` so `bus_gated`/`s_read` stay off the 80 MHz readback cone.
        if (pre.hdmi_ctrl_readdata != expected_ctrl_read) {
            return im.fail_cycle(
                pre, fmt::format("HDMI CTRL readdata @0x{:03x}: rtl=0x{:016x} shadow=0x{:016x}",
                                 static_cast<unsigned>(pre.hdmi_ctrl_address),
                                 pre.hdmi_ctrl_readdata, expected_ctrl_read));
        }
    }
    const std::uint64_t hdmi_ctrl_word_base =
        kHdmiCtrlBase + (static_cast<std::uint64_t>(pre.hdmi_ctrl_address) & 0x1F8ULL);
    if (ctrl_read_valid) {
        im.pending_reads.push_back(Impl::PendingMmioRead{
            .window = MmioWindow::HdmiCtrl,
            .word_base = hdmi_ctrl_word_base,
            .be = pre.hdmi_ctrl_byteenable,
            .raw_word = expected_ctrl_read,
        });
    }
    if (ctrl_write_valid) {
        im.pending_writes.push_back(Impl::PendingMmioWrite{
            .window = MmioWindow::HdmiCtrl,
            .word_base = hdmi_ctrl_word_base,
            .be = pre.hdmi_ctrl_byteenable,
            .wdata = pre.hdmi_ctrl_writedata,
        });
    }

    // Behavioral `altera_pll_reconfig` (`0x20600..0x206FF`, resets only on `base_reset`).
    if (ctrl_bus_active && pre.hdmi_pll_waitrequest != pre.base_reset) {
        return im.fail_cycle(pre, fmt::format("HDMI PLL waitrequest: rtl={} expected={}",
                                              pre.hdmi_pll_waitrequest, pre.base_reset));
    }
    const bool pll_read_valid =
        ctrl_bus_active && !pre.base_reset && pre.hdmi_pll_read && !pre.hdmi_pll_waitrequest;
    const bool pll_write_valid =
        ctrl_bus_active && !pre.base_reset && pre.hdmi_pll_write && !pre.hdmi_pll_waitrequest;
    const std::uint64_t expected_pll_read =
        hdmi.pll_read_value(pre.hdmi_pll_address, pre.hdmi_pll_byteenable);
    if (ctrl_bus_active) {
        if (pre.hdmi_pll_readdatavalid != pll_read_valid) {
            return im.fail_cycle(pre, fmt::format("HDMI PLL readdatavalid: rtl={} expected={}",
                                                  pre.hdmi_pll_readdatavalid, pll_read_valid));
        }
        if (pre.hdmi_pll_readdata != expected_pll_read) {
            return im.fail_cycle(
                pre, fmt::format("HDMI PLL readdata @0x{:02x}: rtl=0x{:016x} shadow=0x{:016x}",
                                 static_cast<unsigned>(pre.hdmi_pll_address), pre.hdmi_pll_readdata,
                                 expected_pll_read));
        }
    }
    const std::uint64_t hdmi_pll_word_base =
        kHdmiPllBase + (static_cast<std::uint64_t>(pre.hdmi_pll_address) & 0xF8ULL);
    if (pll_read_valid) {
        im.pending_reads.push_back(Impl::PendingMmioRead{
            .window = MmioWindow::HdmiPll,
            .word_base = hdmi_pll_word_base,
            .be = pre.hdmi_pll_byteenable,
            .raw_word = expected_pll_read,
        });
    }
    if (pll_write_valid) {
        im.pending_writes.push_back(Impl::PendingMmioWrite{
            .window = MmioWindow::HdmiPll,
            .word_base = hdmi_pll_word_base,
            .be = pre.hdmi_pll_byteenable,
            .wdata = pre.hdmi_pll_writedata,
        });
    }

    // 4 KiB Video Font RAM (`0x24000..0x24FFF`, latency-1 read-before-write).
    if (pre.hdmi_font_waitrequest != hdmi_any_rst_pre) {
        return im.fail_cycle(pre, fmt::format("HDMI FONT waitrequest: rtl={} expected={}",
                                              pre.hdmi_font_waitrequest, hdmi_any_rst_pre));
    }
    const std::uint64_t expected_font_response = hdmi.font_rd_valid ? hdmi.font_q_a : 0U;
    if (pre.hdmi_font_readdatavalid != hdmi.font_rd_valid) {
        return im.fail_cycle(pre, fmt::format("HDMI FONT readdatavalid: rtl={} expected={}",
                                              pre.hdmi_font_readdatavalid, hdmi.font_rd_valid));
    }
    if (pre.hdmi_font_readdata != expected_font_response) {
        return im.fail_cycle(
            pre, fmt::format("HDMI FONT readdata @0x{:03x}: rtl=0x{:016x} shadow=0x{:016x}",
                             static_cast<unsigned>(pre.hdmi_font_address), pre.hdmi_font_readdata,
                             expected_font_response));
    }
    const auto font_word = static_cast<std::uint16_t>(
        (static_cast<std::uint32_t>(pre.hdmi_font_address) >> 3U) & 0x01FFU);
    const std::uint64_t font_q_next = hdmi.font_mem.at(font_word);
    const bool font_rd_acc = !hdmi_any_rst_pre && pre.hdmi_font_read && !pre.hdmi_font_write;
    const bool font_wr_en = !hdmi_any_rst_pre && pre.hdmi_font_write && !pre.hdmi_font_read &&
                            (pre.hdmi_font_byteenable != 0U);
    const std::uint64_t hdmi_font_word_base =
        kHdmiFontBase + (static_cast<std::uint64_t>(pre.hdmi_font_address) & 0x0FF8ULL);
    if (!pre.bus_gated && font_rd_acc) {
        im.pending_reads.push_back(Impl::PendingMmioRead{
            .window = MmioWindow::HdmiFont,
            .word_base = hdmi_font_word_base,
            .be = pre.hdmi_font_byteenable,
            .raw_word = font_q_next,
        });
    }
    if (!pre.bus_gated && font_wr_en) {
        im.pending_writes.push_back(Impl::PendingMmioWrite{
            .window = MmioWindow::HdmiFont,
            .word_base = hdmi_font_word_base,
            .be = pre.hdmi_font_byteenable,
            .wdata = pre.hdmi_font_writedata,
        });
    }

    if (pre.hdmi_fb_waitrequest != hdmi_any_rst_pre) {
        return im.fail_cycle(pre, fmt::format("HDMI FB waitrequest: rtl={} expected={}",
                                              pre.hdmi_fb_waitrequest, hdmi_any_rst_pre));
    }
    const std::uint64_t expected_fb_response = hdmi.fb_rd_valid ? hdmi.fb_q_a : 0U;
    if (pre.hdmi_fb_readdatavalid != hdmi.fb_rd_valid) {
        return im.fail_cycle(pre, fmt::format("HDMI FB readdatavalid: rtl={} expected={}",
                                              pre.hdmi_fb_readdatavalid, hdmi.fb_rd_valid));
    }
    if (pre.hdmi_fb_readdata != expected_fb_response) {
        return im.fail_cycle(
            pre, fmt::format("HDMI FB readdata @0x{:04x}: rtl=0x{:016x} shadow=0x{:016x}",
                             static_cast<unsigned>(pre.hdmi_fb_address), pre.hdmi_fb_readdata,
                             expected_fb_response));
    }
    const auto fb_word = static_cast<std::uint16_t>(
        (static_cast<std::uint32_t>(pre.hdmi_fb_address) >> 3U) & 0x0FFFU);
    const std::uint64_t fb_q_next = hdmi.cell_mem.at(fb_word);
    const bool fb_read_valid =
        !pre.bus_gated && !hdmi_any_rst_pre && pre.hdmi_fb_read && !pre.hdmi_fb_write;
    const bool fb_write_valid = !pre.bus_gated && !hdmi_any_rst_pre && pre.hdmi_fb_write &&
                                !pre.hdmi_fb_read && (pre.hdmi_fb_byteenable != 0U);
    const std::uint64_t hdmi_fb_word_base =
        kHdmiFbBase + (static_cast<std::uint64_t>(pre.hdmi_fb_address) & 0x7FF8ULL);
    if (fb_read_valid) {
        im.pending_reads.push_back(Impl::PendingMmioRead{
            .window = MmioWindow::HdmiFb,
            .word_base = hdmi_fb_word_base,
            .be = pre.hdmi_fb_byteenable,
            .raw_word = fb_q_next,
        });
    }
    if (fb_write_valid) {
        im.pending_writes.push_back(Impl::PendingMmioWrite{
            .window = MmioWindow::HdmiFb,
            .word_base = hdmi_fb_word_base,
            .be = pre.hdmi_fb_byteenable,
            .wdata = pre.hdmi_fb_writedata,
        });
    }

    if (pre.base_reset) {
        hdmi.hard_reset();
    } else {
        const std::uint8_t old_ctrl = hdmi.ctrl;
        const std::uint8_t old_scroll = hdmi.scroll_row;
        const std::uint16_t old_cursor_pos = hdmi.cursor_pos;
        const std::uint32_t old_cursor_shape = hdmi.cursor_shape;
        const std::uint32_t old_border = hdmi.border_rgb;
        const std::array<std::uint32_t, 16> old_palette = hdmi.palette;
        const std::uint64_t old_timing_h = hdmi.mode_timing_h;
        const std::uint64_t old_timing_v = hdmi.mode_timing_v;
        const std::uint32_t old_mode_cfg = hdmi.mode_config;
        const std::uint64_t old_frame = hdmi.frame_count;
        const std::uint8_t old_irq_enable = hdmi.irq_enable;
        const std::uint8_t old_irq_pending = hdmi.irq_pending;
        const bool old_cfg_req = hdmi.cfg_req_tog;
        const bool old_rearm = hdmi.rearm_commit;
        const bool old_prev_in_flight = hdmi.prev_in_flight;
        const bool old_i2c_cfg_req = hdmi.i2c_cfg_req_tog;
        const bool old_i2c_cfg_rearm = hdmi.i2c_cfg_rearm;
        const bool old_i2c_reinit_rearm = hdmi.i2c_reinit_rearm;
        const bool old_prev_hpd = hdmi.prev_hpd;
        const std::uint8_t old_snap_ctrl = hdmi.snap_ctrl;
        const std::uint8_t old_snap_scroll = hdmi.snap_scroll;
        const std::uint16_t old_snap_cpos = hdmi.snap_cpos;
        const std::uint32_t old_snap_cshp = hdmi.snap_cshp;
        const std::uint32_t old_snap_border = hdmi.snap_border;
        const std::array<std::uint32_t, 16> old_snap_palette = hdmi.snap_palette;
        const std::uint64_t old_snap_timing_h = hdmi.snap_timing_h;
        const std::uint64_t old_snap_timing_v = hdmi.snap_timing_v;
        const std::uint16_t old_snap_mode_cfg = hdmi.snap_mode_cfg;

        const std::uint32_t addr_w =
            (static_cast<std::uint32_t>(pre.hdmi_ctrl_address) >> 3U) & 0x3FU;
        const std::uint32_t pal_idx = addr_w & 0x0FU;
        const bool lane0_en = (pre.hdmi_ctrl_byteenable & 0x01U) != 0U;
        const bool any_be = pre.hdmi_ctrl_byteenable != 0U;
        const bool is_ctrl = addr_w == 3U;
        const bool is_scroll = addr_w == 4U;
        const bool is_cursor_pos = addr_w == 5U;
        const bool is_cursor_shp = addr_w == 6U;
        const bool is_border = addr_w == 7U;
        const bool is_commit = addr_w == 8U;
        const bool is_irq_enable = addr_w == 11U;
        const bool is_irq_clear = addr_w == 13U;
        const bool is_palette = (addr_w & 0x30U) == 0x10U;
        const bool is_mode_timing_h = addr_w == 32U;
        const bool is_mode_timing_v = addr_w == 33U;
        const bool is_mode_config = addr_w == 34U;
        const bool is_mode_preset = addr_w == 35U;

        const auto preset_req_idx = static_cast<std::uint8_t>(pre.hdmi_ctrl_writedata & 0x07ULL);
        const bool preset_write_valid =
            ctrl_write_valid && is_mode_preset && lane0_en && (preset_req_idx <= 4U);
        const HdmiModePreset preset_vals = hdmi_mode_preset_values(preset_req_idx);
        const bool manual_timing_write =
            ctrl_write_valid && any_be && (is_mode_timing_h || is_mode_timing_v);
        const bool manual_config_write = ctrl_write_valid && any_be && is_mode_config;

        const std::uint8_t next_ctrl =
            (ctrl_write_valid && is_ctrl && lane0_en)
                ? static_cast<std::uint8_t>(pre.hdmi_ctrl_writedata & 0x3FULL)
                : old_ctrl;
        const std::uint8_t next_scroll =
            (ctrl_write_valid && is_scroll && lane0_en)
                ? static_cast<std::uint8_t>(pre.hdmi_ctrl_writedata & 0x3FULL)
                : old_scroll;
        const std::uint16_t next_cursor_pos =
            (ctrl_write_valid && is_cursor_pos && any_be)
                ? static_cast<std::uint16_t>(merge_byteenable(old_cursor_pos,
                                                              pre.hdmi_ctrl_writedata,
                                                              pre.hdmi_ctrl_byteenable) &
                                             0xFFFFULL)
                : old_cursor_pos;
        const std::uint32_t next_cursor_shape =
            (ctrl_write_valid && is_cursor_shp && any_be)
                ? static_cast<std::uint32_t>(merge_byteenable(old_cursor_shape,
                                                              pre.hdmi_ctrl_writedata,
                                                              pre.hdmi_ctrl_byteenable) &
                                             0x30F0FULL)
                : old_cursor_shape;
        const std::uint32_t next_border =
            (ctrl_write_valid && is_border && any_be)
                ? static_cast<std::uint32_t>(merge_byteenable(old_border, pre.hdmi_ctrl_writedata,
                                                              pre.hdmi_ctrl_byteenable) &
                                             0xFFFFFFULL)
                : old_border;
        std::array<std::uint32_t, 16> next_palette = old_palette;
        if (ctrl_write_valid && is_palette && any_be) {
            const std::uint64_t merged =
                merge_byteenable(old_palette.at(pal_idx), pre.hdmi_ctrl_writedata,
                                 pre.hdmi_ctrl_byteenable) &
                0xFFFFFFULL;
            next_palette.at(pal_idx) = static_cast<std::uint32_t>(merged);
        }
        std::uint64_t next_timing_h = old_timing_h;
        if (preset_write_valid) {
            next_timing_h = preset_vals.timing_h;
        } else if (ctrl_write_valid && is_mode_timing_h && any_be) {
            next_timing_h =
                merge_byteenable(old_timing_h, pre.hdmi_ctrl_writedata, pre.hdmi_ctrl_byteenable) &
                0x0FFF'0FFF'0FFF'0FFFULL;
        }
        std::uint64_t next_timing_v = old_timing_v;
        if (preset_write_valid) {
            next_timing_v = preset_vals.timing_v;
        } else if (ctrl_write_valid && is_mode_timing_v && any_be) {
            next_timing_v =
                merge_byteenable(old_timing_v, pre.hdmi_ctrl_writedata, pre.hdmi_ctrl_byteenable) &
                0x07FF'07FF'07FF'07FFULL;
        }
        std::uint32_t next_mode_cfg = old_mode_cfg;
        if (preset_write_valid) {
            next_mode_cfg = preset_vals.mode_cfg;
        } else if (manual_config_write) {
            const std::uint64_t merged =
                merge_byteenable(old_mode_cfg, pre.hdmi_ctrl_writedata, pre.hdmi_ctrl_byteenable);
            next_mode_cfg = static_cast<std::uint32_t>((merged & 0x0000'7F07ULL) | 0x0007'0000ULL);
        } else if (manual_timing_write) {
            next_mode_cfg = (old_mode_cfg & 0x07F07U) | 0x70000U;
        }

        const bool auto_commit_en = (old_ctrl & 0x04U) != 0U;
        const bool explicit_commit =
            ctrl_write_valid && is_commit && lane0_en && ((pre.hdmi_ctrl_writedata & 1ULL) != 0ULL);
        const bool i2c_reinit_pulse =
            ctrl_write_valid && is_commit && lane0_en && ((pre.hdmi_ctrl_writedata & 2ULL) != 0ULL);
        const bool shadow_reg_written =
            ctrl_write_valid &&
            ((is_ctrl && lane0_en) || (is_scroll && lane0_en) || (is_cursor_pos && any_be) ||
             (is_cursor_shp && any_be) || (is_border && any_be) || (is_palette && any_be) ||
             (is_mode_timing_h && any_be) || (is_mode_timing_v && any_be) ||
             (is_mode_config && any_be) || preset_write_valid);
        const bool next_auto_commit_en = (ctrl_write_valid && is_ctrl && lane0_en)
                                             ? ((pre.hdmi_ctrl_writedata & 0x04ULL) != 0ULL)
                                             : auto_commit_en;
        const bool want_commit_now = explicit_commit || (shadow_reg_written && next_auto_commit_en);
        const bool pll_locked = pre.hdmi_inputs.pll_locked_sync;
        const bool commit_in_flight = pll_locked && (old_cfg_req != pre.hdmi_inputs.cfg_ack_sync);
        const bool commit_completed_now = old_prev_in_flight && !commit_in_flight && pll_locked;
        const bool launch_snapshot = pll_locked && !commit_in_flight && old_rearm;

        hdmi.ctrl = next_ctrl;
        hdmi.scroll_row = next_scroll;
        hdmi.cursor_pos = next_cursor_pos;
        hdmi.cursor_shape = next_cursor_shape;
        hdmi.border_rgb = next_border;
        hdmi.palette = next_palette;
        hdmi.mode_timing_h = next_timing_h;
        hdmi.mode_timing_v = next_timing_v;
        hdmi.mode_config = next_mode_cfg;
        hdmi.prev_in_flight = commit_in_flight;
        if (!pll_locked || want_commit_now) {
            hdmi.rearm_commit = true;
        } else if (launch_snapshot) {
            hdmi.rearm_commit = false;
        } else {
            hdmi.rearm_commit = old_rearm;
        }
        if (!pll_locked) {
            hdmi.cfg_req_tog = false;
        } else {
            hdmi.cfg_req_tog = launch_snapshot ? !old_cfg_req : old_cfg_req;
        }
        hdmi.snap_ctrl = launch_snapshot ? old_ctrl : old_snap_ctrl;
        hdmi.snap_scroll = launch_snapshot ? old_scroll : old_snap_scroll;
        hdmi.snap_cpos = launch_snapshot ? old_cursor_pos : old_snap_cpos;
        hdmi.snap_cshp = launch_snapshot ? old_cursor_shape : old_snap_cshp;
        hdmi.snap_border = launch_snapshot ? old_border : old_snap_border;
        hdmi.snap_palette = launch_snapshot ? old_palette : old_snap_palette;
        hdmi.snap_timing_h = launch_snapshot ? old_timing_h : old_snap_timing_h;
        hdmi.snap_timing_v = launch_snapshot ? old_timing_v : old_snap_timing_v;
        hdmi.snap_mode_cfg = launch_snapshot ? static_cast<std::uint16_t>(old_mode_cfg & 0x7F07U)
                                             : old_snap_mode_cfg;

        // Frozen ADV7513 I2C mode CDC handshake (`src/hdmi_ctrl.spade`).
        const bool i2c_mode_written =
            (ctrl_write_valid && is_ctrl && lane0_en) || manual_config_write || preset_write_valid;
        const bool i2c_want_update = i2c_mode_written || i2c_reinit_pulse;
        const bool i2c_cfg_in_flight = old_i2c_cfg_req != pre.hdmi_inputs.i2c_cfg_ack_sync;
        const bool launch_i2c_snap =
            !i2c_cfg_in_flight && (old_i2c_cfg_rearm || old_i2c_reinit_rearm);

        if (i2c_want_update) {
            hdmi.i2c_cfg_rearm = true;
        } else if (launch_i2c_snap) {
            hdmi.i2c_cfg_rearm = false;
        } else {
            hdmi.i2c_cfg_rearm = old_i2c_cfg_rearm;
        }
        if (i2c_reinit_pulse) {
            hdmi.i2c_reinit_rearm = true;
        } else if (launch_i2c_snap) {
            hdmi.i2c_reinit_rearm = false;
        } else {
            hdmi.i2c_reinit_rearm = old_i2c_reinit_rearm;
        }
        hdmi.i2c_cfg_req_tog = launch_i2c_snap ? !old_i2c_cfg_req : old_i2c_cfg_req;
        if (launch_i2c_snap) {
            hdmi.i2c_snap_hdmi_mode = (old_ctrl & 0x20U) != 0U;
            hdmi.i2c_snap_hsync_neg = (old_mode_cfg & 0x00001U) != 0U;
            hdmi.i2c_snap_vsync_neg = (old_mode_cfg & 0x00002U) != 0U;
            hdmi.i2c_snap_aspect_16_9 = (old_mode_cfg & 0x00004U) != 0U;
            hdmi.i2c_snap_avi_vic = static_cast<std::uint8_t>((old_mode_cfg >> 8U) & 0x7FU);
            hdmi.i2c_snap_do_reinit = old_i2c_reinit_rearm;
        }

        hdmi.frame_count = pre.hdmi_inputs.vsync_pulse ? (old_frame + 1ULL) : old_frame;
        hdmi.prev_hpd = pre.hdmi_inputs.hpd_sync;
        if (hdmi_any_rst_pre) {
            hdmi.irq_enable = 0U;
            hdmi.irq_pending = 0U;
        } else {
            hdmi.irq_enable = (ctrl_write_valid && is_irq_enable && lane0_en)
                                  ? static_cast<std::uint8_t>(pre.hdmi_ctrl_writedata & 0x07ULL)
                                  : old_irq_enable;
            const std::uint8_t clear_mask =
                (ctrl_write_valid && is_irq_clear && lane0_en)
                    ? static_cast<std::uint8_t>(pre.hdmi_ctrl_writedata & 0x07ULL)
                    : 0U;
            std::uint8_t set_mask = 0U;
            if (pre.hdmi_inputs.vsync_pulse) {
                set_mask = static_cast<std::uint8_t>(set_mask | 0x01U);
            }
            if (commit_completed_now) {
                set_mask = static_cast<std::uint8_t>(set_mask | 0x02U);
            }
            if (pre.hdmi_inputs.hpd_sync != old_prev_hpd) {
                set_mask = static_cast<std::uint8_t>(set_mask | 0x04U);
            }
            hdmi.irq_pending =
                static_cast<std::uint8_t>((static_cast<std::uint32_t>(old_irq_pending) &
                                           (~static_cast<std::uint32_t>(clear_mask) & 0x07U)) |
                                          static_cast<std::uint32_t>(set_mask));
        }

        // Behavioral `altera_pll_reconfig` state update (`ingrid_fabric_sim_top.sv`).
        if (hdmi.pll_relock_cnt != 0U) {
            hdmi.pll_relock_cnt = static_cast<std::uint8_t>(hdmi.pll_relock_cnt - 1U);
        }
        if (pll_write_valid) {
            const bool hi_lane = ((pre.hdmi_pll_address & 0x04U) != 0U) ||
                                 (((pre.hdmi_pll_byteenable & 0xF0U) != 0U) &&
                                  ((pre.hdmi_pll_byteenable & 0x0FU) == 0U));
            const std::uint32_t reg_idx =
                ((static_cast<std::uint32_t>(pre.hdmi_pll_address) >> 3U) << 1U) |
                (hi_lane ? 1U : 0U);
            const auto wdata32 = static_cast<std::uint32_t>(
                hi_lane ? (pre.hdmi_pll_writedata >> 32U) : pre.hdmi_pll_writedata);
            switch (reg_idx) {
            case 0U:
                hdmi.pll_mode = (wdata32 & 1U) != 0U;
                break;
            case 2U:
                hdmi.pll_relock_cnt = 6U;
                break;
            case 3U:
                hdmi.pll_n = wdata32;
                break;
            case 4U:
                hdmi.pll_m = wdata32;
                break;
            case 5U:
                hdmi.pll_c = wdata32;
                break;
            case 7U:
                hdmi.pll_k = wdata32;
                break;
            case 8U:
                hdmi.pll_bw = wdata32 & 0x0FU;
                break;
            case 9U:
                hdmi.pll_cp = wdata32 & 0x07U;
                break;
            case 28U:
                hdmi.pll_vco = wdata32 & 1U;
                break;
            default:
                break;
            }
        }
    }

    if (font_wr_en) {
        std::uint64_t& word = hdmi.font_mem.at(font_word);
        for (std::uint32_t lane = 0U; lane < 8U; ++lane) {
            if (be_has_lane(pre.hdmi_font_byteenable, lane)) {
                const std::uint64_t mask = 0xFFULL << (8U * lane);
                word = (word & ~mask) |
                       (((pre.hdmi_font_writedata >> (8U * lane)) & 0xFFULL) << (8U * lane));
            }
        }
    }
    hdmi.font_q_a = font_q_next;
    hdmi.font_rd_valid = font_rd_acc;

    if (fb_write_valid) {
        std::uint64_t& word = hdmi.cell_mem.at(fb_word);
        for (std::uint32_t lane = 0U; lane < 8U; ++lane) {
            if (be_has_lane(pre.hdmi_fb_byteenable, lane)) {
                const std::uint64_t mask = 0xFFULL << (8U * lane);
                word = (word & ~mask) |
                       (((pre.hdmi_fb_writedata >> (8U * lane)) & 0xFFULL) << (8U * lane));
            }
        }
    }
    hdmi.fb_q_a = fb_q_next;
    hdmi.fb_rd_valid = fb_read_valid;

    // ------------------------------------------------------------------
    // PLIC shadow: validate pre-edge bus/read data, apply claim/complete
    // and register writes once at acceptance, then compare post state/IRQs.
    // ------------------------------------------------------------------
    PlicShadow& plic = im.plic_shadow;
    const bool plic_eff_rst_pre = pre.base_reset || pre.plic_soft_rst;
    bool plic_read_valid = false;
    bool plic_write_valid = false;
    if (!pre.bus_gated) {
        if (pre.plic_waitrequest != plic_eff_rst_pre) {
            return im.fail_cycle(pre, fmt::format("PLIC waitrequest: rtl={} expected={}",
                                                  pre.plic_waitrequest, plic_eff_rst_pre));
        }
        plic_read_valid = !plic_eff_rst_pre && pre.plic_read && !pre.plic_waitrequest;
        plic_write_valid = !plic_eff_rst_pre && pre.plic_write && !pre.plic_waitrequest;
        const std::uint64_t expected_plic_read =
            plic_read_value(plic, pre.plic_address, pre.plic_byteenable, pre.plic_irq_sources);
        const std::uint64_t expected_plic_readdata = plic_read_valid ? expected_plic_read : 0U;
        if (pre.plic_readdatavalid != plic_read_valid) {
            return im.fail_cycle(pre, fmt::format("PLIC readdatavalid: rtl={} expected={}",
                                                  pre.plic_readdatavalid, plic_read_valid));
        }
        if (pre.plic_readdata != expected_plic_readdata) {
            return im.fail_cycle(pre,
                                 fmt::format("PLIC readdata @0x{:06x} be=0x{:02x}: rtl=0x{:016x} "
                                             "shadow=0x{:016x}",
                                             pre.plic_address, pre.plic_byteenable,
                                             pre.plic_readdata, expected_plic_readdata));
        }
        const std::uint64_t plic_word_base =
            kPlicBase + (static_cast<std::uint64_t>(pre.plic_address) & 0x003F'FFF8ULL);
        if (plic_read_valid) {
            im.pending_reads.push_back(Impl::PendingMmioRead{
                .window = MmioWindow::Plic,
                .word_base = plic_word_base,
                .be = pre.plic_byteenable,
                .raw_word = expected_plic_read,
            });
        }
        if (plic_write_valid) {
            im.pending_writes.push_back(Impl::PendingMmioWrite{
                .window = MmioWindow::Plic,
                .word_base = plic_word_base,
                .be = pre.plic_byteenable,
                .wdata = pre.plic_writedata,
            });
        }
    }

    const PlicShadow old_plic = plic;
    if (pre.base_reset || pre.plic_soft_rst) {
        plic.reset();
    } else {
        const std::uint32_t word_addr = pre.plic_address & 0x003F'FFF8U;
        const bool lo_b0 = (pre.plic_byteenable & 0x01U) != 0U;
        const bool hi_b0 = (pre.plic_byteenable & 0x10U) != 0U;
        const bool hi_en = (pre.plic_byteenable & 0xF0U) != 0U;
        const auto lo_wdata = static_cast<std::uint32_t>(pre.plic_writedata);
        const auto hi_wdata = static_cast<std::uint32_t>(pre.plic_writedata >> 32U);
        const auto hi_be = static_cast<std::uint8_t>(
            (static_cast<std::uint32_t>(pre.plic_byteenable) >> 4U) & 0x0FU);
        const bool is_prio_0_1 = word_addr == 0x000000U;
        const bool is_prio_2_3 = word_addr == 0x000008U;
        const bool is_prio_4_5 = word_addr == 0x000010U;
        const bool is_enable_m = word_addr == 0x002000U;
        const bool is_enable_s = word_addr == 0x002080U;
        const bool is_ctx_m = word_addr == 0x200000U;
        const bool is_ctx_s = word_addr == 0x201000U;

        if (plic_write_valid && is_prio_0_1 && hi_b0) {
            plic.prio.at(0U) = static_cast<std::uint8_t>(hi_wdata & 0x07U);
        }
        if (plic_write_valid && is_prio_2_3 && lo_b0) {
            plic.prio.at(1U) = static_cast<std::uint8_t>(lo_wdata & 0x07U);
        }
        if (plic_write_valid && is_prio_2_3 && hi_b0) {
            plic.prio.at(2U) = static_cast<std::uint8_t>(hi_wdata & 0x07U);
        }
        if (plic_write_valid && is_prio_4_5 && lo_b0) {
            plic.prio.at(3U) = static_cast<std::uint8_t>(lo_wdata & 0x07U);
        }
        if (plic_write_valid && is_enable_m && lo_b0) {
            plic.enable_m = static_cast<std::uint8_t>((lo_wdata >> 1U) & 0x0FU);
        }
        if (plic_write_valid && is_enable_s && lo_b0) {
            plic.enable_s = static_cast<std::uint8_t>((lo_wdata >> 1U) & 0x0FU);
        }
        if (plic_write_valid && is_ctx_m && lo_b0) {
            plic.thresh_m = static_cast<std::uint8_t>(lo_wdata & 0x07U);
        }
        if (plic_write_valid && is_ctx_s && lo_b0) {
            plic.thresh_s = static_cast<std::uint8_t>(lo_wdata & 0x07U);
        }

        const std::uint8_t pending_pre = plic_pending(old_plic, pre.plic_irq_sources);
        const std::uint8_t best_m_pre =
            plic_select_best(old_plic, pending_pre, old_plic.enable_m, old_plic.thresh_m);
        const std::uint8_t best_s_pre =
            plic_select_best(old_plic, pending_pre, old_plic.enable_s, old_plic.thresh_s);
        const auto claim_set = static_cast<std::uint8_t>(
            ((plic_read_valid && is_ctx_m && hi_en) ? plic_source_bit(best_m_pre) : 0U) |
            ((plic_read_valid && is_ctx_s && hi_en) ? plic_source_bit(best_s_pre) : 0U));
        const std::uint32_t comp_id = plic_mask_u32_by_be(hi_wdata, hi_be);
        const std::uint8_t comp_bit = plic_source_bit_from_u32(comp_id);
        const auto complete_clr = static_cast<std::uint8_t>(
            ((plic_write_valid && is_ctx_m && hi_b0) ? (comp_bit & old_plic.enable_m) : 0U) |
            ((plic_write_valid && is_ctx_s && hi_b0) ? (comp_bit & old_plic.enable_s) : 0U));
        plic.claimed = static_cast<std::uint8_t>(
            (static_cast<std::uint32_t>(old_plic.claimed) | static_cast<std::uint32_t>(claim_set)) &
            (~static_cast<std::uint32_t>(complete_clr) & 0x0FU));
    }

    // ------------------------------------------------------------------
    // Strict post-edge HDMI/PLIC state and IRQ comparison.
    // ------------------------------------------------------------------
    std::string diffs;
    const auto note = [&](std::string_view name, std::uint64_t rtl, std::uint64_t expected) {
        if (rtl != expected) {
            diffs += fmt::format("\n  {}: rtl=0x{:x} shadow=0x{:x}", name, rtl, expected);
        }
    };
    const auto note_bool = [&](std::string_view name, bool rtl, bool expected) {
        note(name, rtl ? 1ULL : 0ULL, expected ? 1ULL : 0ULL);
    };
    const CosimHdmiState hdmi_expected = hdmi.state();
    const CosimHdmiState& hdmi_rtl = post.hdmi_state;
    note("hdmi.ctrl", hdmi_rtl.ctrl, hdmi_expected.ctrl);
    note("hdmi.scroll_row", hdmi_rtl.scroll_row, hdmi_expected.scroll_row);
    note("hdmi.cursor_pos", hdmi_rtl.cursor_pos, hdmi_expected.cursor_pos);
    note("hdmi.cursor_shape", hdmi_rtl.cursor_shape, hdmi_expected.cursor_shape);
    note("hdmi.border_rgb", hdmi_rtl.border_rgb, hdmi_expected.border_rgb);
    if (hdmi_rtl.palette != hdmi_expected.palette) {
        for (std::size_t i = 0U; i < hdmi_rtl.palette.size(); ++i) {
            if (hdmi_rtl.palette.at(i) != hdmi_expected.palette.at(i)) {
                note(fmt::format("hdmi.palette[{}]", i), hdmi_rtl.palette.at(i),
                     hdmi_expected.palette.at(i));
            }
        }
    }
    note("hdmi.mode_timing_h", hdmi_rtl.mode_timing_h, hdmi_expected.mode_timing_h);
    note("hdmi.mode_timing_v", hdmi_rtl.mode_timing_v, hdmi_expected.mode_timing_v);
    note("hdmi.mode_config", hdmi_rtl.mode_config, hdmi_expected.mode_config);
    note("hdmi.frame_count", hdmi_rtl.frame_count, hdmi_expected.frame_count);
    note("hdmi.irq_enable", hdmi_rtl.irq_enable, hdmi_expected.irq_enable);
    note("hdmi.irq_pending", hdmi_rtl.irq_pending, hdmi_expected.irq_pending);
    note_bool("hdmi.cfg_req_tog", hdmi_rtl.cfg_req_tog, hdmi_expected.cfg_req_tog);
    note_bool("hdmi.rearm_commit", hdmi_rtl.rearm_commit, hdmi_expected.rearm_commit);
    note_bool("hdmi.prev_in_flight", hdmi_rtl.prev_in_flight, hdmi_expected.prev_in_flight);
    note_bool("hdmi.i2c_cfg_req_tog", hdmi_rtl.i2c_cfg_req_tog, hdmi_expected.i2c_cfg_req_tog);
    note_bool("hdmi.i2c_cfg_rearm", hdmi_rtl.i2c_cfg_rearm, hdmi_expected.i2c_cfg_rearm);
    note_bool("hdmi.i2c_reinit_rearm", hdmi_rtl.i2c_reinit_rearm, hdmi_expected.i2c_reinit_rearm);
    note_bool("hdmi.i2c_snap_hdmi_mode", hdmi_rtl.i2c_snap_hdmi_mode,
              hdmi_expected.i2c_snap_hdmi_mode);
    note_bool("hdmi.i2c_snap_hsync_neg", hdmi_rtl.i2c_snap_hsync_neg,
              hdmi_expected.i2c_snap_hsync_neg);
    note_bool("hdmi.i2c_snap_vsync_neg", hdmi_rtl.i2c_snap_vsync_neg,
              hdmi_expected.i2c_snap_vsync_neg);
    note_bool("hdmi.i2c_snap_aspect_16_9", hdmi_rtl.i2c_snap_aspect_16_9,
              hdmi_expected.i2c_snap_aspect_16_9);
    note("hdmi.i2c_snap_avi_vic", hdmi_rtl.i2c_snap_avi_vic, hdmi_expected.i2c_snap_avi_vic);
    note_bool("hdmi.i2c_snap_do_reinit", hdmi_rtl.i2c_snap_do_reinit,
              hdmi_expected.i2c_snap_do_reinit);
    note_bool("hdmi.prev_hpd", hdmi_rtl.prev_hpd, hdmi_expected.prev_hpd);
    note("hdmi.snap_ctrl", hdmi_rtl.snap_ctrl, hdmi_expected.snap_ctrl);
    note("hdmi.snap_scroll", hdmi_rtl.snap_scroll, hdmi_expected.snap_scroll);
    note("hdmi.snap_cpos", hdmi_rtl.snap_cpos, hdmi_expected.snap_cpos);
    note("hdmi.snap_cshp", hdmi_rtl.snap_cshp, hdmi_expected.snap_cshp);
    note("hdmi.snap_border", hdmi_rtl.snap_border, hdmi_expected.snap_border);
    if (hdmi_rtl.snap_palette != hdmi_expected.snap_palette) {
        for (std::size_t i = 0U; i < hdmi_rtl.snap_palette.size(); ++i) {
            if (hdmi_rtl.snap_palette.at(i) != hdmi_expected.snap_palette.at(i)) {
                note(fmt::format("hdmi.snap_palette[{}]", i), hdmi_rtl.snap_palette.at(i),
                     hdmi_expected.snap_palette.at(i));
            }
        }
    }
    note("hdmi.snap_timing_h", hdmi_rtl.snap_timing_h, hdmi_expected.snap_timing_h);
    note("hdmi.snap_timing_v", hdmi_rtl.snap_timing_v, hdmi_expected.snap_timing_v);
    note("hdmi.snap_mode_cfg", hdmi_rtl.snap_mode_cfg, hdmi_expected.snap_mode_cfg);
    note("hdmi.fb_q_a", hdmi_rtl.fb_q_a, hdmi_expected.fb_q_a);
    note_bool("hdmi.fb_rd_valid", hdmi_rtl.fb_rd_valid, hdmi_expected.fb_rd_valid);
    note("hdmi.font_q_a", hdmi_rtl.font_q_a, hdmi_expected.font_q_a);
    note_bool("hdmi.font_rd_valid", hdmi_rtl.font_rd_valid, hdmi_expected.font_rd_valid);
    note_bool("hdmi.pll_mode", hdmi_rtl.pll_mode, hdmi_expected.pll_mode);
    note("hdmi.pll_n", hdmi_rtl.pll_n, hdmi_expected.pll_n);
    note("hdmi.pll_m", hdmi_rtl.pll_m, hdmi_expected.pll_m);
    note("hdmi.pll_c", hdmi_rtl.pll_c, hdmi_expected.pll_c);
    note("hdmi.pll_k", hdmi_rtl.pll_k, hdmi_expected.pll_k);
    note("hdmi.pll_bw", hdmi_rtl.pll_bw, hdmi_expected.pll_bw);
    note("hdmi.pll_cp", hdmi_rtl.pll_cp, hdmi_expected.pll_cp);
    note("hdmi.pll_vco", hdmi_rtl.pll_vco, hdmi_expected.pll_vco);
    note("hdmi.pll_relock_cnt", hdmi_rtl.pll_relock_cnt, hdmi_expected.pll_relock_cnt);
    const bool hdmi_any_rst_post = post.base_reset || post.hdmi_soft_rst;
    const bool expected_hdmi_irq =
        !hdmi_any_rst_post && ((hdmi.irq_enable & hdmi.irq_pending) != 0U);
    note_bool("hdmi_irq", post.hdmi_irq, expected_hdmi_irq);

    const CosimPlicState plic_expected = plic.state();
    const CosimPlicState& plic_rtl = post.plic_state;
    note("plic.prio1", plic_rtl.prio1, plic_expected.prio1);
    note("plic.prio2", plic_rtl.prio2, plic_expected.prio2);
    note("plic.prio3", plic_rtl.prio3, plic_expected.prio3);
    note("plic.prio4", plic_rtl.prio4, plic_expected.prio4);
    note("plic.enable_m", plic_rtl.enable_m, plic_expected.enable_m);
    note("plic.enable_s", plic_rtl.enable_s, plic_expected.enable_s);
    note("plic.thresh_m", plic_rtl.thresh_m, plic_expected.thresh_m);
    note("plic.thresh_s", plic_rtl.thresh_s, plic_expected.thresh_s);
    note("plic.claimed", plic_rtl.claimed, plic_expected.claimed);
    const bool plic_eff_rst_post = post.base_reset || post.plic_soft_rst;
    const std::uint8_t pending_post = plic_pending(plic, post.plic_irq_sources);
    const std::uint8_t best_m_post =
        plic_select_best(plic, pending_post, plic.enable_m, plic.thresh_m);
    const std::uint8_t best_s_post =
        plic_select_best(plic, pending_post, plic.enable_s, plic.thresh_s);
    const bool expected_irq_m = (best_m_post != 0U) && !plic_eff_rst_post;
    const bool expected_irq_s = (best_s_post != 0U) && !plic_eff_rst_post;
    note_bool("plic.irq_m_external", plic_rtl.irq_m_external, expected_irq_m);
    note_bool("plic.irq_s_external", plic_rtl.irq_s_external, expected_irq_s);

    if (!diffs.empty()) {
        return im.fail_cycle(pre, "peripheral shadow state mismatch:" + diffs);
    }
    return std::nullopt;
}

CosimStats SpikeCosim::stats() const noexcept {
    CosimStats out{};
    if (impl_ == nullptr) {
        return out;
    }
    out.committed_insns = impl_->committed_insns;
    out.traps = impl_->traps;
    out.interrupts = impl_->interrupts;
    out.mmio_reads = impl_->mmio_reads;
    out.mismatches = impl_->mismatches;
    out.active = impl_->initialized && !impl_->failed;
    return out;
}

bool SpikeCosim::failed() const noexcept { return impl_ != nullptr && impl_->failed; }

} // namespace ingrid_sim
