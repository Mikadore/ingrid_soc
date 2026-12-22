const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;
const uio = @import("uio.zig");

// Ingrid HPS command-line binary.
//
// UIO commands discover Linux's HPS-to-FPGA devices through sysfs without
// assuming a fixed /dev/uioN index. The sysfs and device roots can be
// selected with --sysfs-root/--dev-root (or INGRID_SYSFS_ROOT /
// INGRID_DEV_ROOT) for fixture-based tests.

pub const SYSFS_DEFAULT = uio.SYSFS_DEFAULT;
pub const ENV_SYSFS_ROOT = uio.ENV_SYSFS_ROOT;
pub const DEV_DEFAULT = uio.DEV_DEFAULT;
pub const ENV_DEV_ROOT = uio.ENV_DEV_ROOT;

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

/// Reviewed GHRD onchip_memory2_0.s1 map: mm_bridge_0.m0 base 0x20000 within
/// the 0xff200000 LWHPS2FPGA window, 128 KiB span.
pub const GHRD_BRAM_UIO_NAME = "ghrd-bram";
pub const GHRD_BRAM_ADDR: u64 = 0xff220000;
pub const GHRD_BRAM_SIZE: u64 = 0x20000;
pub const GHRD_BRAM_END: u64 = GHRD_BRAM_ADDR + GHRD_BRAM_SIZE - 1;

const AccessWidth = enum(u8) {
    w8 = 8,
    w16 = 16,
    w32 = 32,
    w64 = 64,

    fn bytes(self: AccessWidth) usize {
        return @as(usize, @backingInt(self)) / 8;
    }

    fn alignment(self: AccessWidth) usize {
        return switch (self) {
            .w8 => 1,
            .w16 => 2,
            .w32, .w64 => 4,
        };
    }
};

const BramLocation = struct {
    device: []const u8,
    map_index: usize,
};

const BramReadRequest = struct {
    location: BramLocation,
    offset: u64,
    width: AccessWidth,
    count: usize,
};

const BramWriteRequest = struct {
    location: BramLocation,
    offset: u64,
    width: AccessWidth,
    value: u64,
};

const BramFillRequest = struct {
    location: BramLocation,
    offset: u64,
    width: AccessWidth,
    count: usize,
    value: u64,
};

const CliAction = union(enum) {
    help,
    uio_list,
    uio_show: []const u8,
    uio_plan: struct { device: []const u8, map_index: usize },
    bram_info: BramLocation,
    bram_read: BramReadRequest,
    bram_write: BramWriteRequest,
    bram_fill: BramFillRequest,
    ghrd_status,
    ghrd_bridge_enable,
    ghrd_sysid,
    ghrd_led_get,
    ghrd_led_set: u8,
};

const CliArgs = struct {
    sysfs_root: ?[]const u8 = null,
    dev_root: ?[]const u8 = null,
    action: CliAction,
};

const CliParseError = error{
    DuplicateOption,
    InvalidBramValue,
    InvalidCount,
    InvalidLedValue,
    InvalidMapIndex,
    InvalidOffset,
    InvalidWidth,
    MissingBramValue,
    MissingCommand,
    MissingCount,
    MissingDevice,
    MissingMapIndex,
    MissingGhrdSubcommand,
    MissingLedValue,
    MissingOffset,
    MissingOptionValue,
    MissingBramSubcommand,
    MissingSubcommand,
    TooManyPositionals,
    UnexpectedOption,
    UnknownCommand,
    UnknownOption,
};

fn parseErrorMessage(err: CliParseError) []const u8 {
    return switch (err) {
        CliParseError.DuplicateOption => "an option was supplied more than once",
        CliParseError.InvalidBramValue => "BRAM --value must fit the selected --width (8/16/32/64 bits)",
        CliParseError.InvalidCount => "BRAM --count must be a positive integer",
        CliParseError.InvalidLedValue => "LED value must be an integer from 0 through 127",
        CliParseError.InvalidMapIndex => "--map must be a non-negative integer",
        CliParseError.InvalidOffset => "--offset must be a non-negative integer (decimal or 0x hex)",
        CliParseError.InvalidWidth => "--width must be one of 8, 16, 32, 64",
        CliParseError.MissingBramValue => "bram write/fill requires --value",
        CliParseError.MissingCommand => "provide a command (for example: uio list or bram info)",
        CliParseError.MissingCount => "bram fill requires --count",
        CliParseError.MissingDevice => "this command requires --device NAME",
        CliParseError.MissingMapIndex => "this command requires --map INDEX",
        CliParseError.MissingGhrdSubcommand => "ghrd requires a subcommand (status, bridge, sysid, led)",
        CliParseError.MissingLedValue => "ghrd led set requires --value 0..127",
        CliParseError.MissingOffset => "bram read/write/fill requires --offset",
        CliParseError.MissingOptionValue => "an option is missing its value",
        CliParseError.MissingBramSubcommand => "bram requires a subcommand (info, read, write, fill)",
        CliParseError.MissingSubcommand => "uio requires a subcommand (list, show, plan)",
        CliParseError.TooManyPositionals => "too many positional arguments",
        CliParseError.UnexpectedOption => "an option is not valid for this command",
        CliParseError.UnknownCommand => "unknown command or subcommand",
        CliParseError.UnknownOption => "unknown option; use --help for usage",
    };
}

