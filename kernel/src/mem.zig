//! Explicit split BRAM + DDR3 memory ownership, stack guard canary, and
//! kernel heap.
//!
//! Enforces three invariants across Ingrid's split memory architecture:
//!   1. Resident bootloader `[0x0000, 0x4000)` in 32 KiB shared BRAM is
//!      validated as non-overlapping and never exposed as a writable handle.
//!   2. Shared HPS<->core BRAM regions (`handoff`, `result`, `ipc` in
//!      `[0x4000, 0x8000)`) are accessed strictly through explicit volatile
//!      handles (`HandoffView`, `ResultWriter`, `SharedRegion`) so normal
//!      Zig slices/heap allocations can never alias or reorder across dual-port
//!      HPS accesses.
//!   3. Kernel-private DDR3 main memory `[0x8000_0000, 0x8400_0000)` (64 MiB)
//!      is explicitly partitioned into image, `FixedBufferAllocator`-backed
//!      `KernelHeap`, 64 B `StackGuard`, and 8 KiB top-of-DDR stack, handed out
//!      once by `init()`.

const std = @import("std");
const handoff_mod = @import("handoff.zig");
const mmio = @import("mmio.zig");
const platform = @import("platform");

pub const min_heap_bytes: u64 = 4096;
pub const min_stack_guard_bytes: u64 = 64;
pub const stack_guard_magic: u64 = 0xA55A_5AA5_C33C_3CC3;
const guard_step_mix: u64 = 0x9E37_79B9_7F4A_7C15;

pub const Region = struct {
    base: u64,
    size: u64,

    pub fn end(self: Region) u64 {
        return self.base + self.size;
    }

    pub fn containsRegion(self: Region, inner: Region) bool {
        if (inner.base < self.base) return false;
        if (inner.size > self.size) return false;
        return inner.base - self.base <= self.size - inner.size;
    }

    pub fn overlaps(self: Region, other: Region) bool {
        if (self.size == 0 or other.size == 0) return false;
        return self.base < other.end() and other.base < self.end();
    }
};

pub const Layout = struct {
    boot: Region,
    handoff: Region,
    result: Region,
    m2s_events: Region,
    ipc: Region,
    image: Region,
    heap: Region,
    stack_guard: Region,
    stack: Region,
};

pub const LayoutError = error{
    EmptyRegion,
    UnalignedRegion,
    OutOfBram,
    OutOfDdr,
    OutOfExpectedWindow,
    RegionOverlap,
    GuardTooSmall,
    HeapTooSmall,
    AlreadyInitialized,
};

pub const AccessError = error{
    OutOfBounds,
    UnalignedOffset,
    UnalignedLength,
};

fn isAligned(value: u64, alignment: u64) bool {
    return (value & (alignment - 1)) == 0;
}

/// Pure split BRAM + DDR layout validator (used both at boot and in host unit tests).
pub fn validateLayout(layout: Layout, bram: Region, ddr: Region) LayoutError!void {
    if (bram.size == 0 or ddr.size == 0) return error.EmptyRegion;
    if (bram.overlaps(ddr)) return error.RegionOverlap;

    const reserved = Region{
        .base = platform.reserved_base,
        .size = platform.reserved_size,
    };
    const payload = Region{
        .base = platform.payload_base,
        .size = platform.payload_size,
    };
    const bram_regions = [_]Region{
        layout.boot,
        layout.handoff,
        layout.result,
        layout.m2s_events,
        layout.ipc,
    };
    const ddr_regions = [_]Region{
        layout.image,
        layout.heap,
        layout.stack_guard,
        layout.stack,
    };
    const all_regions = [_]Region{
        layout.boot,
        layout.handoff,
        layout.result,
        layout.m2s_events,
        layout.ipc,
        layout.image,
        layout.heap,
        layout.stack_guard,
        layout.stack,
    };

    for (bram_regions) |r| {
        if (r.size == 0) return error.EmptyRegion;
        if (!bram.containsRegion(r)) return error.OutOfBram;
    }
    for (ddr_regions) |r| {
        if (r.size == 0) return error.EmptyRegion;
        if (!ddr.containsRegion(r)) return error.OutOfDdr;
    }

    // Sub-window containment checks.
    if (!reserved.containsRegion(layout.handoff) or
        !reserved.containsRegion(layout.result) or
        !reserved.containsRegion(layout.m2s_events) or
        !reserved.containsRegion(layout.ipc))
    {
        return error.OutOfExpectedWindow;
    }
    if (!payload.containsRegion(layout.image) or
        !payload.containsRegion(layout.heap) or
        !payload.containsRegion(layout.stack_guard) or
        !payload.containsRegion(layout.stack))
    {
        return error.OutOfExpectedWindow;
    }

    // Alignment invariants (8 B for shared BRAM windows; 16 B for DDR heap/guard/stack).
    for (bram_regions) |r| {
        if (!isAligned(r.base, 8) or !isAligned(r.size, 8)) return error.UnalignedRegion;
    }
    for ([_]Region{ layout.heap, layout.stack_guard, layout.stack }) |r| {
        if (!isAligned(r.base, 16) or !isAligned(r.size, 16)) return error.UnalignedRegion;
    }
    if (layout.stack_guard.size < min_stack_guard_bytes) return error.GuardTooSmall;
    if (layout.heap.size < min_heap_bytes) return error.HeapTooSmall;
    if (layout.stack_guard.end() != layout.stack.base) return error.OutOfExpectedWindow;

    // Pairwise non-overlap across all 8 regions (BRAM + DDR).
    for (all_regions, 0..) |a, i| {
        var j: usize = i + 1;
        while (j < all_regions.len) : (j += 1) {
            if (a.overlaps(all_regions[j])) return error.RegionOverlap;
        }
    }
}

