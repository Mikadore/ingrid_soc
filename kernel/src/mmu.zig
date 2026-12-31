//! RV64 Sv39 Virtual Memory Interface & Exercise Stubs (`ingrid_spade_mmu`).
//!
//! Matches Ingrid's exact hardware MMU contract (`src/mmu.spade`):
//!   - **Modes:** `satp.MODE = 0` (Bare) and `8` (Sv39, 3-level radix-512).
//!   - **Canonical 39-bit VAs:** `va[63:39]` must all equal `va[38]`.
//!   - **Page sizes:** 4 KiB (`kib4`, L0), 2 MiB (`mib2`, L1), 1 GiB (`gib1`, L2).
//!   - **32-bit PA width (`ADDR_WIDTH = 32`):** valid PPNs fit in 20 bits
//!     (`ppn >> 20 == 0`); any larger PA raises `AccessFault` in hardware.
//!   - **Svade A/D policy:** Ingrid's PTW is strictly read-only. Leaf PTEs MUST
//!     set `a = true` (and `d = true` for writable pages) unless deliberately
//!     using A/D faults; non-leaf PTEs MUST keep `a = false, d = false, u = false`.
//!   - **ASIDLEN = 0:** `satp.asid` is always `0`. Use `arch.sfenceVmaNonGlobal()`
//!     on user context switches to preserve `G = 1` kernel TLB entries.
//!
//! ## Exercise Structure
//!
//! All data types (`VirtAddr`, `Pte`, `PageTable`, `Satp`, `MapFlags`,
//! `PhysMap`, `FrameSource`) are fully defined and verified by default CI
//! (`ninja test-kernel-host`). The `AddressSpace` tree-mutation/lookup methods
//! (`init`, `map`, `unmap`, `setFlags`, `translate`) are intentional stubs
//! returning `error.Unimplemented` for you to implement against the standalone
//! host contract suite (`kernel/src/mmu_test.zig`):
//!
//! ```sh
//! cd kernel && ../toolchain/zig-0.17.1/zig build test-mmu
//! cd kernel && ../toolchain/zig-0.17.1/zig build check-mmu-freestanding
//! ```

const std = @import("std");
const fa = @import("frame_alloc.zig");

pub const PhysAddr = fa.PhysAddr;
pub const PageSize: u64 = 4096;
pub const MegapageSize: u64 = 2 * 1024 * 1024;
pub const GigapageSize: u64 = 1024 * 1024 * 1024;

/// Maximum 32-bit physical address space supported by `ingrid_spade_mmu`.
pub const max_phys_addr_exclusive: u64 = @as(u64, 1) << 32;
pub const max_ppn_32bit: u44 = (@as(u44, 1) << 20) - 1;

pub const PageLevel = enum(u2) {
    kib4 = 0, // L0: 4 KiB
    mib2 = 1, // L1: 2 MiB megapage
    gib1 = 2, // L2: 1 GiB gigapage

    pub fn byteSize(self: PageLevel) u64 {
        return switch (self) {
            .kib4 => PageSize,
            .mib2 => MegapageSize,
            .gib1 => GigapageSize,
        };
    }
};

/// 39-bit canonical Sv39 virtual address layout.
pub const VirtAddr = packed struct(u64) {
    offset: u12,
    vpn0: u9,
    vpn1: u9,
    vpn2: u9,
    sign: u25,

    pub fn fromU64(raw: u64) VirtAddr {
        return @bitCast(raw);
    }

    pub fn toU64(self: VirtAddr) u64 {
        return @bitCast(self);
    }

    /// True iff `va[63:39]` all equal `va[38]` (canonical Sv39 VA).
    pub fn isCanonical(self: VirtAddr) bool {
        const bit38: u1 = @truncate(self.vpn2 >> 8);
        return if (bit38 == 1) self.sign == 0x1FF_FFFF else self.sign == 0;
    }

    pub fn vpn(self: VirtAddr, level: PageLevel) u9 {
        return switch (level) {
            .kib4 => self.vpn0,
            .mib2 => self.vpn1,
            .gib1 => self.vpn2,
        };
    }
};

