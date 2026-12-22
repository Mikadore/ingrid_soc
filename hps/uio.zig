const std = @import("std");
const builtin = @import("builtin");
const Io = std.Io;
const Allocator = std.mem.Allocator;

// Reusable Linux UIO discovery, map planning, and MMIO access.
//
// The library deliberately separates UIO metadata discovery (sysfs) from the
// /dev/uioN mapping. All device regions are accessed through explicit volatile
// 8/16/32-bit loads and stores; 64-bit helpers are two ordered 32-bit bus
// transactions, never an assumed atomic 64-bit MMIO access.

pub const SYSFS_DEFAULT = "/sys";
pub const ENV_SYSFS_ROOT = "INGRID_SYSFS_ROOT";
pub const DEV_DEFAULT = "/dev";
pub const ENV_DEV_ROOT = "INGRID_DEV_ROOT";

/// Upper bound for a single sysfs attribute read.
const READ_LIMIT: Io.Limit = .limited(4096);

/// Maximum number of memory maps probed per UIO device. Real sysfs UIO
/// devices only expose map0..mapN contiguously, but we scan the maps
/// directory instead of probing sequentially, so this bound is only a
/// defensive sanity cap.
pub const MAX_MAPS: usize = 64;

pub const UioDevice = struct {
    /// Name as reported by sysfs (trimmed). Empty names are preserved.
    name: []const u8,
    /// Numeric index parsed from the uioN directory name.
    index: usize,
    /// Major:minor string from sysfs, or "" when unavailable.
    dev_node: []const u8,
    /// Maps sorted by their sysfs index (indices may have gaps).
    maps: []UioMap,

    pub fn deinit(self: *UioDevice, allocator: Allocator) void {
        allocator.free(self.name);
        allocator.free(self.dev_node);
        for (self.maps) |map| allocator.free(map.name);
        allocator.free(self.maps);
    }
};

pub const UioMap = struct {
    index: usize,
    /// Map name from sysfs, or "" when unnamed.
    name: []const u8,
    /// Page-aligned physical base as reported by sysfs `addr`.
    addr: u64,
    /// Mapped size as reported by sysfs `size` (includes `offset`).
    size: u64,
    /// Device-memory offset within its page as reported by sysfs `offset`
    /// (struct uio_mem.offs). This is NOT the mmap file offset.
    offset: u64,
};

pub const UioError = error{
    NoDevicesFound,
    DeviceNotFound,
    AmbiguousName,
    NoMaps,
    MapNotFound,
    FileAccessError,
    MalformedData,
    InvalidPageSize,
    InvalidMapSize,
    InvalidResourceLength,
    MapOffsetOutOfRange,
    MapAddrUnaligned,
    AccessOutOfBounds,
    AccessMisaligned,
    PathTooLong,
};

/// Discovery can also fail with OutOfMemory.
pub const DiscoveryError = UioError || Allocator.Error;
pub const OpenMapError = UioError || std.posix.OpenError || std.posix.MMapError;

// ============================================================================
// UIO discovery
// ============================================================================

/// Scans <sysfs>/class/uio for uioN device directories and parses their
/// metadata. Returns at least one device or an error; an empty class/uio
/// directory (or a missing one) is reported as NoDevicesFound.
pub fn discoverUioDevices(allocator: Allocator, io: Io, sysfs: Io.Dir) DiscoveryError![]UioDevice {
    var class_dir = sysfs.openDir(io, "class/uio", .{ .iterate = true }) catch |err| switch (err) {
        error.FileNotFound => return UioError.NoDevicesFound,
        else => return UioError.FileAccessError,
    };
    defer class_dir.close(io);

    var devices = std.array_list.AlignedManaged(UioDevice, null).init(allocator);
    errdefer {
        for (devices.items) |*d| d.deinit(allocator);
        devices.deinit();
    }

    var iter = class_dir.iterate();
    while (iter.next(io) catch return UioError.FileAccessError) |entry| {
        if (!std.mem.startsWith(u8, entry.name, "uio")) continue;
        const index = std.fmt.parseInt(usize, entry.name[3..], 10) catch continue;
        const device = try parseUioDevice(allocator, io, class_dir, entry.name, index);
        devices.append(device) catch {
            var d = device;
            d.deinit(allocator);
            return error.OutOfMemory;
        };
    }

    if (devices.items.len == 0) return UioError.NoDevicesFound;
    return devices.toOwnedSlice();
}

