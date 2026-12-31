//! Host-Side Contract Test Suite for `kernel/src/mmu.zig` (RV64 Sv39).
//!
//! Run directly against `mmu.AddressSpace` via:
//!
//! ```sh
//! cd kernel && ../toolchain/zig-0.17.1/zig build test-mmu
//! ```
//!
//! Uses a self-contained host `MockFramePool` mapped to synthetic Ingrid DDR3
//! physical addresses `[0x8000_0000, 0x8010_0000)` via `PhysMap`, so you can
//! test your Sv39 implementation independently of hardware and even before or
//! alongside `frame_alloc.zig`. Every test also cross-checks the raw page-table
//! memory directly with an independent reference Sv39 walker mirroring
//! `src/mmu.spade` (canonical VA, Svade A/D, non-leaf D/A/U == 0, 32-bit PA).

const std = @import("std");
const testing = std.testing;
const mmu = @import("mmu");

const PageSize = mmu.PageSize;
const MegapageSize = mmu.MegapageSize;
const PhysAddr = mmu.PhysAddr;
const VirtAddr = mmu.VirtAddr;
const Pte = mmu.Pte;
const PageTable = mmu.PageTable;
const MapFlags = mmu.MapFlags;
const PhysMap = mmu.PhysMap;
const FrameSource = mmu.FrameSource;
const AddressSpace = mmu.AddressSpace;

const fake_ddr_base: PhysAddr = 0x8000_0000;
const pool_frames: usize = 64; // 256 KiB host backing pool

/// Self-contained aligned host RAM pool pretending to sit at `0x8000_0000`.
const MockFramePool = struct {
    backing: []align(4096) u8,
    used: [pool_frames]bool = @splat(false),
    alloc_count: usize = 0,

    fn init(allocator: std.mem.Allocator) !MockFramePool {
        const mem = try allocator.alignedAlloc(u8, std.mem.Alignment.fromByteUnits(4096), pool_frames * PageSize);
        // Poison with 0xAA to verify `AddressSpace` always zeroes new tables!
        @memset(mem, 0xAA);
        return .{ .backing = mem };
    }

    fn deinit(self: *MockFramePool, allocator: std.mem.Allocator) void {
        allocator.free(self.backing);
    }

    fn physMap(self: *const MockFramePool) PhysMap {
        return .{ .offset = @intFromPtr(self.backing.ptr) -% fake_ddr_base };
    }

    fn frameSource(self: *MockFramePool) FrameSource {
        const Ops = struct {
            fn doAlloc(ctx: *anyopaque) error{OutOfMemory}!PhysAddr {
                const p: *MockFramePool = @ptrCast(@alignCast(ctx));
                for (&p.used, 0..) |*slot, idx| {
                    if (!slot.*) {
                        slot.* = true;
                        p.alloc_count += 1;
                        return fake_ddr_base + @as(PhysAddr, @intCast(idx)) * PageSize;
                    }
                }
                return error.OutOfMemory;
            }
            fn doFree(ctx: *anyopaque, phys: PhysAddr) void {
                const p: *MockFramePool = @ptrCast(@alignCast(ctx));
                if (phys < fake_ddr_base) return;
                const idx = (phys - fake_ddr_base) / PageSize;
                if (idx < pool_frames) p.used[@intCast(idx)] = false;
            }
        };
        return .{
            .ctx = self,
            .allocFrameFn = &Ops.doAlloc,
            .freeFrameFn = &Ops.doFree,
        };
    }
};

/// Independent reference Sv39 hardware walker modeling `src/mmu.spade`.
/// Inspects raw page-table memory directly (does not call `AddressSpace.translate`)
/// to catch subtle bugs like non-zero `A/D/U` on branch PTEs or unzeroed tables.
fn refHardwareWalk(root_phys: PhysAddr, phys_map: PhysMap, va_raw: u64) !mmu.Translation {
    const va = VirtAddr.fromU64(va_raw);
    if (!va.isCanonical()) return error.PageFault;

    var table_phys = root_phys;
    var level_i: i32 = 2;
    while (level_i >= 0) : (level_i -= 1) {
        if ((table_phys >> 32) != 0) return error.AccessFault;
        const table = phys_map.tableFromPhys(table_phys);
        const level: mmu.PageLevel = @enumFromInt(@as(u2, @intCast(level_i)));
        const pte = table.entries[va.vpn(level)];

        if (!pte.v) return error.PageFault;
        if (pte.reserved != 0) return error.PageFault;
        if (!pte.r and pte.w) return error.PageFault;

        if (!pte.r and !pte.x) {
            // Non-leaf branch PTE rules in `src/mmu.spade`:
            if (level_i == 0 or pte.d or pte.a or pte.u) return error.PageFault;
            table_phys = pte.physAddr();
            continue;
        }

        // Leaf PTE:
        if ((pte.ppn >> 20) != 0) return error.AccessFault;
        const mask = level.byteSize() - 1;
        if ((pte.physAddr() & mask) != 0) return error.PageFault;
        return .{
            .phys = (pte.physAddr() & ~mask) | (va_raw & mask),
            .level = level,
            .pte = pte,
        };
    }
    return error.PageFault;
}

