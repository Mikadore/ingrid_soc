//! Host-Side Contract Test Suite for `kernel/src/frame_alloc.zig`.
//!
//! Run directly against `frame_alloc.Allocator` via:
//!
//! ```sh
//! cd kernel && ../toolchain/zig-0.17.1/zig build test-frame-alloc
//! ```
//!
//! Before the user implements `frame_alloc.zig`, this suite compiles cleanly
//! and fails loudly with `error.Unimplemented`. Once implemented, every test
//! below must pass with zero hardware dependencies.

const std = @import("std");
const testing = std.testing;
const platform = @import("platform");
const fa = @import("frame_alloc");

const PageSize = fa.PageSize;
const PageSizeU64: u64 = @intCast(PageSize);
const PhysAddr = fa.PhysAddr;
const PhysRange = fa.PhysRange;
const PageRun = fa.PageRun;
const Stats = fa.Stats;
const Allocator = fa.Allocator;

fn assertStatsInvariant(alloc: *const Allocator, expected_total: u32) !Stats {
    const s = alloc.stats();
    try testing.expectEqual(expected_total, s.total_pages);
    const sum: u64 = @as(u64, s.free_pages) + @as(u64, s.reserved_pages) + @as(u64, s.allocated_pages);
    try testing.expectEqual(@as(u64, s.total_pages), sum);
    return s;
}

fn initWithHeapMetadata(
    managed: PhysRange,
    reserved: []const PhysRange,
    poison_byte: u8,
) !struct { alloc: Allocator, meta: []u8 } {
    const req = try Allocator.requiredMetadataBytes(managed);
    try testing.expect(req > 0);
    const meta = try testing.allocator.alloc(u8, req);
    errdefer testing.allocator.free(meta);
    @memset(meta, poison_byte);
    const alloc = try Allocator.init(meta, managed, reserved);
    return .{ .alloc = alloc, .meta = meta };
}

// ===========================================================================
// 1. Exact Region Boundaries & Declarative Platform DDR3 Window
// ===========================================================================

test "1.1 platformDdrRange 64 MiB exact boundaries (first page, last page, exclusive end)" {
    const ddr = fa.platformDdrRange();
    try testing.expectEqual(@as(PhysAddr, platform.ddr.core_base), ddr.start);
    try testing.expectEqual(@as(PhysAddr, platform.ddr.core_end), ddr.end);
    const total: u32 = @intCast((ddr.end - ddr.start) / PageSizeU64);
    try testing.expectEqual(@as(u32, 16384), total);

    var ctx = try initWithHeapMetadata(ddr, &.{}, 0xCC);
    defer testing.allocator.free(ctx.meta);

    var s = try assertStatsInvariant(&ctx.alloc, total);
    try testing.expectEqual(total, s.free_pages);
    try testing.expectEqual(@as(u32, 0), s.reserved_pages);
    try testing.expectEqual(@as(u32, 0), s.allocated_pages);

    // First page must be exact ddr.start.
    const first = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(ddr.start, first.base);
    try testing.expectEqual(@as(u32, 1), first.count);

    // Bulk middle + exact last page (ddr.end - PageSize).
    const middle = try ctx.alloc.allocRun(total - 2, 1);
    try testing.expectEqual(ddr.start + PageSizeU64, middle.base);
    try testing.expectEqual(total - 2, middle.count);

    const last = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(ddr.end - PageSizeU64, last.base);
    try testing.expectEqual(@as(u32, 1), last.count);

    s = try assertStatsInvariant(&ctx.alloc, total);
    try testing.expectEqual(@as(u32, 0), s.free_pages);
    try testing.expectEqual(total, s.allocated_pages);

    // Exhausted: exclusive end must never be handed out.
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = ddr.end, .count = 1 }));

    // Free all three runs and confirm full recovery.
    try ctx.alloc.freeRun(last);
    try ctx.alloc.freeRun(middle);
    try ctx.alloc.freeRun(first);
    s = try assertStatsInvariant(&ctx.alloc, total);
    try testing.expectEqual(total, s.free_pages);
    try testing.expectEqual(@as(u32, 0), s.allocated_pages);
}

test "1.2 single-page managed region and high 64-bit address boundary" {
    const one_page = PhysRange{ .start = 0x8000_0000, .end = 0x8000_1000 };
    var ctx = try initWithHeapMetadata(one_page, &.{}, 0xFF);
    defer testing.allocator.free(ctx.meta);

    _ = try assertStatsInvariant(&ctx.alloc, 1);
    const r0 = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(@as(PhysAddr, 0x8000_0000), r0.base);
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));
    try ctx.alloc.freeRun(r0);
    const r1 = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(@as(PhysAddr, 0x8000_0000), r1.base);

    // High 64-bit page-aligned region near top of u64 space (no wraparound).
    const high_end: PhysAddr = 0xFFFF_FFFF_FFFF_F000;
    const high_start: PhysAddr = high_end - 4 * PageSizeU64;
    var hi = try initWithHeapMetadata(.{ .start = high_start, .end = high_end }, &.{}, 0xA5);
    defer testing.allocator.free(hi.meta);

    const h = try hi.alloc.allocRun(4, 1);
    try testing.expectEqual(high_start, h.base);
    try testing.expectError(error.OutOfMemory, hi.alloc.allocRun(1, 1));
    try testing.expectError(error.OutOfRange, hi.alloc.freeRun(.{ .base = high_end, .count = 1 }));
    try hi.alloc.freeRun(h);
    _ = try assertStatsInvariant(&hi.alloc, 4);
}

