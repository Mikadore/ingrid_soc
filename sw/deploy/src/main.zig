const std = @import("std");

// Cross-compile validation binary for the HPS userspace toolchain.
//
//   zig build-exe src/main.zig -target arm-linux-gnueabihf -mcpu cortex_a9
//
// The Cyclone V HPS is a dual Cortex-A9 with hardfloat (gnueabihf); Zig
// bundles musl, so this builds without any external sysroot.
//
// TODO(when hardware is attached): real UIO MMIO tooling using the
// 0.17 Io-based std API. Kept minimal for now so the cross-build stays valid
// across Zig point releases.
pub fn main() void {
    std.debug.print("ingrid-deploy: cross-compiled for arm-linux-gnueabihf OK\n", .{});
}