fn parseUioDevice(allocator: Allocator, io: Io, class_dir: Io.Dir, uio_name: []const u8, index: usize) DiscoveryError!UioDevice {
    var dev_dir = class_dir.openDir(io, uio_name, .{}) catch return UioError.FileAccessError;
    defer dev_dir.close(io);

    // Name is mandatory for a usable UIO device.
    const name_raw = readSysfsFile(allocator, io, dev_dir, "name") catch |err| switch (err) {
        error.FileNotFound, error.FileAccessError => return UioError.FileAccessError,
        error.OutOfMemory => return error.OutOfMemory,
    };
    defer allocator.free(name_raw);
    const name = try allocator.dupe(u8, trimSysfs(name_raw));
    errdefer allocator.free(name);

    // Major:minor is optional metadata; report it when present.
    const dev_node: []const u8 = blk: {
        const raw = readSysfsFile(allocator, io, dev_dir, "dev") catch |err| switch (err) {
            error.FileNotFound => break :blk try allocator.dupe(u8, ""),
            error.FileAccessError => return UioError.FileAccessError,
            error.OutOfMemory => return error.OutOfMemory,
        };
        defer allocator.free(raw);
        break :blk try allocator.dupe(u8, trimSysfs(raw));
    };
    errdefer allocator.free(dev_node);

    // Maps are optional; a missing maps directory means zero maps.
    var maps = std.array_list.AlignedManaged(UioMap, null).init(allocator);
    errdefer {
        for (maps.items) |m| allocator.free(m.name);
        maps.deinit();
    }
    if (dev_dir.openDir(io, "maps", .{ .iterate = true })) |maps_dir| {
        defer maps_dir.close(io);
        var map_iter = maps_dir.iterate();
        while (map_iter.next(io) catch return UioError.FileAccessError) |entry| {
            if (!std.mem.startsWith(u8, entry.name, "map")) continue;
            const map_index = std.fmt.parseInt(usize, entry.name[3..], 10) catch continue;
            if (map_index >= MAX_MAPS) continue;
            const map = try parseUioMap(allocator, io, maps_dir, entry.name, map_index);
            errdefer allocator.free(map.name);
            try maps.append(map);
        }
    } else |err| switch (err) {
        error.FileNotFound => {}, // zero maps
        else => return UioError.FileAccessError,
    }

    std.mem.sort(UioMap, maps.items, {}, mapIndexLessThan);

    return .{
        .name = name,
        .index = index,
        .dev_node = dev_node,
        .maps = try maps.toOwnedSlice(),
    };
}

fn mapIndexLessThan(_: void, a: UioMap, b: UioMap) bool {
    return a.index < b.index;
}

fn parseUioMap(allocator: Allocator, io: Io, maps_dir: Io.Dir, dir_name: []const u8, index: usize) DiscoveryError!UioMap {
    var map_dir = maps_dir.openDir(io, dir_name, .{}) catch return UioError.FileAccessError;
    defer map_dir.close(io);

    const addr = blk: {
        const raw = readSysfsFile(allocator, io, map_dir, "addr") catch |err| switch (err) {
            error.FileNotFound, error.FileAccessError => return UioError.FileAccessError,
            error.OutOfMemory => return error.OutOfMemory,
        };
        defer allocator.free(raw);
        break :blk parseHexU64(raw) catch return UioError.MalformedData;
    };
    const size = blk: {
        const raw = readSysfsFile(allocator, io, map_dir, "size") catch |err| switch (err) {
            error.FileNotFound, error.FileAccessError => return UioError.FileAccessError,
            error.OutOfMemory => return error.OutOfMemory,
        };
        defer allocator.free(raw);
        break :blk parseHexU64(raw) catch return UioError.MalformedData;
    };
    const offset = blk: {
        const raw = readSysfsFile(allocator, io, map_dir, "offset") catch |err| switch (err) {
            error.FileNotFound, error.FileAccessError => return UioError.FileAccessError,
            error.OutOfMemory => return error.OutOfMemory,
        };
        defer allocator.free(raw);
        break :blk parseHexU64(raw) catch return UioError.MalformedData;
    };

    // Map name is optional metadata.
    const name: []const u8 = blk: {
        const raw = readSysfsFile(allocator, io, map_dir, "name") catch |err| switch (err) {
            error.FileNotFound => break :blk try allocator.dupe(u8, ""),
            error.FileAccessError => return UioError.FileAccessError,
            error.OutOfMemory => return error.OutOfMemory,
        };
        defer allocator.free(raw);
        break :blk try allocator.dupe(u8, trimSysfs(raw));
    };
    errdefer allocator.free(name);

    return .{ .index = index, .name = name, .addr = addr, .size = size, .offset = offset };
}

const SysfsReadError = error{ FileNotFound, FileAccessError } || Allocator.Error;

fn readSysfsFile(allocator: Allocator, io: Io, dir: Io.Dir, sub_path: []const u8) SysfsReadError![]u8 {
    return dir.readFileAlloc(io, sub_path, allocator, READ_LIMIT) catch |err| switch (err) {
        error.FileNotFound => error.FileNotFound,
        error.OutOfMemory => error.OutOfMemory,
        else => error.FileAccessError,
    };
}

/// Trims the whitespace sysfs attributes are typically terminated with.
fn trimSysfs(s: []const u8) []const u8 {
    return std.mem.trim(u8, s, " \t\r\n");
}

/// Parses a sysfs numeric attribute: decimal or hex with an optional 0x
/// prefix. Malformed values are surfaced as MalformedData, not silently
/// dropped.
fn parseHexU64(s_in: []const u8) UioError!u64 {
    var s = trimSysfs(s_in);
    if (s.len >= 2 and s[0] == '0' and (s[1] == 'x' or s[1] == 'X')) s = s[2..];
    if (s.len == 0) return UioError.MalformedData;
    return std.fmt.parseInt(u64, s, 16) catch UioError.MalformedData;
}

