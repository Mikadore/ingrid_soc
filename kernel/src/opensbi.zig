//! Standard RISC-V SBI v2.0 client interface (`a7 = EID`, `a6 = FID`).
//!
//! Calling convention (RISC-V SBI Specification v2.0):
//!   Inputs:  `a7` = Extension ID (EID), `a6` = Function ID (FID),
//!            `a0..a5` = arguments.
//!   Outputs: `a0` = `sbiret.error` (`i64`, `0` = success, negative = error),
//!            `a1` = `sbiret.value` (`i64` / `u64`).
//!
//! This module coexists with the legacy `sbi.zig` (resident BRAM M-monitor ABI)
//! so the kernel can transition cleanly onto OpenSBI `platform/generic` without
//! breaking existing M-monitor tests while the OpenSBI boot flow lands.

const builtin = @import("builtin");
const std = @import("std");

// ---------------------------------------------------------------------------
// Standard SBI Extension IDs (EID)
// ---------------------------------------------------------------------------

pub const eid_base: i64 = 0x10;
pub const eid_time: i64 = 0x54494D45; // "TIME"
pub const eid_ipi: i64 = 0x735049; // "sPI"
pub const eid_rfnc: i64 = 0x52464E43; // "RFNC"
pub const eid_hsm: i64 = 0x48534D; // "HSM"
pub const eid_srst: i64 = 0x53525354; // "SRST"
pub const eid_pmu: i64 = 0x504D55; // "PMU"
pub const eid_dbcn: i64 = 0x4442434E; // "DBCN"

// Base extension Function IDs (EID = 0x10).
pub const fid_base_get_spec_version: i64 = 0;
pub const fid_base_get_impl_id: i64 = 1;
pub const fid_base_get_impl_version: i64 = 2;
pub const fid_base_probe_extension: i64 = 3;
pub const fid_base_get_mvendorid: i64 = 4;
pub const fid_base_get_marchid: i64 = 5;
pub const fid_base_get_mimpid: i64 = 6;

// Timer extension Function IDs (EID = "TIME").
pub const fid_time_set_timer: i64 = 0;

// Debug Console extension Function IDs (EID = "DBCN").
pub const fid_dbcn_write: i64 = 0;
pub const fid_dbcn_read: i64 = 1;
pub const fid_dbcn_write_byte: i64 = 2;

// System Reset extension Function IDs (EID = "SRST").
pub const fid_srst_system_reset: i64 = 0;

// Known SBI implementation IDs (returned by `getImplId`).
pub const impl_id_opensbi: u64 = 1;

// ---------------------------------------------------------------------------
// Error Codes & Return Types
// ---------------------------------------------------------------------------

pub const SbiError = error{
    Failed,
    NotSupported,
    InvalidParam,
    Denied,
    InvalidAddress,
    AlreadyAvailable,
    AlreadyStarted,
    AlreadyStopped,
    NoShmem,
    InvalidState,
    BadRange,
    Timeout,
    Io,
    UnknownSbiError,
};

pub const RawRet = struct {
    err: i64,
    value: i64,

    pub fn toResult(self: RawRet) SbiError!u64 {
        return switch (self.err) {
            0 => @bitCast(self.value),
            -1 => error.Failed,
            -2 => error.NotSupported,
            -3 => error.InvalidParam,
            -4 => error.Denied,
            -5 => error.InvalidAddress,
            -6 => error.AlreadyAvailable,
            -7 => error.AlreadyStarted,
            -8 => error.AlreadyStopped,
            -9 => error.NoShmem,
            -10 => error.InvalidState,
            -11 => error.BadRange,
            -12 => error.Timeout,
            -13 => error.Io,
            else => error.UnknownSbiError,
        };
    }
};

pub const SpecVersion = struct {
    major: u7,
    minor: u24,

    pub fn decode(raw: u64) SpecVersion {
        return .{
            .major = @truncate((raw >> 24) & 0x7F),
            .minor = @truncate(raw & 0xFF_FFFF),
        };
    }
};

pub const ResetType = enum(u32) {
    shutdown = 0x0000_0000,
    cold_reboot = 0x0000_0001,
    warm_reboot = 0x0000_0002,
};

pub const ResetReason = enum(u32) {
    no_reason = 0x0000_0000,
    system_failure = 0x0000_0001,
};

// ---------------------------------------------------------------------------
// Low-level SBI `ecall` Primitive
// ---------------------------------------------------------------------------

pub inline fn ecall(
    eid: i64,
    fid: i64,
    arg0: u64,
    arg1: u64,
    arg2: u64,
) RawRet {
    if (builtin.cpu.arch != .riscv64) {
        return .{ .err = 0, .value = 0 };
    }
    var err_out: i64 = undefined;
    var val_out: i64 = undefined;
    asm volatile ("ecall"
        : [r0] "={x10}" (err_out),
          [r1] "={x11}" (val_out),
        : [a0] "{x10}" (arg0),
          [a1] "{x11}" (arg1),
          [a2] "{x12}" (arg2),
          [a6] "{x16}" (fid),
          [a7] "{x17}" (eid),
        : .{ .memory = true }
    );
    return .{ .err = err_out, .value = val_out };
}

// ---------------------------------------------------------------------------
// Base Extension (EID = 0x10)
// ---------------------------------------------------------------------------

pub fn getSpecVersion() SbiError!SpecVersion {
    const raw = try ecall(eid_base, fid_base_get_spec_version, 0, 0, 0).toResult();
    return SpecVersion.decode(raw);
}