// ===========================================================================
// 2. Unaligned, Overlapping, Adjacent, Empty & Out-of-Range Reservations
// ===========================================================================

test "2.1 unaligned single-byte, cross-page, and boundary-touching reservations" {
    const base: PhysAddr = 0x8000_0000;
    const managed = PhysRange{ .start = base, .end = base + 10 * PageSizeU64 };

    // - [base + 17, base + 18) -> touches ONLY page 0
    // - [base + 2*4096 + 4095, base + 3*4096 + 1) -> straddles pages 2 and 3
    // - [base + 5*4096 + 100, base + 7*4096) -> touches pages 5 and 6 (NOT 7!)
    const reserved = [_]PhysRange{
        .{ .start = base + 17, .end = base + 18 },
        .{ .start = base + 2 * PageSizeU64 + 4095, .end = base + 3 * PageSizeU64 + 1 },
        .{ .start = base + 5 * PageSizeU64 + 100, .end = base + 7 * PageSizeU64 },
    };

    var ctx = try initWithHeapMetadata(managed, &reserved, 0x5A);
    defer testing.allocator.free(ctx.meta);

    const s = try assertStatsInvariant(&ctx.alloc, 10);
    try testing.expectEqual(@as(u32, 5), s.reserved_pages); // pages 0, 2, 3, 5, 6
    try testing.expectEqual(@as(u32, 5), s.free_pages); // pages 1, 4, 7, 8, 9

    // First-fit single-page allocations must yield exact free pages in order.
    const expected_pages = [_]u64{ 1, 4, 7, 8, 9 };
    for (expected_pages) |p| {
        const run = try ctx.alloc.allocRun(1, 1);
        try testing.expectEqual(base + p * PageSizeU64, run.base);
    }
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));
}

test "2.2 overlapping, adjacent, empty, and partly/fully out-of-range reservations" {
    const base: PhysAddr = 0x8010_0000;
    const managed = PhysRange{ .start = base, .end = base + 16 * PageSizeU64 };

    const reserved = [_]PhysRange{
        // Empty ranges (inside and outside) -> no-op
        .{ .start = base, .end = base },
        .{ .start = base + 123, .end = base + 123 },
        .{ .start = base - 500, .end = base - 500 },
        .{ .start = managed.end + 500, .end = managed.end + 500 },
        // Completely out-of-range (including exact exclusive boundary touchers)
        .{ .start = 0, .end = PageSizeU64 },
        .{ .start = base - PageSizeU64, .end = base },
        .{ .start = managed.end, .end = managed.end + PageSizeU64 },
        .{ .start = managed.end + 10 * PageSizeU64, .end = std.math.maxInt(u64) },
        // Partly overlapping start -> touches ONLY page 0
        .{ .start = base - 5000, .end = base + 1 },
        // Partly overlapping end -> touches ONLY page 15
        .{ .start = managed.end - 1, .end = managed.end + 5000 },
        // Overlapping pair: [p2, p6) U [p4, p8) -> 6 unique pages (2..7)
        .{ .start = base + 2 * PageSizeU64, .end = base + 6 * PageSizeU64 },
        .{ .start = base + 4 * PageSizeU64 + 1, .end = base + 7 * PageSizeU64 + 1 },
        // Adjacent to previous: [p8, p10) -> pages 8, 9
        .{ .start = base + 8 * PageSizeU64, .end = base + 10 * PageSizeU64 },
    };

    var ctx = try initWithHeapMetadata(managed, &reserved, 0x33);
    defer testing.allocator.free(ctx.meta);

    // Reserved: {0, 2, 3, 4, 5, 6, 7, 8, 9, 15} = 10 unique pages
    // Free: {1, 10, 11, 12, 13, 14} = 6 pages
    const s = try assertStatsInvariant(&ctx.alloc, 16);
    try testing.expectEqual(@as(u32, 10), s.reserved_pages);
    try testing.expectEqual(@as(u32, 6), s.free_pages);

    // Largest contiguous free run is 5 pages at page 10..14.
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(6, 1));
    const big = try ctx.alloc.allocRun(5, 1);
    try testing.expectEqual(base + 10 * PageSizeU64, big.base);
    const lone = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(base + 1 * PageSizeU64, lone.base);
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));
}

