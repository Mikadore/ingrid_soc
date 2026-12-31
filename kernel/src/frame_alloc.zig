//! Physical-Frame Allocator — Public Interface & Exercise Stubs.
//!
//! Manages 4 KiB physical page frames across a half-open physical address range
//! `[managed.start, managed.end)` (for example Ingrid's 64 MiB DDR3 main-memory
//! window from `platformDdrRange()`, `[0x8000_0000, 0x8400_0000)` = 16,384 pages).
//!
//! ## Architectural Independence
//!
//! This module is intentionally decoupled from:
//! - Hardware caches (`ingrid_cache_l1_v0` / `ingrid_cache_ctrl`)
//! - Virtual memory / MMU (`satp=Bare` today; Sv39 page tables later)
//! - Hardware peripherals, dynamic heap allocation, and host OS APIs
//!
//! It compiles identically on the host (for unit and randomized model tests)
//! and for freestanding `riscv64` (`RV64IMAC + Zbb + Zicntr`, `-mcmodel=medium`).
//!
//! ## Contract Summary
//!
//! - **Page size**: fixed at `PageSize = 4096` bytes (`4 KiB`).
//! - **Managed range**: half-open `[managed.start, managed.end)`:
//!   - `managed.start` and `managed.end` MUST be `PageSize`-aligned.
//!   - `managed.start < managed.end` (`error.InvalidRange` if empty/inverted).
//!   - Total page count `(managed.end - managed.start) / PageSize` MUST fit in
//!     `u32` (`error.RangeTooLarge` otherwise).
//! - **Metadata**: caller-supplied byte slice `metadata: []u8` (may live inside
//!   `managed` provided its physical range is listed in `reserved`).
//!   - `requiredMetadataBytes(managed)` returns the minimum `metadata.len`
//!     required for `managed`.
//!   - `init` MUST initialize/zero all metadata bytes it uses (callers are not
//!     required to pre-zero `metadata`) and return `error.MetadataTooSmall` if
//!     `metadata.len < try requiredMetadataBytes(managed)`.
//! - **Reservations**: each `r` in `reserved` is half-open `[r.start, r.end)`:
//!   - If `r.start > r.end`, return `error.InvalidRange`.
//!   - If `r.start == r.end`, treat as an empty no-op.
//!   - Ranges MAY be unaligned, overlapping, adjacent, or partly/fully outside
//!     `managed`. Intersect `[r.start, r.end)` with `managed`, then round the
//!     intersected start down to `PageSize` and the intersected end up to
//!     `PageSize` so every touched managed page is permanently marked reserved.
//!   - Overlapping reservations MUST count each reserved page only once.
//! - **Allocation (`allocRun(count, alignment_pages)`)**:
//!   - `count == 0` -> `error.InvalidCount`.
//!   - `alignment_pages == 0` or not a power of two -> `error.InvalidAlignment`.
//!   - **First-fit physical-address alignment**: find the lowest physical address
//!     `base` in `managed` such that:
//!       1. `base % (@as(u64, alignment_pages) * PageSize) == 0` (overflow-safe),
//!       2. `[base, base + @as(u64, count) * PageSize)` lies completely within
//!          `managed`, and
//!       3. every page in that run is currently free (neither reserved nor
//!          allocated).
//!   - Mark all `count` pages allocated and return `PageRun{ .base = base, .count = count }`.
//!   - On any error (including `error.OutOfMemory` or arithmetic overflow), leave
//!     allocator state and `stats()` completely unchanged.
//! - **Freeing (`freeRun(run)`)**:
//!   - `run.count == 0` -> `error.InvalidRun`.
//!   - `run.base % PageSize != 0` -> `error.UnalignedAddress`.
//!   - `run` outside `managed` or `run.base + run.count * PageSize` overflows
//!     `u64` / exceeds `managed.end` -> `error.OutOfRange`.
//!   - Any page in `run` is reserved -> `error.ReservedPage`.
//!   - Any page in `run` is already free (never allocated or double-freed) ->
//!     `error.NotAllocated`.
//!   - **Atomicity**: validate the entire run BEFORE mutating any page. On any
//!     error, zero pages are freed and `stats()` remains unchanged.
//!   - Splitting/coalescing: callers may free any valid sub-run of previously
//!     allocated pages; adjacent freed runs become immediately eligible for
//!     contiguous reuse.
//! - **Stats invariant**: after `init` and after every operation (success or
//!   failure), `free_pages + reserved_pages + allocated_pages == total_pages`.
//!
//! ## Suggested Implementation Sketch (Left for the Exercise)
//!
//! A compact, constant-overhead two-bitmap representation uses 2 bits per page
//! (1 bit for `allocated`, 1 bit for `reserved`):
//! - `bitmap_bytes = (total_pages + 7) / 8`
//! - `requiredMetadataBytes(managed) = 2 * bitmap_bytes`
//! - For Ingrid's 64 MiB DDR3 (`16,384` pages): `2 * 2,048 = 4,096` bytes
//!   (exactly **1 single 4 KiB page** of metadata!).
//!
//! All allocator methods below are intentional stubs returning
//! `error.Unimplemented`. Run the contract test suite from `kernel/` with:
//!
//! ```sh
//! ../toolchain/zig-0.17.1/zig build test-frame-alloc
//! ../toolchain/zig-0.17.1/zig build check-frame-alloc-freestanding
//! ```

