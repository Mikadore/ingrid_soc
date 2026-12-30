// Binary Unix-socket IPC protocol shared between the C++ Verilator fabric
// harness (`sim/verilator/ingrid_fabric_sim.cpp`) and the Rust `ingrid-hps`
// `SimBackend` (`hps/ingrid-hps/src/sim/protocol.rs`).
//
// All multi-byte integers on the wire are little-endian.
// Request:  32-byte header + optional payload (`width_or_len` bytes for
//           OP_LOAD_BRAM and OP_UART_PUSH_RX only).
// Response: 24-byte header + optional payload (`data_len` bytes for
//           OP_UART_TAKE_TX).
#pragma once

#include <cstddef>
#include <cstdint>

namespace ingrid_sim {

constexpr uint32_t kProtocolMagic   = 0x4953494Du;  // "ISIM"
constexpr uint16_t kProtocolVersion = 1u;

constexpr size_t kRequestHeaderBytes  = 32u;
constexpr size_t kResponseHeaderBytes = 24u;

enum Status : uint16_t {
    STATUS_OK                = 0u,
    STATUS_INVALID_ARG       = 1u,
    STATUS_OUT_OF_BOUNDS     = 2u,
    STATUS_IRQ_TIMEOUT       = 3u,
    STATUS_IRQ_NOT_AVAILABLE = 4u,
    STATUS_INTERNAL_ERROR    = 5u,
};

enum Space : uint32_t {
    SPACE_BRAM    = 0u,
    SPACE_MBOX    = 1u,
    SPACE_BRINGUP = 2u,
};

enum Opcode : uint16_t {
    OP_PING              = 1u,
    OP_READ              = 2u,
    OP_WRITE             = 3u,
    OP_STEP_NS           = 4u,
    OP_GET_TIME_NS       = 5u,
    OP_IRQ_OPEN          = 6u,
    OP_IRQ_SET_ENABLE    = 7u,
    OP_IRQ_WAIT          = 8u,
    OP_IRQ_INFO          = 9u,
    OP_SET_IRQ_AVAILABLE = 10u,
    OP_RESET             = 11u,
    OP_LOAD_BRAM         = 12u,
    OP_UART_TAKE_TX      = 13u,
    OP_UART_PUSH_RX      = 14u,
    OP_DBG_READ_REG      = 15u,
    OP_SHUTDOWN          = 16u,
};

struct RequestHeader {
    uint32_t magic        = 0u;
    uint16_t version      = 0u;
    uint16_t opcode       = 0u;
    uint32_t space        = 0u;
    uint32_t width_or_len = 0u;
    uint64_t arg0         = 0u;
    uint64_t arg1         = 0u;
};

struct ResponseHeader {
    uint32_t magic    = kProtocolMagic;
    uint16_t status   = STATUS_OK;
    uint16_t reserved = 0u;
    uint32_t data_len = 0u;
    uint32_t extra    = 0u;
    uint64_t value    = 0u;
};

inline uint16_t read_le16(const uint8_t* p) {
    return static_cast<uint16_t>(
        static_cast<uint16_t>(p[0]) |
        (static_cast<uint16_t>(p[1]) << 8u));
}

inline uint32_t read_le32(const uint8_t* p) {
    return static_cast<uint32_t>(p[0]) |
           (static_cast<uint32_t>(p[1]) << 8u) |
           (static_cast<uint32_t>(p[2]) << 16u) |
           (static_cast<uint32_t>(p[3]) << 24u);
}

inline uint64_t read_le64(const uint8_t* p) {
    return static_cast<uint64_t>(read_le32(p)) |
           (static_cast<uint64_t>(read_le32(p + 4u)) << 32u);
}

inline void write_le16(uint8_t* p, uint16_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFFu);
    p[1] = static_cast<uint8_t>((v >> 8u) & 0xFFu);
}

inline void write_le32(uint8_t* p, uint32_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFFu);
    p[1] = static_cast<uint8_t>((v >> 8u) & 0xFFu);
    p[2] = static_cast<uint8_t>((v >> 16u) & 0xFFu);
    p[3] = static_cast<uint8_t>((v >> 24u) & 0xFFu);
}

inline void write_le64(uint8_t* p, uint64_t v) {
    write_le32(p, static_cast<uint32_t>(v & 0xFFFFFFFFu));
    write_le32(p + 4u, static_cast<uint32_t>((v >> 32u) & 0xFFFFFFFFu));
}

inline RequestHeader decode_request(const uint8_t buf[kRequestHeaderBytes]) {
    RequestHeader h;
    h.magic        = read_le32(buf + 0u);
    h.version      = read_le16(buf + 4u);
    h.opcode       = read_le16(buf + 6u);
    h.space        = read_le32(buf + 8u);
    h.width_or_len = read_le32(buf + 12u);
    h.arg0         = read_le64(buf + 16u);
    h.arg1         = read_le64(buf + 24u);
    return h;
}

inline void encode_response(const ResponseHeader& h, uint8_t buf[kResponseHeaderBytes]) {
    write_le32(buf + 0u, h.magic);
    write_le16(buf + 4u, h.status);
    write_le16(buf + 6u, h.reserved);
    write_le32(buf + 8u, h.data_len);
    write_le32(buf + 12u, h.extra);
    write_le64(buf + 16u, h.value);
}

inline bool opcode_has_request_payload(uint16_t opcode) {
    return opcode == OP_LOAD_BRAM || opcode == OP_UART_PUSH_RX;
}

}  // namespace ingrid_sim