test "2.3 superset reservation leaves zero free pages and inverted reservation fails" {
    const base: PhysAddr = 0x8000_0000;
    const managed = PhysRange{ .start = base, .end = base + 8 * PageSizeU64 };

    // Superset [0, maxInt(u64)) reserves all 8 pages without overflow.
    const superset = [_]PhysRange{.{ .start = 0, .end = std.math.maxInt(u64) }};
    var ctx = try initWithHeapMetadata(managed, &superset, 0x77);
    defer testing.allocator.free(ctx.meta);

    const s = try assertStatsInvariant(&ctx.alloc, 8);
    try testing.expectEqual(@as(u32, 8), s.reserved_pages);
    try testing.expectEqual(@as(u32, 0), s.free_pages);
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));

    // Inverted reserved range (start > end) must return error.InvalidRange.
    const req = try Allocator.requiredMetadataBytes(managed);
    const meta = try testing.allocator.alloc(u8, req);
    defer testing.allocator.free(meta);
    const bad_res = [_]PhysRange{.{ .start = base + 2 * PageSizeU64, .end = base + PageSizeU64 }};
    try testing.expectError(error.InvalidRange, Allocator.init(meta, managed, &bad_res));
}

// ===========================================================================
// 3. Metadata Sizing, Invalid Ranges & Integer Overflow Defenses
// ===========================================================================

test "3.1 requiredMetadataBytes and init validation (invalid, unaligned, too large, undersized)" {
    const valid = PhysRange{ .start = 0x8000_0000, .end = 0x8001_0000 }; // 16 pages
    const req = try Allocator.requiredMetadataBytes(valid);
    try testing.expect(req > 0);

    // Invalid managed ranges in requiredMetadataBytes:
    try testing.expectError(error.InvalidRange, Allocator.requiredMetadataBytes(.{ .start = 0x8000_0000, .end = 0x8000_0000 }));
    try testing.expectError(error.InvalidRange, Allocator.requiredMetadataBytes(.{ .start = 0x8001_0000, .end = 0x8000_0000 }));
    try testing.expectError(error.UnalignedRange, Allocator.requiredMetadataBytes(.{ .start = 0x8000_0001, .end = 0x8001_0000 }));
    try testing.expectError(error.UnalignedRange, Allocator.requiredMetadataBytes(.{ .start = 0x8000_0000, .end = 0x8001_0FFF }));

    // > maxInt(u32) pages: (1 << 32) + 1 pages = 0x1000_0000_1000 bytes
    const huge = PhysRange{ .start = 0, .end = (@as(u64, std.math.maxInt(u32)) + 2) * PageSizeU64 };
    try testing.expectError(error.RangeTooLarge, Allocator.requiredMetadataBytes(huge));

    // Undersized metadata buffers must fail with error.MetadataTooSmall.
    const small = try testing.allocator.alloc(u8, req - 1);
    defer testing.allocator.free(small);
    try testing.expectError(error.MetadataTooSmall, Allocator.init(&.{}, valid, &.{}));
    try testing.expectError(error.MetadataTooSmall, Allocator.init(small, valid, &.{}));

    // Exact and oversized metadata buffers must both succeed.
    const exact = try testing.allocator.alloc(u8, req);
    defer testing.allocator.free(exact);
    @memset(exact, 0xEE);
    var a_exact = try Allocator.init(exact, valid, &.{});
    _ = try assertStatsInvariant(&a_exact, 16);

    const extra = try testing.allocator.alloc(u8, req + 64);
    defer testing.allocator.free(extra);
    @memset(extra, 0xDD);
    var a_extra = try Allocator.init(extra, valid, &.{});
    _ = try assertStatsInvariant(&a_extra, 16);

    // Invalid managed ranges in init must also be rejected.
    try testing.expectError(error.InvalidRange, Allocator.init(extra, .{ .start = 0x8000_0000, .end = 0x8000_0000 }, &.{}));
    try testing.expectError(error.InvalidRange, Allocator.init(extra, .{ .start = 0x8001_0000, .end = 0x8000_0000 }, &.{}));
    try testing.expectError(error.UnalignedRange, Allocator.init(extra, .{ .start = 0x8000_0800, .end = 0x8001_0000 }, &.{}));
    try testing.expectError(error.UnalignedRange, Allocator.init(extra, .{ .start = 0x8000_0000, .end = 0x8001_0800 }, &.{}));
    try testing.expectError(error.RangeTooLarge, Allocator.init(extra, huge, &.{}));
}