const std = @import("std");
const platform = @import("platform");

pub const PageSize: usize = 4096;
pub const PhysAddr = u64;

/// Half-open physical byte range `[start, end)`.
pub const PhysRange = struct {
    start: PhysAddr,
    end: PhysAddr,
};

/// Contiguous run of `count` allocated 4 KiB physical pages starting at `base`.
pub const PageRun = struct {
    base: PhysAddr,
    count: u32,
};

/// Exact page accounting snapshot.
/// Invariant: `free_pages + reserved_pages + allocated_pages == total_pages`.
pub const Stats = struct {
    total_pages: u32,
    free_pages: u32,
    reserved_pages: u32,
    allocated_pages: u32,
};

pub const InitError = error{
    InvalidRange,
    UnalignedRange,
    RangeTooLarge,
    MetadataTooSmall,
    Unimplemented,
};

pub const AllocError = error{
    InvalidCount,
    InvalidAlignment,
    OutOfMemory,
    Unimplemented,
};

pub const FreeError = error{
    InvalidRun,
    UnalignedAddress,
    OutOfRange,
    ReservedPage,
    NotAllocated,
    Unimplemented,
};

/// Returns the declarative Ingrid DDR3 core-visible physical range
/// `[platform.ddr.core_base, platform.ddr.core_end)` from generated
/// `ingrid_platform.zig` (64 MiB: `0x8000_0000..0x8400_0000`).
pub fn platformDdrRange() PhysRange {
    return .{
        .start = platform.ddr.core_base,
        .end = platform.ddr.core_end,
    };
}

const PageSizeU64: u64 = PageSize;

fn bitPos(idx: u32) struct { byte: usize, mask: u8 } {
    const bit: u3 = @truncate(idx); // low 3 bits (idx & 7)
    return .{
        .byte = @as(usize, idx >> 3),
        .mask = @as(u8, 1) << bit,
    };
}

fn isBitSet(bitmap: []const u8, idx: u32) bool {
    const pos = bitPos(idx);
    return (bitmap[pos.byte] & pos.mask) != 0;
}

fn setBit(bitmap: []u8, idx: u32) void {
    const pos = bitPos(idx);
    bitmap[pos.byte] |= pos.mask;
}

fn clearBit(bitmap: []u8, idx: u32) void {
    const pos = bitPos(idx);
    bitmap[pos.byte] &= ~pos.mask;
}