/// Returns the index of the single device whose sysfs name matches, or
/// DeviceNotFound / AmbiguousName when the name does not identify exactly
/// one device.
pub fn findDeviceByName(devices: []const UioDevice, name: []const u8) UioError!usize {
    var found: ?usize = null;
    for (devices, 0..) |device, idx| {
        if (std.mem.eql(u8, device.name, name)) {
            if (found != null) return UioError.AmbiguousName;
            found = idx;
        }
    }
    return found orelse UioError.DeviceNotFound;
}

/// Looks up a map by its sysfs map index (not its position in a possibly
/// sparse array of discovered maps).
pub fn findMapByIndex(device: UioDevice, map_index: usize) UioError!UioMap {
    if (device.maps.len == 0) return UioError.NoMaps;
    for (device.maps) |map| {
        if (map.index == map_index) return map;
    }
    return UioError.MapNotFound;
}

/// The mmap() file offset for a UIO map.
///
/// The kernel's uio_mmap() uses the mmap offset (in pages) as the *map
/// index*; see uio_find_mem_index() in drivers/uio/uio.c ("userspace uses
/// offset = N*PAGE_SIZE to use mem[N]"). The sysfs `offset` attribute is a
/// different value: it is the offset of the device memory within its page
/// (struct uio_mem.offs in include/linux/uio_driver.h), usually 0, and must
/// NOT be passed as the mmap file offset -- for map >= 1 that would silently
/// target map 0. mmap() takes its offset in bytes and it must be a whole
/// number of host pages, so the offset is map_index * page_size.
pub fn mmapFileOffsetForMap(map_index: usize, page_size: u64) UioError!u64 {
    if (page_size == 0) return UioError.MalformedData;
    const idx = std.math.cast(u64, map_index) orelse return UioError.MalformedData;
    return std.math.mul(u64, idx, page_size) catch UioError.MalformedData;
}

/// Validated access plan for one UIO map.
pub const MapPlan = struct {
    map_index: usize,
    /// Page-aligned physical address reported by sysfs `addr`.
    page_base: u64,
    /// Sysfs `offset`: device-memory offset within its page.
    sysfs_offset: u64,
    /// Physical address of the first device byte (`page_base + sysfs_offset`).
    physical_start: u64,
    /// Length passed to mmap() (`map.size`, including sysfs_offset).
    mapped_length: u64,
    /// Bytes mappable beginning at `physical_start` (`map.size - offset`).
    /// This can include page padding beyond the actual device resource.
    mappable_length: u64,
    /// File offset passed to mmap() (`map_index * page_size`).
    mmap_file_offset: u64,
    page_size: u64,

    pub fn physicalEnd(self: MapPlan) u64 {
        return self.physical_start + self.mappable_length - 1;
    }
};

/// Validates a sysfs map and computes the safe mapping/access layout.
///
/// Checks:
/// - page_size and map size are non-zero;
/// - sysfs `addr` is page-aligned (required by uio_mmap_physical);
/// - sysfs `offset` is inside a page and inside the reported map size;
/// - the mmap file offset does not overflow.
pub fn planMap(map: UioMap, page_size: u64) UioError!MapPlan {
    if (page_size == 0) return UioError.InvalidPageSize;
    if (map.size == 0) return UioError.InvalidMapSize;
    if (map.addr % page_size != 0) return UioError.MapAddrUnaligned;
    if (map.offset >= page_size) return UioError.MapOffsetOutOfRange;
    if (map.offset >= map.size) return UioError.MapOffsetOutOfRange;

    const physical_start = std.math.add(u64, map.addr, map.offset) catch return UioError.MalformedData;
    const mappable_length = map.size - map.offset;
    _ = std.math.add(u64, physical_start, mappable_length - 1) catch return UioError.MalformedData;
    const mmap_file_offset = try mmapFileOffsetForMap(map.index, page_size);
    return .{
        .map_index = map.index,
        .page_base = map.addr,
        .sysfs_offset = map.offset,
        .physical_start = physical_start,
        .mapped_length = map.size,
        .mappable_length = mappable_length,
        .mmap_file_offset = mmap_file_offset,
        .page_size = page_size,
    };
}

/// Ordering barrier for MMIO. ARM/ARM64 get a real DMB SY; other hosts get a
/// compiler barrier. All accessors use volatile operations so the compiler
/// cannot fuse, split, or elide the intended bus transactions.
pub inline fn ioBarrier() void {
    switch (builtin.cpu.arch) {
        .arm, .armeb, .thumb, .thumbeb, .aarch64, .aarch64_be => asm volatile ("dmb sy" ::: .{ .memory = true }),
        else => asm volatile ("" ::: .{ .memory = true }),
    }
}