test "3.2 integer overflow cases in allocRun and freeRun" {
    const base: PhysAddr = 0x8000_0000;
    const managed = PhysRange{ .start = base, .end = base + 32 * PageSizeU64 };
    var ctx = try initWithHeapMetadata(managed, &.{}, 0x11);
    defer testing.allocator.free(ctx.meta);

    // Extreme counts / alignments must return OutOfMemory cleanly (no panic/wrap).
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(std.math.maxInt(u32), 1));
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(33, 1));
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, @as(u32, 1) << 20));
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, @as(u32, 1) << 31));

    const r = try ctx.alloc.allocRun(2, 1);
    const before = try assertStatsInvariant(&ctx.alloc, 32);

    // u64 wrap-around in freeRun must return OutOfRange and preserve state.
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = base, .count = std.math.maxInt(u32) }));
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = 0xFFFF_FFFF_FFFF_F000, .count = 2 }));
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = std.math.maxInt(u64) - PageSizeU64 + 1, .count = 1 }));
    try testing.expectEqual(before, ctx.alloc.stats());

    try ctx.alloc.freeRun(r);

    // High-region u64 wrap-around where `base` IS inside `managed` and
    // `base + count * PageSize` wraps below `managed.end`.
    const hi_end: PhysAddr = 0xFFFF_FFFF_FFFF_F000;
    const hi_start: PhysAddr = hi_end - 4 * PageSizeU64;
    var hi = try initWithHeapMetadata(.{ .start = hi_start, .end = hi_end }, &.{}, 0x22);
    defer testing.allocator.free(hi.meta);
    const hr = try hi.alloc.allocRun(2, 1);
    const hi_before = try assertStatsInvariant(&hi.alloc, 4);
    try testing.expectError(error.OutOfRange, hi.alloc.freeRun(.{ .base = hi_start, .count = 0x0010_0000 }));
    try testing.expectEqual(hi_before, hi.alloc.stats());
    try hi.alloc.freeRun(hr);
}

// ===========================================================================
// 4. First-Fit Contiguous Allocation, Alignment, Fragmentation & Reuse
// ===========================================================================

test "4.1 first-fit placement, fragmentation, coalescing, and sub-run splitting" {
    const base: PhysAddr = 0x8000_0000;
    const managed = PhysRange{ .start = base, .end = base + 12 * PageSizeU64 };
    var ctx = try initWithHeapMetadata(managed, &.{}, 0x42);
    defer testing.allocator.free(ctx.meta);

    // Allocate 12 single pages.
    var pages: [12]PageRun = undefined;
    for (&pages, 0..) |*slot, i| {
        slot.* = try ctx.alloc.allocRun(1, 1);
        try testing.expectEqual(base + @as(u64, @intCast(i)) * PageSizeU64, slot.base);
    }
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));

    // Create holes: p1 (len 1), p3..p5 (len 3), p7..p8 (len 2).
    try ctx.alloc.freeRun(pages[1]);
    try ctx.alloc.freeRun(pages[3]);
    try ctx.alloc.freeRun(pages[4]);
    try ctx.alloc.freeRun(pages[5]);
    try ctx.alloc.freeRun(pages[7]);
    try ctx.alloc.freeRun(pages[8]);

    // First-fit for count=2 must choose p3..p4 (NOT p7..p8), skipping p1.
    const a2 = try ctx.alloc.allocRun(2, 1);
    try testing.expectEqual(base + 3 * PageSizeU64, a2.base);
    // Next count=2 must choose p7..p8 (p5 is only 1 page).
    const b2 = try ctx.alloc.allocRun(2, 1);
    try testing.expectEqual(base + 7 * PageSizeU64, b2.base);
    // Next count=1 must choose lowest hole p1, then p5.
    const c1 = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(base + 1 * PageSizeU64, c1.base);
    const d1 = try ctx.alloc.allocRun(1, 1);
    try testing.expectEqual(base + 5 * PageSizeU64, d1.base);
    try testing.expectError(error.OutOfMemory, ctx.alloc.allocRun(1, 1));

    // Free everything and verify full coalescing into one 12-page run.
    try ctx.alloc.freeRun(pages[0]);
    try ctx.alloc.freeRun(c1);
    try ctx.alloc.freeRun(pages[2]);
    try ctx.alloc.freeRun(a2);
    try ctx.alloc.freeRun(d1);
    try ctx.alloc.freeRun(pages[6]);
    try ctx.alloc.freeRun(b2);
    try ctx.alloc.freeRun(pages[9]);
    try ctx.alloc.freeRun(pages[10]);
    try ctx.alloc.freeRun(pages[11]);

    const all = try ctx.alloc.allocRun(12, 1);
    try testing.expectEqual(base, all.base);

    // Partial sub-run freeing (splitting a multi-page allocation).
    try ctx.alloc.freeRun(.{ .base = base + 4 * PageSizeU64, .count = 4 });
    const s = try assertStatsInvariant(&ctx.alloc, 12);
    try testing.expectEqual(@as(u32, 4), s.free_pages);
    try testing.expectEqual(@as(u32, 8), s.allocated_pages);

    const mid = try ctx.alloc.allocRun(4, 1);
    try testing.expectEqual(base + 4 * PageSizeU64, mid.base);
    try ctx.alloc.freeRun(.{ .base = base, .count = 12 });
    _ = try assertStatsInvariant(&ctx.alloc, 12);
}