/// Freestanding physical page-frame allocator.
///
/// NOTE: Methods are intentionally unimplemented stubs for the post-acceptance
/// exercise. Replace the stub bodies and add any private fields needed while
/// preserving the public type names, error sets, and method signatures.
pub const Allocator = struct {
    managed: PhysRange = .{ .start = 0, .end = 0 },
    alloc_bitmap: []u8 = &.{},
    reserved_bitmap: []u8 = &.{},
    total_pages: u32 = 0,
    reserved_pages: u32 = 0,
    allocated_pages: u32 = 0,

    /// Compute the minimum number of metadata bytes required to manage
    /// `managed`. Validates `managed` according to the init range rules.
    pub fn requiredMetadataBytes(managed: PhysRange) InitError!usize {
        if (managed.start >= managed.end) return error.InvalidRange;
        if (managed.start % PageSize != 0 or managed.end % PageSize != 0) return error.UnalignedRange;
        const total_pages = (managed.end - managed.start) / PageSizeU64;
        if (total_pages > std.math.maxInt(u32)) return error.RangeTooLarge;

        const byte_count: usize = @intCast((total_pages + 7) / 8);
        return 2 * byte_count; // 2 bits per page (allocated + reserved)
    }

    /// Initialize an allocator over `managed` using caller-supplied `metadata`,
    /// marking every managed page touched by any range in `reserved` as
    /// permanently reserved.
    pub fn init(
        metadata: []u8,
        managed: PhysRange,
        reserved: []const PhysRange,
    ) InitError!Allocator {
        const required = try requiredMetadataBytes(managed);
        if (metadata.len < required) return error.MetadataTooSmall;

        const bitmap_bytes = required / 2;
        const alloc_bitmap = metadata[0..bitmap_bytes];
        const reserved_bitmap = metadata[bitmap_bytes..required];
        @memset(alloc_bitmap, 0);
        @memset(reserved_bitmap, 0);

        const total_pages: u32 = @intCast((managed.end - managed.start) / PageSizeU64);
        var reserved_pages: u32 = 0;

        for (reserved) |r| {
            if (r.start > r.end) return error.InvalidRange;
            if (r.start == r.end) continue; // empty no-op

            const intersect_start = @max(r.start, managed.start);
            const intersect_end = @min(r.end, managed.end);
            if (intersect_start >= intersect_end) continue; // outside managed

            // Subtract managed.start first so page offsets are 0-based and
            // cannot overflow u64 even near 0xFFFF_FFFF_FFFF_F000.
            const offset_start = intersect_start - managed.start;
            const offset_end = intersect_end - managed.start;
            const first_idx: u32 = @intCast(offset_start / PageSizeU64);
            const last_idx: u32 = @intCast((offset_end - 1) / PageSizeU64);

            var idx: u32 = first_idx;
            while (idx <= last_idx) : (idx += 1) {
                if (!isBitSet(reserved_bitmap, idx)) {
                    setBit(reserved_bitmap, idx);
                    reserved_pages += 1;
                }
            }
        }

        return .{
            .managed = managed,
            .alloc_bitmap = alloc_bitmap,
            .reserved_bitmap = reserved_bitmap,
            .total_pages = total_pages,
            .reserved_pages = reserved_pages,
            .allocated_pages = 0,
        };
    }

    /// Allocate the lowest-address (first-fit) contiguous run of `count` free
    /// pages whose physical `base` is aligned to `alignment_pages * PageSize`.
    pub fn allocRun(self: *Allocator, count: u32, alignment_pages: u32) AllocError!PageRun {
        if (count == 0) return error.InvalidCount;
        if (alignment_pages == 0 or !std.math.isPowerOfTwo(alignment_pages)) {
            return error.InvalidAlignment;
        }
        const free_pages = self.total_pages - self.reserved_pages - self.allocated_pages;
        if (count > free_pages) return error.OutOfMemory;

        // Compute the lowest physical address >= managed.start aligned to
        // alignment_pages * PageSize (power of two).
        const align_bytes: u64 = @as(u64, alignment_pages) * PageSizeU64;
        const rem: u64 = self.managed.start & (align_bytes - 1);
        const first_aligned_addr: u64 = if (rem == 0)
            self.managed.start
        else
            std.math.add(u64, self.managed.start, align_bytes - rem) catch return error.OutOfMemory;
        if (first_aligned_addr >= self.managed.end) return error.OutOfMemory;

        const first_idx: u64 = (first_aligned_addr - self.managed.start) / PageSizeU64;
        const max_start_idx: u64 = @as(u64, self.total_pages - count);
        const align_mask: u64 = @as(u64, alignment_pages) - 1;

        var candidate: u64 = first_idx;
        while (candidate <= max_start_idx) {
            const start_idx: u32 = @intCast(candidate);
            var blocked_offset: ?u32 = null;

            var k: u32 = 0;
            while (k < count) : (k += 1) {
                const idx = start_idx + k;
                if (isBitSet(self.reserved_bitmap, idx) or isBitSet(self.alloc_bitmap, idx)) {
                    blocked_offset = k;
                    break;
                }
            }

            if (blocked_offset) |k_bad| {
                // Skip past the blocked page to the next aligned candidate.
                const step: u64 = (@as(u64, k_bad) + 1 + align_mask) & ~align_mask;
                candidate += step;
            } else {
                k = 0;
                while (k < count) : (k += 1) {
                    setBit(self.alloc_bitmap, start_idx + k);
                }
                self.allocated_pages += count;
                return .{
                    .base = self.managed.start + candidate * PageSizeU64,
                    .count = count,
                };
            }
        }

        return error.OutOfMemory;
    }

    /// Atomically validate and free a contiguous run of previously allocated
    /// pages. On any error, allocator state and `stats()` remain unchanged.
    pub fn freeRun(self: *Allocator, run: PageRun) FreeError!void {
        if (run.count == 0) return error.InvalidRun;
        if (run.base % PageSizeU64 != 0) return error.UnalignedAddress;
        if (run.base < self.managed.start or run.base >= self.managed.end) {
            return error.OutOfRange;
        }

        const byte_len = std.math.mul(u64, @as(u64, run.count), PageSizeU64) catch return error.OutOfRange;
        const end_addr = std.math.add(u64, run.base, byte_len) catch return error.OutOfRange;
        if (end_addr > self.managed.end) return error.OutOfRange;

        const start_idx: u32 = @intCast((run.base - self.managed.start) / PageSizeU64);

        // Pass 1 & 2: validate the entire run before mutating anything (atomic).
        var k: u32 = 0;
        while (k < run.count) : (k += 1) {
            if (isBitSet(self.reserved_bitmap, start_idx + k)) return error.ReservedPage;
        }
        k = 0;
        while (k < run.count) : (k += 1) {
            if (!isBitSet(self.alloc_bitmap, start_idx + k)) return error.NotAllocated;
        }

        // Pass 3: commit free.
        k = 0;
        while (k < run.count) : (k += 1) {
            clearBit(self.alloc_bitmap, start_idx + k);
        }
        self.allocated_pages -= run.count;
    }

    /// Return current page accounting counters.
    pub fn stats(self: *const Allocator) Stats {
        return .{
            .total_pages = self.total_pages,
            .free_pages = self.total_pages - self.reserved_pages - self.allocated_pages,
            .reserved_pages = self.reserved_pages,
            .allocated_pages = self.allocated_pages,
        };
    }
};