fn guardWordPattern(index: usize) u64 {
    return stack_guard_magic ^ (@as(u64, @intCast(index)) *% guard_step_mix);
}

/// Software canary band immediately below `_kernel_stack_bottom`.
pub const StackGuard = struct {
    words: []volatile u64,

    pub fn initFromSlice(words: []volatile u64) StackGuard {
        for (words, 0..) |*slot, i| {
            slot.* = guardWordPattern(i);
        }
        return .{ .words = words };
    }

    pub fn isIntact(self: StackGuard) bool {
        for (self.words, 0..) |*slot, i| {
            if (slot.* != guardWordPattern(i)) return false;
        }
        return true;
    }

    pub fn base(self: StackGuard) u64 {
        return @intFromPtr(self.words.ptr);
    }

    pub fn size(self: StackGuard) u64 {
        return @as(u64, @intCast(self.words.len)) * @sizeOf(u64);
    }
};

/// Read-only volatile handle for the bootloader handoff window (`0x4000..0x403F`).
pub const HandoffView = struct {
    region: Region,

    pub fn read(self: HandoffView) handoff_mod.Record {
        return handoff_mod.readFrom(self.region.base);
    }

    pub fn readValidated(self: HandoffView) handoff_mod.ValidationError!handoff_mod.Record {
        const rec = self.read();
        try handoff_mod.validate(rec);
        return rec;
    }
};

/// Kernel-owned volatile writer for the RESULT evidence window (`0x4040..0x407F`).
pub const ResultWriter = struct {
    region: Region,

    pub fn writeMagic(self: ResultWriter, magic: u64) void {
        mmio.write64(self.region.base + platform.result.magic_offset, magic);
    }

    pub fn writeOk(self: ResultWriter) void {
        self.writeMagic(platform.result.magic);
    }

    pub fn writePanic(self: ResultWriter) void {
        self.writeMagic(handoff_mod.panic_magic);
    }

    pub fn writeCounter(self: ResultWriter, counter: u64) void {
        mmio.write64(self.region.base + platform.result.counter_offset, counter);
    }

    pub fn writeDdrEvidence(
        self: ResultWriter,
        live_pc: u64,
        live_sp: u64,
        heap_base: u64,
        heap_size: u64,
    ) void {
        mmio.write64(self.region.base + 0x20, live_pc);
        mmio.write64(self.region.base + 0x28, live_sp);
        mmio.write64(self.region.base + 0x30, heap_base);
        mmio.write64(self.region.base + 0x38, heap_size);
    }
};