test "4.2 physical-address power-of-two alignment and invalid count/alignment errors" {
    // Non-4-page-aligned managed.start (0x8000_1000) specifically verifies
    // physical-address alignment rather than relative page-index alignment!
    const base: PhysAddr = 0x8000_1000;
    const managed = PhysRange{ .start = base, .end = base + 32 * PageSizeU64 };
    var ctx = try initWithHeapMetadata(managed, &.{}, 0x99);
    defer testing.allocator.free(ctx.meta);

    // Invalid count and non-power-of-two / zero alignments must leave state untouched.
    const initial = try assertStatsInvariant(&ctx.alloc, 32);
    try testing.expectError(error.InvalidCount, ctx.alloc.allocRun(0, 1));
    for ([_]u32{ 0, 3, 5, 6, 7, 9, 12, 15, std.math.maxInt(u32) }) |bad_align| {
        try testing.expectError(error.InvalidAlignment, ctx.alloc.allocRun(1, bad_align));
    }
    try testing.expectEqual(initial, ctx.alloc.stats());

    // alignment_pages = 4 -> 16 KiB physical alignment -> first valid base is 0x8000_4000!
    const r4 = try ctx.alloc.allocRun(2, 4);
    try testing.expectEqual(@as(PhysAddr, 0x8000_4000), r4.base);
    try testing.expectEqual(@as(PhysAddr, 0), r4.base % (4 * PageSizeU64));

    // alignment_pages = 8 -> 32 KiB physical alignment -> 0x8000_8000!
    const r8 = try ctx.alloc.allocRun(3, 8);
    try testing.expectEqual(@as(PhysAddr, 0x8000_8000), r8.base);
    try testing.expectEqual(@as(PhysAddr, 0), r8.base % (8 * PageSizeU64));

    // alignment_pages = 16 -> 64 KiB physical alignment -> 0x8001_0000!
    const r16 = try ctx.alloc.allocRun(4, 16);
    try testing.expectEqual(@as(PhysAddr, 0x8001_0000), r16.base);
    try testing.expectEqual(@as(PhysAddr, 0), r16.base % (16 * PageSizeU64));

    // Lowest unaligned pages [0x8000_1000, 0x8000_4000) remain free for align=1.
    const low = try ctx.alloc.allocRun(3, 1);
    try testing.expectEqual(@as(PhysAddr, 0x8000_1000), low.base);

    // 2 MiB (512-page) superpage alignment inside full 64 MiB platform DDR3.
    const ddr = fa.platformDdrRange();
    const res = [_]PhysRange{.{ .start = ddr.start, .end = ddr.start + PageSizeU64 }};
    var ddr_ctx = try initWithHeapMetadata(ddr, &res, 0x00);
    defer testing.allocator.free(ddr_ctx.meta);
    const mega = try ddr_ctx.alloc.allocRun(512, 512);
    try testing.expectEqual(ddr.start + 512 * PageSizeU64, mega.base);
    try testing.expectEqual(@as(PhysAddr, 0), mega.base % (512 * PageSizeU64));
}

// ===========================================================================
// 5. Invalid Frees, Double Frees & Atomic Failure Preservation
// ===========================================================================

test "5.1 invalid, double, reserved, out-of-range, and atomic mixed-run frees" {
    const base: PhysAddr = 0x8000_0000;
    const managed = PhysRange{ .start = base, .end = base + 8 * PageSizeU64 };
    const reserved = [_]PhysRange{.{ .start = base + 2 * PageSizeU64, .end = base + 3 * PageSizeU64 }}; // page 2
    var ctx = try initWithHeapMetadata(managed, &reserved, 0xBB);
    defer testing.allocator.free(ctx.meta);

    // Allocate p0..p1 (2 pages) and p3..p4 (2 pages); p2 reserved; p5..p7 free.
    const r01 = try ctx.alloc.allocRun(2, 1);
    const r34 = try ctx.alloc.allocRun(2, 1);
    try testing.expectEqual(base, r01.base);
    try testing.expectEqual(base + 3 * PageSizeU64, r34.base);

    const snap = try assertStatsInvariant(&ctx.alloc, 8);

    // Invalid count == 0
    try testing.expectError(error.InvalidRun, ctx.alloc.freeRun(.{ .base = base, .count = 0 }));
    // Unaligned addresses
    try testing.expectError(error.UnalignedAddress, ctx.alloc.freeRun(.{ .base = base + 1, .count = 1 }));
    try testing.expectError(error.UnalignedAddress, ctx.alloc.freeRun(.{ .base = base + 4095, .count = 1 }));
    // Out-of-range (below start, at end, straddling end)
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = base - PageSizeU64, .count = 1 }));
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = base - PageSizeU64, .count = 2 }));
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = managed.end, .count = 1 }));
    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(.{ .base = base + 4 * PageSizeU64, .count = 5 }));
    // Single reserved page
    try testing.expectError(error.ReservedPage, ctx.alloc.freeRun(.{ .base = base + 2 * PageSizeU64, .count = 1 }));
    // Mixed [allocated p0..p1, reserved p2] -> MUST fail atomically (p0, p1 stay allocated!)
    try testing.expectError(error.ReservedPage, ctx.alloc.freeRun(.{ .base = base, .count = 3 }));
    try testing.expectEqual(snap, ctx.alloc.stats());
    // Single never-allocated page
    try testing.expectError(error.NotAllocated, ctx.alloc.freeRun(.{ .base = base + 5 * PageSizeU64, .count = 1 }));
    // Mixed [allocated p3..p4, free p5] -> MUST fail atomically (p3, p4 stay allocated!)
    try testing.expectError(error.NotAllocated, ctx.alloc.freeRun(.{ .base = base + 3 * PageSizeU64, .count = 3 }));
    try testing.expectEqual(snap, ctx.alloc.stats());

    // Prove p0..p1 and p3..p4 are still genuinely allocated by freeing them cleanly now,
    // and confirming immediate double-free returns NotAllocated.
    try ctx.alloc.freeRun(r01);
    try testing.expectError(error.NotAllocated, ctx.alloc.freeRun(r01));
    try ctx.alloc.freeRun(r34);
    try testing.expectError(error.NotAllocated, ctx.alloc.freeRun(r34));

    const end_stats = try assertStatsInvariant(&ctx.alloc, 8);
    try testing.expectEqual(@as(u32, 7), end_stats.free_pages);
    try testing.expectEqual(@as(u32, 1), end_stats.reserved_pages);
    try testing.expectEqual(@as(u32, 0), end_stats.allocated_pages);
}