// ---------------------------------------------------------------------------
// Default host test suite (`zig build test` / `ninja test-kernel-host`):
// Verifies ONLY the compile-time public API contract and declarative platform
// range so default CI remains green both before and after the exercise is
// implemented. Behavioral contract tests live in `frame_alloc_test.zig`
// (`zig build test-frame-alloc`).
// ---------------------------------------------------------------------------

test "frame_alloc public API signatures and types" {
    try std.testing.expectEqual(@as(usize, 4096), PageSize);
    try std.testing.expectEqual(u64, PhysAddr);

    // Verify exact field types of public structs.
    const r = PhysRange{ .start = 0, .end = PageSize };
    try std.testing.expectEqual(@as(PhysAddr, 0), r.start);
    try std.testing.expectEqual(@as(PhysAddr, PageSize), r.end);

    const run = PageRun{ .base = PageSize, .count = 1 };
    try std.testing.expectEqual(@as(PhysAddr, PageSize), run.base);
    try std.testing.expectEqual(@as(u32, 1), run.count);

    const st = Stats{
        .total_pages = 16,
        .free_pages = 10,
        .reserved_pages = 4,
        .allocated_pages = 2,
    };
    try std.testing.expectEqual(st.total_pages, st.free_pages + st.reserved_pages + st.allocated_pages);

    // Verify exact method function signatures on Allocator.
    const RequiredFn = fn (PhysRange) InitError!usize;
    const InitFn = fn ([]u8, PhysRange, []const PhysRange) InitError!Allocator;
    const AllocFn = fn (*Allocator, u32, u32) AllocError!PageRun;
    const FreeFn = fn (*Allocator, PageRun) FreeError!void;
    const StatsFn = fn (*const Allocator) Stats;

    comptime {
        if (@TypeOf(Allocator.requiredMetadataBytes) != RequiredFn) @compileError("requiredMetadataBytes signature mismatch");
        if (@TypeOf(Allocator.init) != InitFn) @compileError("init signature mismatch");
        if (@TypeOf(Allocator.allocRun) != AllocFn) @compileError("allocRun signature mismatch");
        if (@TypeOf(Allocator.freeRun) != FreeFn) @compileError("freeRun signature mismatch");
        if (@TypeOf(Allocator.stats) != StatsFn) @compileError("stats signature mismatch");
    }
}

test "frame_alloc platformDdrRange matches generated ingrid_platform.zig" {
    const ddr = platformDdrRange();
    try std.testing.expectEqual(@as(PhysAddr, platform.ddr.core_base), ddr.start);
    try std.testing.expectEqual(@as(PhysAddr, platform.ddr.core_end), ddr.end);
    try std.testing.expectEqual(@as(PhysAddr, 0), ddr.start % PageSize);
    try std.testing.expectEqual(@as(PhysAddr, 0), ddr.end % PageSize);
    try std.testing.expectEqual(@as(u64, platform.ddr.size / PageSize), (ddr.end - ddr.start) / PageSize);
}
