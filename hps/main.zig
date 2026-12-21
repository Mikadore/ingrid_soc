const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;

// Ingrid HPS command-line binary.
//
// UIO commands inspect Linux's discovered HPS-to-FPGA devices without
// assuming a fixed /dev/uioN index. The sysfs root can be selected with
// --sysfs-root or INGRID_SYSFS_ROOT for fixture-based tests.

pub const SYSFS_DEFAULT = "/sys";
pub const ENV_SYSFS_ROOT = "INGRID_SYSFS_ROOT";

/// Addresses recorded by the generated DE10-Nano reference GHRD .sopcinfo
/// and the Linux SoCFPGA reset/bridge drivers. These are GHRD-only bring-up
/// constants, not the future Ingrid platform map.
pub const GHRD_SYSID_ADDR: u64 = 0xff201000;
pub const GHRD_LED_PIO_ADDR: u64 = 0xff203000;
pub const GHRD_LW_BRIDGE_RESET_ADDR: u64 = 0xffd0501c;
pub const GHRD_LW_BRIDGE_RESET_MASK: u32 = 1 << 1;
/// Reset bits for the other two Cyclone V HPS/FPGA bridges in the GHRD.
pub const GHRD_OTHER_BRIDGES_RESET_MASK: u32 = (1 << 0) | (1 << 2);
pub const GHRD_L3_REMAP_ADDR: u64 = 0xff800000;
pub const GHRD_L3_REMAP_ENABLED: u32 = 0x11;
pub const GHRD_SYSID: u32 = 0x494e4752;
pub const GHRD_LED_MASK: u32 = 0x7f;

/// Upper bound for a single sysfs attribute read.
const READ_LIMIT: Io.Limit = .limited(4096);

/// Maximum number of memory maps probed per UIO device. Real sysfs UIO
/// devices only expose map0..mapN contiguously, but we scan the maps
/// directory instead of probing sequentially, so this bound is only a
/// defensive sanity cap.
const MAX_MAPS: usize = 64;

const CliAction = union(enum) {
    help,
    uio_list,
    uio_show: []const u8,
    uio_plan: struct { device: []const u8, map_index: usize },
    ghrd_status,
    ghrd_bridge_enable,
    ghrd_sysid,
    ghrd_led_get,
    ghrd_led_set: u8,
};

const CliArgs = struct {
    sysfs_root: ?[]const u8 = null,
    action: CliAction,
};

const CliParseError = error{
    DuplicateOption,
    InvalidMapIndex,
    MissingCommand,
    MissingDevice,
    MissingMapIndex,
    MissingGhrdSubcommand,
    MissingLedValue,
    MissingOptionValue,
    MissingSubcommand,
    TooManyPositionals,
    UnexpectedOption,
    InvalidLedValue,
    UnknownCommand,
    UnknownOption,
};

fn parseErrorMessage(err: CliParseError) []const u8 {
    return switch (err) {
        CliParseError.DuplicateOption => "an option was supplied more than once",
        CliParseError.InvalidMapIndex => "--map must be a non-negative integer",
        CliParseError.MissingCommand => "provide a command (for example: uio list)",
        CliParseError.MissingDevice => "this command requires --device NAME",
        CliParseError.MissingMapIndex => "this command requires --map INDEX",
        CliParseError.MissingGhrdSubcommand => "ghrd requires a subcommand (status, bridge, sysid, led)",
        CliParseError.MissingLedValue => "ghrd led set requires --value 0..127",
        CliParseError.MissingOptionValue => "an option is missing its value",
        CliParseError.MissingSubcommand => "uio requires a subcommand (list, show, plan)",
        CliParseError.TooManyPositionals => "too many positional arguments",
        CliParseError.UnexpectedOption => "an option is not valid for this command",
        CliParseError.InvalidLedValue => "LED value must be an integer from 0 through 127",
        CliParseError.UnknownCommand => "unknown command or subcommand",
        CliParseError.UnknownOption => "unknown option; use --help for usage",
    };
}

