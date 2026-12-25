const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;
const uio = @import("uio.zig");
const ingrid = @import("ingrid.zig");
const platform = @import("platform");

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

/// Ingrid bring-up control/status block (`ingrid_bringup`, HPS physical
/// 0xff207000-0xff20701f; docs/15-core-program-bringup.md). CONTROL bit 0 is
/// the sticky write-one-to-set CORE_RELEASE request; STATUS bit 1 is the
/// synchronized CORE_RELEASED level and STATUS bit 0 the (inactive under the
/// trap core) HALTED flag.
pub const CORE_CONTROL_ADDR: u64 = 0xff207000;
pub const CORE_STATUS_ADDR: u64 = 0xff207004;
pub const CORE_RELEASE_BIT: u5 = 0;
pub const CORE_HALTED_BIT: u5 = 0;
pub const CORE_RELEASED_BIT: u5 = 1;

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

const MboxLocation = struct {
    device: []const u8,
};

const BootRunRequest = struct {
    payload: []const u8,
    base: u64,
    entry: u64,
    seq: ?u64,
    timeout_ms: u64,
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
    mbox_info: MboxLocation,
    mbox_status: MboxLocation,
    boot_run: BootRunRequest,
    ghrd_status,
    ghrd_bridge_enable,
    ghrd_sysid,
    ghrd_led_get,
    ghrd_led_set: u8,
    core_release,
    core_status,
};

const CliArgs = struct {
    sysfs_root: ?[]const u8 = null,
    dev_root: ?[]const u8 = null,
    action: CliAction,
};