/// Single-owner volatile handle for dual-port shared BRAM (`ipc`, `0x5000..0x7FFF`).
///
/// Never exposes a plain `[]u8` slice so compiler optimizations cannot cache,
/// reorder, or coalesce accesses against concurrent HPS port-s1 activity.
/// Subsystems carve exclusive sub-regions via `split(prefix_len)`.
pub const SharedRegion = struct {
    region: Region,

    pub fn base(self: SharedRegion) u64 {
        return self.region.base;
    }

    pub fn size(self: SharedRegion) u64 {
        return self.region.size;
    }

    pub fn end(self: SharedRegion) u64 {
        return self.region.end();
    }

    fn checkRange(self: SharedRegion, offset: u64, len: u64) AccessError!u64 {
        if (offset > self.region.size or len > self.region.size - offset) {
            return error.OutOfBounds;
        }
        return self.region.base + offset;
    }

    pub fn readU32(self: SharedRegion, offset: u64) AccessError!u32 {
        if (!isAligned(offset, 4)) return error.UnalignedOffset;
        const addr = try self.checkRange(offset, 4);
        return mmio.read32(addr);
    }

    pub fn writeU32(self: SharedRegion, offset: u64, value: u32) AccessError!void {
        if (!isAligned(offset, 4)) return error.UnalignedOffset;
        const addr = try self.checkRange(offset, 4);
        mmio.write32(addr, value);
    }

    pub fn readU64(self: SharedRegion, offset: u64) AccessError!u64 {
        if (!isAligned(offset, 8)) return error.UnalignedOffset;
        const addr = try self.checkRange(offset, 8);
        return mmio.read64(addr);
    }

    pub fn writeU64(self: SharedRegion, offset: u64, value: u64) AccessError!void {
        if (!isAligned(offset, 8)) return error.UnalignedOffset;
        const addr = try self.checkRange(offset, 8);
        mmio.write64(addr, value);
    }

    pub fn readBytes(self: SharedRegion, offset: u64, out: []u8) AccessError!void {
        const addr = try self.checkRange(offset, @intCast(out.len));
        for (out, 0..) |*dst, i| {
            dst.* = mmio.read8(addr + @as(u64, @intCast(i)));
        }
    }

    pub fn writeBytes(self: SharedRegion, offset: u64, data: []const u8) AccessError!void {
        const addr = try self.checkRange(offset, @intCast(data.len));
        for (data, 0..) |b, i| {
            mmio.write8(addr + @as(u64, @intCast(i)), b);
        }
    }

    /// Exclusively carve an 8-byte-aligned prefix off the front of this region,
    /// shrinking `self` so the two resulting handles never overlap.
    pub fn split(self: *SharedRegion, prefix_len: u64) AccessError!SharedRegion {
        if (prefix_len == 0 or !isAligned(prefix_len, 8)) return error.UnalignedLength;
        if (prefix_len > self.region.size) return error.OutOfBounds;
        const prefix = Region{
            .base = self.region.base,
            .size = prefix_len,
        };
        self.region = .{
            .base = self.region.base + prefix_len,
            .size = self.region.size - prefix_len,
        };
        return .{ .region = prefix };
    }
};

/// Kernel heap backed by `std.heap.FixedBufferAllocator` over kernel-private
/// BRAM `[_kernel_heap_start, _kernel_heap_end)`. Richer allocators (free-list,
/// slab/pools) can be layered directly on top of this allocator.
pub const KernelHeap = struct {
    fba: std.heap.FixedBufferAllocator,
    region: Region,

    pub fn initBuffer(buf: []u8) KernelHeap {
        return .{
            .fba = std.heap.FixedBufferAllocator.init(buf),
            .region = .{
                .base = @intFromPtr(buf.ptr),
                .size = @intCast(buf.len),
            },
        };
    }

    pub fn allocator(self: *KernelHeap) std.mem.Allocator {
        return self.fba.allocator();
    }

    pub fn capacity(self: *const KernelHeap) usize {
        return self.fba.buffer.len;
    }

    pub fn used(self: *const KernelHeap) usize {
        return self.fba.end_index;
    }

    pub fn remaining(self: *const KernelHeap) usize {
        return self.fba.buffer.len - self.fba.end_index;
    }

    pub fn reset(self: *KernelHeap) void {
        self.fba.reset();
    }
};

pub const MemoryHandles = struct {
    layout: Layout,
    handoff: HandoffView,
    result: ResultWriter,
    m2s_events: SharedRegion,
    ipc: SharedRegion,
    heap: KernelHeap,
    stack_guard: StackGuard,
};

var initialized: bool = false;

extern const _kernel_image_start: u8;
extern const _kernel_image_end: u8;
extern var _kernel_heap_start: u8;
extern const _kernel_heap_end: u8;
extern var _kernel_stack_guard_bottom: u64;
extern const _kernel_stack_guard_top: u64;
extern const _kernel_stack_bottom: u8;
extern const _kernel_stack_top: u8;