/// Explicit MMIO window over a mapped device region.
///
/// Accessors issue volatile loads/stores directly at the requested offset;
/// they never use memcpy or normal slice reads/writes. Bounds are checked
/// against the caller-declared resource length, and every access must satisfy
/// its natural alignment relative to the mapped device base. 64-bit helpers
/// are two ordered 32-bit transactions, little-endian: the low word is at
/// offset and the high word at offset + 4. They are not atomic and must not be
/// used as a lock-free primitive.
pub const Mmio = struct {
    base: [*]u8,
    len: usize,

    pub fn read8(self: Mmio, offset: usize) UioError!u8 {
        try self.checkAccess(offset, 1, 1);
        const value = self.rawLoad8(offset);
        ioBarrier();
        return value;
    }

    pub fn read16(self: Mmio, offset: usize) UioError!u16 {
        try self.checkAccess(offset, 2, 2);
        const value = self.rawLoad16(offset);
        ioBarrier();
        return value;
    }

    pub fn read32(self: Mmio, offset: usize) UioError!u32 {
        try self.checkAccess(offset, 4, 4);
        const value = self.rawLoad32(offset);
        ioBarrier();
        return value;
    }

    pub fn read64(self: Mmio, offset: usize) UioError!u64 {
        // Two 32-bit transactions: the lightweight HPS bridge is 32-bit, and
        // a 64-bit register is not guaranteed to be read atomically.
        try self.checkAccess(offset, 8, 4);
        const lo = self.rawLoad32(offset);
        ioBarrier();
        const hi = self.rawLoad32(offset + 4);
        ioBarrier();
        return @as(u64, lo) | (@as(u64, hi) << 32);
    }

    pub fn write8(self: Mmio, offset: usize, value: u8) UioError!void {
        try self.checkAccess(offset, 1, 1);
        self.rawStore8(offset, value);
        ioBarrier();
    }

    pub fn write16(self: Mmio, offset: usize, value: u16) UioError!void {
        try self.checkAccess(offset, 2, 2);
        self.rawStore16(offset, value);
        ioBarrier();
    }

    pub fn write32(self: Mmio, offset: usize, value: u32) UioError!void {
        try self.checkAccess(offset, 4, 4);
        self.rawStore32(offset, value);
        ioBarrier();
    }

    pub fn write64(self: Mmio, offset: usize, value: u64) UioError!void {
        // Two ordered 32-bit writes; intermediate state is externally visible.
        try self.checkAccess(offset, 8, 4);
        const lo: u32 = @truncate(value);
        const hi: u32 = @truncate(value >> 32);
        self.rawStore32(offset, lo);
        ioBarrier();
        self.rawStore32(offset + 4, hi);
        ioBarrier();
    }

    /// Checks the complete range and starting alignment without touching the
    /// device. This lets bulk operations reject a bad request before making
    /// any writes.
    pub fn validateRange(self: Mmio, offset: usize, length: usize, alignment: usize) UioError!void {
        if (alignment == 0) return UioError.AccessMisaligned;
        if (offset > self.len or length > self.len - offset) return UioError.AccessOutOfBounds;
        if (offset % alignment != 0) return UioError.AccessMisaligned;
        const address = @intFromPtr(self.base) + offset;
        if (address % alignment != 0) return UioError.AccessMisaligned;
    }

    fn checkAccess(self: Mmio, offset: usize, width: usize, alignment: usize) UioError!void {
        try self.validateRange(offset, width, alignment);
    }

    fn rawLoad8(self: Mmio, offset: usize) u8 {
        const ptr: *const volatile u8 = @ptrCast(self.base + offset);
        return ptr.*;
    }

    fn rawLoad16(self: Mmio, offset: usize) u16 {
        const ptr: *const volatile u16 = @ptrCast(@alignCast(self.base + offset));
        return ptr.*;
    }

    fn rawLoad32(self: Mmio, offset: usize) u32 {
        const ptr: *const volatile u32 = @ptrCast(@alignCast(self.base + offset));
        return ptr.*;
    }

    fn rawStore8(self: Mmio, offset: usize, value: u8) void {
        const ptr: *volatile u8 = @ptrCast(self.base + offset);
        ptr.* = value;
    }

    fn rawStore16(self: Mmio, offset: usize, value: u16) void {
        const ptr: *volatile u16 = @ptrCast(@alignCast(self.base + offset));
        ptr.* = value;
    }

    fn rawStore32(self: Mmio, offset: usize, value: u32) void {
        const ptr: *volatile u32 = @ptrCast(@alignCast(self.base + offset));
        ptr.* = value;
    }
};

/// An open /dev/uioN file and its mapped region.
///
/// `open` maps `map.size` bytes at file offset `map.index * page_size`, then
/// exposes exactly the caller-declared device resource length beginning at
/// `mapping + map.offset`. UIO sysfs may report a page-rounded size, so callers
/// must not use that size as the device access bound without an independent
/// resource contract. `deinit` unmaps and closes the file descriptor; it is
/// safe to call more than once.
pub const MappedMap = struct {
    fd: std.posix.fd_t,
    mapping: ?[]align(std.heap.page_size_min) u8,
    plan: MapPlan,
    mmio: Mmio,

    pub fn openPath(path: []const u8, map: UioMap, page_size: u64, resource_length: u64) OpenMapError!MappedMap {
        const plan = try planMap(map, page_size);
        if (resource_length == 0 or resource_length > plan.mappable_length) return UioError.InvalidResourceLength;
        const mapping_len = std.math.cast(usize, plan.mapped_length) orelse return UioError.MalformedData;
        const device_offset = std.math.cast(usize, plan.sysfs_offset) orelse return UioError.MapOffsetOutOfRange;
        const resource_len = std.math.cast(usize, resource_length) orelse return UioError.MalformedData;

        const fd = try std.posix.openat(
            std.posix.AT.FDCWD,
            path,
            .{ .ACCMODE = .RDWR, .SYNC = true },
            0,
        );
        errdefer _ = std.posix.system.close(fd);

        const mapping = try std.posix.mmap(
            null,
            mapping_len,
            .{ .READ = true, .WRITE = true },
            .{ .TYPE = .SHARED },
            fd,
            plan.mmap_file_offset,
        );
        errdefer std.posix.munmap(mapping);

        return .{
            .fd = fd,
            .mapping = mapping,
            .plan = plan,
            .mmio = .{
                .base = mapping.ptr + device_offset,
                .len = resource_len,
            },
        };
    }

    pub fn deinit(self: *MappedMap) void {
        if (self.mapping) |mapping| {
            std.posix.munmap(mapping);
            self.mapping = null;
        }
        if (self.fd >= 0) {
            _ = std.posix.system.close(self.fd);
            self.fd = -1;
        }
        self.mmio.len = 0;
    }
};

