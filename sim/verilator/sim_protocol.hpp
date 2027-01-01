// Binary Unix-socket IPC protocol shared between the C++20 Verilator fabric
// harness (`sim/verilator/ingrid_fabric_sim.cpp`) and the Rust `ingrid-hps`
// `SimBackend` (`hps/ingrid-hps/src/sim/protocol.rs`).
//
// All multi-byte integers on the wire are little-endian.
// Request:  32-byte header + optional payload (`width_or_len` bytes for
//           Opcode::LoadBram, Opcode::UartPushRx, and Opcode::LoadDdr).
// Response: 24-byte header + optional payload (`data_len` bytes for
//           Opcode::UartTakeTx, Opcode::ReadDdr and Opcode::GetCosimStats).
#pragma once

#include <array>
#include <concepts>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>

namespace ingrid_sim {

inline constexpr std::uint32_t kProtocolMagic = 0x4953494DU; // "ISIM"
inline constexpr std::uint16_t kProtocolVersion = 1U;

inline constexpr std::size_t kRequestHeaderBytes = 32U;
inline constexpr std::size_t kResponseHeaderBytes = 24U;

using RequestBuffer = std::array<std::uint8_t, kRequestHeaderBytes>;
using ResponseBuffer = std::array<std::uint8_t, kResponseHeaderBytes>;

enum class Status : std::uint8_t {
    Ok = 0U,
    InvalidArg = 1U,
    OutOfBounds = 2U,
    IrqTimeout = 3U,
    IrqNotAvailable = 4U,
    InternalError = 5U,
};

enum class Space : std::uint8_t {
    Bram = 0U,
    Mbox = 1U,
    Bringup = 2U,
    Ddr = 3U,
    CacheCtrl = 4U,
};

enum class Opcode : std::uint8_t {
    Ping = 1U,
    Read = 2U,
    Write = 3U,
    StepNs = 4U,
    GetTimeNs = 5U,
    IrqOpen = 6U,
    IrqSetEnable = 7U,
    IrqWait = 8U,
    IrqInfo = 9U,
    SetIrqAvailable = 10U,
    Reset = 11U,
    LoadBram = 12U,
    UartTakeTx = 13U,
    UartPushRx = 14U,
    DbgReadReg = 15U,
    Shutdown = 16U,
    LoadDdr = 17U,
    ReadDdr = 18U,
    SetDdrConfig = 19U,
    GetDdrStats = 20U,
    // Backward-compatible additive query: Spike tandem lockstep counters.
    // Always succeeds (also on baselines built without INGRID_SIM_COSIM, where
    // `reserved` bit0 is clear and every counter is zero).
    GetCosimStats = 21U,
};

struct RequestHeader {
    std::uint32_t magic = 0U;
    std::uint16_t version = 0U;
    std::uint16_t opcode = 0U;
    std::uint32_t space = 0U;
    std::uint32_t width_or_len = 0U;
    std::uint64_t arg0 = 0U;
    std::uint64_t arg1 = 0U;
};

struct ResponseHeader {
    std::uint32_t magic = kProtocolMagic;
    Status status = Status::Ok;
    std::uint16_t reserved = 0U;
    std::uint32_t data_len = 0U;
    std::uint32_t extra = 0U;
    std::uint64_t value = 0U;
};

[[nodiscard]] constexpr std::uint16_t to_wire(Status status) noexcept {
    return static_cast<std::uint16_t>(status);
}

[[nodiscard]] constexpr std::optional<Space> parse_space(std::uint32_t raw) noexcept {
    switch (raw) {
    case static_cast<std::uint32_t>(Space::Bram):
        return Space::Bram;
    case static_cast<std::uint32_t>(Space::Mbox):
        return Space::Mbox;
    case static_cast<std::uint32_t>(Space::Bringup):
        return Space::Bringup;
    case static_cast<std::uint32_t>(Space::Ddr):
        return Space::Ddr;
    case static_cast<std::uint32_t>(Space::CacheCtrl):
        return Space::CacheCtrl;
    default:
        return std::nullopt;
    }
}

[[nodiscard]] constexpr std::optional<Opcode> parse_opcode(std::uint16_t raw) noexcept {
    switch (raw) {
    case static_cast<std::uint16_t>(Opcode::Ping):
        return Opcode::Ping;
    case static_cast<std::uint16_t>(Opcode::Read):
        return Opcode::Read;
    case static_cast<std::uint16_t>(Opcode::Write):
        return Opcode::Write;
    case static_cast<std::uint16_t>(Opcode::StepNs):
        return Opcode::StepNs;
    case static_cast<std::uint16_t>(Opcode::GetTimeNs):
        return Opcode::GetTimeNs;
    case static_cast<std::uint16_t>(Opcode::IrqOpen):
        return Opcode::IrqOpen;
    case static_cast<std::uint16_t>(Opcode::IrqSetEnable):
        return Opcode::IrqSetEnable;
    case static_cast<std::uint16_t>(Opcode::IrqWait):
        return Opcode::IrqWait;
    case static_cast<std::uint16_t>(Opcode::IrqInfo):
        return Opcode::IrqInfo;
    case static_cast<std::uint16_t>(Opcode::SetIrqAvailable):
        return Opcode::SetIrqAvailable;
    case static_cast<std::uint16_t>(Opcode::Reset):
        return Opcode::Reset;
    case static_cast<std::uint16_t>(Opcode::LoadBram):
        return Opcode::LoadBram;
    case static_cast<std::uint16_t>(Opcode::UartTakeTx):
        return Opcode::UartTakeTx;
    case static_cast<std::uint16_t>(Opcode::UartPushRx):
        return Opcode::UartPushRx;
    case static_cast<std::uint16_t>(Opcode::DbgReadReg):
        return Opcode::DbgReadReg;
    case static_cast<std::uint16_t>(Opcode::Shutdown):
        return Opcode::Shutdown;
    case static_cast<std::uint16_t>(Opcode::LoadDdr):
        return Opcode::LoadDdr;
    case static_cast<std::uint16_t>(Opcode::ReadDdr):
        return Opcode::ReadDdr;
    case static_cast<std::uint16_t>(Opcode::SetDdrConfig):
        return Opcode::SetDdrConfig;
    case static_cast<std::uint16_t>(Opcode::GetDdrStats):
        return Opcode::GetDdrStats;
    case static_cast<std::uint16_t>(Opcode::GetCosimStats):
        return Opcode::GetCosimStats;
    default:
        return std::nullopt;
    }
}

template <std::unsigned_integral T>
[[nodiscard]] constexpr T read_le(std::span<const std::uint8_t, sizeof(T)> bytes) noexcept {
    std::uint64_t acc = 0ULL;
    unsigned int shift = 0U;
    for (const std::uint8_t byte : bytes) {
        acc |= static_cast<std::uint64_t>(byte) << shift;
        shift += 8U;
    }
    return static_cast<T>(acc);
}

template <std::unsigned_integral T>
constexpr void write_le(std::span<std::uint8_t, sizeof(T)> dst, T value) noexcept {
    unsigned int shift = 0U;
    for (std::uint8_t& byte : dst) {
        byte = static_cast<std::uint8_t>((static_cast<std::uint64_t>(value) >> shift) & 0xFFU);
        shift += 8U;
    }
}

[[nodiscard]] constexpr std::uint16_t read_le16(std::span<const std::uint8_t, 2> bytes) noexcept {
    return read_le<std::uint16_t>(bytes);
}

[[nodiscard]] constexpr std::uint32_t read_le32(std::span<const std::uint8_t, 4> bytes) noexcept {
    return read_le<std::uint32_t>(bytes);
}

[[nodiscard]] constexpr std::uint64_t read_le64(std::span<const std::uint8_t, 8> bytes) noexcept {
    return read_le<std::uint64_t>(bytes);
}

constexpr void write_le16(std::span<std::uint8_t, 2> dst, std::uint16_t value) noexcept {
    write_le<std::uint16_t>(dst, value);
}

constexpr void write_le32(std::span<std::uint8_t, 4> dst, std::uint32_t value) noexcept {
    write_le<std::uint32_t>(dst, value);
}

constexpr void write_le64(std::span<std::uint8_t, 8> dst, std::uint64_t value) noexcept {
    write_le<std::uint64_t>(dst, value);
}

[[nodiscard]] constexpr RequestHeader
decode_request(std::span<const std::uint8_t, kRequestHeaderBytes> buf) noexcept {
    return RequestHeader{
        .magic = read_le32(buf.subspan<0, 4>()),
        .version = read_le16(buf.subspan<4, 2>()),
        .opcode = read_le16(buf.subspan<6, 2>()),
        .space = read_le32(buf.subspan<8, 4>()),
        .width_or_len = read_le32(buf.subspan<12, 4>()),
        .arg0 = read_le64(buf.subspan<16, 8>()),
        .arg1 = read_le64(buf.subspan<24, 8>()),
    };
}

[[nodiscard]] constexpr ResponseBuffer encode_response(const ResponseHeader& hdr) noexcept {
    ResponseBuffer buf{};
    const std::span<std::uint8_t, kResponseHeaderBytes> out{buf};
    write_le32(out.subspan<0, 4>(), hdr.magic);
    write_le16(out.subspan<4, 2>(), to_wire(hdr.status));
    write_le16(out.subspan<6, 2>(), hdr.reserved);
    write_le32(out.subspan<8, 4>(), hdr.data_len);
    write_le32(out.subspan<12, 4>(), hdr.extra);
    write_le64(out.subspan<16, 8>(), hdr.value);
    return buf;
}

[[nodiscard]] constexpr bool opcode_has_request_payload(Opcode opcode) noexcept {
    return opcode == Opcode::LoadBram || opcode == Opcode::UartPushRx || opcode == Opcode::LoadDdr;
}

} // namespace ingrid_sim