/// Architectural 64-bit Sv39 Page Table Entry (RISC-V Priv Spec §4.4.1).
pub const Pte = packed struct(u64) {
    v: bool = false,
    r: bool = false,
    w: bool = false,
    x: bool = false,
    u: bool = false,
    g: bool = false,
    a: bool = false,
    d: bool = false,
    rsw: u2 = 0,
    ppn: u44 = 0,
    reserved: u10 = 0,

    pub fn isLeaf(self: Pte) bool {
        return self.v and (self.r or self.x);
    }

    pub fn isBranch(self: Pte) bool {
        return self.v and !self.r and !self.w and !self.x;
    }

    pub fn physAddr(self: Pte) PhysAddr {
        return @as(PhysAddr, self.ppn) << 12;
    }

    /// Construct a valid non-leaf branch PTE pointing to a 4 KiB child table.
    /// Enforces `a = false, d = false, u = false` (required by `src/mmu.spade`).
    pub fn fromBranch(table_phys: PhysAddr) MmuError!Pte {
        if ((table_phys & (PageSize - 1)) != 0) return error.UnalignedAddress;
        if (table_phys >= max_phys_addr_exclusive) return error.PhysAddrOutOfRange;
        return .{
            .v = true,
            .ppn = @intCast(table_phys >> 12),
        };
    }

    /// Construct a valid leaf PTE for `level`, enforcing Ingrid's hardware rules:
    ///   - 32-bit PA (`pa < 4 GiB`) and level alignment (4 KiB / 2 MiB / 1 GiB)
    ///   - No reserved `W=1, R=0` encoding
    ///   - At least one of `R` or `X` set (otherwise it would decode as a branch)
    pub fn fromLeaf(pa: PhysAddr, level: PageLevel, flags: MapFlags) MmuError!Pte {
        if (flags.w and !flags.r) return error.InvalidPermissions;
        if (!flags.r and !flags.x) return error.InvalidPermissions;
        const align_mask = level.byteSize() - 1;
        if ((pa & align_mask) != 0) return error.UnalignedAddress;
        if (pa >= max_phys_addr_exclusive) return error.PhysAddrOutOfRange;
        return .{
            .v = true,
            .r = flags.r,
            .w = flags.w,
            .x = flags.x,
            .u = flags.u,
            .g = flags.g,
            .a = flags.a,
            .d = flags.d,
            .rsw = flags.rsw,
            .ppn = @intCast(pa >> 12),
        };
    }
};

/// 4 KiB Sv39 page table (512 x 8-byte PTEs).
pub const PageTable = extern struct {
    entries: [512]Pte align(4096),
};

pub const SatpMode = enum(u4) {
    bare = 0,
    sv39 = 8,
};

pub const Satp = packed struct(u64) {
    ppn: u44 = 0,
    asid: u16 = 0,
    mode: SatpMode = .bare,

    pub fn sv39(root_phys: PhysAddr) MmuError!Satp {
        if ((root_phys & (PageSize - 1)) != 0) return error.UnalignedAddress;
        if (root_phys >= max_phys_addr_exclusive) return error.PhysAddrOutOfRange;
        return .{
            .ppn = @intCast(root_phys >> 12),
            .asid = 0,
            .mode = .sv39,
        };
    }

    pub fn toU64(self: Satp) u64 {
        return @bitCast(self);
    }
};

pub const MapFlags = struct {
    r: bool = false,
    w: bool = false,
    x: bool = false,
    u: bool = false,
    g: bool = false,
    /// Pre-set `A=1` by default for Ingrid's Svade (read-only PTW) policy.
    a: bool = true,
    /// Pre-set `D` to match `w` by default for Ingrid's Svade policy; set to
    /// `false` explicitly if implementing software dirty-page tracking.
    d: bool = false,
    rsw: u2 = 0,

    pub const kernel_rx: MapFlags = .{ .r = true, .x = true, .g = true, .a = true };
    pub const kernel_ro: MapFlags = .{ .r = true, .g = true, .a = true };
    pub const kernel_rw: MapFlags = .{ .r = true, .w = true, .g = true, .a = true, .d = true };
    pub const mmio_rw: MapFlags = .{ .r = true, .w = true, .g = true, .a = true, .d = true };
    pub const user_rx: MapFlags = .{ .r = true, .x = true, .u = true, .a = true };
    pub const user_ro: MapFlags = .{ .r = true, .u = true, .a = true };
    pub const user_rw: MapFlags = .{ .r = true, .w = true, .u = true, .a = true, .d = true };
};

