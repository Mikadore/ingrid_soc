//! Explicit volatile MMIO helpers for Ingrid's 64-bit byte-addressed Avalon-MM
//! core bus. All accesses must be naturally aligned to avoid core alignment traps.

pub inline fn read32(address: u64) u32 {
    return @as(*volatile u32, @ptrFromInt(address)).*;
}

pub inline fn write32(address: u64, value: u32) void {
    @as(*volatile u32, @ptrFromInt(address)).* = value;
}

pub inline fn read64(address: u64) u64 {
    return @as(*volatile u64, @ptrFromInt(address)).*;
}

pub inline fn write64(address: u64, value: u64) void {
    @as(*volatile u64, @ptrFromInt(address)).* = value;
}

pub inline fn read8(address: u64) u8 {
    return @as(*volatile u8, @ptrFromInt(address)).*;
}

pub inline fn write8(address: u64, value: u8) void {
    @as(*volatile u8, @ptrFromInt(address)).* = value;
}