/// Parses argv including argv[0]. Command names are positional; command
/// parameters use named flags so the one binary can grow new HPS commands
/// without making their arguments ambiguous.
fn parseArgs(args: []const []const u8) CliParseError!CliArgs {
    var positionals: [4][]const u8 = undefined;
    var positional_count: usize = 0;
    var sysfs_root: ?[]const u8 = null;
    var device: ?[]const u8 = null;
    var map_index: ?usize = null;
    var led_value: ?u8 = null;
    var i: usize = 1;

    while (i < args.len) {
        const arg = args[i];
        if (std.mem.eql(u8, arg, "-h") or std.mem.eql(u8, arg, "--help")) {
            return .{ .sysfs_root = sysfs_root, .action = .help };
        } else if (std.mem.eql(u8, arg, "--sysfs-root")) {
            if (sysfs_root != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0) return CliParseError.MissingOptionValue;
            sysfs_root = args[i];
        } else if (std.mem.eql(u8, arg, "--device")) {
            if (device != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            device = args[i];
        } else if (std.mem.eql(u8, arg, "--map")) {
            if (map_index != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            map_index = std.fmt.parseInt(usize, args[i], 10) catch return CliParseError.InvalidMapIndex;
        } else if (std.mem.eql(u8, arg, "--value")) {
            if (led_value != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            const parsed_value = std.fmt.parseInt(u16, args[i], 0) catch return CliParseError.InvalidLedValue;
            if (parsed_value > 127) return CliParseError.InvalidLedValue;
            led_value = @intCast(parsed_value);
        } else if (std.mem.startsWith(u8, arg, "-")) {
            return CliParseError.UnknownOption;
        } else {
            if (positional_count == positionals.len) return CliParseError.TooManyPositionals;
            positionals[positional_count] = arg;
            positional_count += 1;
        }
        i += 1;
    }

    if (positional_count == 0) return CliParseError.MissingCommand;
    if (std.mem.eql(u8, positionals[0], "uio")) {
        if (positional_count != 2) return CliParseError.TooManyPositionals;
        if (led_value != null) return CliParseError.UnexpectedOption;

        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "list")) {
            if (device != null or map_index != null) return CliParseError.UnexpectedOption;
            return .{ .sysfs_root = sysfs_root, .action = .uio_list };
        }
        if (std.mem.eql(u8, subcommand, "show")) {
            if (device == null) return CliParseError.MissingDevice;
            if (map_index != null) return CliParseError.UnexpectedOption;
            return .{ .sysfs_root = sysfs_root, .action = .{ .uio_show = device.? } };
        }
        if (std.mem.eql(u8, subcommand, "plan")) {
            if (device == null) return CliParseError.MissingDevice;
            if (map_index == null) return CliParseError.MissingMapIndex;
            return .{
                .sysfs_root = sysfs_root,
                .action = .{ .uio_plan = .{ .device = device.?, .map_index = map_index.? } },
            };
        }
        return CliParseError.UnknownCommand;
    }
    if (std.mem.eql(u8, positionals[0], "ghrd")) {
        if (sysfs_root != null or device != null or map_index != null) return CliParseError.UnexpectedOption;
        if (positional_count < 2) return CliParseError.MissingGhrdSubcommand;

        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "status")) {
            if (positional_count != 2 or led_value != null) return CliParseError.UnexpectedOption;
            return .{ .sysfs_root = null, .action = .ghrd_status };
        }
        if (std.mem.eql(u8, subcommand, "sysid")) {
            if (positional_count != 2 or led_value != null) return CliParseError.UnexpectedOption;
            return .{ .sysfs_root = null, .action = .ghrd_sysid };
        }
        if (std.mem.eql(u8, subcommand, "bridge")) {
            if (positional_count != 3 or led_value != null) return CliParseError.UnexpectedOption;
            if (std.mem.eql(u8, positionals[2], "enable")) {
                return .{ .sysfs_root = null, .action = .ghrd_bridge_enable };
            }
            return CliParseError.UnknownCommand;
        }
        if (std.mem.eql(u8, subcommand, "led")) {
            if (positional_count != 3) return CliParseError.TooManyPositionals;
            if (std.mem.eql(u8, positionals[2], "get")) {
                if (led_value != null) return CliParseError.UnexpectedOption;
                return .{ .sysfs_root = null, .action = .ghrd_led_get };
            }
            if (std.mem.eql(u8, positionals[2], "set")) {
                return .{ .sysfs_root = null, .action = .{ .ghrd_led_set = led_value orelse return CliParseError.MissingLedValue } };
            }
            return CliParseError.UnknownCommand;
        }
        return CliParseError.UnknownCommand;
    }
    return CliParseError.UnknownCommand;
}