pub const Translation = struct {
    phys: PhysAddr,
    level: PageLevel,
    pte: Pte,
};

pub const MmuError = error{
    NonCanonicalVirtAddr,
    UnalignedAddress,
    PhysAddrOutOfRange,
    InvalidPermissions,
    AlreadyMapped,
    SuperpageConflict,
    NotMapped,
    OutOfMemory,
    Unimplemented,
};

/// Linear physical-to-virtual direct map used by S-mode (and host tests) to
/// read/write page-table frames after Sv39 is enabled:
///   - Identity map on Ingrid: `offset = 0`
///   - Higher-Half Direct Map: `offset = 0xFFFF_FFC0_0000_0000`
///   - Host unit tests:        `offset = @intFromPtr(buf.ptr) -% fake_ddr_base`
pub const PhysMap = struct {
    offset: u64 = 0,

    pub inline fn physToVirt(self: PhysMap, pa: PhysAddr) u64 {
        return pa +% self.offset;
    }

    pub inline fn tableFromPhys(self: PhysMap, table_phys: PhysAddr) *PageTable {
        return @ptrFromInt(self.physToVirt(table_phys));
    }
};

/// Minimal 4 KiB frame-allocator adapter so `AddressSpace` works identically
/// with `frame_alloc.Allocator` on Ingrid and mock frame pools in host tests.
pub const FrameSource = struct {
    ctx: *anyopaque,
    allocFrameFn: *const fn (ctx: *anyopaque) error{OutOfMemory}!PhysAddr,
    freeFrameFn: *const fn (ctx: *anyopaque, phys: PhysAddr) void,

    pub fn allocFrame(self: FrameSource) error{OutOfMemory}!PhysAddr {
        return self.allocFrameFn(self.ctx);
    }

    pub fn freeFrame(self: FrameSource, phys: PhysAddr) void {
        self.freeFrameFn(self.ctx, phys);
    }

    pub fn fromFrameAllocator(alloc: *fa.Allocator) FrameSource {
        const Adapter = struct {
            fn doAlloc(ctx: *anyopaque) error{OutOfMemory}!PhysAddr {
                const a: *fa.Allocator = @ptrCast(@alignCast(ctx));
                const run = a.allocRun(1, 1) catch return error.OutOfMemory;
                return run.base;
            }
            fn doFree(ctx: *anyopaque, phys: PhysAddr) void {
                const a: *fa.Allocator = @ptrCast(@alignCast(ctx));
                a.freeRun(.{ .base = phys, .count = 1 }) catch {};
            }
        };
        return .{
            .ctx = alloc,
            .allocFrameFn = &Adapter.doAlloc,
            .freeFrameFn = &Adapter.doFree,
        };
    }
};