const CliParseError = error{
    DuplicateOption,
    InvalidBase,
    InvalidBramValue,
    InvalidCount,
    InvalidEntry,
    InvalidLedValue,
    InvalidMapIndex,
    InvalidOffset,
    InvalidSeq,
    InvalidTimeout,
    InvalidWidth,
    MissingBramValue,
    MissingBootSubcommand,
    MissingCommand,
    MissingCount,
    MissingCoreSubcommand,
    MissingDevice,
    MissingMapIndex,
    MissingMboxSubcommand,
    MissingGhrdSubcommand,
    MissingLedValue,
    MissingOffset,
    MissingOptionValue,
    MissingPayload,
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
        CliParseError.InvalidBase => "boot --base must be a non-negative integer (decimal or 0x hex)",
        CliParseError.InvalidBramValue => "BRAM --value must fit the selected --width (8/16/32/64 bits)",
        CliParseError.InvalidCount => "BRAM --count must be a positive integer",
        CliParseError.InvalidEntry => "boot --entry must be a non-negative integer (decimal or 0x hex)",
        CliParseError.InvalidLedValue => "LED value must be an integer from 0 through 127",
        CliParseError.InvalidMapIndex => "--map must be a non-negative integer",
        CliParseError.InvalidOffset => "--offset must be a non-negative integer (decimal or 0x hex)",
        CliParseError.InvalidSeq => "boot --seq must be a non-negative integer",
        CliParseError.InvalidTimeout => "boot --timeout must be a non-negative integer of milliseconds",
        CliParseError.InvalidWidth => "--width must be one of 8, 16, 32, 64",
        CliParseError.MissingBramValue => "bram write/fill requires --value",
        CliParseError.MissingBootSubcommand => "boot requires a subcommand (run)",
        CliParseError.MissingCommand => "provide a command (for example: uio list or bram info)",
        CliParseError.MissingCount => "bram fill requires --count",
        CliParseError.MissingCoreSubcommand => "core requires a subcommand (release, status)",
        CliParseError.MissingDevice => "this command requires --device NAME",
        CliParseError.MissingMapIndex => "this command requires --map INDEX",
        CliParseError.MissingMboxSubcommand => "mbox requires a subcommand (info, status)",
        CliParseError.MissingGhrdSubcommand => "ghrd requires a subcommand (status, bridge, sysid, led)",
        CliParseError.MissingLedValue => "ghrd led set requires --value 0..127",
        CliParseError.MissingOffset => "bram read/write/fill requires --offset",
        CliParseError.MissingOptionValue => "an option is missing its value",
        CliParseError.MissingPayload => "boot run requires --payload FILE",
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
    var payload_path: ?[]const u8 = null;
    var base_raw: ?u64 = null;
    var entry_raw: ?u64 = null;
    var seq_raw: ?u64 = null;
    var timeout_raw: ?u64 = null;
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
        } else if (std.mem.eql(u8, arg, "--payload")) {
            if (payload_path != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            payload_path = args[i];
        } else if (std.mem.eql(u8, arg, "--base")) {
            if (base_raw != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            base_raw = std.fmt.parseInt(u64, args[i], 0) catch return CliParseError.InvalidBase;
        } else if (std.mem.eql(u8, arg, "--entry")) {
            if (entry_raw != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            entry_raw = std.fmt.parseInt(u64, args[i], 0) catch return CliParseError.InvalidEntry;
        } else if (std.mem.eql(u8, arg, "--seq")) {
            if (seq_raw != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            seq_raw = std.fmt.parseInt(u64, args[i], 0) catch return CliParseError.InvalidSeq;
        } else if (std.mem.eql(u8, arg, "--timeout")) {
            if (timeout_raw != null) return CliParseError.DuplicateOption;
            i += 1;
            if (i >= args.len or args[i].len == 0 or std.mem.startsWith(u8, args[i], "--")) {
                return CliParseError.MissingOptionValue;
            }
            timeout_raw = std.fmt.parseInt(u64, args[i], 0) catch return CliParseError.InvalidTimeout;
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
    // Options that only the mbox/boot commands accept; every other branch
    // rejects them explicitly instead of silently ignoring them.
    const needs_boot_options = payload_path != null or base_raw != null or entry_raw != null or
        seq_raw != null or timeout_raw != null;
    if (std.mem.eql(u8, positionals[0], "uio")) {
        if (positional_count != 2) return CliParseError.TooManyPositionals;
        if (dev_root != null or offset != null or width != null or count != null or value_raw != null or needs_boot_options) {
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
        if (needs_boot_options) return CliParseError.UnexpectedOption;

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
    if (std.mem.eql(u8, positionals[0], "mbox")) {
        if (positional_count < 2) return CliParseError.MissingMboxSubcommand;
        if (positional_count != 2) return CliParseError.TooManyPositionals;
        if (map_index != null or offset != null or width != null or count != null or
            value_raw != null or needs_boot_options)
        {
            return CliParseError.UnexpectedOption;
        }

        const location = MboxLocation{ .device = device orelse ingrid.Mbox.DEVICE_NAME };
        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "info")) {
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .mbox_info = location },
            };
        }
        if (std.mem.eql(u8, subcommand, "status")) {
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .mbox_status = location },
            };
        }
        return CliParseError.UnknownCommand;
    }
    if (std.mem.eql(u8, positionals[0], "boot")) {
        if (positional_count < 2) return CliParseError.MissingBootSubcommand;
        if (positional_count != 2) return CliParseError.TooManyPositionals;
        if (device != null or map_index != null or offset != null or width != null or count != null or value_raw != null) {
            return CliParseError.UnexpectedOption;
        }

        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "run")) {
            const base = base_raw orelse platform.payload_base;
            return .{
                .sysfs_root = sysfs_root,
                .dev_root = dev_root,
                .action = .{ .boot_run = .{
                    .payload = payload_path orelse return CliParseError.MissingPayload,
                    .base = base,
                    .entry = entry_raw orelse base,
                    .seq = seq_raw,
                    .timeout_ms = timeout_raw orelse ingrid.DEFAULT_TIMEOUT_MS,
                } },
            };
        }
        return CliParseError.UnknownCommand;
    }
    if (std.mem.eql(u8, positionals[0], "ghrd")) {
        if (sysfs_root != null or dev_root != null or device != null or map_index != null or
            offset != null or width != null or count != null or needs_boot_options)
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
    if (std.mem.eql(u8, positionals[0], "core")) {
        if (sysfs_root != null or dev_root != null or device != null or map_index != null or
            offset != null or width != null or count != null or value_raw != null or needs_boot_options)
        {
            return CliParseError.UnexpectedOption;
        }
        if (positional_count < 2) return CliParseError.MissingCoreSubcommand;
        if (positional_count != 2) return CliParseError.TooManyPositionals;

        const subcommand = positionals[1];
        if (std.mem.eql(u8, subcommand, "release")) {
            return .{ .sysfs_root = null, .action = .core_release };
        }
        if (std.mem.eql(u8, subcommand, "status")) {
            return .{ .sysfs_root = null, .action = .core_status };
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
        .mbox_info => |loc| cmdMboxInfo(gpa, io, sysfs_root, dev_root, loc.device),
        .mbox_status => |loc| cmdMboxStatus(gpa, io, sysfs_root, dev_root, loc.device),
        .boot_run => |req| cmdBootRun(gpa, io, sysfs_root, dev_root, req),
        .ghrd_status => cmdGhrdStatus(),
        .ghrd_bridge_enable => cmdGhrdBridgeEnable(),
        .ghrd_sysid => cmdGhrdSysid(),
        .ghrd_led_get => cmdGhrdLedGet(),
        .ghrd_led_set => |value| cmdGhrdLedSet(value),
        .core_release => cmdCoreRelease(),
        .core_status => cmdCoreStatus(),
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
        \\  mbox info [--device NAME]
        \\  mbox status [--device NAME]
        \\  boot run --payload FILE [--base BASE] [--entry ENTRY] [--seq N] [--timeout MS]
        \\  ghrd status
        \\  ghrd bridge enable
        \\  ghrd sysid
        \\  ghrd led get
        \\  ghrd led set --value 0..127
        \\  core release
        \\  core status
        \\
        \\Options:
        \\  --sysfs-root PATH     Override sysfs root (default: /sys)
        \\  --dev-root PATH       Override device root (default: /dev)
        \\  --device NAME         UIO device name (bram default: ghrd-bram;
        \\                        mbox default: ingrid-mbox)
        \\  --map INDEX           UIO map index (bram default: 0)
        \\  --offset OFFSET       Byte offset from the map's device base
        \\  --width BITS          MMIO access width: 8, 16, 32 (default), or 64
        \\  --count N             Number of values to read/fill
        \\  --value VALUE         Value to write (decimal or 0x hex)
        \\  --payload FILE        Raw payload image to stage (boot run)
        \\  --base BASE           Payload staging base (default: platform payload base)
        \\  --entry ENTRY         Payload entry address (default: --base)
        \\  --seq N               Request sequence (default: next doorbell count)
        \\  --timeout MS          Result/handoff budget in ms (default: 2000)
        \\  -h, --help            Show this help and exit
        \\
        \\'core' and 'ghrd' access fixed physical registers through /dev/mem
        \\(root required); load the reviewed GHRD and run 'ghrd bridge enable'
        \\first. Under the trap core the GHRD HALTED status is an inactive
        \\compatibility output; bootloader readiness is visible through
        \\'mbox status' (CORE_STATUS.CORE_READY).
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

// ============================================================================
// Ingrid mailbox and boot (docs/19)
// ============================================================================

/// Time between the two payload-evidence reads, in milliseconds.
const EVIDENCE_INTERVAL_MS: i64 = 50;

fn yesNo(value: bool) []const u8 {
    return if (value) "yes" else "no";
}

fn onOff(value: bool) []const u8 {
    return if (value) "set" else "clear";
}

/// Reports a failure to open a UIO device through the ingrid library.
fn reportIngridOpenError(err: anyerror, device_name: []const u8) void {
    switch (err) {
        uio.UioError.NoDevicesFound => std.debug.print("Error: no UIO devices found under class/uio\n", .{}),
        uio.UioError.DeviceNotFound => std.debug.print(
            "Error: UIO device '{s}' not found (check the device-tree binding)\n",
            .{device_name},
        ),
        uio.UioError.AmbiguousName => std.debug.print(
            "Error: multiple UIO devices match '{s}'; use a unique name\n",
            .{device_name},
        ),
        uio.UioError.NoMaps => std.debug.print("Error: device '{s}' has no memory maps\n", .{device_name}),
        uio.UioError.MapNotFound => std.debug.print("Error: device '{s}' has no map 0\n", .{device_name}),
        uio.UioError.InvalidResourceLength => std.debug.print(
            "Error: device '{s}' map is smaller than the declared resource span\n",
            .{device_name},
        ),
        error.MapWindowMismatch => std.debug.print(
            "Error: device '{s}' is not mapped at the expected mailbox HPS window 0x{x}\n",
            .{ device_name, platform.mbox.hps_phys_base },
        ),
        error.FileNotFound => std.debug.print(
            "Error: UIO device file not found (check the UIO binding)\n",
            .{},
        ),
        error.PermissionDenied, error.AccessDenied => std.debug.print(
            "Error: permission denied opening the UIO device file (run as root or grant UIO access)\n",
            .{},
        ),
        else => std.debug.print("Error: cannot open or map UIO device '{s}': {t}\n", .{ device_name, err }),
    }
}

fn reportMboxError(err: anyerror) void {
    switch (err) {
        error.NotIngridMbox => std.debug.print("Error: the device is not the Ingrid mailbox (ID/CAPS mismatch)\n", .{}),
        error.StagingMismatch => std.debug.print("Error: the staging register readback did not match the request\n", .{}),
        error.SequenceOutOfRange => std.debug.print("Error: the request sequence does not fit the 32-bit mailbox fields\n", .{}),
        else => std.debug.print("Error: mailbox register access failed: {t}\n", .{err}),
    }
}

fn reportWaitError(err: anyerror) void {
    switch (err) {
        error.Timeout => std.debug.print("Error: timed out waiting for the core result\n", .{}),
        error.StaleResult => std.debug.print("Error: the core published a result for a different sequence\n", .{}),
        error.DoorbellOverrun => std.debug.print(
            "Error: the mailbox reports sticky OVERRUN (a doorbell was refused while PENDING was set)\n",
            .{},
        ),
        error.AckError => std.debug.print(
            "Error: the mailbox reports sticky ACK_ERROR (an acknowledgement did not match PENDING_SEQ)\n",
            .{},
        ),
        error.SequenceOutOfRange => std.debug.print("Error: the request sequence does not fit the 32-bit mailbox fields\n", .{}),
        else => std.debug.print("Error: waiting for the core result failed: {t}\n", .{err}),
    }
}

fn cmdMboxInfo(
    allocator: Allocator,
    io: Io,
    sysfs_root: []const u8,
    dev_root: []const u8,
    device_name: []const u8,
) u8 {
    var mbox = ingrid.Mbox.open(allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
        .device_name = device_name,
    }) catch |err| {
        reportIngridOpenError(err, device_name);
        return 1;
    };
    defer mbox.deinit();

    const id_raw = mbox.mmio.read64(ingrid.regs.id) catch |err| {
        reportMboxError(err);
        return 1;
    };
    const caps = ingrid.Mbox.Caps.decode(mbox.mmio.read64(ingrid.regs.caps) catch |err| {
        reportMboxError(err);
        return 1;
    });
    const id_ok = id_raw == platform.mbox.id_value;
    const expected_version: u16 = @intCast(platform.mbox.caps_value & 0xFFFF);
    const caps_ok = caps.version == expected_version;

    var path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const path = uio.formatDevicePath(&path_buf, dev_root, mbox.index) catch "<path too long>";

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    w.print("Device: {s} (uio{d})\n", .{ device_name, mbox.index }) catch return 1;
    w.print("Device file: {s}\n", .{path}) catch return 1;
    w.print("Sysfs root: {s}; device root: {s}\n", .{ sysfs_root, dev_root }) catch return 1;
    if (mbox.plan) |plan| {
        w.print("Physical window: 0x{x}..0x{x}\n", .{ plan.physical_start, plan.physicalEnd() }) catch return 1;
        w.print("Page size: {d} bytes; mmap file offset: 0x{x}\n", .{ plan.page_size, plan.mmap_file_offset }) catch return 1;
    }
    w.print("Declared register span: 0x{x} bytes\n", .{mbox.mmio.len}) catch return 1;
    w.print("ID: 0x{x:0>16} ({s})\n", .{ id_raw, if (id_ok) "ok" else "MISMATCH" }) catch return 1;
    w.print("CAPS: 0x{x:0>16} (version {d}, expected {d}: {s})\n", .{
        caps.raw, caps.version, expected_version, if (caps_ok) "ok" else "MISMATCH",
    }) catch return 1;
    w.print("  STAGE_SHADOW: {s}\n", .{onOff(caps.stage_shadow)}) catch return 1;
    w.print("  SEQ_ACK: {s}\n", .{onOff(caps.seq_ack)}) catch return 1;
    w.print("  OVERRUN flag: {s}\n", .{onOff(caps.overrun_flag)}) catch return 1;
    w.print("  ACK_ERROR flag: {s}\n", .{onOff(caps.ack_error_flag)}) catch return 1;
    w.print("  DOORBELL_COUNT: {s}\n", .{onOff(caps.doorbell_count)}) catch return 1;
    out.end() catch return 1;
    return if (id_ok and caps_ok) 0 else 1;
}

fn cmdMboxStatus(
    allocator: Allocator,
    io: Io,
    sysfs_root: []const u8,
    dev_root: []const u8,
    device_name: []const u8,
) u8 {
    var mbox = ingrid.Mbox.open(allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
        .device_name = device_name,
    }) catch |err| {
        reportIngridOpenError(err, device_name);
        return 1;
    };
    defer mbox.deinit();

    _ = mbox.id() catch |err| {
        reportMboxError(err);
        return 1;
    };
    const irq = mbox.irqStatus() catch |err| {
        reportMboxError(err);
        return 1;
    };
    const status = mbox.coreStatus() catch |err| {
        reportMboxError(err);
        return 1;
    };
    const count = mbox.doorbellCount() catch |err| {
        reportMboxError(err);
        return 1;
    };

    var buffer: [8192]u8 = undefined;
    var out = Io.File.stdout().writerStreaming(io, &buffer);
    const w = &out.interface;
    w.print("IRQ_STATUS: 0x{x:0>16}\n", .{irq.raw}) catch return 1;
    w.print("  PENDING: {s}\n", .{onOff(irq.pending)}) catch return 1;
    w.print("  OVERRUN: {s}\n", .{onOff(irq.overrun)}) catch return 1;
    w.print("  ACK_ERROR: {s}\n", .{onOff(irq.ack_error)}) catch return 1;
    w.print("  PENDING_SEQ: {d}\n", .{irq.pending_seq}) catch return 1;
    w.print("CORE_STATUS: 0x{x:0>16}\n", .{status.raw}) catch return 1;
    w.print("  CORE_READY: {s}\n", .{yesNo(status.ready)}) catch return 1;
    w.print("  CORE_BUSY: {s}\n", .{yesNo(status.busy)}) catch return 1;
    w.print("  LAST_RESULT: {s} ({d})\n", .{ status.resultName(), @backingInt(status.result) }) catch return 1;
    w.print("  LAST_REASON: {s} (0x{x})\n", .{ status.reasonName(), status.reason }) catch return 1;
    w.print("  LAST_SEQ: {d}\n", .{status.seq}) catch return 1;
    w.print("DOORBELL_COUNT: {d}\n", .{count}) catch return 1;
    out.end() catch return 1;
    return 0;
}

fn cmdBootRun(
    allocator: Allocator,
    io: Io,
    sysfs_root: []const u8,
    dev_root: []const u8,
    request: BootRunRequest,
) u8 {
    var mbox = ingrid.Mbox.open(allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
    }) catch |err| {
        reportIngridOpenError(err, ingrid.Mbox.DEVICE_NAME);
        return 1;
    };
    defer mbox.deinit();
    var bram = ingrid.Bram.open(allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
    }) catch |err| {
        reportIngridOpenError(err, ingrid.Bram.DEVICE_NAME);
        return 1;
    };
    defer bram.deinit();

    _ = mbox.id() catch |err| {
        reportMboxError(err);
        return 1;
    };

    // Read the payload file bounded by the payload region before staging.
    const payload = Io.Dir.cwd().readFileAlloc(
        io,
        request.payload,
        allocator,
        .limited64(platform.payload_size + 1),
    ) catch |err| switch (err) {
        error.StreamTooLong => {
            std.debug.print(
                "Error: payload file is larger than the payload region ({d} bytes)\n",
                .{platform.payload_size},
            );
            return 1;
        },
        else => {
            std.debug.print("Error: cannot read payload file '{s}': {t}\n", .{ request.payload, err });
            return 1;
        },
    };
    defer allocator.free(payload);

    const seq = request.seq orelse blk: {
        const count = mbox.doorbellCount() catch |err| {
            reportMboxError(err);
            return 1;
        };
        break :blk count + 1;
    };

    std.debug.print("Payload: {s} ({d} bytes)\n", .{ request.payload, payload.len });
    std.debug.print(
        "Staging: base 0x{x}, entry 0x{x}, seq {d}, timeout {d} ms\n",
        .{ request.base, request.entry, seq, request.timeout_ms },
    );

    // docs/19 §6.5 steps 1-2: commit the image and verify the readback
    // through the same UIO mapping before staging the request.
    var mismatch: u64 = std.math.maxInt(u64);
    bram.loadImage(payload, request.base, &mismatch) catch |err| {
        switch (err) {
            error.ImageVerifyMismatch => std.debug.print(
                "Error: staged image readback mismatch at image byte offset 0x{x}\n",
                .{mismatch},
            ),
            error.ImageEmpty => std.debug.print("Error: payload file '{s}' is empty\n", .{request.payload}),
            error.ImageOutOfPayloadRegion => {
                const end = std.math.add(u64, request.base, payload.len) catch std.math.maxInt(u64);
                std.debug.print(
                    "Error: image [0x{x}, 0x{x}) is not fully inside the payload region [0x{x}, 0x{x})\n",
                    .{ request.base, end, platform.payload_base, platform.payload_end },
                );
            },
            else => std.debug.print("Error: cannot stage the payload image: {t}\n", .{err}),
        }
        return 1;
    };
    std.debug.print("Staged and verified {d} bytes at 0x{x}\n", .{ payload.len, request.base });

    // docs/19 §6.5 steps 3-4: field readback, then one doorbell store.
    mbox.writeStaging(request.entry, request.base, payload.len, platform.mbox.cmd_boot, seq) catch |err| {
        reportMboxError(err);
        return 1;
    };
    std.debug.print("Request staged and verified: cmd BOOT, entry 0x{x}, seq {d}\n", .{ request.entry, seq });
    mbox.ringDoorbell() catch |err| {
        reportMboxError(err);
        return 1;
    };
    std.debug.print("Doorbell rung; waiting up to {d} ms for the core result\n", .{request.timeout_ms});

    const status = mbox.waitResult(io, seq, request.timeout_ms) catch |err| {
        reportWaitError(err);
        // Best-effort diagnostics for the failure.
        if (mbox.irqStatus()) |irq| {
            std.debug.print(
                "  IRQ_STATUS: 0x{x} (pending {s}, overrun {s}, ack_error {s}, pending_seq {d})\n",
                .{ irq.raw, onOff(irq.pending), onOff(irq.overrun), onOff(irq.ack_error), irq.pending_seq },
            );
        } else |_| {}
        if (mbox.coreStatus()) |core| {
            std.debug.print(
                "  CORE_STATUS: 0x{x} (ready {s}, busy {s}, result {s}, reason {s}, seq {d})\n",
                .{ core.raw, yesNo(core.ready), yesNo(core.busy), core.resultName(), core.reasonName(), core.seq },
            );
        } else |_| {}
        return 1;
    };
    std.debug.print("Core result: {s} (seq {d}, reason {s})\n", .{
        status.resultName(), status.seq, status.reasonName(),
    });

    if (status.result == .rejected) {
        const hint: []const u8 = switch (status.reason) {
            platform.boot_reason.bad_command => "REQ_META.cmd is not the BOOT command",
            platform.boot_reason.bad_image => "the image is empty or outside the payload region",
            platform.boot_reason.bad_entry => "the entry is misaligned or outside the image",
            platform.boot_reason.unexpected => "a non-mailbox trap was taken by the bootloader",
            platform.boot_reason.ack_mismatch => "the hardware reported ACK_ERROR",
            platform.boot_reason.internal => "internal bootloader error",
            else => "unknown reject reason",
        };
        std.debug.print("Error: the bootloader rejected the request: {s} (0x{x}): {s}\n", .{
            status.reasonName(), status.reason, hint,
        });
        return 1;
    }

    // Accepted: the handoff record is coherent once magic and seq match
    // (docs/19 §6.5); it must appear within the same timeout budget.
    const record = bram.waitHandoff(io, seq, request.timeout_ms) catch |err| {
        switch (err) {
            error.Timeout => std.debug.print(
                "Error: the handoff record did not appear within {d} ms\n",
                .{request.timeout_ms},
            ),
            else => std.debug.print("Error: cannot read the handoff record: {t}\n", .{err}),
        }
        return 1;
    };
    std.debug.print(
        "Handoff: magic 0x{x} seq {d} state {s} ({d}) reason {s} (0x{x})\n",
        .{ record.magic, record.seq, record.stateName(), record.state, record.reasonName(), record.reason },
    );
    std.debug.print(
        "Handoff: entry_pc 0x{x} img_base 0x{x} img_len {d} mailbox_base 0x{x}\n",
        .{ record.entry_pc, record.img_base, record.img_len, record.mailbox_base },
    );

    // Payload evidence from the RESULT convention: two reads separated in
    // time show the example payload's liveness counter.
    const first = bram.resultArea() catch |err| {
        std.debug.print("Error: cannot read the result area: {t}\n", .{err});
        return 1;
    };
    Io.sleep(io, Io.Duration.fromMilliseconds(EVIDENCE_INTERVAL_MS), .awake) catch {};
    const second = bram.resultArea() catch |err| {
        std.debug.print("Error: cannot read the result area: {t}\n", .{err});
        return 1;
    };
    if (first.magic == platform.result.magic and second.magic == platform.result.magic) {
        std.debug.print("Payload evidence: magic 0x{x} counter 0x{x} -> 0x{x} ({s})\n", .{
            second.magic,
            first.counter,
            second.counter,
            if (second.counter != first.counter) "advancing" else "unchanged",
        });
    } else {
        std.debug.print(
            "Payload evidence: result magic 0x{x}/0x{x} (expected 0x{x}); the payload has not published the result area\n",
            .{ first.magic, second.magic, platform.result.magic },
        );
    }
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