// ===========================================================================
// 6. Self-Hosted Metadata Inside Managed RAM & Ingrid Kernel Layout Simulation
// ===========================================================================

test "6.1 metadata living inside managed RAM with its pages reserved is never handed out or corrupted" {
    // Back a 64-page (256 KiB) simulated DDR region with real page-aligned host RAM,
    // place the allocator's metadata INSIDE page 1.. and reserve image + metadata + stack.
    var sim_ram: [64 * PageSize]u8 align(PageSize) = undefined;
    @memset(&sim_ram, 0xCC);

    const ram_base: PhysAddr = @intFromPtr(&sim_ram[0]);
    const managed = PhysRange{ .start = ram_base, .end = ram_base + sim_ram.len };
    const req = try Allocator.requiredMetadataBytes(managed);
    try testing.expect(req <= 4 * PageSize);

    const meta_offset: usize = PageSize; // page 1
    const meta_slice = sim_ram[meta_offset .. meta_offset + req];
    const meta_range = PhysRange{
        .start = ram_base + meta_offset,
        .end = ram_base + meta_offset + req,
    };
    const img_range = PhysRange{ .start = ram_base, .end = ram_base + 2500 }; // unaligned image in page 0
    const stack_range = PhysRange{ .start = managed.end - 2 * PageSizeU64 - 64, .end = managed.end }; // guard + 8 KiB stack -> 3 pages

    const reserved = [_]PhysRange{ img_range, meta_range, stack_range };
    var alloc = try Allocator.init(meta_slice, managed, &reserved);

    const meta_pages: u32 = @intCast((req + PageSize - 1) / PageSize);
    const expected_reserved: u32 = 1 + meta_pages + 3;
    const s0 = try assertStatsInvariant(&alloc, 64);
    try testing.expectEqual(expected_reserved, s0.reserved_pages);
    try testing.expectEqual(64 - expected_reserved, s0.free_pages);

    // Allocate every free page and scribble 0x55 across ALL returned page bytes!
    // If metadata pages were ever handed out, writing 0x55 would corrupt the allocator.
    var held: [64]PageRun = undefined;
    var held_count: usize = 0;
    while (true) {
        const run = alloc.allocRun(1, 1) catch |err| switch (err) {
            error.OutOfMemory => break,
            else => return err,
        };
        try testing.expect(run.base >= managed.start and run.base + PageSizeU64 <= managed.end);
        // Must not intersect reserved physical pages.
        try testing.expect(run.base >= ram_base + (1 + @as(u64, meta_pages)) * PageSizeU64);
        try testing.expect(run.base < managed.end - 3 * PageSizeU64);

        const page_ptr: *[PageSize]u8 = @ptrFromInt(@as(usize, @intCast(run.base)));
        @memset(page_ptr, 0x55);
        held[held_count] = run;
        held_count += 1;
    }

    try testing.expectEqual(@as(usize, s0.free_pages), held_count);
    const s_full = try assertStatsInvariant(&alloc, 64);
    try testing.expectEqual(@as(u32, 0), s_full.free_pages);
    try testing.expectEqual(s0.free_pages, s_full.allocated_pages);

    // Free every page cleanly — proves metadata stayed 100% intact.
    for (held[0..held_count]) |run| {
        try alloc.freeRun(run);
    }
    const s_end = try assertStatsInvariant(&alloc, 64);
    try testing.expectEqual(s0, s_end);
}

// ===========================================================================
// 7. Deterministic Model-Based Randomized Test (600 Ops vs Reference Oracle)
// ===========================================================================

const SplitMix64 = struct {
    state: u64,

    fn next(self: *SplitMix64) u64 {
        self.state +%= 0x9E37_79B9_7F4A_7C15;
        var z = self.state;
        z = (z ^ (z >> 30)) *% 0xBF58_476D_1CE4_E5B9;
        z = (z ^ (z >> 27)) *% 0x94D0_49BB_1331_11EB;
        return z ^ (z >> 31);
    }

    fn bound(self: *SplitMix64, upper: u64) u64 {
        return self.next() % upper;
    }
};