pub fn main(init: std.process.Init) !u8 {
    const io = init.io;
    const gpa = init.gpa;
    const args = try init.minimal.args.toSlice(init.arena.allocator());

    const parsed = parseArgs(args) catch |err| {
        std.debug.print("Error: {s}\n\n", .{parseErrorMessage(err)});
        _ = printUsage(io);
        return 2;
    };
    if (std.meta.activeTag(parsed.action) == .help) {
        if (!printUsage(io)) return 1;
        return 0;
    }

    const sysfs_root = parsed.sysfs_root orelse init.environ_map.get(ENV_SYSFS_ROOT) orelse SYSFS_DEFAULT;
    var sysfs = Io.Dir.openDirAbsolute(io, sysfs_root, .{}) catch |err| {
        std.debug.print("Error: cannot open sysfs root '{s}': {t}\n", .{ sysfs_root, err });
        return 1;
    };
    defer sysfs.close(io);

    return switch (parsed.action) {
        .help => 0,
        .uio_list => cmdUioList(gpa, io, sysfs),
        .uio_show => |name| cmdUioShow(gpa, io, sysfs, name),
        .uio_plan => |plan| cmdUioPlan(gpa, io, sysfs, plan.device, plan.map_index),
        .ghrd_status => cmdGhrdStatus(),
        .ghrd_bridge_enable => cmdGhrdBridgeEnable(),
        .ghrd_sysid => cmdGhrdSysid(),
        .ghrd_led_get => cmdGhrdLedGet(),
        .ghrd_led_set => |value| cmdGhrdLedSet(value),
    };
}

fn printUsage(io: Io) bool {
    var buffer: [4096]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    out.interface.print(
        \\ingrid-hps - HPS userspace command-line tool
        \\
        \\Usage: ingrid-hps [--sysfs-root PATH] <command> [options]
        \\
        \\  uio list
        \\  uio show --device NAME
        \\  uio plan --device NAME --map INDEX
        \\  ghrd status
        \\  ghrd bridge enable
        \\  ghrd sysid
        \\  ghrd led get
        \\  ghrd led set --value 0..127
        \\
        \\Options:
        \\  --sysfs-root PATH     Override sysfs root (default: /sys)
        \\  -h, --help            Show this help and exit
        \\
        \\The INGRID_SYSFS_ROOT environment variable provides the same
        \\sysfs-root override for fixture-based testing.
        \\
    , .{}) catch return false;
    out.end() catch return false;
    return true;
}

// ============================================================================
// Data structures
// ============================================================================

pub const UioDevice = struct {
    /// Name as reported by sysfs (trimmed). Empty names are preserved.
    name: []const u8,
    /// Numeric index parsed from the uioN directory name.
    index: usize,
    /// Major:minor string from sysfs, or "" when unavailable.
    dev_node: []const u8,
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
    addr: u64,
    size: u64,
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
};

/// Discovery can also fail with OutOfMemory.
pub const DiscoveryError = UioError || Allocator.Error;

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

/// The mmap() file offset for a UIO map.
///
/// The kernel's uio_mmap() uses the mmap offset (in pages) as the *map
/// index*; see uio_find_mem_index() in drivers/uio/uio.c ("userspace uses
/// offset = N*PAGE_SIZE to use mem[N]"). The sysfs `offset` attribute is a
/// different value: it is the offset of the device memory within its page
/// (struct uio_mem.offs in include/linux/uio_driver.h), usually 0, and must
/// NOT be passed as the mmap file offset — for map >= 1 that would silently
/// target map 0. mmap() takes its offset in bytes and it must be a whole
/// number of host pages, so the offset is map_index * page_size.
pub fn mmapFileOffsetForMap(map_index: usize, page_size: u64) UioError!u64 {
    if (page_size == 0) return UioError.MalformedData;
    const idx = std.math.cast(u64, map_index) orelse return UioError.MalformedData;
    return std.math.mul(u64, idx, page_size) catch UioError.MalformedData;
}

// ============================================================================
// Commands
// ============================================================================

fn cmdUioList(allocator: Allocator, io: Io, sysfs: Io.Dir) u8 {
    const devices = discoverUioDevices(allocator, io, sysfs) catch |err| {
        reportDiscoveryError(err);
        return 1;
    };
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    w.print("UIO devices:\n", .{}) catch return 1;
    for (devices) |device| {
        w.print("  [{d}] {s} ({d} map{s})\n", .{
            device.index,
            device.name,
            device.maps.len,
            if (device.maps.len == 1) @as([]const u8, "") else @as([]const u8, "s"),
        }) catch return 1;
    }
    out.end() catch return 1;
    return 0;
}