/// Formats "<dev_root>/uioN" into `buf`. A trailing slash on dev_root is
/// accepted without producing a doubled slash.
pub fn formatDevicePath(buf: []u8, dev_root: []const u8, index: usize) UioError![]const u8 {
    if (dev_root.len > 0 and dev_root[dev_root.len - 1] == '/') {
        return std.fmt.bufPrint(buf, "{s}uio{d}", .{ dev_root, index }) catch UioError.PathTooLong;
    }
    return std.fmt.bufPrint(buf, "{s}/uio{d}", .{ dev_root, index }) catch UioError.PathTooLong;
}

/// Opens and maps a UIO device map from an alternate device directory root
/// (default /dev for production; fixture tests can pass a temporary root).
pub fn openMapIn(dev_root: []const u8, device: UioDevice, map_index: usize, page_size: u64, resource_length: u64) OpenMapError!MappedMap {
    const map = try findMapByIndex(device, map_index);
    var path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const path = try formatDevicePath(&path_buf, dev_root, device.index);
    return MappedMap.openPath(path, map, page_size, resource_length);
}

/// Opens and maps a UIO device map from /dev/uioN.
pub fn openUioMap(device: UioDevice, map_index: usize, page_size: u64, resource_length: u64) OpenMapError!MappedMap {
    return openMapIn(DEV_DEFAULT, device, map_index, page_size, resource_length);
}

// ============================================================================
// Tests
// ============================================================================

const testing = std.testing;

/// Creates a sysfs-like fixture with one device (uio0 "test-device") that has
/// a single named map at 0xff200000/0x10000.
fn fixtureDevice(io: Io, dir: Io.Dir) !void {
    try dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = "test-device\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/dev", .data = "253:0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff200000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x10000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "0x0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/name", .data = "ctrl\n" });
}

test "discoverUioDevices returns NoDevicesFound for missing class/uio" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try testing.expectError(UioError.NoDevicesFound, discoverUioDevices(testing.allocator, io, tmp.dir));
}

test "discoverUioDevices returns NoDevicesFound for empty class/uio" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try tmp.dir.createDirPath(io, "class/uio");
    try testing.expectError(UioError.NoDevicesFound, discoverUioDevices(testing.allocator, io, tmp.dir));
}

test "discoverUioDevices returns FileAccessError when name is missing" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try tmp.dir.createDirPath(io, "class/uio/uio0");
    try testing.expectError(UioError.FileAccessError, discoverUioDevices(testing.allocator, io, tmp.dir));
}

test "parseUioDevice reads name, dev node, and sorted maps" {
    const io = testing.io;
    const allocator = testing.allocator;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();

    try fixtureDevice(io, tmp.dir);
    // Second map written after map2 to exercise index-based sorting.
    try tmp.dir.createDirPath(io, "class/uio/uio0/maps/map2");
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map2/addr", .data = "0xff210000\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map2/size", .data = "0x1000\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map2/offset", .data = "0x0\n" });

    var class_uio = try tmp.dir.openDir(io, "class/uio", .{});
    defer class_uio.close(io);

    var device = try parseUioDevice(allocator, io, class_uio, "uio0", 0);
    defer device.deinit(allocator);

    try testing.expectEqualStrings("test-device", device.name);
    try testing.expectEqualStrings("253:0", device.dev_node);
    try testing.expectEqual(@as(usize, 0), device.index);
    try testing.expectEqual(@as(usize, 2), device.maps.len);
    try testing.expectEqual(@as(u64, 0xff200000), device.maps[0].addr);
    try testing.expectEqual(@as(u64, 0x10000), device.maps[0].size);
    try testing.expectEqualStrings("ctrl", device.maps[0].name);
    try testing.expectEqual(@as(usize, 2), device.maps[1].index);
    try testing.expectEqual(@as(u64, 0xff210000), device.maps[1].addr);
    try testing.expectEqual(@as(u64, 0), device.maps[1].offset);
    try testing.expectEqualStrings("", device.maps[1].name);
}

