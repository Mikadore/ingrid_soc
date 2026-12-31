//! Standard RISC-V / SiFive PLIC (`sifive,plic-1.0.0` / `riscv,plic0`) S-mode driver.
//!
//! Takes its base address (physical before Sv39, or virtual after Sv39) and
//! S-mode context index dynamically (discovered from the DTB via `fdt.zig`).
//!
//! Standard PLIC register map (32-bit registers):
//!   - `0x00_0000 + 4 * id`                  : Source `id` priority (`0` = off, `1..7` = active)
//!   - `0x00_1000 + 4 * (id / 32)`           : Pending bits (read-only)
//!   - `0x00_2000 + 0x80 * ctx + 4*(id / 32)`: Context `ctx` enable bits
//!   - `0x20_0000 + 0x1000 * ctx`            : Context `ctx` priority threshold
//!   - `0x20_0004 + 0x1000 * ctx`            : Context `ctx` claim (read) / complete (write)

const std = @import("std");
const mmio = @import("mmio.zig");

pub const default_s_context: u32 = 1; // Context 0 = M-mode, Context 1 = S-mode (single hart)

pub fn priorityOffset(irq_id: u32) u64 {
    return @as(u64, irq_id) * 4;
}

pub fn pendingWordOffset(irq_id: u32) u64 {
    return 0x00_1000 + @as(u64, irq_id / 32) * 4;
}

pub fn enableWordOffset(ctx: u32, irq_id: u32) u64 {
    return 0x00_2000 + @as(u64, ctx) * 0x80 + @as(u64, irq_id / 32) * 4;
}

pub fn thresholdOffset(ctx: u32) u64 {
    return 0x20_0000 + @as(u64, ctx) * 0x1000;
}

pub fn claimCompleteOffset(ctx: u32) u64 {
    return 0x20_0004 + @as(u64, ctx) * 0x1000;
}

pub const Plic = struct {
    base: u64,
    context: u32,
    max_irq: u32,

    pub fn init(base: u64, context: u32, max_irq: u32) Plic {
        return .{
            .base = base,
            .context = context,
            .max_irq = max_irq,
        };
    }

    /// Rebind to a new virtual base address after Sv39 paging is enabled.
    pub fn setBase(self: *Plic, new_base: u64) void {
        self.base = new_base;
    }

    pub fn setPriority(self: Plic, irq_id: u32, priority: u32) void {
        if (irq_id == 0 or irq_id > self.max_irq) return;
        mmio.write32(self.base + priorityOffset(irq_id), priority);
    }

    pub fn setThreshold(self: Plic, threshold: u32) void {
        mmio.write32(self.base + thresholdOffset(self.context), threshold);
    }

    pub fn enable(self: Plic, irq_id: u32) void {
        if (irq_id == 0 or irq_id > self.max_irq) return;
        const addr = self.base + enableWordOffset(self.context, irq_id);
        const bit: u32 = @as(u32, 1) << @truncate(irq_id % 32);
        mmio.write32(addr, mmio.read32(addr) | bit);
    }

    pub fn disable(self: Plic, irq_id: u32) void {
        if (irq_id == 0 or irq_id > self.max_irq) return;
        const addr = self.base + enableWordOffset(self.context, irq_id);
        const bit: u32 = @as(u32, 1) << @truncate(irq_id % 32);
        mmio.write32(addr, mmio.read32(addr) & ~bit);
    }

    pub fn isPending(self: Plic, irq_id: u32) bool {
        if (irq_id == 0 or irq_id > self.max_irq) return false;
        const word = mmio.read32(self.base + pendingWordOffset(irq_id));
        const bit: u32 = @as(u32, 1) << @truncate(irq_id % 32);
        return (word & bit) != 0;
    }

    /// Claim the highest-priority pending enabled IRQ for this context (`0` if none).
    pub fn claim(self: Plic) u32 {
        return mmio.read32(self.base + claimCompleteOffset(self.context));
    }

    /// Signal completion of a previously claimed IRQ, re-arming its gateway.
    pub fn complete(self: Plic, irq_id: u32) void {
        if (irq_id == 0 or irq_id > self.max_irq) return;
        mmio.write32(self.base + claimCompleteOffset(self.context), irq_id);
    }
};

// ---------------------------------------------------------------------------
// Host Unit Tests
// ---------------------------------------------------------------------------

test "plic register offsets match standard SiFive PLIC memory map" {
    try std.testing.expectEqual(@as(u64, 0x00_0004), priorityOffset(1));
    try std.testing.expectEqual(@as(u64, 0x00_0008), priorityOffset(2));
    try std.testing.expectEqual(@as(u64, 0x00_1000), pendingWordOffset(1));
    try std.testing.expectEqual(@as(u64, 0x00_1004), pendingWordOffset(32));
    try std.testing.expectEqual(@as(u64, 0x00_2000), enableWordOffset(0, 1));
    try std.testing.expectEqual(@as(u64, 0x00_2080), enableWordOffset(1, 1));
    try std.testing.expectEqual(@as(u64, 0x20_0000), thresholdOffset(0));
    try std.testing.expectEqual(@as(u64, 0x20_0004), claimCompleteOffset(0));
    try std.testing.expectEqual(@as(u64, 0x20_1000), thresholdOffset(1));
    try std.testing.expectEqual(@as(u64, 0x20_1004), claimCompleteOffset(1));
}
