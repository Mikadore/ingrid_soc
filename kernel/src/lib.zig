//! Root library module for the Ingrid RV64IM Zig kernel.
//!
//! Platform addresses and register offsets always come from the generated
//! `platform` module (`build/generated/ingrid_platform.zig`).

pub const platform = @import("platform");
pub const arch = @import("arch.zig");
pub const sbi = @import("sbi.zig");
pub const opensbi = @import("opensbi.zig");
pub const fdt = @import("fdt.zig");
pub const plic = @import("plic.zig");
pub const m2s_events = @import("m2s_events.zig");
pub const clint = @import("clint.zig");
pub const mmio = @import("mmio.zig");
pub const uart = @import("uart.zig");
pub const handoff = @import("handoff.zig");
pub const mem = @import("mem.zig");
pub const frame_alloc = @import("frame_alloc.zig");
pub const mmu = @import("mmu.zig");
pub const fmt = @import("fmt.zig");
pub const log = @import("log.zig");
pub const panic = @import("panic.zig");
pub const trap = @import("trap.zig");
pub const timer = @import("timer.zig");
pub const mailbox = @import("mailbox.zig");
pub const ipc = @import("ipc.zig");
pub const ipc_v2 = @import("ipc_v2.zig");

test {
    _ = opensbi;
    _ = fdt;
    _ = plic;
    _ = clint;
    _ = m2s_events;
    _ = handoff;
    _ = mem;
    _ = frame_alloc;
    _ = mmu;
    _ = fmt;
    _ = log;
    _ = panic;
    _ = trap;
    _ = timer;
    _ = ipc;
    _ = ipc_v2;
}
