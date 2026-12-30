// sw/zig/mmio.zig -- explicit volatile MMIO access for core byte addresses.
//
// The core's Avalon-MM core view is byte-addressed and aligned on 8-byte
// boundaries. Loads/stores are naturally aligned: the compiler emits ld/sd for
// u64, ld/sb for lane-0 byte writes/reads. No MMIO access is fused or elided.

pub const Ptr64 = *volatile u64;
pub const Ptr32 = *volatile u32;
pub const Ptr8 = *volatile u8;

pub inline fn ptr64(address: u64) Ptr64 {
    return @ptrFromInt(address);
}

pub inline fn ptr32(address: u64) Ptr32 {
    return @ptrFromInt(address);
}

pub inline fn ptr8(address: u64) Ptr8 {
    return @ptrFromInt(address);
}

pub inline fn read64(address: u64) u64 {
    return ptr64(address).*;
}

pub inline fn write64(address: u64, value: u64) void {
    ptr64(address).* = value;
}

pub inline fn read32(address: u64) u32 {
    return ptr32(address).*;
}

pub inline fn write32(address: u64, value: u32) void {
    ptr32(address).* = value;
}

pub inline fn write8(address: u64, value: u8) void {
    ptr8(address).* = value;
}