pub fn getImplId() SbiError!u64 {
    return ecall(eid_base, fid_base_get_impl_id, 0, 0, 0).toResult();
}

pub fn getImplVersion() SbiError!u64 {
    return ecall(eid_base, fid_base_get_impl_version, 0, 0, 0).toResult();
}

pub fn probeExtension(eid: i64) bool {
    const val = ecall(eid_base, fid_base_probe_extension, @bitCast(eid), 0, 0).toResult() catch return false;
    return val != 0;
}

pub fn getMvendorId() SbiError!u64 {
    return ecall(eid_base, fid_base_get_mvendorid, 0, 0, 0).toResult();
}

pub fn getMarchId() SbiError!u64 {
    return ecall(eid_base, fid_base_get_marchid, 0, 0, 0).toResult();
}

pub fn getMimpId() SbiError!u64 {
    return ecall(eid_base, fid_base_get_mimpid, 0, 0, 0).toResult();
}

// ---------------------------------------------------------------------------
// Timer Extension (EID = "TIME")
// ---------------------------------------------------------------------------

pub fn setTimer(stime_value: u64) SbiError!void {
    _ = try ecall(eid_time, fid_time_set_timer, stime_value, 0, 0).toResult();
}

// ---------------------------------------------------------------------------
// Debug Console Extension (EID = "DBCN")
// ---------------------------------------------------------------------------

/// Write a single byte via SBI DBCN. Works identically before and after Sv39
/// paging is enabled because the byte is passed by value in `a0`.
pub fn dbcnWriteByte(byte: u8) SbiError!void {
    _ = try ecall(eid_dbcn, fid_dbcn_write_byte, byte, 0, 0).toResult();
}

/// Write a slice byte-by-byte via `dbcnWriteByte` (safe under Sv39 without
/// requiring physical-address translation of the buffer).
pub fn dbcnWriteBytes(bytes: []const u8) void {
    for (bytes) |b| {
        dbcnWriteByte(b) catch return;
    }
}

/// Bulk physical-buffer DBCN write (`base_phys` must be a valid physical address).
pub fn dbcnWritePhys(base_phys: u64, num_bytes: u64) SbiError!u64 {
    return ecall(eid_dbcn, fid_dbcn_write, num_bytes, base_phys, 0).toResult();
}

/// Bulk physical-buffer DBCN read (`base_phys` must be a valid physical address).
pub fn dbcnReadPhys(base_phys: u64, num_bytes: u64) SbiError!u64 {
    return ecall(eid_dbcn, fid_dbcn_read, num_bytes, base_phys, 0).toResult();
}

// ---------------------------------------------------------------------------
// System Reset Extension (EID = "SRST")
// ---------------------------------------------------------------------------

pub fn systemReset(reset_type: ResetType, reason: ResetReason) SbiError!void {
    _ = try ecall(
        eid_srst,
        fid_srst_system_reset,
        @intFromEnum(reset_type),
        @intFromEnum(reason),
        0,
    ).toResult();
}

// ---------------------------------------------------------------------------
// Host Unit Tests
// ---------------------------------------------------------------------------

test "opensbi standard EIDs match RISC-V SBI v2.0 ASCII encodings" {
    try std.testing.expectEqual(@as(i64, 0x10), eid_base);
    try std.testing.expectEqual(@as(i64, 0x54494D45), eid_time);
    try std.testing.expectEqual(@as(i64, 0x53525354), eid_srst);
    try std.testing.expectEqual(@as(i64, 0x4442434E), eid_dbcn);
}

test "opensbi RawRet decodes success and all standard negative error codes" {
    const ok = RawRet{ .err = 0, .value = 42 };
    try std.testing.expectEqual(@as(u64, 42), try ok.toResult());

    // Negative values on err == 0 preserve two's-complement bit pattern.
    const neg_val = RawRet{ .err = 0, .value = -1 };
    try std.testing.expectEqual(@as(u64, 0xFFFF_FFFF_FFFF_FFFF), try neg_val.toResult());

    try std.testing.expectError(error.Failed, (RawRet{ .err = -1, .value = 0 }).toResult());
    try std.testing.expectError(error.NotSupported, (RawRet{ .err = -2, .value = 0 }).toResult());
    try std.testing.expectError(error.InvalidParam, (RawRet{ .err = -3, .value = 0 }).toResult());
    try std.testing.expectError(error.Denied, (RawRet{ .err = -4, .value = 0 }).toResult());
    try std.testing.expectError(error.InvalidAddress, (RawRet{ .err = -5, .value = 0 }).toResult());
    try std.testing.expectError(error.BadRange, (RawRet{ .err = -11, .value = 0 }).toResult());
    try std.testing.expectError(error.Io, (RawRet{ .err = -13, .value = 0 }).toResult());
    try std.testing.expectError(error.UnknownSbiError, (RawRet{ .err = -99, .value = 0 }).toResult());
}

test "opensbi SpecVersion decodes SBI v2.0 and v0.3 encodings" {
    const v2_0 = SpecVersion.decode((2 << 24) | 0);
    try std.testing.expectEqual(@as(u7, 2), v2_0.major);
    try std.testing.expectEqual(@as(u24, 0), v2_0.minor);

    const v0_3 = SpecVersion.decode((0 << 24) | 3);
    try std.testing.expectEqual(@as(u7, 0), v0_3.major);
    try std.testing.expectEqual(@as(u24, 3), v0_3.minor);
}