fn cmdUioShow(allocator: Allocator, io: Io, sysfs: Io.Dir, name: []const u8) u8 {
    const devices = discoverUioDevices(allocator, io, sysfs) catch |err| {
        reportDiscoveryError(err);
        return 1;
    };
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }

    const idx = findDeviceByName(devices, name) catch |err| switch (err) {
        UioError.DeviceNotFound => {
            std.debug.print("Error: device '{s}' not found\n", .{name});
            return 1;
        },
        UioError.AmbiguousName => {
            std.debug.print("Error: multiple devices match '{s}'; use a unique name\n", .{name});
            return 1;
        },
        else => {
            reportDiscoveryError(err);
            return 1;
        },
    };

    const device = devices[idx];
    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    w.print("Device: {s}\n", .{device.name}) catch return 1;
    w.print("  Index:    {d}\n", .{device.index}) catch return 1;
    w.print("  DevNode:  {s}\n", .{device.dev_node}) catch return 1;
    w.print("  DevPath:  /dev/uio{d}\n", .{device.index}) catch return 1;
    w.print("  Maps:     {d}\n", .{device.maps.len}) catch return 1;
    for (device.maps) |map| {
        w.print("\n  Map {d}:\n", .{map.index}) catch return 1;
        if (map.name.len > 0) {
            w.print("    Name:   {s}\n", .{map.name}) catch return 1;
        }
        w.print("    Addr:   0x{x} ({d})\n", .{ map.addr, map.addr }) catch return 1;
        w.print("    Size:   0x{x} ({d} bytes)\n", .{ map.size, map.size }) catch return 1;
        w.print("    Offset: 0x{x} ({d} bytes)\n", .{ map.offset, map.offset }) catch return 1;
    }
    out.end() catch return 1;
    return 0;
}

fn cmdUioPlan(allocator: Allocator, io: Io, sysfs: Io.Dir, name: []const u8, map_idx: usize) u8 {
    const devices = discoverUioDevices(allocator, io, sysfs) catch |err| {
        reportDiscoveryError(err);
        return 1;
    };
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }

    const dev_idx = findDeviceByName(devices, name) catch |err| switch (err) {
        UioError.DeviceNotFound => {
            std.debug.print("Error: device '{s}' not found\n", .{name});
            return 1;
        },
        UioError.AmbiguousName => {
            std.debug.print("Error: multiple devices match '{s}'; use a unique name\n", .{name});
            return 1;
        },
        else => {
            reportDiscoveryError(err);
            return 1;
        },
    };

    const device = devices[dev_idx];

    if (device.maps.len == 0) {
        std.debug.print("Error: device '{s}' has no memory maps\n", .{device.name});
        return 1;
    }
    if (map_idx >= device.maps.len) {
        std.debug.print("Error: map index {d} out of range (device has maps 0-{d})\n", .{ map_idx, device.maps.len - 1 });
        return 1;
    }

    const map = device.maps[map_idx];
    const page_size: u64 = @intCast(std.heap.pageSize());
    const file_offset = mmapFileOffsetForMap(map.index, page_size) catch {
        std.debug.print("Error: cannot compute the mmap file offset for map {d}\n", .{map.index});
        return 1;
    };
    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    w.print("=== Access Plan (DRY RUN) ===\n\n", .{}) catch return 1;
    w.print("Device:      {s}\n", .{device.name}) catch return 1;
    w.print("Device file: /dev/uio{d}\n", .{device.index}) catch return 1;
    w.print("Map index:   {d}\n", .{map.index}) catch return 1;
    if (map.name.len > 0) {
        w.print("Map name:    {s}\n", .{map.name}) catch return 1;
    }
    w.print("\n", .{}) catch return 1;
    w.print("Physical address: 0x{x}\n", .{map.addr}) catch return 1;
    w.print("Size:             {d} bytes ({d} KiB)\n", .{ map.size, map.size / 1024 }) catch return 1;
    w.print("Page size:        {d} bytes\n", .{page_size}) catch return 1;
    w.print("mmap file offset: 0x{x} (map index {d} x page size {d})\n", .{ file_offset, map.index, page_size }) catch return 1;
    w.print("Sysfs map offset: 0x{x} (device-memory offset within its page; not the mmap file offset)\n", .{map.offset}) catch return 1;
    w.print("\n", .{}) catch return 1;
    w.print("Planned operations:\n", .{}) catch return 1;
    w.print("  1. Open /dev/uio{d} (requires root or the uio group)\n", .{device.index}) catch return 1;
    w.print("  2. mmap PROT_READ|PROT_WRITE, length {d} bytes (mmap rounds up to whole pages),\n", .{map.size}) catch return 1;
    w.print("     with offset 0x{x} from /dev/uio{d}. The kernel's uio mmap uses the file\n", .{ file_offset, device.index }) catch return 1;
    w.print("     offset as the map index, so map {d} is selected by offset {d} * page size.\n", .{ map.index, map.index }) catch return 1;
    w.print("     Do not pass the sysfs map `offset` value here.\n", .{}) catch return 1;
    w.print("  3. Access {d} bytes of MMIO region mapped at physical 0x{x}\n", .{ map.size, map.addr }) catch return 1;
    w.print("  4. munmap and close on exit\n", .{}) catch return 1;
    w.print("\n", .{}) catch return 1;
    w.print("NOTE: dry run only; no device access is performed.\n", .{}) catch return 1;
    out.end() catch return 1;
    return 0;
}

