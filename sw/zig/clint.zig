// sw/zig/clint.zig -- core-local interruptor (CLINT: msip, mtime, mtimecmp).
//
// Register offsets and bitfield masks come from the generated platform module
// (build/generated/ingrid_platform.zig). All registers are 64-bit volatile
// accesses in the core clock domain (docs/features/clint.md).

const mmio = @import("mmio.zig");
const platform = @import("platform");

const clint_base: u64 = @as(u64, platform.clint.base);

/// Counter frequency in Hz (raw core clock, configured in build.py).
pub const tick_hz: u64 = platform.clint.tick_hz;

pub inline fn readMsip() u64 {
    return mmio.read64(clint_base + @as(u64, platform.clint.msip));
}

pub inline fn writeMsip(value: u64) void {
    mmio.write64(clint_base + @as(u64, platform.clint.msip), value);
}

pub inline fn raiseSoftwareInterrupt() void {
    writeMsip(platform.clint.msip_pending_mask);
}

pub inline fn clearSoftwareInterrupt() void {
    writeMsip(0);
}

pub inline fn readMtime() u64 {
    return mmio.read64(clint_base + @as(u64, platform.clint.mtime));
}

pub inline fn writeMtime(value: u64) void {
    mmio.write64(clint_base + @as(u64, platform.clint.mtime), value);
}

pub inline fn readMtimecmp() u64 {
    return mmio.read64(clint_base + @as(u64, platform.clint.mtimecmp));
}

pub inline fn writeMtimecmp(value: u64) void {
    mmio.write64(clint_base + @as(u64, platform.clint.mtimecmp), value);
}

/// Schedule a machine timer interrupt `ticks` cycles after the current `mtime`
/// (saturating at `u64::MAX` so near-overflow schedules never wrap to a past time).
pub inline fn scheduleAfter(ticks: u64) void {
    writeMtimecmp(readMtime() +| ticks);
}

/// Disarm the machine timer interrupt by setting `mtimecmp` to `u64::MAX`.
pub inline fn disarmTimer() void {
    writeMtimecmp(0xFFFF_FFFF_FFFF_FFFF);
}