test "1.1 init zeroes poisoned root table and produces valid Sv39 satp" {
    var pool = try MockFramePool.init(testing.allocator);
    defer pool.deinit(testing.allocator);

    const as = try AddressSpace.init(pool.frameSource(), pool.physMap());
    try testing.expectEqual(fake_ddr_base, as.rootPhys());

    const satp = try as.satpValue();
    try testing.expectEqual((@as(u64, 8) << 60) | (fake_ddr_base >> 12), satp);

    // Every entry in the newly initialized root table MUST be zeroed (not 0xAA).
    const root = pool.physMap().tableFromPhys(as.rootPhys());
    for (root.entries) |entry| {
        try testing.expectEqual(@as(u64, 0), @as(u64, @bitCast(entry)));
    }
}

test "1.2 4 KiB identity and higher-half mappings match reference hardware walker" {
    var pool = try MockFramePool.init(testing.allocator);
    defer pool.deinit(testing.allocator);

    var as = try AddressSpace.init(pool.frameSource(), pool.physMap());

    // Identity-mapped kernel code (RX, G=1) and UART MMIO (RW, G=1).
    try as.map(0x8020_0000, 0x8020_0000, .kib4, MapFlags.kernel_rx, pool.frameSource());
    try as.map(0x0002_0000, 0x0002_0000, .kib4, MapFlags.mmio_rw, pool.frameSource());
    // Higher-half direct map alias of DDR3 page.
    try as.map(0xFFFF_FFC0_8020_1000, 0x8020_1000, .kib4, MapFlags.kernel_rw, pool.frameSource());
    // User page (U=1, G=0).
    try as.map(0x0000_0000_0040_0000, 0x8025_0000, .kib4, MapFlags.user_rw, pool.frameSource());

    // Verify with both `AddressSpace.translate` and independent hardware walker.
    const cases = [_]struct { va: u64, pa: PhysAddr, x: bool, w: bool, u: bool, g: bool }{
        .{ .va = 0x8020_0124, .pa = 0x8020_0124, .x = true, .w = false, .u = false, .g = true },
        .{ .va = 0x0002_0108, .pa = 0x0002_0108, .x = false, .w = true, .u = false, .g = true },
        .{ .va = 0xFFFF_FFC0_8020_1FFF, .pa = 0x8020_1FFF, .x = false, .w = true, .u = false, .g = true },
        .{ .va = 0x0000_0000_0040_0040, .pa = 0x8025_0040, .x = false, .w = true, .u = true, .g = false },
    };

    for (cases) |c| {
        const sw = try as.translate(c.va);
        const hw = try refHardwareWalk(as.rootPhys(), pool.physMap(), c.va);
        try testing.expectEqual(c.pa, sw.phys);
        try testing.expectEqual(c.pa, hw.phys);
        try testing.expectEqual(mmu.PageLevel.kib4, hw.level);
        try testing.expectEqual(c.x, hw.pte.x);
        try testing.expectEqual(c.w, hw.pte.w);
        try testing.expectEqual(c.u, hw.pte.u);
        try testing.expectEqual(c.g, hw.pte.g);
        try testing.expect(hw.pte.a);
        try testing.expectEqual(c.w, hw.pte.d);
    }

    // Unmapped page must fail cleanly.
    try testing.expectError(error.NotMapped, as.translate(0x8020_2000));
}