test "discoverUioDevices ignores non-uio entries" {
    const io = testing.io;
    const allocator = testing.allocator;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();

    try fixtureDevice(io, tmp.dir);
    // Noise: not a uioN name, so it must not be parsed as a device.
    try tmp.dir.createDirPath(io, "class/uio/not-uio");

    const devices = try discoverUioDevices(allocator, io, tmp.dir);
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }
    try testing.expectEqual(@as(usize, 1), devices.len);
}

test "discoverUioDevices with multiple devices" {
    const io = testing.io;
    const allocator = testing.allocator;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();

    try fixtureDevice(io, tmp.dir);
    try tmp.dir.createDirPath(io, "class/uio/uio1");
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio1/name", .data = "second-device\n" });

    const devices = try discoverUioDevices(allocator, io, tmp.dir);
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }
    try testing.expectEqual(@as(usize, 2), devices.len);

    const idx = try findDeviceByName(devices, "second-device");
    try testing.expectEqual(@as(usize, 1), devices[idx].index);
}

test "findDeviceByName returns correct index" {
    const allocator = testing.allocator;
    var devices: [2]UioDevice = undefined;
    devices[0] = .{
        .name = try allocator.dupe(u8, "device-a"),
        .index = 0,
        .dev_node = try allocator.dupe(u8, "253:0"),
        .maps = &.{},
    };
    devices[1] = .{
        .name = try allocator.dupe(u8, "device-b"),
        .index = 1,
        .dev_node = try allocator.dupe(u8, "253:1"),
        .maps = &.{},
    };
    defer for (&devices) |*d| d.deinit(allocator);

    try testing.expectEqual(@as(usize, 1), try findDeviceByName(&devices, "device-b"));
}

test "findDeviceByName returns DeviceNotFound for unknown name" {
    const allocator = testing.allocator;
    var devices: [1]UioDevice = undefined;
    devices[0] = .{
        .name = try allocator.dupe(u8, "device-a"),
        .index = 0,
        .dev_node = try allocator.dupe(u8, "253:0"),
        .maps = &.{},
    };
    defer devices[0].deinit(allocator);

    try testing.expectError(UioError.DeviceNotFound, findDeviceByName(&devices, "unknown"));
}

test "findDeviceByName returns AmbiguousName for duplicate names" {
    const allocator = testing.allocator;
    var devices: [2]UioDevice = undefined;
    devices[0] = .{
        .name = try allocator.dupe(u8, "same-name"),
        .index = 0,
        .dev_node = try allocator.dupe(u8, "253:0"),
        .maps = &.{},
    };
    devices[1] = .{
        .name = try allocator.dupe(u8, "same-name"),
        .index = 1,
        .dev_node = try allocator.dupe(u8, "253:1"),
        .maps = &.{},
    };
    defer for (&devices) |*d| d.deinit(allocator);

    try testing.expectError(UioError.AmbiguousName, findDeviceByName(&devices, "same-name"));
}

test "findMapByIndex finds sparse map indices" {
    const map0 = UioMap{ .index = 0, .name = "", .addr = 0xff220000, .size = 0x1000, .offset = 0 };
    const map2 = UioMap{ .index = 2, .name = "", .addr = 0xff230000, .size = 0x1000, .offset = 0 };
    var maps = [_]UioMap{ map0, map2 };
    const device = UioDevice{ .name = "d", .index = 0, .dev_node = "", .maps = &maps };
    try testing.expectEqual(@as(u64, 0xff230000), (try findMapByIndex(device, 2)).addr);
    try testing.expectError(UioError.MapNotFound, findMapByIndex(device, 1));
    const mapless = UioDevice{ .name = "d", .index = 0, .dev_node = "", .maps = &.{} };
    try testing.expectError(UioError.NoMaps, findMapByIndex(mapless, 0));
}

test "malformed map address reports MalformedData" {
    const io = testing.io;
    const allocator = testing.allocator;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();

    try tmp.dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = "bad-hex\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "not-hex\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x1000\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "0x0\n" });

    var class_uio = try tmp.dir.openDir(io, "class/uio", .{});
    defer class_uio.close(io);

    try testing.expectError(
        UioError.MalformedData,
        parseUioDevice(allocator, io, class_uio, "uio0", 0),
    );
}

test "malformed map size and offset report MalformedData" {
    const io = testing.io;
    const allocator = testing.allocator;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();

    try tmp.dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = "bad-offset\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff220000\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x20000\n" });
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "wat\n" });

    var class_uio = try tmp.dir.openDir(io, "class/uio", .{});
    defer class_uio.close(io);

    try testing.expectError(
        UioError.MalformedData,
        parseUioDevice(allocator, io, class_uio, "uio0", 0),
    );
}

test "parseHexU64 accepts hex with and without 0x prefix" {
    try testing.expectEqual(@as(u64, 0xff200000), try parseHexU64("0xff200000\n"));
    try testing.expectEqual(@as(u64, 0xff200000), try parseHexU64("ff200000\n"));
    try testing.expectEqual(@as(u64, 0), try parseHexU64("0x0\n"));
    try testing.expectError(UioError.MalformedData, parseHexU64("not-hex"));
    try testing.expectError(UioError.MalformedData, parseHexU64(""));
}