/// CONTROL bit 0 readback: the sticky CORE_RELEASE request is latched.
pub fn coreReleaseRequested(control: u32) bool {
    return control & (@as(u32, 1) << CORE_RELEASE_BIT) != 0;
}

/// The value written to CONTROL to request a core release: bit 0 only. The
/// RTL is write-one-to-set, ignores the other bits, and writing 0 has no
/// effect, so writing it again when the bit is already latched changes
/// nothing (idempotent).
pub fn coreReleaseWriteValue() u32 {
    return @as(u32, 1) << CORE_RELEASE_BIT;
}

/// STATUS bit 0: the GHRD HALTED flag (an inactive compatibility output under
/// the trap core, which never asserts the bring-up halt).
pub fn coreStatusHalted(status: u32) bool {
    return status & (@as(u32, 1) << CORE_HALTED_BIT) != 0;
}

/// STATUS bit 1: the synchronized CORE_RELEASED level.
pub fn coreStatusReleased(status: u32) bool {
    return status & (@as(u32, 1) << CORE_RELEASED_BIT) != 0;
}

const GhrdSysidInfo = struct {
    id: u32,
    timestamp: u32,
};

/// Device node behind the physical-register helpers. Production is always
/// /dev/mem; the native tests point this at a nonexistent node so the
/// failure path of the /dev/mem-backed commands is exercised without root.
var physical_mem_path: []const u8 = "/dev/mem";