pub fn ghrdLwBridgeEnabled(reset_register: u32) bool {
    return reset_register & GHRD_LW_BRIDGE_RESET_MASK == 0;
}

pub fn ghrdLwBridgeDeassertValue(reset_register: u32) u32 {
    return reset_register & ~GHRD_LW_BRIDGE_RESET_MASK;
}

pub fn ghrdOtherBridgesAreReset(reset_register: u32) bool {
    return reset_register & GHRD_OTHER_BRIDGES_RESET_MASK == GHRD_OTHER_BRIDGES_RESET_MASK;
}

const GhrdSysidInfo = struct {
    id: u32,
    timestamp: u32,
};

/// Reads one aligned 32-bit physical register through /dev/mem. The GHRD
/// bridge and peripheral addresses are page-aligned or word-aligned, and the
/// mapped page is always unmapped before returning.
fn readPhysical32(address: u64) anyerror!u32 {
    const page_size = std.heap.pageSize();
    const page_mask: u64 = @as(u64, @intCast(page_size)) - 1;
    const page_base = address & ~page_mask;
    const page_offset: usize = @intCast(address - page_base);
    const fd = try std.posix.openat(
        std.posix.AT.FDCWD,
        "/dev/mem",
        .{ .ACCMODE = .RDONLY, .SYNC = true },
        0,
    );
    defer _ = std.posix.system.close(fd);
    const mapped = try std.posix.mmap(
        null,
        page_size,
        .{ .READ = true },
        .{ .TYPE = .SHARED },
        fd,
        page_base,
    );
    defer std.posix.munmap(mapped);

    const word: *const volatile u32 = @ptrCast(@alignCast(mapped.ptr + page_offset));
    return word.*;
}

fn writePhysical32(address: u64, value: u32) anyerror!void {
    const page_size = std.heap.pageSize();
    const page_mask: u64 = @as(u64, @intCast(page_size)) - 1;
    const page_base = address & ~page_mask;
    const page_offset: usize = @intCast(address - page_base);
    const fd = try std.posix.openat(
        std.posix.AT.FDCWD,
        "/dev/mem",
        .{ .ACCMODE = .RDWR, .SYNC = true },
        0,
    );
    defer _ = std.posix.system.close(fd);
    const mapped = try std.posix.mmap(
        null,
        page_size,
        .{ .READ = true, .WRITE = true },
        .{ .TYPE = .SHARED },
        fd,
        page_base,
    );
    defer std.posix.munmap(mapped);

    const word: *volatile u32 = @ptrCast(@alignCast(mapped.ptr + page_offset));
    word.* = value;
}

fn readGhrdSysid() anyerror!GhrdSysidInfo {
    const reset_register = try readPhysical32(GHRD_LW_BRIDGE_RESET_ADDR);
    if (!ghrdLwBridgeEnabled(reset_register)) return error.GhrdBridgeDisabled;
    return .{
        .id = try readPhysical32(GHRD_SYSID_ADDR),
        .timestamp = try readPhysical32(GHRD_SYSID_ADDR + 4),
    };
}

fn cmdGhrdStatus() u8 {
    const reset_register = readPhysical32(GHRD_LW_BRIDGE_RESET_ADDR) catch |err| {
        std.debug.print("Error: cannot read the SoCFPGA bridge reset register: {t}\n", .{err});
        return 1;
    };
    const enabled = ghrdLwBridgeEnabled(reset_register);
    std.debug.print("GHRD lightweight bridge: {s}\n", .{if (enabled) "enabled" else "disabled"});
    if (!enabled) {
        std.debug.print("System ID: not read; run 'ghrd bridge enable' after loading the GHRD\n", .{});
        return 0;
    }

    const info = readGhrdSysid() catch |err| {
        std.debug.print("Error: cannot read the GHRD system ID: {t}\n", .{err});
        return 1;
    };
    std.debug.print("System ID: 0x{x:0>8} (expected 0x{x:0>8})\n", .{ info.id, GHRD_SYSID });
    std.debug.print("Timestamp: 0x{x:0>8}\n", .{info.timestamp});
    return if (info.id == GHRD_SYSID) 0 else 1;
}