/// Sv39 address space rooted at a 4 KiB L2 `PageTable`.
///
/// NOTE: Methods below are intentional stubs for your Sv39 implementation
/// exercise (after `frame_alloc.zig`). Preserve the public method signatures
/// and error set so `mmu_test.zig` compiles and tests your implementation.
pub const AddressSpace = struct {
    root_phys: PhysAddr = 0,
    phys_map: PhysMap = .{},

    /// Allocate and zero a fresh 4 KiB L2 root page table from `frames`.
    pub fn init(frames: FrameSource, phys_map: PhysMap) MmuError!AddressSpace {
        const root_phys: PhysAddr = try frames.allocFrame();
        errdefer frames.freeFrame(root_phys);
        _ = try Satp.sv39(root_phys);
        const table = phys_map.tableFromPhys(root_phys);
        table.entries = @splat(.{});
        return .{
            .root_phys = root_phys,
            .phys_map = phys_map,
        };
    }

    fn findLeaf(self: *const AddressSpace, va: u64) MmuError!struct { entry: *Pte, level: PageLevel } {
        const virt = VirtAddr.fromU64(va);
        if (!virt.isCanonical()) return error.NonCanonicalVirtAddr;

        var table_phys = self.root_phys;
        var cur: i32 = 2;

        while (cur >= 0) : (cur -= 1) {
            const cur_level: PageLevel = @fromBackingInt(@as(u2, @intCast(cur)));
            const entry = &self.phys_map.tableFromPhys(table_phys).entries[virt.vpn(cur_level)];

            if (!entry.v) return error.NotMapped;
            if (entry.isLeaf()) return .{
                .entry = entry,
                .level = cur_level,
            };
            if (entry.isBranch()) {
                if (cur == 0) return error.NotMapped;
                table_phys = entry.physAddr();
            } else {
                return error.NotMapped;
            }
        }
        return error.NotMapped;
    }

    /// Physical address of the 4 KiB L2 root table.
    pub fn rootPhys(self: *const AddressSpace) PhysAddr {
        return self.root_phys;
    }

    /// Encoded `satp` CSR value (`MODE = Sv39`, `ASID = 0`, `PPN = root_phys >> 12`).
    pub fn satpValue(self: *const AddressSpace) MmuError!u64 {
        return (try Satp.sv39(self.root_phys)).toU64();
    }

    /// Map one page (`kib4`, `mib2`, or `gib1`) from `va` to `pa` with `flags`.
    /// Must reject non-canonical VAs, misaligned VA/PA, PA >= 4 GiB, invalid
    /// permissions (`W=1 && !R`, or `!R && !X`), existing leaf mappings
    /// (`AlreadyMapped`), or descending through a superpage (`SuperpageConflict`).
    pub fn map(
        self: *AddressSpace,
        va: u64,
        pa: PhysAddr,
        level: PageLevel,
        flags: MapFlags,
        frames: FrameSource,
    ) MmuError!void {
        const virt = VirtAddr.fromU64(va);
        if (!virt.isCanonical()) return error.NonCanonicalVirtAddr;
        if ((va & (level.byteSize() - 1)) != 0) return error.UnalignedAddress;

        const leaf = try Pte.fromLeaf(pa, level, flags);
        var table_phys = self.root_phys;
        var cur: u2 = 2;

        // Descend from L2 (gib1) down to `level`, allocating missing branch tables.
        while (cur > @backingInt(level)) : (cur -= 1) {
            const cur_level: PageLevel = @fromBackingInt(@intCast(cur));
            const table = self.phys_map.tableFromPhys(table_phys);
            const entry = &table.entries[virt.vpn(cur_level)];

            if (entry.isLeaf()) return error.SuperpageConflict;
            if (entry.isBranch()) {
                table_phys = entry.physAddr();
            } else {
                const child_phys = try frames.allocFrame();
                errdefer frames.freeFrame(child_phys);
                const branch = try Pte.fromBranch(child_phys);
                self.phys_map.tableFromPhys(child_phys).entries = @splat(.{});
                entry.* = branch;
                table_phys = child_phys;
            }
        }

        // Install the leaf PTE at the target level.
        const leaf_table = self.phys_map.tableFromPhys(table_phys);
        const leaf_entry = &leaf_table.entries[virt.vpn(level)];
        if (leaf_entry.isLeaf()) return error.AlreadyMapped;
        if (leaf_entry.isBranch()) return error.SuperpageConflict;
        leaf_entry.* = leaf;
    }
    /// Unmap the leaf entry covering `va` and return the unmapped `Translation`.
    /// Callers must execute `sfence.vma` before reusing the freed physical frame.
    pub fn unmap(self: *AddressSpace, va: u64) MmuError!Translation {
        const found = try self.findLeaf(va);
        const pte = found.entry.*;
        const mask = found.level.byteSize() - 1;
        found.entry.* = .{};
        return .{
            .phys = (pte.physAddr() & ~mask) | (va & mask),
            .level = found.level,
            .pte = pte,
        };
    }

    /// Update the flags (`r/w/x/u/g/a/d/rsw`) of an existing leaf mapping at `va`
    /// without changing its physical backing frame (useful for W^X and CoW).
    pub fn setFlags(self: *AddressSpace, va: u64, flags: MapFlags) MmuError!void {
        const found = try self.findLeaf(va);
        found.entry.* = try Pte.fromLeaf(found.entry.physAddr(), found.level, flags);
    }

    /// Software Sv39 walk translating any canonical `va` (preserving page offset).
    pub fn translate(self: *const AddressSpace, va: u64) MmuError!Translation {
        const found = try self.findLeaf(va);
        const pte = found.entry.*;
        const mask = found.level.byteSize() - 1;
        return .{
            .phys = (pte.physAddr() & ~mask) | (va & mask),
            .level = found.level,
            .pte = pte,
        };
    }
};