fn parseWidth(raw: []const u8) CliParseError!AccessWidth {
    const parsed = std.fmt.parseInt(u8, raw, 10) catch return CliParseError.InvalidWidth;
    return switch (parsed) {
        8 => .w8,
        16 => .w16,
        32 => .w32,
        64 => .w64,
        else => CliParseError.InvalidWidth,
    };
}

fn parseBramValue(raw: []const u8, width: AccessWidth) CliParseError!u64 {
    const value = std.fmt.parseInt(u64, raw, 0) catch return CliParseError.InvalidBramValue;
    const max_value: u64 = switch (width) {
        .w8 => 0xff,
        .w16 => 0xffff,
        .w32 => 0xffff_ffff,
        .w64 => std.math.maxInt(u64),
    };
    if (value > max_value) return CliParseError.InvalidBramValue;
    return value;
}

/// Parses argv including argv[0]. Command names are positional; command
/// parameters use named flags so the one binary can grow new HPS commands
/// without making their arguments ambiguous.
fn parseArgs(args: []const []const u8) CliParseError!CliArgs {
    var positionals: [4][]const u8 = undefined;
    var positional_count: usize = 0;
    var sysfs_root: ?[]const u8 = null;
    var dev_root: ?[]const u8 = null;
    var device: ?[]const u8 = null;
    var map_index: ?usize = null;
    var offset: ?u64 = null;
    var width: ?AccessWidth = null;
    var count: ?usize = null;
    var value_raw: ?[]const u8 = null;
    var i: usize = 1;

    while (i < args.len) {
        const arg = args[i];
        if (std.mem.eql(u8, arg, "-h") or std.mem.eql(u8, arg, "--help")) {
            return .{ .sysfs_root = sysfs_root, .dev_root = dev_root, .action = .help };
        } else if (std.mem.eql(u8, arg, "--sysfs-root")) {
            if (sysfs_root != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0) return CliParseError.MissingOptionValue;
            sysfs_root = args[i];
        } else if (std.mem.eql(u8, arg, "--dev-root")) {
            if (dev_root != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0) return CliParseError.MissingOptionValue;
            dev_root = args[i];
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
        } else if (std.mem.eql(u8, arg, "--offset")) {
            if (offset != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            offset = std.fmt.parseInt(u64, args[i], 0) catch return CliParseError.InvalidOffset;
        } else if (std.mem.eql(u8, arg, "--width")) {
            if (width != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            width = try parseWidth(args[i]);
        } else if (std.mem.eql(u8, arg, "--count")) {
            if (count != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            const parsed = std.fmt.parseInt(usize, args[i], 0) catch return CliParseError.InvalidCount;
            if (parsed == 0) return CliParseError.InvalidCount;
            count = parsed;
        } else if (std.mem.eql(u8, arg, "--value")) {
            if (value_raw != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            value_raw = args[i];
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
        if (dev_root != null or offset != null or width != null or count != null or value_raw != null) {
            return CliParseError.UnexpectedOption;
        }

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
    if (std.mem.eql(u8, positionals[0], "bram")) {
        if (positional_count < 2) return CliParseError.MissingBramSubcommand;
        if (positional_count != 2) return CliParseError.TooManyPositionals;

        const location = BramLocation{
            .device = device orelse GHRD_BRAM_UIO_NAME,
            .map_index = map_index orelse 0,
        };
        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "info")) {
            if (offset != null or width != null or count != null or value_raw != null) {
                return CliParseError.UnexpectedOption;
            }
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .bram_info = location },
            };
        }
        if (std.mem.eql(u8, subcommand, "read")) {
            if (value_raw != null) return CliParseError.UnexpectedOption;
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .bram_read = .{
                    .location = location,
                    .offset = offset orelse return CliParseError.MissingOffset,
                    .width = width orelse .w32,
                    .count = count orelse 1,
                } },
            };
        }
        if (std.mem.eql(u8, subcommand, "write")) {
            if (count != null) return CliParseError.UnexpectedOption;
            const selected_width = width orelse .w32;
            const raw_value = value_raw orelse return CliParseError.MissingBramValue;
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .bram_write = .{
                    .location = location,
                    .offset = offset orelse return CliParseError.MissingOffset,
                    .width = selected_width,
                    .value = try parseBramValue(raw_value, selected_width),
                } },
            };
        }
        if (std.mem.eql(u8, subcommand, "fill")) {
            const selected_width = width orelse .w32;
            const raw_value = value_raw orelse return CliParseError.MissingBramValue;
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .bram_fill = .{
                    .location = location,
                    .offset = offset orelse return CliParseError.MissingOffset,
                    .width = selected_width,
                    .count = count orelse return CliParseError.MissingCount,
                    .value = try parseBramValue(raw_value, selected_width),
                } },
            };
        }
        return CliParseError.UnknownCommand;
    }
    if (std.mem.eql(u8, positionals[0], "ghrd")) {
        if (sysfs_root != null or dev_root != null or device != null or map_index != null or
            offset != null or width != null or count != null)
        {
            return CliParseError.UnexpectedOption;
        }
        if (positional_count < 2) return CliParseError.MissingGhrdSubcommand;

        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "status")) {
            if (positional_count != 2 or value_raw != null) return CliParseError.UnexpectedOption;
            return .{ .sysfs_root = null, .action = .ghrd_status };
        }
        if (std.mem.eql(u8, subcommand, "sysid")) {
            if (positional_count != 2 or value_raw != null) return CliParseError.UnexpectedOption;
            return .{ .sysfs_root = null, .action = .ghrd_sysid };
        }
        if (std.mem.eql(u8, subcommand, "bridge")) {
            if (positional_count != 3 or value_raw != null) return CliParseError.UnexpectedOption;
            if (std.mem.eql(u8, positionals[2], "enable")) {
                return .{ .sysfs_root = null, .action = .ghrd_bridge_enable };
            }
            return CliParseError.UnknownCommand;
        }
        if (std.mem.eql(u8, subcommand, "led")) {
            if (positional_count != 3) return CliParseError.TooManyPositionals;
            if (std.mem.eql(u8, positionals[2], "get")) {
                if (value_raw != null) return CliParseError.UnexpectedOption;
                return .{ .sysfs_root = null, .action = .ghrd_led_get };
            }
            if (std.mem.eql(u8, positionals[2], "set")) {
                const raw = value_raw orelse return CliParseError.MissingLedValue;
                const parsed_value = std.fmt.parseInt(u16, raw, 0) catch return CliParseError.InvalidLedValue;
                if (parsed_value > 127) return CliParseError.InvalidLedValue;
                return .{ .sysfs_root = null, .action = .{ .ghrd_led_set = @intCast(parsed_value) } };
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
    const dev_root = parsed.dev_root orelse init.environ_map.get(ENV_DEV_ROOT) orelse DEV_DEFAULT;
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
        .bram_info => |location| cmdBramInfo(gpa, io, sysfs, dev_root, location),
        .bram_read => |req| cmdBramRead(gpa, io, sysfs, dev_root, req),
        .bram_write => |req| cmdBramWrite(gpa, io, sysfs, dev_root, req),
        .bram_fill => |req| cmdBramFill(gpa, io, sysfs, dev_root, req),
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
        \\Usage: ingrid-hps [--sysfs-root PATH] [--dev-root PATH] <command> [options]
        \\
        \\  uio list
        \\  uio show --device NAME
        \\  uio plan --device NAME --map INDEX
        \\  bram info [--device NAME] [--map INDEX]
        \\  bram read --offset OFFSET [--width 8|16|32|64] [--count N]
        \\  bram write --offset OFFSET --value VALUE [--width 8|16|32|64]
        \\  bram fill --offset OFFSET --count N --value VALUE [--width 8|16|32|64]
        \\  ghrd status
        \\  ghrd bridge enable
        \\  ghrd sysid
        \\  ghrd led get
        \\  ghrd led set --value 0..127
        \\
        \\Options:
        \\  --sysfs-root PATH     Override sysfs root (default: /sys)
        \\  --dev-root PATH       Override device root (default: /dev)
        \\  --device NAME         UIO device name (bram default: ghrd-bram)
        \\  --map INDEX           UIO map index (bram default: 0)
        \\  --offset OFFSET       Byte offset from the map's device base
        \\  --width BITS          MMIO access width: 8, 16, 32 (default), or 64
        \\  --count N             Number of values to read/fill
        \\  --value VALUE         Value to write (decimal or 0x hex)
        \\  -h, --help            Show this help and exit
        \\
        \\The INGRID_SYSFS_ROOT and INGRID_DEV_ROOT environment variables
        \\provide the same overrides for fixture-based testing.
        \\
    , .{}) catch return false;
    out.end() catch return false;
    return true;
}