/// Reads one aligned 32-bit physical register through `physical_mem_path`
/// (/dev/mem in production). The GHRD bridge and peripheral addresses are
/// page-aligned or word-aligned, and the mapped page is always unmapped
/// before returning.
fn readPhysical32(address: u64) anyerror!u32 {
    const page_size = std.heap.pageSize();
    const page_mask: u64 = @as(u64, @intCast(page_size)) - 1;
    const page_base = address & ~page_mask;
    const page_offset: usize = @intCast(address - page_base);
    const fd = try std.posix.openat(
        std.posix.AT.FDCWD,
        physical_mem_path,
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
        physical_mem_path,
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

// ----------------------------------------------------------------------------
// Ingrid core bring-up commands (`core`) through /dev/mem (temporary)
// ----------------------------------------------------------------------------

/// Sets the sticky CORE_RELEASE request (write-one-to-set at CONTROL bit 0,
/// HPS physical 0xff207000) unless it is already latched, then reads CONTROL
/// and STATUS back and requires both the request bit and the synchronized
/// CORE_RELEASED status bit (0xff207004 bit 1). Only CONTROL is ever written;
/// repeated runs are idempotent because the bit is only written when clear
/// and the hardware keeps it sticky anyway.
fn cmdCoreRelease() u8 {
    const control_before = readPhysical32(CORE_CONTROL_ADDR) catch |err| {
        std.debug.print("Error: cannot read the bring-up CONTROL register: {t}\n", .{err});
        return 1;
    };
    if (!coreReleaseRequested(control_before)) {
        writePhysical32(CORE_CONTROL_ADDR, coreReleaseWriteValue()) catch |err| {
            std.debug.print("Error: cannot write the bring-up CONTROL register: {t}\n", .{err});
            return 1;
        };
    }

    const control = readPhysical32(CORE_CONTROL_ADDR) catch |err| {
        std.debug.print("Error: cannot read back the bring-up CONTROL register: {t}\n", .{err});
        return 1;
    };
    const status = readPhysical32(CORE_STATUS_ADDR) catch |err| {
        std.debug.print("Error: cannot read the bring-up STATUS register: {t}\n", .{err});
        return 1;
    };

    const requested = coreReleaseRequested(control);
    const released = coreStatusReleased(status);
    std.debug.print("CONTROL 0x{x:0>8}: CORE_RELEASE {s}\n", .{ control, yesNo(requested) });
    std.debug.print("STATUS  0x{x:0>8}: HALTED {s}, CORE_RELEASED {s}\n", .{
        status,
        yesNo(coreStatusHalted(status)),
        yesNo(released),
    });
    if (!requested or !released) {
        std.debug.print(
            "Error: core release did not take effect (CONTROL.CORE_RELEASE {s}, STATUS.CORE_RELEASED {s}); load the reviewed GHRD and run 'ghrd bridge enable' first\n",
            .{ yesNo(requested), yesNo(released) },
        );
        return 1;
    }
    return 0;
}

/// Reads CONTROL and STATUS and prints the decoded CORE_RELEASE, HALTED, and
/// CORE_RELEASED bits. Read-only; it exits non-zero only when either register
/// cannot be read.
fn cmdCoreStatus() u8 {
    const control = readPhysical32(CORE_CONTROL_ADDR) catch |err| {
        std.debug.print("Error: cannot read the bring-up CONTROL register: {t}\n", .{err});
        return 1;
    };
    const status = readPhysical32(CORE_STATUS_ADDR) catch |err| {
        std.debug.print("Error: cannot read the bring-up STATUS register: {t}\n", .{err});
        return 1;
    };
    std.debug.print("CONTROL 0x{x:0>8}: CORE_RELEASE {s}\n", .{
        control,
        yesNo(coreReleaseRequested(control)),
    });
    std.debug.print("STATUS  0x{x:0>8}: HALTED {s}, CORE_RELEASED {s}\n", .{
        status,
        yesNo(coreStatusHalted(status)),
        yesNo(coreStatusReleased(status)),
    });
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

test "core bring-up helpers decode the CONTROL and STATUS bits" {
    // CONTROL bit 0 is the sticky W1S release request; the write value sets
    // exactly bit 0 and nothing else.
    try testing.expect(!coreReleaseRequested(0));
    try testing.expect(!coreReleaseRequested(2));
    try testing.expect(coreReleaseRequested(1));
    try testing.expect(coreReleaseRequested(0xffff_ffff));
    try testing.expectEqual(@as(u32, 1), coreReleaseWriteValue());
    try testing.expectEqual(@as(u32, 0xffff_fffe), ~coreReleaseWriteValue());

    // STATUS bit 0 HALTED, bit 1 CORE_RELEASED.
    try testing.expect(!coreStatusHalted(0));
    try testing.expect(coreStatusHalted(1));
    try testing.expect(coreStatusHalted(3));
    try testing.expect(!coreStatusReleased(0));
    try testing.expect(!coreStatusReleased(1));
    try testing.expect(coreStatusReleased(2));
    try testing.expect(coreStatusReleased(3));
}

test "CLI parses the core release and status commands" {
    const release = try parseArgs(&.{ "ingrid-hps", "core", "release" });
    try testing.expect(std.meta.activeTag(release.action) == .core_release);

    const status = try parseArgs(&.{ "ingrid-hps", "core", "status" });
    try testing.expect(std.meta.activeTag(status.action) == .core_status);
}

test "CLI rejects invalid core commands and options" {
    try testing.expectError(CliParseError.MissingCoreSubcommand, parseArgs(&.{ "ingrid-hps", "core" }));
    try testing.expectError(CliParseError.UnknownCommand, parseArgs(&.{ "ingrid-hps", "core", "halt" }));
    try testing.expectError(
        CliParseError.TooManyPositionals,
        parseArgs(&.{ "ingrid-hps", "core", "release", "extra" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "core", "release", "--value", "1" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "core", "status", "--sysfs-root", "/tmp/sys" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "core", "status", "--payload", "img" }),
    );
}

test "core commands fail cleanly when the physical memory node is missing" {
    const saved = physical_mem_path;
    physical_mem_path = "/definitely/not/a/physical/memory/node";
    defer physical_mem_path = saved;

    // Both commands run the real /dev/mem-backed path and must report the
    // open failure as a non-zero exit instead of trapping.
    try testing.expectEqual(@as(u8, 1), cmdCoreStatus());
    try testing.expectEqual(@as(u8, 1), cmdCoreRelease());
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

// ----------------------------------------------------------------------------
// Ingrid mailbox and boot fixtures
// ----------------------------------------------------------------------------

fn writeFixtureU64(io: Io, file: Io.File, offset: u64, value: u64) !void {
    var bytes: [8]u8 = undefined;
    std.mem.writeInt(u64, &bytes, value, .little);
    try file.writePositionalAll(io, &bytes, offset);
}

fn readFixtureU64(io: Io, file: Io.File, offset: u64) !u64 {
    var bytes: [8]u8 = undefined;
    const count = try file.readPositionalAll(io, &bytes, offset);
    if (count != 8) return error.ShortFixtureRead;
    return std.mem.readInt(u64, &bytes, .little);
}

fn fixtureSysfsRoot(io: Io, dir: Io.Dir, buf: []u8) ![]const u8 {
    var dir_path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dir_len = try dir.realPath(io, &dir_path_buf);
    return std.fmt.bufPrint(buf, "{s}", .{dir_path_buf[0..dir_len]});
}

/// Combined fixture matching the real bindings: uio0 "ingrid-mbox" at
/// 0xff208000 (one page, ID/CAPS answered by the backing file) and uio1
/// "ghrd-bram" at 0xff220000 (128 KiB).
fn fixtureIngridDevices(io: Io, dir: Io.Dir) !void {
    try dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = ingrid.Mbox.DEVICE_NAME ++ "\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/dev", .data = "253:0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff208000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x1000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "0x0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/name", .data = "mbox\n" });

    try dir.createDirPath(io, "class/uio/uio1/maps/map0");
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio1/name", .data = ingrid.Bram.DEVICE_NAME ++ "\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio1/dev", .data = "253:1\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio1/maps/map0/addr", .data = "0xff220000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio1/maps/map0/size", .data = "0x20000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio1/maps/map0/offset", .data = "0x0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio1/maps/map0/name", .data = "bram\n" });

    try dir.createDirPath(io, "dev");
    const mbox_file = try dir.createFile(io, "dev/uio0", .{ .read = true, .truncate = true });
    defer mbox_file.close(io);
    try mbox_file.setLength(io, 0x1000);
    try writeFixtureU64(io, mbox_file, ingrid.regs.id, platform.mbox.id_value);
    try writeFixtureU64(io, mbox_file, ingrid.regs.caps, platform.mbox.caps_value);

    const bram_file = try dir.createFile(io, "dev/uio1", .{ .read = true, .truncate = true });
    defer bram_file.close(io);
    try bram_file.setLength(io, platform.ram_size);
}

test "CLI parses mbox info and status with the default and custom device" {
    const info = try parseArgs(&.{ "ingrid-hps", "mbox", "info" });
    switch (info.action) {
        .mbox_info => |loc| try testing.expectEqualStrings(ingrid.Mbox.DEVICE_NAME, loc.device),
        else => return error.TestUnexpectedResult,
    }

    const status = try parseArgs(&.{
        "ingrid-hps",
        "--sysfs-root",
        "/tmp/sys",
        "--dev-root",
        "/tmp/dev",
        "mbox",
        "status",
        "--device",
        "custom-mbox",
    });
    try testing.expectEqualStrings("/tmp/sys", status.sysfs_root.?);
    try testing.expectEqualStrings("/tmp/dev", status.dev_root.?);
    switch (status.action) {
        .mbox_status => |loc| try testing.expectEqualStrings("custom-mbox", loc.device),
        else => return error.TestUnexpectedResult,
    }
}

test "CLI parses boot run defaults and explicit options" {
    const defaults = try parseArgs(&.{ "ingrid-hps", "boot", "run", "--payload", "/tmp/payload.bin" });
    switch (defaults.action) {
        .boot_run => |req| {
            try testing.expectEqualStrings("/tmp/payload.bin", req.payload);
            try testing.expectEqual(platform.payload_base, req.base);
            try testing.expectEqual(platform.payload_base, req.entry);
            try testing.expectEqual(@as(?u64, null), req.seq);
            try testing.expectEqual(ingrid.DEFAULT_TIMEOUT_MS, req.timeout_ms);
        },
        else => return error.TestUnexpectedResult,
    }

    const explicit = try parseArgs(&.{
        "ingrid-hps",
        "--sysfs-root",
        "/tmp/sys",
        "--dev-root",
        "/tmp/dev",
        "boot",
        "run",
        "--payload",
        "/tmp/p.bin",
        "--base",
        "0x9000",
        "--entry",
        "0x9004",
        "--seq",
        "7",
        "--timeout",
        "250",
    });
    try testing.expectEqualStrings("/tmp/sys", explicit.sysfs_root.?);
    try testing.expectEqualStrings("/tmp/dev", explicit.dev_root.?);
    switch (explicit.action) {
        .boot_run => |req| {
            try testing.expectEqual(@as(u64, 0x9000), req.base);
            try testing.expectEqual(@as(u64, 0x9004), req.entry);
            try testing.expectEqual(@as(?u64, 7), req.seq);
            try testing.expectEqual(@as(u64, 250), req.timeout_ms);
        },
        else => return error.TestUnexpectedResult,
    }
}

test "CLI rejects missing or invalid mbox and boot options" {
    try testing.expectError(CliParseError.MissingMboxSubcommand, parseArgs(&.{ "ingrid-hps", "mbox" }));
    try testing.expectError(CliParseError.MissingBootSubcommand, parseArgs(&.{ "ingrid-hps", "boot" }));
    try testing.expectError(CliParseError.MissingPayload, parseArgs(&.{ "ingrid-hps", "boot", "run" }));
    try testing.expectError(
        CliParseError.InvalidBase,
        parseArgs(&.{ "ingrid-hps", "boot", "run", "--payload", "img", "--base", "later" }),
    );
    try testing.expectError(
        CliParseError.InvalidEntry,
        parseArgs(&.{ "ingrid-hps", "boot", "run", "--payload", "img", "--entry", "later" }),
    );
    try testing.expectError(
        CliParseError.InvalidSeq,
        parseArgs(&.{ "ingrid-hps", "boot", "run", "--payload", "img", "--seq", "next" }),
    );
    try testing.expectError(
        CliParseError.InvalidTimeout,
        parseArgs(&.{ "ingrid-hps", "boot", "run", "--payload", "img", "--timeout", "soon" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "mbox", "info", "--offset", "0" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "mbox", "status", "--payload", "img" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "bram", "info", "--payload", "img" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "uio", "list", "--timeout", "5" }),
    );
    try testing.expectError(
        CliParseError.UnexpectedOption,
        parseArgs(&.{ "ingrid-hps", "ghrd", "status", "--seq", "1" }),
    );
    try testing.expectError(CliParseError.UnknownCommand, parseArgs(&.{ "ingrid-hps", "mbox", "explode" }));
    try testing.expectError(CliParseError.UnknownCommand, parseArgs(&.{ "ingrid-hps", "boot", "explode" }));
}

test "cmdMboxInfo and cmdMboxStatus succeed on the combined fixture" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureIngridDevices(io, tmp.dir);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureSysfsRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    try testing.expectEqual(@as(u8, 0), cmdMboxInfo(
        testing.allocator,
        io,
        sysfs_root,
        dev_root,
        ingrid.Mbox.DEVICE_NAME,
    ));
    try testing.expectEqual(@as(u8, 0), cmdMboxStatus(
        testing.allocator,
        io,
        sysfs_root,
        dev_root,
        ingrid.Mbox.DEVICE_NAME,
    ));
}

test "cmdMboxInfo and cmdMboxStatus fail on a wrong mailbox ID" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureIngridDevices(io, tmp.dir);

    const file = try tmp.dir.openFile(io, "dev/uio0", .{ .mode = .read_write });
    defer file.close(io);
    try writeFixtureU64(io, file, ingrid.regs.id, 0);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureSysfsRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    try testing.expectEqual(@as(u8, 1), cmdMboxInfo(
        testing.allocator,
        io,
        sysfs_root,
        dev_root,
        ingrid.Mbox.DEVICE_NAME,
    ));
    try testing.expectEqual(@as(u8, 1), cmdMboxStatus(
        testing.allocator,
        io,
        sysfs_root,
        dev_root,
        ingrid.Mbox.DEVICE_NAME,
    ));
}

test "cmdBootRun stages, verifies, rings, and accepts the handoff record" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureIngridDevices(io, tmp.dir);

    const payload = [_]u8{
        0x13, 0x05, 0x00, 0x00, // addi a0, x0, 0
        0x6F, 0x00, 0x00, 0x00, // j .
        0x73, 0x00, 0x10, 0x00, // wfi (unreachable here, just bytes)
        0x00, 0x00, // tail bytes to exercise the partial-word path
    };
    try tmp.dir.writeFile(io, .{ .sub_path = "payload.bin", .data = &payload });

    // What the bootloader would have written for seq 1 before ACKing.
    const bram_file = try tmp.dir.openFile(io, "dev/uio1", .{ .mode = .read_write });
    defer bram_file.close(io);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.magic_offset, platform.handoff.magic);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.seq_offset, 1);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.state_offset, ingrid.handoff_state_accepted);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.entry_pc_offset, platform.payload_base);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.img_base_offset, platform.payload_base);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.img_len_offset, payload.len);
    try writeFixtureU64(io, bram_file, platform.handoff.base + platform.handoff.mailbox_base_offset, platform.mbox.base);
    try writeFixtureU64(io, bram_file, platform.result.base + platform.result.magic_offset, platform.result.magic);
    try writeFixtureU64(io, bram_file, platform.result.base + platform.result.counter_offset, 0x1234);

    // The core has already accepted seq 1 (as it would after the bootloader ran).
    const mbox_file = try tmp.dir.openFile(io, "dev/uio0", .{ .mode = .read_write });
    defer mbox_file.close(io);
    const accepted_status: u64 = (@as(u64, 1) << platform.mbox.core_status_seq_shift) |
        (@as(u64, @backingInt(ingrid.CoreResult.accepted)) << platform.mbox.core_status_result_shift) |
        (@as(u64, 1) << platform.mbox.core_status_ready_bit);
    try writeFixtureU64(io, mbox_file, ingrid.regs.core_status, accepted_status);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var payload_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureSysfsRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);
    const payload_path = try std.fmt.bufPrint(&payload_buf, "{s}/payload.bin", .{sysfs_root});

    try testing.expectEqual(@as(u8, 0), cmdBootRun(testing.allocator, io, sysfs_root, dev_root, .{
        .payload = payload_path,
        .base = platform.payload_base,
        .entry = platform.payload_base,
        .seq = null, // resolves to doorbell count 0 + 1
        .timeout_ms = 500,
    }));

    // The image was staged and verified into the BRAM fixture file.
    var staged: [payload.len]u8 = undefined;
    _ = try bram_file.readPositionalAll(io, &staged, platform.payload_base);
    try testing.expectEqualSlices(u8, &payload, &staged);

    // The staging registers and REQ_META landed in the mailbox fixture file.
    try testing.expectEqual(@as(u64, platform.payload_base), try readFixtureU64(io, mbox_file, ingrid.regs.entry_pc));
    try testing.expectEqual(@as(u64, platform.payload_base), try readFixtureU64(io, mbox_file, ingrid.regs.img_base));
    try testing.expectEqual(@as(u64, payload.len), try readFixtureU64(io, mbox_file, ingrid.regs.img_len));
    const meta = try readFixtureU64(io, mbox_file, ingrid.regs.req_meta);
    try testing.expectEqual(platform.mbox.cmd_boot, meta & platform.mbox.req_meta_cmd_mask);
    try testing.expectEqual(@as(u64, 1), meta >> platform.mbox.req_meta_seq_shift);
}