test "1.3 2 MiB megapages (e.g. PLIC / DDR3) and superpage conflict rejection" {
    var pool = try MockFramePool.init(testing.allocator);
    defer pool.deinit(testing.allocator);

    var as = try AddressSpace.init(pool.frameSource(), pool.physMap());

    // Map PLIC's 2 MiB regions with megapages (costs only 1 L1 table, zero L0 tables!).
    try as.map(0x0C00_0000, 0x0C00_0000, .mib2, MapFlags.mmio_rw, pool.frameSource());
    try as.map(0x0C20_0000, 0x0C20_0000, .mib2, MapFlags.mmio_rw, pool.frameSource());
    // Root L2 (1 frame) + 1 L1 table (1 frame) = 2 frames total!
    try testing.expectEqual(@as(usize, 2), pool.alloc_count);

    // Claim/Complete register for S-mode Context 1 (`0x0C20_1004`) must translate cleanly!
    const claim_sw = try as.translate(0x0C20_1004);
    const claim_hw = try refHardwareWalk(as.rootPhys(), pool.physMap(), 0x0C20_1004);
    try testing.expectEqual(@as(PhysAddr, 0x0C20_1004), claim_sw.phys);
    try testing.expectEqual(@as(PhysAddr, 0x0C20_1004), claim_hw.phys);
    try testing.expectEqual(mmu.PageLevel.mib2, claim_hw.level);

    // Attempting to map a 4 KiB page inside an existing 2 MiB megapage must fail.
    try testing.expectError(
        error.SuperpageConflict,
        as.map(0x0C20_1000, 0x0C20_1000, .kib4, MapFlags.mmio_rw, pool.frameSource()),
    );

    // Unaligned megapage VA or PA must fail.
    try testing.expectError(
        error.UnalignedAddress,
        as.map(0x8010_0000, 0x8020_0000, .mib2, MapFlags.kernel_rw, pool.frameSource()),
    );
    try testing.expectError(
        error.UnalignedAddress,
        as.map(0x8020_0000, 0x8010_0000, .mib2, MapFlags.kernel_rw, pool.frameSource()),
    );
}

test "1.4 validation errors: non-canonical VA, PA >= 4 GiB, duplicate map, bad perms" {
    var pool = try MockFramePool.init(testing.allocator);
    defer pool.deinit(testing.allocator);

    var as = try AddressSpace.init(pool.frameSource(), pool.physMap());

    try testing.expectError(
        error.NonCanonicalVirtAddr,
        as.map(0x0000_0040_0000_0000, 0x8020_0000, .kib4, MapFlags.kernel_rw, pool.frameSource()),
    );
    try testing.expectError(
        error.PhysAddrOutOfRange,
        as.map(0x8020_0000, 0x1_0000_0000, .kib4, MapFlags.kernel_rw, pool.frameSource()),
    );
    try testing.expectError(
        error.InvalidPermissions,
        as.map(0x8020_0000, 0x8020_0000, .kib4, .{ .w = true }, pool.frameSource()),
    );

    try as.map(0x8020_0000, 0x8020_0000, .kib4, MapFlags.kernel_ro, pool.frameSource());
    try testing.expectError(
        error.AlreadyMapped,
        as.map(0x8020_0000, 0x8020_1000, .kib4, MapFlags.kernel_rw, pool.frameSource()),
    );
}

test "1.5 setFlags (W^X / CoW) and unmap + remap" {
    var pool = try MockFramePool.init(testing.allocator);
    defer pool.deinit(testing.allocator);

    var as = try AddressSpace.init(pool.frameSource(), pool.physMap());
    const va: u64 = 0x0000_0000_0050_0000;

    // Map user page read-only with RSW=1 (Copy-on-Write marker).
    var cow_flags = MapFlags.user_ro;
    cow_flags.rsw = 1;
    try as.map(va, 0x8030_0000, .kib4, cow_flags, pool.frameSource());

    var hw = try refHardwareWalk(as.rootPhys(), pool.physMap(), va);
    try testing.expect(!hw.pte.w);
    try testing.expectEqual(@as(u2, 1), hw.pte.rsw);

    // Promote permissions via setFlags without changing backing physical page.
    try as.setFlags(va, MapFlags.user_rw);
    hw = try refHardwareWalk(as.rootPhys(), pool.physMap(), va);
    try testing.expectEqual(@as(PhysAddr, 0x8030_0000), hw.phys);
    try testing.expect(hw.pte.w and hw.pte.d);
    try testing.expectEqual(@as(u2, 0), hw.pte.rsw);

    // Unmap returns previous translation and leaves VA unmapped.
    const removed = try as.unmap(va);
    try testing.expectEqual(@as(PhysAddr, 0x8030_0000), removed.phys);
    try testing.expectError(error.NotMapped, as.translate(va));
    try testing.expectError(error.NotMapped, as.unmap(va));

    // Re-mapping the same VA to a new physical frame succeeds.
    try as.map(va, 0x8031_0000, .kib4, MapFlags.user_rw, pool.frameSource());
    const remapped = try refHardwareWalk(as.rootPhys(), pool.physMap(), va);
    try testing.expectEqual(@as(PhysAddr, 0x8031_0000), remapped.phys);
}