/// Deliberately simple, unoptimized byte-per-page test oracle (test-only).
const ReferenceModel = struct {
    const State = enum(u8) { free, reserved, allocated };

    managed: PhysRange,
    pages: []State,

    fn init(
        backing: []State,
        managed: PhysRange,
        reserved: []const PhysRange,
    ) ReferenceModel {
        const total: usize = @intCast((managed.end - managed.start) / PageSizeU64);
        const pages = backing[0..total];
        @memset(pages, .free);

        for (reserved) |r| {
            if (r.start == r.end) continue;
            const lo = @max(r.start, managed.start);
            const hi = @min(r.end, managed.end);
            if (lo >= hi) continue;
            const first_idx: usize = @intCast((lo - managed.start) / PageSizeU64);
            const last_idx: usize = @intCast((hi - 1 - managed.start) / PageSizeU64);
            for (first_idx..last_idx + 1) |idx| {
                pages[idx] = .reserved;
            }
        }
        return .{ .managed = managed, .pages = pages };
    }

    fn stats(self: *const ReferenceModel) Stats {
        var free_c: u32 = 0;
        var res_c: u32 = 0;
        var alloc_c: u32 = 0;
        for (self.pages) |p| switch (p) {
            .free => free_c += 1,
            .reserved => res_c += 1,
            .allocated => alloc_c += 1,
        };
        return .{
            .total_pages = @intCast(self.pages.len),
            .free_pages = free_c,
            .reserved_pages = res_c,
            .allocated_pages = alloc_c,
        };
    }

    fn allocRun(self: *ReferenceModel, count: u32, alignment_pages: u32) fa.AllocError!PageRun {
        if (count == 0) return error.InvalidCount;
        if (alignment_pages == 0 or !std.math.isPowerOfTwo(alignment_pages)) {
            return error.InvalidAlignment;
        }
        const total: u32 = @intCast(self.pages.len);
        if (count > total) return error.OutOfMemory;
        const align_bytes: u64 = @as(u64, alignment_pages) * PageSizeU64;

        var start_idx: u32 = 0;
        while (start_idx + count <= total) : (start_idx += 1) {
            const addr = self.managed.start + @as(u64, start_idx) * PageSizeU64;
            if (addr % align_bytes != 0) continue;
            var ok = true;
            var k: u32 = 0;
            while (k < count) : (k += 1) {
                if (self.pages[start_idx + k] != .free) {
                    ok = false;
                    break;
                }
            }
            if (ok) {
                k = 0;
                while (k < count) : (k += 1) {
                    self.pages[start_idx + k] = .allocated;
                }
                return .{ .base = addr, .count = count };
            }
        }
        return error.OutOfMemory;
    }

    fn freeRun(self: *ReferenceModel, run: PageRun) fa.FreeError!void {
        if (run.count == 0) return error.InvalidRun;
        if (run.base % PageSizeU64 != 0) return error.UnalignedAddress;
        if (run.base < self.managed.start or run.base >= self.managed.end) return error.OutOfRange;
        const byte_len = std.math.mul(u64, @as(u64, run.count), PageSizeU64) catch return error.OutOfRange;
        const end_addr = std.math.add(u64, run.base, byte_len) catch return error.OutOfRange;
        if (end_addr > self.managed.end) return error.OutOfRange;

        const start_idx: usize = @intCast((run.base - self.managed.start) / PageSizeU64);
        const end_idx: usize = start_idx + @as(usize, run.count);

        // Two-pass atomic validation: check reserved/not-allocated before mutating.
        for (start_idx..end_idx) |i| {
            if (self.pages[i] == .reserved) return error.ReservedPage;
        }
        for (start_idx..end_idx) |i| {
            if (self.pages[i] != .allocated) return error.NotAllocated;
        }
        for (start_idx..end_idx) |i| {
            self.pages[i] = .free;
        }
    }
};