/// Construct the live kernel memory layout from linker symbols and generated
/// platform constants. Only callable on the freestanding kernel target where
/// `kernel/link.ld` provides the `_kernel_*` symbols.
pub fn liveLayout() Layout {
    const img_start: u64 = @intFromPtr(&_kernel_image_start);
    const img_end: u64 = @intFromPtr(&_kernel_image_end);
    const heap_start: u64 = @intFromPtr(&_kernel_heap_start);
    const heap_end: u64 = @intFromPtr(&_kernel_heap_end);
    const guard_bottom: u64 = @intFromPtr(&_kernel_stack_guard_bottom);
    const guard_top: u64 = @intFromPtr(&_kernel_stack_guard_top);
    const stack_bottom: u64 = @intFromPtr(&_kernel_stack_bottom);
    const stack_top: u64 = @intFromPtr(&_kernel_stack_top);

    return .{
        .boot = .{ .base = platform.boot_base, .size = platform.boot_size },
        .handoff = .{ .base = platform.handoff.base, .size = platform.handoff.size },
        .result = .{ .base = platform.result.base, .size = platform.result.size },
        .m2s_events = .{ .base = platform.m2s_events.base, .size = platform.m2s_events.size },
        .ipc = .{ .base = platform.ipc.base, .size = platform.ipc.size },
        .image = .{ .base = img_start, .size = img_end - img_start },
        .heap = .{ .base = heap_start, .size = heap_end - heap_start },
        .stack_guard = .{ .base = guard_bottom, .size = guard_top - guard_bottom },
        .stack = .{ .base = stack_bottom, .size = stack_top - stack_bottom },
    };
}

/// Initialize the kernel memory subsystem once at boot: validate split BRAM
/// and DDR partitions, arm the 64 B DDR stack guard canary, and return
/// single-owner handles.
pub fn init() LayoutError!MemoryHandles {
    if (initialized) return error.AlreadyInitialized;

    const bram = Region{ .base = platform.bram_base, .size = platform.bram_size };
    const ddr = Region{ .base = platform.ddr_core_base, .size = platform.ddr_size };
    const layout = liveLayout();
    try validateLayout(layout, bram, ddr);

    const guard_ptr: [*]volatile u64 = @ptrFromInt(layout.stack_guard.base);
    const guard_len: usize = @intCast(layout.stack_guard.size / @sizeOf(u64));
    const stack_guard = StackGuard.initFromSlice(guard_ptr[0..guard_len]);

    const heap_ptr: [*]u8 = @ptrFromInt(layout.heap.base);
    const heap_len: usize = @intCast(layout.heap.size);
    const heap = KernelHeap.initBuffer(heap_ptr[0..heap_len]);

    initialized = true;

    return .{
        .layout = layout,
        .handoff = .{ .region = layout.handoff },
        .result = .{ .region = layout.result },
        .m2s_events = .{ .region = layout.m2s_events },
        .ipc = .{ .region = layout.ipc },
        .heap = heap,
        .stack_guard = stack_guard,
    };
}

// ---------------------------------------------------------------------------
// Host unit tests (`ninja -f build/build.ninja test-kernel-host`)
// ---------------------------------------------------------------------------

fn sampleValidLayout() Layout {
    const img_size: u64 = 0x8000;
    const guard_size: u64 = 64;
    const stack_size: u64 = 8192;
    const heap_base = platform.payload_base + img_size;
    const guard_base = platform.payload_end - stack_size - guard_size;
    return .{
        .boot = .{ .base = platform.boot_base, .size = platform.boot_size },
        .handoff = .{ .base = platform.handoff.base, .size = platform.handoff.size },
        .result = .{ .base = platform.result.base, .size = platform.result.size },
        .m2s_events = .{ .base = platform.m2s_events.base, .size = platform.m2s_events.size },
        .ipc = .{ .base = platform.ipc.base, .size = platform.ipc.size },
        .image = .{ .base = platform.payload_base, .size = img_size },
        .heap = .{ .base = heap_base, .size = guard_base - heap_base },
        .stack_guard = .{ .base = guard_base, .size = guard_size },
        .stack = .{ .base = platform.payload_end - stack_size, .size = stack_size },
    };
}

test "validateLayout accepts canonical split BRAM + DDR layout" {
    const bram = Region{ .base = platform.bram_base, .size = platform.bram_size };
    const ddr = Region{ .base = platform.ddr_core_base, .size = platform.ddr_size };
    try validateLayout(sampleValidLayout(), bram, ddr);
}