fn cmdGhrdBridgeEnable() u8 {
    const before = readPhysical32(GHRD_LW_BRIDGE_RESET_ADDR) catch |err| {
        std.debug.print("Error: cannot read the SoCFPGA bridge reset register: {t}\n", .{err});
        return 1;
    };
    if (!ghrdOtherBridgesAreReset(before)) {
        std.debug.print(
            "Error: another HPS/FPGA bridge is already out of reset (0x{x:0>8}); refusing to replace the write-only L3 remap value\n",
            .{before},
        );
        return 1;
    }
    const after = ghrdLwBridgeDeassertValue(before);
    writePhysical32(GHRD_LW_BRIDGE_RESET_ADDR, after) catch |err| {
        std.debug.print("Error: cannot deassert the GHRD lightweight bridge: {t}\n", .{err});
        return 1;
    };
    // This is the value written by the in-tree SoCFPGA bridge driver's
    // enable path when only LWHPS2FPGA is active.
    writePhysical32(GHRD_L3_REMAP_ADDR, GHRD_L3_REMAP_ENABLED) catch |err| {
        std.debug.print("Error: cannot update the SoCFPGA L3 remap register: {t}\n", .{err});
        return 1;
    };
    const reset_readback = readPhysical32(GHRD_LW_BRIDGE_RESET_ADDR) catch |err| {
        std.debug.print("Error: cannot verify the SoCFPGA bridge reset register: {t}\n", .{err});
        return 1;
    };
    // The Cyclone V L3 remap register is write-only, so only verify the
    // readable reset-controller state here. The following GHRD SYSID check
    // verifies that the bridge is usable.
    if (!ghrdLwBridgeEnabled(reset_readback)) {
        std.debug.print(
            "Error: bridge reset readback still asserts reset (0x{x:0>8})\n",
            .{reset_readback},
        );
        return 1;
    }
    const info = readGhrdSysid() catch |err| {
        std.debug.print("Error: bridge is out of reset, but GHRD SYSID access failed: {t}\n", .{err});
        return 1;
    };
    if (info.id != GHRD_SYSID) {
        std.debug.print("Error: bridge is out of reset, but SYSID is 0x{x:0>8}, expected 0x{x:0>8}\n", .{ info.id, GHRD_SYSID });
        return 1;
    }
    std.debug.print("GHRD lightweight bridge enabled (reset 0x{x:0>8} -> 0x{x:0>8}, SYSID 0x{x:0>8})\n", .{ before, reset_readback, info.id });
    return 0;
}

fn cmdGhrdSysid() u8 {
    const info = readGhrdSysid() catch |err| {
        std.debug.print("Error: cannot read GHRD system ID: {t}\n", .{err});
        return 1;
    };
    std.debug.print("System ID: 0x{x:0>8} (expected 0x{x:0>8})\n", .{ info.id, GHRD_SYSID });
    std.debug.print("Timestamp: 0x{x:0>8}\n", .{info.timestamp});
    return if (info.id == GHRD_SYSID) 0 else 1;
}

fn cmdGhrdLedGet() u8 {
    const info = readGhrdSysid() catch |err| {
        std.debug.print("Error: cannot confirm the loaded GHRD system ID: {t}\n", .{err});
        return 1;
    };
    if (info.id != GHRD_SYSID) {
        std.debug.print("Error: loaded design ID 0x{x:0>8} does not match the GHRD\n", .{info.id});
        return 1;
    }
    const value = readPhysical32(GHRD_LED_PIO_ADDR) catch |err| {
        std.debug.print("Error: cannot read the GHRD LED PIO: {t}\n", .{err});
        return 1;
    };
    std.debug.print("LED PIO: 0x{x:0>2}\n", .{value & GHRD_LED_MASK});
    return 0;
}