test "mmapFileOffsetForMap multiplies the map index by the host page size" {
    // uio_mmap() treats the mmap offset (in pages) as the map index, so the
    // file offset for map N is N * page_size -- never the sysfs `offset`
    // attribute (the device-memory offset within its page).
    try testing.expectEqual(@as(u64, 0), try mmapFileOffsetForMap(0, 4096));
    try testing.expectEqual(@as(u64, 4096), try mmapFileOffsetForMap(1, 4096));
    try testing.expectEqual(@as(u64, 2 * 4096), try mmapFileOffsetForMap(2, 4096));
    try testing.expectEqual(@as(u64, 8 * 8192), try mmapFileOffsetForMap(8, 8192));
    // Host page size must never be zero, and the multiply must not overflow.
    try testing.expectError(UioError.MalformedData, mmapFileOffsetForMap(1, 0));
    try testing.expectError(UioError.MalformedData, mmapFileOffsetForMap(std.math.maxInt(usize), 4096));
}

test "planMap accounts for sysfs offset and mmap index" {
    const map = UioMap{
        .index = 2,
        .name = "regs",
        .addr = 0xff220000,
        .size = 0x4000,
        .offset = 0x120,
    };
    const plan = try planMap(map, 4096);
    try testing.expectEqual(@as(usize, 2), plan.map_index);
    try testing.expectEqual(@as(u64, 0xff220000), plan.page_base);
    try testing.expectEqual(@as(u64, 0x120), plan.sysfs_offset);
    try testing.expectEqual(@as(u64, 0xff220120), plan.physical_start);
    try testing.expectEqual(@as(u64, 0x4000), plan.mapped_length);
    try testing.expectEqual(@as(u64, 0x4000 - 0x120), plan.mappable_length);
    try testing.expectEqual(@as(u64, 0xff220120 + 0x4000 - 0x120 - 1), plan.physicalEnd());
    try testing.expectEqual(@as(u64, 2 * 4096), plan.mmap_file_offset);
}

test "planMap rejects zero page size, zero/unaligned map, and bad offsets" {
    const base = UioMap{ .index = 0, .name = "", .addr = 0xff220000, .size = 0x2000, .offset = 0 };
    try testing.expectError(UioError.InvalidPageSize, planMap(base, 0));

    var bad = base;
    bad.size = 0;
    try testing.expectError(UioError.InvalidMapSize, planMap(bad, 4096));

    bad = base;
    bad.addr = 0xff220001;
    try testing.expectError(UioError.MapAddrUnaligned, planMap(bad, 4096));

    bad = base;
    bad.offset = 4096;
    try testing.expectError(UioError.MapOffsetOutOfRange, planMap(bad, 4096));

    bad = base;
    bad.size = 0x1000;
    bad.offset = 0x1000;
    try testing.expectError(UioError.MapOffsetOutOfRange, planMap(bad, 4096));

    bad = base;
    bad.index = std.math.maxInt(usize);
    try testing.expectError(UioError.MalformedData, planMap(bad, 4096));
}

test "formatDevicePath handles normal and trailing-slash roots" {
    var buf: [64]u8 = undefined;
    try testing.expectEqualStrings("/dev/uio3", try formatDevicePath(&buf, "/dev", 3));
    try testing.expectEqualStrings("/tmp/dev/uio0", try formatDevicePath(&buf, "/tmp/dev/", 0));
    var tiny: [3]u8 = undefined;
    try testing.expectError(UioError.PathTooLong, formatDevicePath(&tiny, "/dev", 0));
}

test "Mmio bounds and alignment checks happen before access" {
    var storage: [32]u8 align(4) = @splat(0);
    const mmio = Mmio{ .base = storage[0..].ptr, .len = storage.len };

    try mmio.write32(28, 0x11223344);
    try testing.expectEqual(@as(u32, 0x11223344), try mmio.read32(28));
    try testing.expectError(UioError.AccessOutOfBounds, mmio.read32(29));
    try testing.expectError(UioError.AccessOutOfBounds, mmio.write32(29, 0));
    try testing.expectError(UioError.AccessOutOfBounds, mmio.read8(32));
    try testing.expectError(UioError.AccessMisaligned, mmio.read32(1));
    try testing.expectError(UioError.AccessMisaligned, mmio.write32(2, 0));
    try testing.expectError(UioError.AccessMisaligned, mmio.read16(1));
    try testing.expectError(UioError.AccessMisaligned, mmio.write16(3, 0));
    try mmio.validateRange(4, 24, 4);
    try testing.expectError(UioError.AccessOutOfBounds, mmio.validateRange(28, 8, 4));
    try testing.expectError(UioError.AccessMisaligned, mmio.validateRange(1, 4, 4));
    try testing.expectError(UioError.AccessMisaligned, mmio.validateRange(0, 4, 0));
    try testing.expectError(UioError.AccessMisaligned, mmio.read64(2));
    try testing.expectError(UioError.AccessMisaligned, mmio.write64(6, 0));
    try testing.expectError(UioError.AccessOutOfBounds, mmio.read64(28));
    try mmio.write8(31, 0xaa);
    try testing.expectEqual(@as(u8, 0xaa), try mmio.read8(31));
}