test "cmdBootRun exits non-zero on a rejected result" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureIngridDevices(io, tmp.dir);
    try tmp.dir.writeFile(io, .{ .sub_path = "payload.bin", .data = &[_]u8{ 1, 2, 3, 4 } });

    const mbox_file = try tmp.dir.openFile(io, "dev/uio0", .{ .mode = .read_write });
    defer mbox_file.close(io);
    const rejected_status: u64 = (@as(u64, 1) << platform.mbox.core_status_seq_shift) |
        (@as(u64, @backingInt(ingrid.CoreResult.rejected)) << platform.mbox.core_status_result_shift) |
        (@as(u64, platform.boot_reason.bad_image) << platform.mbox.core_status_reason_shift) |
        (@as(u64, 1) << platform.mbox.core_status_ready_bit);
    try writeFixtureU64(io, mbox_file, ingrid.regs.core_status, rejected_status);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var payload_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureSysfsRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);
    const payload_path = try std.fmt.bufPrint(&payload_buf, "{s}/payload.bin", .{sysfs_root});

    try testing.expectEqual(@as(u8, 1), cmdBootRun(testing.allocator, io, sysfs_root, dev_root, .{
        .payload = payload_path,
        .base = platform.payload_base,
        .entry = platform.payload_base,
        .seq = null,
        .timeout_ms = 500,
    }));
}