// ---------------------------------------------------------------------------
// Default host test suite (`ninja test-kernel-host`):
// Verifies architectural bit-layouts and compile-time API signatures so CI
// stays green both before and after you implement `AddressSpace`.
// Behavioral contract tests live in `mmu_test.zig` (`zig build test-mmu`).
// ---------------------------------------------------------------------------

comptime {
    if (@sizeOf(VirtAddr) != 8) @compileError("VirtAddr must be 8 bytes");
    if (@sizeOf(Pte) != 8) @compileError("Pte must be 8 bytes");
    if (@sizeOf(PageTable) != 4096) @compileError("PageTable must be 4096 bytes");
    if (@alignOf(PageTable) != 4096) @compileError("PageTable must be 4096-byte aligned");
    if (@sizeOf(Satp) != 8) @compileError("Satp must be 8 bytes");
}

test "mmu Sv39 bitfield layouts match RISC-V Privileged Spec and src/mmu.spade" {
    // VirtAddr decomposition.
    const va = VirtAddr.fromU64(0xFFFF_FFC0_8020_1ABC);
    try std.testing.expect(va.isCanonical());
    try std.testing.expectEqual(@as(u12, 0xABC), va.offset);
    try std.testing.expectEqual(@as(u9, 0x001), va.vpn0);
    try std.testing.expectEqual(@as(u9, 0x001), va.vpn1);
    try std.testing.expectEqual(@as(u9, 0x102), va.vpn2);

    const low_va = VirtAddr.fromU64(0x0000_0000_8020_0000);
    try std.testing.expect(low_va.isCanonical());
    try std.testing.expectEqual(@as(u9, 2), low_va.vpn2);
    try std.testing.expectEqual(@as(u9, 1), low_va.vpn1);
    try std.testing.expectEqual(@as(u9, 0), low_va.vpn0);

    // Non-canonical VA (bit 38 = 0, upper bits nonzero; and bit 38 = 1, upper bits zero).
    try std.testing.expect(!VirtAddr.fromU64(0x0000_0040_0000_0000).isCanonical());
    try std.testing.expect(!VirtAddr.fromU64(0xFFFF_FF80_0000_0000).isCanonical());

    // Pte exact bit positions: V=0, R=1, W=2, X=3, U=4, G=5, A=6, D=7, RSW=9:8, PPN=53:10.
    const leaf = try Pte.fromLeaf(0x8020_0000, .kib4, MapFlags.kernel_rw);
    const raw_leaf: u64 = @bitCast(leaf);
    const expected_leaf: u64 =
        (@as(u64, 0x8020_0000 >> 12) << 10) |
        (1 << 0) | (1 << 1) | (1 << 2) | (1 << 5) | (1 << 6) | (1 << 7);
    try std.testing.expectEqual(expected_leaf, raw_leaf);
    try std.testing.expect(leaf.isLeaf());
    try std.testing.expect(!leaf.isBranch());

    const branch = try Pte.fromBranch(0x8030_0000);
    try std.testing.expect(branch.isBranch());
    try std.testing.expect(!branch.isLeaf());
    try std.testing.expect(!branch.a and !branch.d and !branch.u);

    // Hardware rejection rules enforced by Pte constructors.
    try std.testing.expectError(error.InvalidPermissions, Pte.fromLeaf(0x8020_0000, .kib4, .{ .w = true }));
    try std.testing.expectError(error.InvalidPermissions, Pte.fromLeaf(0x8020_0000, .kib4, .{}));
    try std.testing.expectError(error.UnalignedAddress, Pte.fromLeaf(0x8010_0000, .mib2, MapFlags.kernel_rw));
    try std.testing.expectError(error.PhysAddrOutOfRange, Pte.fromLeaf(0x1_0000_0000, .kib4, MapFlags.kernel_rw));

    // satp encoding: MODE=8 at [63:60], ASID=0, PPN at [43:0].
    const s = try Satp.sv39(0x8030_0000);
    try std.testing.expectEqual((@as(u64, 8) << 60) | (@as(u64, 0x8030_0000) >> 12), s.toU64());
}