// ============================================================================
// Commands
// ============================================================================

fn cmdUioList(allocator: Allocator, io: Io, sysfs: Io.Dir) u8 {
    const devices = uio.discoverUioDevices(allocator, io, sysfs) catch |err| {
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
    const devices = uio.discoverUioDevices(allocator, io, sysfs) catch |err| {
        reportDiscoveryError(err);
        return 1;
    };
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }

    const idx = uio.findDeviceByName(devices, name) catch |err| switch (err) {
        uio.UioError.DeviceNotFound => {
            std.debug.print("Error: device '{s}' not found\n", .{name});
            return 1;
        },
        uio.UioError.AmbiguousName => {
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
    const devices = uio.discoverUioDevices(allocator, io, sysfs) catch |err| {
        reportDiscoveryError(err);
        return 1;
    };
    defer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }

    const dev_idx = uio.findDeviceByName(devices, name) catch |err| switch (err) {
        uio.UioError.DeviceNotFound => {
            std.debug.print("Error: device '{s}' not found\n", .{name});
            return 1;
        },
        uio.UioError.AmbiguousName => {
            std.debug.print("Error: multiple devices match '{s}'; use a unique name\n", .{name});
            return 1;
        },
        else => {
            reportDiscoveryError(err);
            return 1;
        },
    };

    const device = devices[dev_idx];
    const map = uio.findMapByIndex(device, map_idx) catch |err| switch (err) {
        uio.UioError.NoMaps => {
            std.debug.print("Error: device '{s}' has no memory maps\n", .{device.name});
            return 1;
        },
        uio.UioError.MapNotFound => {
            if (device.maps.len > 0) {
                std.debug.print("Error: map index {d} not found (device has {d} map(s): {d}-{d})\n", .{
                    map_idx,
                    device.maps.len,
                    device.maps[0].index,
                    device.maps[device.maps.len - 1].index,
                });
            } else {
                std.debug.print("Error: map index {d} not found\n", .{map_idx});
            }
            return 1;
        },
        else => {
            reportDiscoveryError(err);
            return 1;
        },
    };

    const page_size: u64 = @intCast(std.heap.pageSize());
    const plan = uio.planMap(map, page_size) catch |err| {
        std.debug.print("Error: invalid UIO map {d}: {t}\n", .{ map.index, err });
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
    w.print("Physical map base: 0x{x}\n", .{plan.page_base}) catch return 1;
    w.print("Mappable range:    0x{x}..0x{x}\n", .{ plan.physical_start, plan.physicalEnd() }) catch return 1;
    w.print("Mappable size:     {d} bytes ({d} KiB)\n", .{ plan.mappable_length, plan.mappable_length / 1024 }) catch return 1;
    w.print("Page size:         {d} bytes\n", .{page_size}) catch return 1;
    w.print("mmap file offset:  0x{x} (map index {d} x page size {d})\n", .{ plan.mmap_file_offset, map.index, page_size }) catch return 1;
    w.print("Sysfs map offset:  0x{x} (device-memory offset within its page; not the mmap file offset)\n", .{plan.sysfs_offset}) catch return 1;
    w.print("Mapped length:     {d} bytes (mappable from device base: {d} bytes)\n", .{ plan.mapped_length, plan.mappable_length }) catch return 1;
    w.print("\n", .{}) catch return 1;
    w.print("Planned operations:\n", .{}) catch return 1;
    w.print("  1. Open /dev/uio{d} (requires root or the uio group)\n", .{device.index}) catch return 1;
    w.print("  2. mmap PROT_READ|PROT_WRITE, length {d} bytes (mmap rounds up to whole pages),\n", .{plan.mapped_length}) catch return 1;
    w.print("     with offset 0x{x} from /dev/uio{d}. The kernel's uio mmap uses the file\n", .{ plan.mmap_file_offset, device.index }) catch return 1;
    w.print("     offset as the map index, so map {d} is selected by offset {d} * page size.\n", .{ map.index, map.index }) catch return 1;
    w.print("     Do not pass the sysfs map `offset` value here.\n", .{}) catch return 1;
    w.print("  3. Start device access at mapped + 0x{x} (sysfs map offset); exact resource size\n", .{plan.sysfs_offset}) catch return 1;
    w.print("     must come from the component contract, not the possibly page-rounded map size.\n", .{}) catch return 1;
    w.print("     Sysfs mappable range: 0x{x}..0x{x} ({d} bytes)\n", .{ plan.physical_start, plan.physicalEnd(), plan.mappable_length }) catch return 1;
    w.print("  4. munmap and close on exit\n", .{}) catch return 1;
    w.print("\n", .{}) catch return 1;
    w.print("NOTE: dry run only; no device access is performed.\n", .{}) catch return 1;
    out.end() catch return 1;
    return 0;
}

// ============================================================================
// BRAM UIO playground
// ============================================================================

const BramError = uio.OpenMapError || Allocator.Error || error{GhrdBramRangeMismatch};

const OpenedBram = struct {
    devices: []uio.UioDevice,
    device_index: usize,
    map: uio.UioMap,
    mapped: uio.MappedMap,

    fn deinit(self: *OpenedBram, allocator: Allocator) void {
        self.mapped.deinit();
        for (self.devices) |*d| d.deinit(allocator);
        allocator.free(self.devices);
    }
};

/// Checks that the mapped region is exactly the reviewed GHRD BRAM window:
/// onchip_memory2_0.s1 (128 KiB) behind mm_bridge_0.m0 at HPS physical
/// 0xff220000..0xff23ffff.
pub fn matchesGhrdBramPlan(plan: uio.MapPlan) bool {
    return plan.physical_start == GHRD_BRAM_ADDR and plan.mappable_length == GHRD_BRAM_SIZE;
}

fn openBramMap(
    allocator: Allocator,
    io: Io,
    sysfs: Io.Dir,
    dev_root: []const u8,
    location: BramLocation,
) BramError!OpenedBram {
    const devices = try uio.discoverUioDevices(allocator, io, sysfs);
    errdefer {
        for (devices) |*d| d.deinit(allocator);
        allocator.free(devices);
    }

    const dev_idx = try uio.findDeviceByName(devices, location.device);
    const device = devices[dev_idx];
    const map = try uio.findMapByIndex(device, location.map_index);
    const page_size: u64 = @intCast(std.heap.pageSize());
    const plan = try uio.planMap(map, page_size);
    if (!matchesGhrdBramPlan(plan)) return error.GhrdBramRangeMismatch;

    var mapped = try uio.openMapIn(dev_root, device, location.map_index, page_size, GHRD_BRAM_SIZE);
    errdefer mapped.deinit();

    return .{
        .devices = devices,
        .device_index = dev_idx,
        .map = map,
        .mapped = mapped,
    };
}

fn reportBramOpenError(err: anyerror, location: BramLocation) void {
    switch (err) {
        uio.UioError.NoDevicesFound => std.debug.print("Error: no UIO devices found under class/uio\n", .{}),
        uio.UioError.DeviceNotFound => std.debug.print("Error: UIO device '{s}' not found\n", .{location.device}),
        uio.UioError.AmbiguousName => std.debug.print("Error: multiple UIO devices match '{s}'; use a unique name\n", .{location.device}),
        uio.UioError.NoMaps => std.debug.print("Error: device '{s}' has no memory maps\n", .{location.device}),
        uio.UioError.MapNotFound => std.debug.print("Error: device '{s}' has no map index {d}\n", .{ location.device, location.map_index }),
        error.GhrdBramRangeMismatch => std.debug.print(
            "Error: map {d} does not match the reviewed GHRD BRAM window 0x{x}..0x{x} ({d} bytes)\n",
            .{ location.map_index, GHRD_BRAM_ADDR, GHRD_BRAM_END, GHRD_BRAM_SIZE },
        ),
        error.FileNotFound => std.debug.print("Error: UIO device file not found (check the UIO binding)\n", .{}),
        error.PermissionDenied, error.AccessDenied => std.debug.print(
            "Error: permission denied opening the UIO device file (run as root or grant UIO access)\n",
            .{},
        ),
        else => std.debug.print("Error: cannot open or map the GHRD BRAM UIO device: {t}\n", .{err}),
    }
}

fn reportAccessError(err: anyerror) void {
    switch (err) {
        uio.UioError.AccessOutOfBounds => std.debug.print("Error: access is outside the mapped BRAM region\n", .{}),
        uio.UioError.AccessMisaligned => std.debug.print("Error: access offset is not aligned for the requested width\n", .{}),
        else => std.debug.print("Error: BRAM access failed: {t}\n", .{err}),
    }
}

fn readWidth(mmio: uio.Mmio, width: AccessWidth, offset: usize) uio.UioError!u64 {
    return switch (width) {
        .w8 => @as(u64, try mmio.read8(offset)),
        .w16 => @as(u64, try mmio.read16(offset)),
        .w32 => @as(u64, try mmio.read32(offset)),
        .w64 => try mmio.read64(offset),
    };
}

fn writeWidth(mmio: uio.Mmio, width: AccessWidth, offset: usize, value: u64) uio.UioError!void {
    switch (width) {
        .w8 => try mmio.write8(offset, @truncate(value)),
        .w16 => try mmio.write16(offset, @truncate(value)),
        .w32 => try mmio.write32(offset, @truncate(value)),
        .w64 => try mmio.write64(offset, value),
    }
}

fn itemOffset(base: u64, index: usize, stride: usize) ?u64 {
    const delta = std.math.mul(u64, @intCast(index), @intCast(stride)) catch return null;
    return std.math.add(u64, base, delta) catch null;
}

fn printMmioLine(w: anytype, width: AccessWidth, offset: u64, value: u64) !void {
    switch (width) {
        .w8 => try w.print("0x{x:0>8}: 0x{x:0>2}\n", .{ offset, value }),
        .w16 => try w.print("0x{x:0>8}: 0x{x:0>4}\n", .{ offset, value }),
        .w32 => try w.print("0x{x:0>8}: 0x{x:0>8}\n", .{ offset, value }),
        .w64 => try w.print("0x{x:0>8}: 0x{x:0>16}\n", .{ offset, value }),
    }
}

fn cmdBramInfo(
    allocator: Allocator,
    io: Io,
    sysfs: Io.Dir,
    dev_root: []const u8,
    location: BramLocation,
) u8 {
    var opened = openBramMap(allocator, io, sysfs, dev_root, location) catch |err| {
        reportBramOpenError(err, location);
        return 1;
    };
    defer opened.deinit(allocator);

    const device = opened.devices[opened.device_index];
    const map = opened.map;
    const plan = opened.mapped.plan;
    var path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const path = uio.formatDevicePath(&path_buf, dev_root, device.index) catch "<path too long>";

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    w.print("Device: {s} (uio{d})\n", .{ device.name, device.index }) catch return 1;
    w.print("Device file: {s}\n", .{path}) catch return 1;
    w.print("Map index: {d}\n", .{map.index}) catch return 1;
    if (map.name.len > 0) {
        w.print("Map name: {s}\n", .{map.name}) catch return 1;
    }
    w.print("Physical range: 0x{x}..0x{x}\n", .{ plan.physical_start, plan.physicalEnd() }) catch return 1;
    w.print("Size: {d} bytes ({d} KiB)\n", .{ opened.mapped.mmio.len, opened.mapped.mmio.len / 1024 }) catch return 1;
    w.print("Page size: {d} bytes\n", .{plan.page_size}) catch return 1;
    w.print("mmap file offset: 0x{x} (map index {d} x page size)\n", .{ plan.mmap_file_offset, map.index }) catch return 1;
    w.print("Sysfs map offset: 0x{x}\n", .{plan.sysfs_offset}) catch return 1;
    w.print("Mapped length: {d} bytes; declared resource length: {d} bytes\n", .{ plan.mapped_length, opened.mapped.mmio.len }) catch return 1;
    w.print("GHRD BRAM range check: OK (0x{x}..0x{x})\n", .{ GHRD_BRAM_ADDR, GHRD_BRAM_END }) catch return 1;
    out.end() catch return 1;
    return 0;
}

fn cmdBramRead(
    allocator: Allocator,
    io: Io,
    sysfs: Io.Dir,
    dev_root: []const u8,
    req: BramReadRequest,
) u8 {
    var opened = openBramMap(allocator, io, sysfs, dev_root, req.location) catch |err| {
        reportBramOpenError(err, req.location);
        return 1;
    };
    defer opened.deinit(allocator);

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    var i: usize = 0;
    while (i < req.count) : (i += 1) {
        const off64 = itemOffset(req.offset, i, req.width.bytes()) orelse {
            std.debug.print("Error: access offset overflow\n", .{});
            return 1;
        };
        const off = std.math.cast(usize, off64) orelse {
            reportAccessError(uio.UioError.AccessOutOfBounds);
            return 1;
        };
        const value = readWidth(opened.mapped.mmio, req.width, off) catch |err| {
            reportAccessError(err);
            return 1;
        };
        printMmioLine(w, req.width, off64, value) catch return 1;
    }
    out.end() catch return 1;
    return 0;
}

fn cmdBramWrite(
    allocator: Allocator,
    io: Io,
    sysfs: Io.Dir,
    dev_root: []const u8,
    req: BramWriteRequest,
) u8 {
    var opened = openBramMap(allocator, io, sysfs, dev_root, req.location) catch |err| {
        reportBramOpenError(err, req.location);
        return 1;
    };
    defer opened.deinit(allocator);

    const off = std.math.cast(usize, req.offset) orelse {
        reportAccessError(uio.UioError.AccessOutOfBounds);
        return 1;
    };
    writeWidth(opened.mapped.mmio, req.width, off, req.value) catch |err| {
        reportAccessError(err);
        return 1;
    };
    const readback = readWidth(opened.mapped.mmio, req.width, off) catch |err| {
        reportAccessError(err);
        return 1;
    };
    if (readback != req.value) {
        std.debug.print("Error: readback 0x{x} does not match written value 0x{x}\n", .{ readback, req.value });
        return 1;
    }

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    printMmioLine(w, req.width, req.offset, req.value) catch return 1;
    w.print("write verified (readback 0x{x})\n", .{readback}) catch return 1;
    out.end() catch return 1;
    return 0;
}

fn cmdBramFill(
    allocator: Allocator,
    io: Io,
    sysfs: Io.Dir,
    dev_root: []const u8,
    req: BramFillRequest,
) u8 {
    var opened = openBramMap(allocator, io, sysfs, dev_root, req.location) catch |err| {
        reportBramOpenError(err, req.location);
        return 1;
    };
    defer opened.deinit(allocator);

    const start = std.math.cast(usize, req.offset) orelse {
        reportAccessError(uio.UioError.AccessOutOfBounds);
        return 1;
    };
    const total_bytes = std.math.mul(usize, req.count, req.width.bytes()) catch {
        std.debug.print("Error: access length overflow\n", .{});
        return 1;
    };
    opened.mapped.mmio.validateRange(start, total_bytes, req.width.alignment()) catch |err| {
        reportAccessError(err);
        return 1;
    };

    var i: usize = 0;
    while (i < req.count) : (i += 1) {
        const off64 = itemOffset(req.offset, i, req.width.bytes()) orelse {
            std.debug.print("Error: access offset overflow\n", .{});
            return 1;
        };
        const off = std.math.cast(usize, off64) orelse {
            reportAccessError(uio.UioError.AccessOutOfBounds);
            return 1;
        };
        writeWidth(opened.mapped.mmio, req.width, off, req.value) catch |err| {
            reportAccessError(err);
            return 1;
        };
        const readback = readWidth(opened.mapped.mmio, req.width, off) catch |err| {
            reportAccessError(err);
            return 1;
        };
        if (readback != req.value) {
            std.debug.print(
                "Error: readback 0x{x} at offset 0x{x} does not match written value 0x{x}\n",
                .{ readback, off64, req.value },
            );
            return 1;
        }
    }

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    out.interface.print(
        "Filled {d} x {d}-bit value(s) 0x{x} starting at 0x{x}; readback verified\n",
        .{ req.count, @backingInt(req.width), req.value, req.offset },
    ) catch return 1;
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
        uio.UioError.NoDevicesFound => std.debug.print("Error: no UIO devices found under class/uio\n", .{}),
        uio.UioError.FileAccessError => std.debug.print("Error: cannot read UIO device metadata from sysfs\n", .{}),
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

/// Creates the reviewed GHRD BRAM UIO fixture plus a regular file standing in
/// for /dev/uio0 (mapped with the same mmap offset/length contract).
fn fixtureBramDevice(io: Io, dir: Io.Dir) !void {
    try dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = GHRD_BRAM_UIO_NAME ++ "\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/dev", .data = "253:0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff220000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x20000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "0x0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/name", .data = "bram\n" });

    try dir.createDirPath(io, "dev");
    const file = try dir.createFile(io, "dev/uio0", .{ .read = true, .truncate = true });
    defer file.close(io);
    try file.setLength(io, GHRD_BRAM_SIZE);
}

fn fixtureDevRoot(io: Io, dir: Io.Dir, buf: []u8) ![]const u8 {
    var dir_path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dir_len = try dir.realPath(io, &dir_path_buf);
    return std.fmt.bufPrint(buf, "{s}/dev", .{dir_path_buf[0..dir_len]});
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

test "matchesGhrdBramPlan requires the exact reviewed window" {
    const good = try uio.planMap(.{
        .index = 0,
        .name = "bram",
        .addr = GHRD_BRAM_ADDR,
        .size = GHRD_BRAM_SIZE,
        .offset = 0,
    }, 4096);
    try testing.expect(matchesGhrdBramPlan(good));
    try testing.expectEqual(@as(u64, 0xff23ffff), good.physicalEnd());

    const wrong_addr = try uio.planMap(.{
        .index = 0,
        .name = "bram",
        .addr = 0xff200000,
        .size = GHRD_BRAM_SIZE,
        .offset = 0,
    }, 4096);
    try testing.expect(!matchesGhrdBramPlan(wrong_addr));

    const wrong_size = try uio.planMap(.{
        .index = 0,
        .name = "bram",
        .addr = GHRD_BRAM_ADDR,
        .size = GHRD_BRAM_SIZE / 2,
        .offset = 0,
    }, 4096);
    try testing.expect(!matchesGhrdBramPlan(wrong_size));
}

test "CLI parses BRAM playground commands and defaults" {
    const info = try parseArgs(&.{ "ingrid-hps", "bram", "info" });
    const info_action = switch (info.action) {
        .bram_info => |location| location,
        else => return error.TestUnexpectedResult,
    };
    try testing.expectEqualStrings(GHRD_BRAM_UIO_NAME, info_action.device);
    try testing.expectEqual(@as(usize, 0), info_action.map_index);

    const read = try parseArgs(&.{
        "ingrid-hps",
        "--sysfs-root",
        "/tmp/sys",
        "--dev-root",
        "/tmp/dev",
        "bram",
        "read",
        "--device",
        "custom-bram",
        "--map",
        "1",
        "--offset",
        "0x10",
        "--width",
        "16",
        "--count",
        "3",
    });
    try testing.expectEqualStrings("/tmp/sys", read.sysfs_root.?);
    try testing.expectEqualStrings("/tmp/dev", read.dev_root.?);
    switch (read.action) {
        .bram_read => |req| {
            try testing.expectEqualStrings("custom-bram", req.location.device);
            try testing.expectEqual(@as(usize, 1), req.location.map_index);
            try testing.expectEqual(@as(u64, 0x10), req.offset);
            try testing.expectEqual(AccessWidth.w16, req.width);
            try testing.expectEqual(@as(usize, 3), req.count);
        },
        else => return error.TestUnexpectedResult,
    }

    const write = try parseArgs(&.{
        "ingrid-hps",
        "bram",
        "write",
        "--offset",
        "4",
        "--value",
        "0xdeadbeef",
    });
    switch (write.action) {
        .bram_write => |req| {
            try testing.expectEqual(@as(u64, 4), req.offset);
            try testing.expectEqual(AccessWidth.w32, req.width);
            try testing.expectEqual(@as(u64, 0xdeadbeef), req.value);
        },
        else => return error.TestUnexpectedResult,
    }

    const fill = try parseArgs(&.{
        "ingrid-hps",
        "bram",
        "fill",
        "--offset",
        "0",
        "--count",
        "8",
        "--width",
        "8",
        "--value",
        "0xaa",
    });
    switch (fill.action) {
        .bram_fill => |req| {
            try testing.expectEqual(@as(usize, 8), req.count);
            try testing.expectEqual(AccessWidth.w8, req.width);
            try testing.expectEqual(@as(u64, 0xaa), req.value);
        },
        else => return error.TestUnexpectedResult,
    }
}

test "CLI rejects invalid BRAM options and values" {
    try testing.expectError(
        CliParseError.MissingOffset,
        parseArgs(&.{ "ingrid-hps", "bram", "read" }),
    );
    try testing.expectError(
        CliParseError.MissingBramValue,
        parseArgs(&.{ "ingrid-hps", "bram", "write", "--offset", "0" }),
    );
    try testing.expectError(
        CliParseError.MissingCount,
        parseArgs(&.{ "ingrid-hps", "bram", "fill", "--offset", "0", "--value", "1" }),
    );
    try testing.expectError(
        CliParseError.InvalidWidth,
        parseArgs(&.{ "ingrid-hps", "bram", "read", "--offset", "0", "--width", "24" }),
    );
    try testing.expectError(
        CliParseError.InvalidCount,
        parseArgs(&.{ "ingrid-hps", "bram", "fill", "--offset", "0", "--count", "0", "--value", "1" }),
    );
    try testing.expectError(
        CliParseError.InvalidOffset,
        parseArgs(&.{ "ingrid-hps", "bram", "read", "--offset", "nope" }),
    );
    try testing.expectError(
        CliParseError.InvalidBramValue,
        parseArgs(&.{ "ingrid-hps", "bram", "write", "--offset", "0", "--width", "8", "--value", "256" }),
    );
    try testing.expectError(
        CliParseError.InvalidBramValue,
        parseArgs(&.{ "ingrid-hps", "bram", "write", "--offset", "0", "--value", "0x1_0000_0000_0000_0000" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "bram", "read", "--offset", "0", "--value", "1" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "--dev-root", "/tmp/dev", "uio", "list" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "--dev-root", "/tmp/dev", "ghrd", "status" }),
    );
}

test "cmdBramInfo succeeds on the GHRD BRAM fixture" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureBramDevice(io, tmp.dir);
    var dev_root_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_root_buf);

    try testing.expectEqual(@as(u8, 0), cmdBramInfo(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .device = GHRD_BRAM_UIO_NAME, .map_index = 0 },
    ));
}

test "cmdBramWrite and cmdBramRead access the mapped fixture" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureBramDevice(io, tmp.dir);
    var dev_root_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_root_buf);
    const location = BramLocation{ .device = GHRD_BRAM_UIO_NAME, .map_index = 0 };

    try testing.expectEqual(@as(u8, 0), cmdBramWrite(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = 0x10, .width = .w32, .value = 0xdeadbeef },
    ));
    try testing.expectEqual(@as(u8, 0), cmdBramRead(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = 0x10, .width = .w32, .count = 1 },
    ));

    // The write/read went through mmap; verify the backing file bytes too.
    const file = try tmp.dir.openFile(io, "dev/uio0", .{});
    defer file.close(io);
    var bytes: [4]u8 = undefined;
    _ = try file.readPositionalAll(io, &bytes, 0x10);
    try testing.expectEqualSlices(u8, &.{ 0xef, 0xbe, 0xad, 0xde }, &bytes);

    try testing.expectEqual(@as(u8, 0), cmdBramFill(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = 0, .width = .w64, .count = 2, .value = 0x0123456789abcdef },
    ));
}

