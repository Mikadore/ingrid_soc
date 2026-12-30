//! Root library module for the Ingrid RV64IM Zig kernel.
//!
//! Platform addresses and register offsets always come from the generated
//! `platform` module (`build/generated/ingrid_platform.zig`).

pub const platform = @import("platform");
pub const arch = @import("arch.zig");
pub const mmio = @import("mmio.zig");
pub const uart = @import("uart.zig");
pub const handoff = @import("handoff.zig");
pub const mem = @import("mem.zig");
pub const fmt = @import("fmt.zig");

test {
    _ = handoff;
    _ = mem;
    _ = fmt;
}