test "cmdBootRun exits non-zero when the core never publishes a result" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureIngridDevices(io, tmp.dir);
    try tmp.dir.writeFile(io, .{ .sub_path = "payload.bin", .data = &[_]u8{ 1, 2, 3, 4 } });

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var payload_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureSysfsRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);
    const payload_path = try std.fmt.bufPrint(&payload_buf, "{s}/payload.bin", .{sysfs_root});

    // CORE_STATUS stays zero: the bounded wait must time out and report.
    try testing.expectEqual(@as(u8, 1), cmdBootRun(testing.allocator, io, sysfs_root, dev_root, .{
        .payload = payload_path,
        .base = platform.payload_base,
        .entry = platform.payload_base,
        .seq = 1,
        .timeout_ms = 5,
    }));
}

test "cmdBootRun fails for a missing or oversized payload file" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureIngridDevices(io, tmp.dir);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureSysfsRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    const missing = try std.fmt.bufPrint(&path_buf, "{s}/missing.bin", .{sysfs_root});
    try testing.expectEqual(@as(u8, 1), cmdBootRun(testing.allocator, io, sysfs_root, dev_root, .{
        .payload = missing,
        .base = platform.payload_base,
        .entry = platform.payload_base,
        .seq = 1,
        .timeout_ms = 10,
    }));

    const huge = try tmp.dir.createFile(io, "huge.bin", .{ .read = true, .truncate = true });
    defer huge.close(io);
    try huge.setLength(io, platform.payload_size + 1);
    var huge_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const huge_path = try std.fmt.bufPrint(&huge_buf, "{s}/huge.bin", .{sysfs_root});
    try testing.expectEqual(@as(u8, 1), cmdBootRun(testing.allocator, io, sysfs_root, dev_root, .{
        .payload = huge_path,
        .base = platform.payload_base,
        .entry = platform.payload_base,
        .seq = 1,
        .timeout_ms = 10,
    }));
}