test "Mmio 8/16/32/64 accessors use little-endian bus word layout" {
    var storage: [16]u8 align(4) = @splat(0);
    const mmio = Mmio{ .base = storage[0..].ptr, .len = storage.len };

    try mmio.write8(0, 0x12);
    try mmio.write16(2, 0x3456);
    try mmio.write32(4, 0x789abcde);
    try mmio.write64(8, 0x0123456789abcdef);
    try testing.expectEqual(@as(u8, 0x12), try mmio.read8(0));
    try testing.expectEqual(@as(u16, 0x3456), try mmio.read16(2));
    try testing.expectEqual(@as(u32, 0x789abcde), try mmio.read32(4));
    try testing.expectEqual(@as(u64, 0x0123456789abcdef), try mmio.read64(8));

    try testing.expectEqual(@as(u32, 0x89abcdef), try mmio.read32(8));
    try testing.expectEqual(@as(u32, 0x01234567), try mmio.read32(12));
    try testing.expectEqualSlices(u8, &.{ 0xef, 0xcd, 0xab, 0x89, 0x67, 0x45, 0x23, 0x01 }, storage[8..16]);
}

test "MappedMap opens a file at map index offset, applies sysfs offset, and cleans up" {
    const io = testing.io;
    const page_size: u64 = @intCast(std.heap.pageSize());
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();

    // Use map index 1 (second page) and a non-zero sysfs offset to exercise
    // both the mmap file offset and the device-memory offset adjustment.
    const map = UioMap{
        .index = 1,
        .name = "fixture",
        .addr = 0xff220000,
        .size = @intCast(page_size * 2),
        .offset = 0x120,
    };
    const file_len: u64 = page_size * 3;
    const file = try tmp.dir.createFile(io, "uio0", .{ .read = true, .truncate = true });
    defer file.close(io);
    try file.setLength(io, file_len);

    // Pattern at mmap file offset + map index*page + sysfs offset.
    const pattern = [_]u8{ 0x44, 0x33, 0x22, 0x11 };
    try file.writePositionalAll(io, &pattern, page_size + map.offset);

    var dir_path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dir_path_len = try tmp.dir.realPath(io, &dir_path_buf);
    var path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const path = try std.fmt.bufPrint(&path_buf, "{s}/uio0", .{dir_path_buf[0..dir_path_len]});

    // The UIO map is two pages, but the caller knows the hardware resource
    // occupies only 16 bytes. The rest can be page padding and stays
    // inaccessible through Mmio.
    var mapped = try MappedMap.openPath(path, map, page_size, 16);
    defer mapped.deinit();

    try testing.expectEqual(@as(u64, page_size), mapped.plan.mmap_file_offset);
    try testing.expectEqual(@as(u64, 0x120), mapped.plan.sysfs_offset);
    try testing.expectEqual(@as(u64, 0x120), mapped.plan.physical_start - map.addr);
    try testing.expectEqual(@as(usize, 16), mapped.mmio.len);
    try testing.expectEqual(@as(u32, 0x11223344), try mapped.mmio.read32(0));
    try testing.expectError(UioError.AccessOutOfBounds, mapped.mmio.read32(16));

    try mapped.mmio.write32(4, 0xaabbccdd);
    try testing.expectEqual(@as(u32, 0xaabbccdd), try mapped.mmio.read32(4));

    mapped.deinit();
    mapped.deinit(); // idempotent cleanup

    // Verify the MAP_SHARED write reached the file at the adjusted offset.
    const check = [_]u8{ 0xdd, 0xcc, 0xbb, 0xaa };
    var readback: [4]u8 = undefined;
    _ = try file.readPositionalAll(io, &readback, page_size + map.offset + 4);
    try testing.expectEqualSlices(u8, &check, &readback);
}

test "MappedMap validation failures do not leak or open the path" {
    const page_size: u64 = @intCast(std.heap.pageSize());
    var bad = UioMap{
        .index = 0,
        .name = "",
        .addr = 0xff220000,
        .size = 0x2000,
        .offset = 0,
    };
    bad.offset = page_size;
    try testing.expectError(
        UioError.MapOffsetOutOfRange,
        MappedMap.openPath("/definitely/not/a/uio/device", bad, page_size, 0x1000),
    );

    const good = UioMap{ .index = 0, .name = "", .addr = 0xff220000, .size = 0x2000, .offset = 0 };
    try testing.expectError(
        error.FileNotFound,
        MappedMap.openPath("/definitely/not/a/uio/device", good, page_size, 0x1000),
    );
    try testing.expectError(
        UioError.InvalidResourceLength,
        MappedMap.openPath("/definitely/not/a/uio/device", good, page_size, 0x3000),
    );
}

test "openMapIn reports missing device maps and missing device files" {
    const page_size: u64 = @intCast(std.heap.pageSize());
    const map = UioMap{ .index = 0, .name = "", .addr = 0xff220000, .size = 0x2000, .offset = 0 };
    var maps = [_]UioMap{map};
    const device = UioDevice{ .name = "ghrd-bram", .index = 7, .dev_node = "253:7", .maps = &maps };
    try testing.expectError(UioError.MapNotFound, openMapIn("/tmp", device, 3, page_size, 0x1000));
    try testing.expectError(error.FileNotFound, openMapIn("/definitely/not/a/dev/root", device, 0, page_size, 0x1000));
}