fn cmdGhrdLedSet(value: u8) u8 {
    const info = readGhrdSysid() catch |err| {
        std.debug.print("Error: cannot confirm the loaded GHRD system ID: {t}\n", .{err});
        return 1;
    };
    if (info.id != GHRD_SYSID) {
        std.debug.print("Error: loaded design ID 0x{x:0>8} does not match the GHRD\n", .{info.id});
        return 1;
    }
    writePhysical32(GHRD_LED_PIO_ADDR, value) catch |err| {
        std.debug.print("Error: cannot write the GHRD LED PIO: {t}\n", .{err});
        return 1;
    };
    const readback = readPhysical32(GHRD_LED_PIO_ADDR) catch |err| {
        std.debug.print("Error: cannot read back the GHRD LED PIO: {t}\n", .{err});
        return 1;
    };
    if (readback & GHRD_LED_MASK != value) {
        std.debug.print("Error: LED PIO readback 0x{x:0>2} did not match requested value 0x{x:0>2}\n", .{ readback & GHRD_LED_MASK, value });
        return 1;
    }
    std.debug.print("LED PIO: 0x{x:0>2}\n", .{readback & GHRD_LED_MASK});
    return 0;
}

fn reportDiscoveryError(err: anyerror) void {
    switch (err) {
        UioError.NoDevicesFound => std.debug.print("Error: no UIO devices found under class/uio\n", .{}),
        UioError.FileAccessError => std.debug.print("Error: cannot read UIO device metadata from sysfs\n", .{}),
        else => std.debug.print("Error: {t}\n", .{err}),
    }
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

test "parseHexU64 accepts hex with and without 0x prefix" {
    try testing.expectEqual(@as(u64, 0xff200000), try parseHexU64("0xff200000\n"));
    try testing.expectEqual(@as(u64, 0xff200000), try parseHexU64("ff200000\n"));
    try testing.expectEqual(@as(u64, 0), try parseHexU64("0x0\n"));
    try testing.expectError(UioError.MalformedData, parseHexU64("not-hex"));
    try testing.expectError(UioError.MalformedData, parseHexU64(""));
}

test "cmdUioList succeeds on fixture" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureDevice(io, tmp.dir);
    try testing.expectEqual(@as(u8, 0), cmdUioList(testing.allocator, io, tmp.dir));
}

test "cmdUioList fails when no devices exist" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try testing.expectEqual(@as(u8, 1), cmdUioList(testing.allocator, io, tmp.dir));
}

test "cmdUioShow succeeds for fixture device" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureDevice(io, tmp.dir);
    try testing.expectEqual(@as(u8, 0), cmdUioShow(testing.allocator, io, tmp.dir, "test-device"));
}

test "cmdUioShow fails for unknown device" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureDevice(io, tmp.dir);
    try testing.expectEqual(@as(u8, 1), cmdUioShow(testing.allocator, io, tmp.dir, "missing"));
}

test "cmdUioShow fails for ambiguous device name" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureDevice(io, tmp.dir);
    try tmp.dir.createDirPath(io, "class/uio/uio1");
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio1/name", .data = "test-device\n" });
    try testing.expectEqual(@as(u8, 1), cmdUioShow(testing.allocator, io, tmp.dir, "test-device"));
}

test "cmdUioPlan succeeds for map 0" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureDevice(io, tmp.dir);
    try testing.expectEqual(@as(u8, 0), cmdUioPlan(testing.allocator, io, tmp.dir, "test-device", 0));
}

test "cmdUioPlan fails for out-of-range map" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureDevice(io, tmp.dir);
    try testing.expectEqual(@as(u8, 1), cmdUioPlan(testing.allocator, io, tmp.dir, "test-device", 1));
}

test "cmdUioPlan fails for device without maps" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try tmp.dir.createDirPath(io, "class/uio/uio0");
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = "mapless\n" });
    try testing.expectEqual(@as(u8, 1), cmdUioPlan(testing.allocator, io, tmp.dir, "mapless", 0));
}

test "mmapFileOffsetForMap multiplies the map index by the host page size" {
    // uio_mmap() treats the mmap offset (in pages) as the map index, so the
    // file offset for map N is N * page_size — never the sysfs `offset`
    // attribute (the device-memory offset within its page).
    try testing.expectEqual(@as(u64, 0), try mmapFileOffsetForMap(0, 4096));
    try testing.expectEqual(@as(u64, 4096), try mmapFileOffsetForMap(1, 4096));
    try testing.expectEqual(@as(u64, 2 * 4096), try mmapFileOffsetForMap(2, 4096));
    try testing.expectEqual(@as(u64, 8 * 8192), try mmapFileOffsetForMap(8, 8192));
    // Host page size must never be zero, and the multiply must not overflow.
    try testing.expectError(UioError.MalformedData, mmapFileOffsetForMap(1, 0));
    try testing.expectError(UioError.MalformedData, mmapFileOffsetForMap(std.math.maxInt(usize), 4096));
}