test "cmdBramFill rejects the whole range before writing anything" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureBramDevice(io, tmp.dir);
    var dev_root_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_root_buf);
    const location = BramLocation{ .device = GHRD_BRAM_UIO_NAME, .map_index = 0 };
    const last_word = GHRD_BRAM_SIZE - 4;
    const sentinel: u32 = 0x13579bdf;

    try testing.expectEqual(@as(u8, 0), cmdBramWrite(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = last_word, .width = .w32, .value = sentinel },
    ));
    try testing.expectEqual(@as(u8, 1), cmdBramFill(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = last_word, .width = .w32, .count = 2, .value = 0xdeadbeef },
    ));

    const file = try tmp.dir.openFile(io, "dev/uio0", .{});
    defer file.close(io);
    var bytes: [4]u8 = undefined;
    _ = try file.readPositionalAll(io, &bytes, last_word);
    try testing.expectEqualSlices(u8, &.{ 0xdf, 0x9b, 0x57, 0x13 }, &bytes);
}

test "cmdBramRead and cmdBramWrite reject bounds, alignment, and wrong maps" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureBramDevice(io, tmp.dir);
    var dev_root_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_root_buf);
    const location = BramLocation{ .device = GHRD_BRAM_UIO_NAME, .map_index = 0 };

    try testing.expectEqual(@as(u8, 0), cmdBramRead(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = GHRD_BRAM_SIZE - 4, .width = .w32, .count = 1 },
    ));
    try testing.expectEqual(@as(u8, 1), cmdBramRead(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = GHRD_BRAM_SIZE - 2, .width = .w32, .count = 1 },
    ));
    try testing.expectEqual(@as(u8, 1), cmdBramRead(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = 1, .width = .w32, .count = 1 },
    ));
    try testing.expectEqual(@as(u8, 1), cmdBramWrite(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = location, .offset = GHRD_BRAM_SIZE - 2, .width = .w32, .value = 1 },
    ));
    try testing.expectEqual(@as(u8, 1), cmdBramRead(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .location = .{ .device = "missing", .map_index = 0 }, .offset = 0, .width = .w32, .count = 1 },
    ));
    try testing.expectEqual(@as(u8, 1), cmdBramInfo(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        .{ .device = GHRD_BRAM_UIO_NAME, .map_index = 1 },
    ));

    // A fixture with the wrong physical window must be refused before mapping.
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff200000\n" });
    try testing.expectEqual(@as(u8, 1), cmdBramInfo(
        testing.allocator,
        io,
        tmp.dir,
        dev_root,
        location,
    ));
}
