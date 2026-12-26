// sw/zig/evidence.zig -- RESULT area (0x4040) example-payload convention.
//
// docs/19 section 3: the RESULT area is an example-payload convention, not
// hardware. Payloads write the result magic at +0 and an advancing u64 counter
// at +8 so HPS evidence readers can observe execution. All constants come
// from the generated platform module.

const mmio = @import("mmio.zig");
const platform = @import("platform");

/// Distinct failure magic (< INGRIDOK) used by panic/park paths.
pub const PANIC_MAGIC: u64 = 0x494E475249444552; // "INGRIDERR"

pub inline fn writeResultMagic(magic: u64) void {
    mmio.write64(
        @as(u64, platform.result.base) + @as(u64, platform.result.magic_offset),
        magic,
    );
}

pub inline fn writeResultCounter(counter: u64) void {
    mmio.write64(
        @as(u64, platform.result.base) + @as(u64, platform.result.counter_offset),
        counter,
    );
}

pub inline fn writeResultMagicDefault() void {
    writeResultMagic(@as(u64, platform.result.magic));
}