test "CLI parses the UIO list command with a global sysfs flag" {
    const parsed = try parseArgs(&.{ "ingrid-hps", "--sysfs-root", "/tmp/sys", "uio", "list" });
    try testing.expectEqualStrings("/tmp/sys", parsed.sysfs_root.?);
    try testing.expect(std.meta.activeTag(parsed.action) == .uio_list);
}

test "CLI parses device and map flags for UIO plan" {
    const parsed = try parseArgs(&.{
        "ingrid-hps",
        "uio",
        "plan",
        "--device",
        "mailbox",
        "--map",
        "2",
    });
    switch (parsed.action) {
        .uio_plan => |plan| {
            try testing.expectEqualStrings("mailbox", plan.device);
            try testing.expectEqual(@as(usize, 2), plan.map_index);
        },
        else => return error.TestUnexpectedResult,
    }
}

test "CLI requires named values for UIO commands" {
    try testing.expectError(
        CliParseError.MissingDevice,
        parseArgs(&.{ "ingrid-hps", "uio", "show" }),
    );
    try testing.expectError(
        CliParseError.MissingMapIndex,
        parseArgs(&.{ "ingrid-hps", "uio", "plan", "--device", "mailbox" }),
    );
    try testing.expectError(
        CliParseError.InvalidMapIndex,
        parseArgs(&.{ "ingrid-hps", "uio", "plan", "--device", "mailbox", "--map", "last" }),
    );
}

test "CLI rejects unknown flags and duplicate options" {
    try testing.expectError(
        CliParseError.UnknownOption,
        parseArgs(&.{ "ingrid-hps", "uio", "list", "--mystery" }),
    );
    try testing.expectError(
        CliParseError.DuplicateOption,
        parseArgs(&.{ "ingrid-hps", "uio", "list", "--sysfs-root", "/sys", "--sysfs-root", "/tmp/sys" }),
    );
}

test "GHRD bridge helpers change only the lightweight bridge reset bit" {
    try testing.expect(!ghrdLwBridgeEnabled(0x7));
    try testing.expect(ghrdLwBridgeEnabled(0x5));
    try testing.expectEqual(@as(u32, 0x5), ghrdLwBridgeDeassertValue(0x7));
    try testing.expectEqual(@as(u32, 0x5), ghrdLwBridgeDeassertValue(0x5));
    try testing.expectEqual(@as(u32, 0x80000005), ghrdLwBridgeDeassertValue(0x80000007));
    try testing.expect(ghrdOtherBridgesAreReset(0x7));
    try testing.expect(ghrdOtherBridgesAreReset(0x5));
    try testing.expect(!ghrdOtherBridgesAreReset(0x4));
}

test "CLI parses GHRD status and bridge commands" {
    const status = try parseArgs(&.{ "ingrid-hps", "ghrd", "status" });
    try testing.expect(std.meta.activeTag(status.action) == .ghrd_status);

    const enable = try parseArgs(&.{ "ingrid-hps", "ghrd", "bridge", "enable" });
    try testing.expect(std.meta.activeTag(enable.action) == .ghrd_bridge_enable);

    const sysid = try parseArgs(&.{ "ingrid-hps", "ghrd", "sysid" });
    try testing.expect(std.meta.activeTag(sysid.action) == .ghrd_sysid);
}

test "CLI parses bounded GHRD LED reads and writes" {
    const get = try parseArgs(&.{ "ingrid-hps", "ghrd", "led", "get" });
    try testing.expect(std.meta.activeTag(get.action) == .ghrd_led_get);

    const set_decimal = try parseArgs(&.{ "ingrid-hps", "ghrd", "led", "set", "--value", "127" });
    switch (set_decimal.action) {
        .ghrd_led_set => |value| try testing.expectEqual(@as(u8, 127), value),
        else => return error.TestUnexpectedResult,
    }

    const set_hex = try parseArgs(&.{ "ingrid-hps", "ghrd", "led", "set", "--value", "0x01" });
    switch (set_hex.action) {
        .ghrd_led_set => |value| try testing.expectEqual(@as(u8, 1), value),
        else => return error.TestUnexpectedResult,
    }

    try testing.expectError(
        CliParseError.InvalidLedValue,
        parseArgs(&.{ "ingrid-hps", "ghrd", "led", "set", "--value", "128" }),
    );
    try testing.expectError(
        CliParseError.MissingLedValue,
        parseArgs(&.{ "ingrid-hps", "ghrd", "led", "set" }),
    );
}