test "validateLayout rejects overlaps, cross-window placement, alignment, and undersized regions" {
    const bram = Region{ .base = platform.bram_base, .size = platform.bram_size };
    const ddr = Region{ .base = platform.ddr_core_base, .size = platform.ddr_size };

    // IPC overlapping result.
    var bad = sampleValidLayout();
    bad.ipc = .{ .base = platform.result.base + 0x20, .size = 0x1000 };
    try std.testing.expectError(error.RegionOverlap, validateLayout(bad, bram, ddr));

    // IPC placed outside BRAM (in DDR).
    bad = sampleValidLayout();
    bad.ipc = .{ .base = platform.ddr_core_base + 0x1000, .size = 0x1000 };
    try std.testing.expectError(error.OutOfBram, validateLayout(bad, bram, ddr));

    // Heap overlapping stack guard.
    bad = sampleValidLayout();
    bad.heap.size += 16;
    try std.testing.expectError(error.RegionOverlap, validateLayout(bad, bram, ddr));

    // Unaligned heap start.
    bad = sampleValidLayout();
    bad.heap.base += 8;
    bad.heap.size -= 8;
    try std.testing.expectError(error.UnalignedRegion, validateLayout(bad, bram, ddr));

    // Heap placed in BRAM bootloader window.
    bad = sampleValidLayout();
    bad.heap = .{ .base = platform.boot_base + 0x1000, .size = 0x2000 };
    try std.testing.expectError(error.OutOfDdr, validateLayout(bad, bram, ddr));

    // Guard smaller than 64 B.
    bad = sampleValidLayout();
    bad.stack_guard = .{ .base = bad.stack.base - 32, .size = 32 };
    try std.testing.expectError(error.GuardTooSmall, validateLayout(bad, bram, ddr));

    // Heap smaller than 4 KiB.
    bad = sampleValidLayout();
    bad.heap.size = 2048;
    try std.testing.expectError(error.HeapTooSmall, validateLayout(bad, bram, ddr));
}

test "StackGuard writes sentinel words and detects corruption" {
    var backing: [8]u64 align(16) = @splat(0);
    const guard = StackGuard.initFromSlice(@ptrCast(&backing));
    try std.testing.expect(guard.isIntact());
    try std.testing.expectEqual(@as(u64, 64), guard.size());

    // Simulate a 1-byte overflow touching the top guard word.
    backing[7] ^= 1;
    try std.testing.expect(!guard.isIntact());
}

test "SharedRegion enforces bounds, alignment, and exclusive split" {
    var backing: [64]u8 align(8) = @splat(0);
    var ipc = SharedRegion{
        .region = .{ .base = @intFromPtr(&backing), .size = backing.len },
    };

    try ipc.writeU64(0, 0x1122_3344_5566_7788);
    try std.testing.expectEqual(@as(u64, 0x1122_3344_5566_7788), try ipc.readU64(0));

    try ipc.writeU32(4, 0xDEAD_BEEF);
    try std.testing.expectEqual(@as(u32, 0xDEAD_BEEF), try ipc.readU32(4));
    try std.testing.expectError(error.UnalignedOffset, ipc.readU32(2));
    try std.testing.expectError(error.UnalignedOffset, ipc.writeU32(6, 0));
    try std.testing.expectError(error.OutOfBounds, ipc.readU32(64));

    try std.testing.expectError(error.UnalignedOffset, ipc.readU64(4));
    try std.testing.expectError(error.UnalignedOffset, ipc.writeU64(60, 0));
    try std.testing.expectError(error.OutOfBounds, ipc.readU64(64));
    try std.testing.expectError(error.OutOfBounds, ipc.writeU64(64, 0));

    var rx_ring = try ipc.split(24);
    try std.testing.expectEqual(@as(u64, 24), rx_ring.size());
    try std.testing.expectEqual(@as(u64, 40), ipc.size());
    try std.testing.expect(!rx_ring.region.overlaps(ipc.region));

    try rx_ring.writeBytes(0, "INGRID");
    var readback: [6]u8 = undefined;
    try rx_ring.readBytes(0, &readback);
    try std.testing.expectEqualStrings("INGRID", &readback);
    try std.testing.expectError(error.OutOfBounds, rx_ring.readU64(24));
    try std.testing.expectError(error.UnalignedLength, ipc.split(5));
    try std.testing.expectError(error.OutOfBounds, ipc.split(48));
}

test "KernelHeap wraps FixedBufferAllocator with accounting and reset" {
    var backing: [256]u8 align(16) = undefined;
    var heap = KernelHeap.initBuffer(&backing);
    try std.testing.expectEqual(@as(usize, 256), heap.capacity());
    try std.testing.expectEqual(@as(usize, 0), heap.used());
    try std.testing.expectEqual(@as(usize, 256), heap.remaining());

    const alloc = heap.allocator();
    const nums = try alloc.alloc(u64, 8);
    for (nums, 0..) |*n, i| n.* = @as(u64, @intCast(i)) * 3 + 1;
    try std.testing.expectEqual(@as(u64, 22), nums[7]);
    try std.testing.expect(heap.used() >= 64);

    try std.testing.expectError(error.OutOfMemory, alloc.alloc(u8, 256));

    heap.reset();
    try std.testing.expectEqual(@as(usize, 0), heap.used());
    try std.testing.expectEqual(@as(usize, 256), heap.remaining());
}