test "7.1 deterministic 600-op randomized sequence matches reference oracle exactly" {
    // Non-power-of-two aligned base (0x8000_3000) exercises physical alignment math.
    const num_pages: usize = 256;
    const base: PhysAddr = 0x8000_3000;
    const managed = PhysRange{ .start = base, .end = base + num_pages * PageSizeU64 };

    const reserved = [_]PhysRange{
        .{ .start = base - 100, .end = base + 50 }, // clips to page 0
        .{ .start = base + 17 * PageSizeU64 + 3000, .end = base + 20 * PageSizeU64 + 12 }, // pages 17..20
        .{ .start = base + 19 * PageSizeU64, .end = base + 22 * PageSizeU64 }, // overlaps 19..21
        .{ .start = base + 120 * PageSizeU64, .end = base + 128 * PageSizeU64 }, // 8-page hole barrier
        .{ .start = managed.end - 1, .end = managed.end + 8192 }, // clips to last page 255
        .{ .start = base + 64 * PageSizeU64, .end = base + 64 * PageSizeU64 }, // empty no-op
    };

    var ref_backing: [num_pages]ReferenceModel.State = undefined;
    var ref = ReferenceModel.init(&ref_backing, managed, &reserved);

    var ctx = try initWithHeapMetadata(managed, &reserved, 0xF0);
    defer testing.allocator.free(ctx.meta);

    try testing.expectEqual(ref.stats(), try assertStatsInvariant(&ctx.alloc, num_pages));

    var rng = SplitMix64{ .state = 0x1A68_D33F_2026_1230 };
    var live_runs: [256]PageRun = undefined;
    var live_len: usize = 0;
    const valid_aligns = [_]u32{ 1, 1, 1, 2, 4, 8, 16 };
    const bad_aligns = [_]u32{ 0, 3, 5, 6, 7 };

    for (0..600) |_| {
        const op = rng.bound(100);
        if (op < 52) {
            // Valid allocation attempt (may succeed or hit OutOfMemory).
            const count: u32 = @intCast(1 + rng.bound(18));
            const alignment = valid_aligns[@intCast(rng.bound(valid_aligns.len))];
            const ref_res = ref.allocRun(count, alignment);
            const dut_res = ctx.alloc.allocRun(count, alignment);
            if (ref_res) |expected_run| {
                const got_run = try dut_res;
                try testing.expectEqual(expected_run, got_run);
                if (live_len < live_runs.len) {
                    live_runs[live_len] = got_run;
                    live_len += 1;
                }
            } else |expected_err| {
                try testing.expectError(expected_err, dut_res);
            }
        } else if (op < 82 and live_len > 0) {
            // Free an active run (either full run or random sub-run split).
            const pick: usize = @intCast(rng.bound(live_len));
            const chosen = live_runs[pick];
            live_runs[pick] = live_runs[live_len - 1];
            live_len -= 1;

            if (chosen.count > 2 and rng.bound(3) == 0) {
                // Split into prefix + suffix and free prefix now, keep suffix tracked.
                const cut: u32 = @intCast(1 + rng.bound(chosen.count - 1));
                const head = PageRun{ .base = chosen.base, .count = cut };
                const tail = PageRun{
                    .base = chosen.base + @as(u64, cut) * PageSizeU64,
                    .count = chosen.count - cut,
                };
                try ref.freeRun(head);
                try ctx.alloc.freeRun(head);
                live_runs[live_len] = tail;
                live_len += 1;
            } else {
                try ref.freeRun(chosen);
                try ctx.alloc.freeRun(chosen);
            }
        } else if (op < 90) {
            // Invalid allocation arguments (count == 0 or bad alignment).
            if (rng.bound(2) == 0) {
                try testing.expectError(error.InvalidCount, ctx.alloc.allocRun(0, 1));
            } else {
                const bad_a = bad_aligns[@intCast(rng.bound(bad_aligns.len))];
                try testing.expectError(error.InvalidAlignment, ctx.alloc.allocRun(1, bad_a));
            }
        } else {
            // Unambiguous invalid free probes (unaligned, out-of-range, reserved, double/free).
            switch (rng.bound(4)) {
                0 => {
                    const bad_run = PageRun{ .base = base + 123, .count = 1 };
                    try testing.expectError(error.UnalignedAddress, ctx.alloc.freeRun(bad_run));
                },
                1 => {
                    const bad_run = PageRun{ .base = managed.end, .count = 1 };
                    try testing.expectError(error.OutOfRange, ctx.alloc.freeRun(bad_run));
                },
                2 => {
                    // Page 0 is always reserved.
                    const bad_run = PageRun{ .base = base, .count = 1 };
                    try testing.expectError(error.ReservedPage, ctx.alloc.freeRun(bad_run));
                },
                else => {
                    // Find a currently free page (if any) and verify NotAllocated.
                    for (ref.pages, 0..) |st, idx| {
                        if (st == .free) {
                            const bad_run = PageRun{
                                .base = base + @as(u64, @intCast(idx)) * PageSizeU64,
                                .count = 1,
                            };
                            try testing.expectError(error.NotAllocated, ctx.alloc.freeRun(bad_run));
                            break;
                        }
                    }
                },
            }
        }

        // Exact stats parity & invariant check after EVERY single operation.
        try testing.expectEqual(ref.stats(), try assertStatsInvariant(&ctx.alloc, num_pages));
    }

    // Drain every remaining allocated page and confirm 100% clean recovery.
    for (ref.pages, 0..) |st, idx| {
        if (st == .allocated) {
            const run = PageRun{
                .base = base + @as(u64, @intCast(idx)) * PageSizeU64,
                .count = 1,
            };
            try ref.freeRun(run);
            try ctx.alloc.freeRun(run);
        }
    }
    const final_stats = try assertStatsInvariant(&ctx.alloc, num_pages);
    try testing.expectEqual(ref.stats(), final_stats);
    try testing.expectEqual(@as(u32, 0), final_stats.allocated_pages);
}
