// sw/zig/firmware.zig -- reusable Ingrid soft-core firmware library.
//
// This module is imported by every Zig firmware app (bootloader, payload,
// bring-up, UART demo) through the generated Ninja graph. It owns the low-level
// CSRs/trap primitives, volatile MMIO helpers, the docs/19 mailbox protocol
// operations and the fabric Avalon-MM UART helpers. It is not a runtime or OS:
// apps still choose their own entry/handler/startup/link layout, leaving room
// for a future Zig runtime/OS without building one now.
//
// Platform constants always come from the generated module
// (build/generated/ingrid_platform.zig, rendered from build.py by mapgen), never
// from duplicated literals.

pub const platform = @import("platform");
pub const arch = @import("arch.zig");
pub const cache_ctrl = arch.cache_ctrl;
pub const mmio = @import("mmio.zig");
pub const clint = @import("clint.zig");
pub const mailbox = @import("mailbox.zig");
pub const uart = @import("uart.zig");
pub const evidence = @import("evidence.zig");
pub const pmp = @import("pmp.zig");
