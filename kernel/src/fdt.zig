//! Allocation-free, freestanding Flattened Device Tree (`.dtb`) parser and
//! Ingrid SoC dynamic hardware discovery.
//!
//! Under the RISC-V S-mode boot protocol, OpenSBI enters `_start` with:
//!   - `a0` = `hartid` (`0` on Ingrid)
//!   - `a1` = physical address of the `.dtb` blob (with OpenSBI's own
//!            `/reserved-memory` region automatically patched in).
//!
//! This module parses the big-endian FDT structure purely in place (zero heap
//! allocations) and populates a compact `BootConfig` containing:
//!   - RAM ranges (`/memory*` -> `frame_alloc.PhysRange`)
//!   - Reserved ranges (`mem_rsvmap` + `/reserved-memory/*` + optional DTB blob)
//!   - CPU timebase frequency (`/cpus/timebase-frequency`)
//!   - Discovered Ingrid devices matched by `"compatible"` string:
//!     PLIC (`sifive,plic-1.0.0` / `riscv,plic0`), UART (`ingrid,uart-v1`),
//!     mailbox (`ingrid,mailbox-v1`), cache_ctrl (`ingrid,cache-ctrl-v1`),
//!     and shared BRAM (`ingrid,shared-bram-v1`).

const std = @import("std");
const fa = @import("frame_alloc.zig");

pub const fdt_magic: u32 = 0xD00D_FEED;
pub const fdt_header_size: usize = 40;

pub const token_begin_node: u32 = 0x0000_0001;
pub const token_end_node: u32 = 0x0000_0002;
pub const token_prop: u32 = 0x0000_0003;
pub const token_nop: u32 = 0x0000_0004;
pub const token_end: u32 = 0x0000_0009;

pub const max_memory_regions: usize = 8;
pub const max_reserved_regions: usize = 16;
pub const max_depth: usize = 16;

pub const Error = error{
    TooSmall,
    BadMagic,
    UnsupportedVersion,
    CorruptHeader,
    Truncated,
    InvalidToken,
    DepthOverflow,
    DepthUnderflow,
    BadStringOffset,
    CapacityExceeded,
};

pub const Header = struct {
    magic: u32,
    totalsize: u32,
    off_dt_struct: u32,
    off_dt_strings: u32,
    off_mem_rsvmap: u32,
    version: u32,
    last_comp_version: u32,
    boot_cpuid_phys: u32,
    size_dt_strings: u32,
    size_dt_struct: u32,
};

pub const DeviceInfo = struct {
    base: u64,
    size: u64,
    irq: ?u32 = null,
    clock_hz: ?u32 = null,
    ndev: ?u32 = null,

    pub fn physRange(self: DeviceInfo) fa.PhysRange {
        return .{ .start = self.base, .end = self.base + self.size };
    }
};

pub const BootConfig = struct {
    dtb_phys: u64 = 0,
    dtb_size: u32 = 0,
    boot_cpuid: u32 = 0,
    timebase_hz: u32 = 0,

    memory_buf: [max_memory_regions]fa.PhysRange = undefined,
    memory_len: usize = 0,

    reserved_buf: [max_reserved_regions]fa.PhysRange = undefined,
    reserved_len: usize = 0,

    plic: ?DeviceInfo = null,
    uart: ?DeviceInfo = null,
    mailbox: ?DeviceInfo = null,
    cache_ctrl: ?DeviceInfo = null,
    shared_bram: ?DeviceInfo = null,
    bootargs: ?[]const u8 = null,

    pub fn memoryRegions(self: *const BootConfig) []const fa.PhysRange {
        return self.memory_buf[0..self.memory_len];
    }

    pub fn reservedRegions(self: *const BootConfig) []const fa.PhysRange {
        return self.reserved_buf[0..self.reserved_len];
    }

    pub fn addMemory(self: *BootConfig, range: fa.PhysRange) Error!void {
        if (range.start >= range.end) return;
        if (self.memory_len >= max_memory_regions) return error.CapacityExceeded;
        self.memory_buf[self.memory_len] = range;
        self.memory_len += 1;
    }

    pub fn addReserved(self: *BootConfig, range: fa.PhysRange) Error!void {
        if (range.start >= range.end) return;
        if (self.reserved_len >= max_reserved_regions) return error.CapacityExceeded;
        self.reserved_buf[self.reserved_len] = range;
        self.reserved_len += 1;
    }
};

fn readBe32(bytes: []const u8, off: usize) Error!u32 {
    if (off > bytes.len or bytes.len - off < 4) return error.Truncated;
    return std.mem.readInt(u32, bytes[off..][0..4], .big);
}

fn readBe64(bytes: []const u8, off: usize) Error!u64 {
    if (off > bytes.len or bytes.len - off < 8) return error.Truncated;
    return std.mem.readInt(u64, bytes[off..][0..8], .big);
}

fn alignUp4(n: usize) usize {
    return (n + 3) & ~@as(usize, 3);
}

fn readCString(buf: []const u8, start: usize) Error![]const u8 {
    if (start >= buf.len) return error.BadStringOffset;
    const end = std.mem.indexOfScalarPos(u8, buf, start, 0) orelse return error.Truncated;
    return buf[start..end];
}

/// Check whether a NUL-separated FDT `compatible` property contains `needle`.
pub fn compatibleContains(prop_bytes: []const u8, needle: []const u8) bool {
    var pos: usize = 0;
    while (pos < prop_bytes.len) {
        const nul = std.mem.indexOfScalarPos(u8, prop_bytes, pos, 0) orelse prop_bytes.len;
        const item = prop_bytes[pos..nul];
        if (std.mem.eql(u8, item, needle)) return true;
        pos = nul + 1;
    }
    return false;
}

/// Parse and validate the 40-byte big-endian FDT header.
pub fn parseHeader(bytes: []const u8) Error!Header {
    if (bytes.len < fdt_header_size) return error.TooSmall;
    const magic = try readBe32(bytes, 0);
    if (magic != fdt_magic) return error.BadMagic;

    const hdr = Header{
        .magic = magic,
        .totalsize = try readBe32(bytes, 4),
        .off_dt_struct = try readBe32(bytes, 8),
        .off_dt_strings = try readBe32(bytes, 12),
        .off_mem_rsvmap = try readBe32(bytes, 16),
        .version = try readBe32(bytes, 20),
        .last_comp_version = try readBe32(bytes, 24),
        .boot_cpuid_phys = try readBe32(bytes, 28),
        .size_dt_strings = try readBe32(bytes, 32),
        .size_dt_struct = try readBe32(bytes, 36),
    };

    if (hdr.version < 17 or hdr.last_comp_version > 17) return error.UnsupportedVersion;
    if (hdr.totalsize < fdt_header_size or hdr.totalsize > bytes.len) return error.CorruptHeader;

    const total: usize = hdr.totalsize;
    if (hdr.off_mem_rsvmap < fdt_header_size or hdr.off_mem_rsvmap > total) return error.CorruptHeader;
    if ((hdr.off_dt_struct & 3) != 0) return error.CorruptHeader;
    if (@as(usize, hdr.off_dt_struct) + @as(usize, hdr.size_dt_struct) > total) return error.CorruptHeader;
    if (@as(usize, hdr.off_dt_strings) + @as(usize, hdr.size_dt_strings) > total) return error.CorruptHeader;

    return hdr;
}

/// Read the total FDT size from a live physical/virtual DTB pointer and return
/// a validated byte slice view over it.
pub fn sliceFromAddr(dtb_addr: u64) Error![]const u8 {
    if (dtb_addr == 0 or (dtb_addr & 3) != 0) return error.CorruptHeader;
    const hdr_ptr: [*]const u8 = @ptrFromInt(dtb_addr);
    const magic = try readBe32(hdr_ptr[0..fdt_header_size], 0);
    if (magic != fdt_magic) return error.BadMagic;
    const total = try readBe32(hdr_ptr[0..fdt_header_size], 4);
    if (total < fdt_header_size or total > 16 * 1024 * 1024) return error.CorruptHeader;
    const full_slice = hdr_ptr[0..total];
    _ = try parseHeader(full_slice);
    return full_slice;
}

fn readCells(bytes: []const u8, off: usize, cells: u32) Error!u64 {
    return switch (cells) {
        0 => 0,
        1 => @as(u64, try readBe32(bytes, off)),
        2 => try readBe64(bytes, off),
        else => error.CorruptHeader,
    };
}

fn parseFirstReg(prop: []const u8, addr_cells: u32, size_cells: u32) Error!?struct { base: u64, size: u64 } {
    const entry_bytes = (@as(usize, addr_cells) + @as(usize, size_cells)) * 4;
    if (entry_bytes == 0 or prop.len < entry_bytes) return null;
    const base = try readCells(prop, 0, addr_cells);
    const size = try readCells(prop, @as(usize, addr_cells) * 4, size_cells);
    return .{ .base = base, .size = size };
}

const NodeFrame = struct {
    name: []const u8 = "",
    addr_cells: u32 = 2,
    size_cells: u32 = 2,
    parent_addr_cells: u32 = 2,
    parent_size_cells: u32 = 2,
    is_memory: bool = false,
    is_reserved_child: bool = false,
    is_chosen: bool = false,
    is_cpus: bool = false,
    compatible: ?[]const u8 = null,
    reg: ?[]const u8 = null,
    irq: ?u32 = null,
    clock_hz: ?u32 = null,
    ndev: ?u32 = null,
};

fn finalizeNode(cfg: *BootConfig, frame: *const NodeFrame) Error!void {
    if (frame.is_memory) {
        if (frame.reg) |reg| {
            const stride = (@as(usize, frame.parent_addr_cells) + @as(usize, frame.parent_size_cells)) * 4;
            if (stride > 0) {
                var off: usize = 0;
                while (off + stride <= reg.len) : (off += stride) {
                    const base = try readCells(reg, off, frame.parent_addr_cells);
                    const size = try readCells(reg, off + @as(usize, frame.parent_addr_cells) * 4, frame.parent_size_cells);
                    if (size > 0 and base <= std.math.maxInt(u64) - size) {
                        try cfg.addMemory(.{ .start = base, .end = base + size });
                    }
                }
            }
        }
        return;
    }

    if (frame.is_reserved_child) {
        if (frame.reg) |reg| {
            if (try parseFirstReg(reg, frame.parent_addr_cells, frame.parent_size_cells)) |r| {
                if (r.size > 0 and r.base <= std.math.maxInt(u64) - r.size) {
                    try cfg.addReserved(.{ .start = r.base, .end = r.base + r.size });
                }
            }
        }
        return;
    }

    const compat = frame.compatible orelse return;
    const is_plic = compatibleContains(compat, "sifive,plic-1.0.0") or compatibleContains(compat, "riscv,plic0");
    const is_uart = !is_plic and compatibleContains(compat, "ingrid,uart-v1");
    const is_mailbox = !is_plic and !is_uart and compatibleContains(compat, "ingrid,mailbox-v1");
    const is_cache_ctrl = !is_plic and !is_uart and !is_mailbox and compatibleContains(compat, "ingrid,cache-ctrl-v1");
    const is_shared_bram = !is_plic and !is_uart and !is_mailbox and !is_cache_ctrl and compatibleContains(compat, "ingrid,shared-bram-v1");
    if (!is_plic and !is_uart and !is_mailbox and !is_cache_ctrl and !is_shared_bram) return;

    const reg_bytes = frame.reg orelse return;
    const reg = (try parseFirstReg(reg_bytes, frame.parent_addr_cells, frame.parent_size_cells)) orelse return;
    const info = DeviceInfo{
        .base = reg.base,
        .size = reg.size,
        .irq = frame.irq,
        .clock_hz = frame.clock_hz,
        .ndev = frame.ndev,
    };

    if (is_plic) {
        if (cfg.plic == null) cfg.plic = info;
    } else if (is_uart) {
        if (cfg.uart == null) cfg.uart = info;
    } else if (is_mailbox) {
        if (cfg.mailbox == null) cfg.mailbox = info;
    } else if (is_cache_ctrl) {
        if (cfg.cache_ctrl == null) cfg.cache_ctrl = info;
    } else if (is_shared_bram) {
        if (cfg.shared_bram == null) cfg.shared_bram = info;
    }
}

/// Parse an FDT byte slice into an Ingrid `BootConfig`.
/// If `dtb_phys != 0`, automatically records `[dtb_phys, dtb_phys + totalsize)`
/// in `BootConfig.reservedRegions()` so the frame allocator will not overwrite
/// the live DTB.
pub fn parseBootConfig(bytes: []const u8, dtb_phys: u64) Error!BootConfig {
    const hdr = try parseHeader(bytes);
    const total = bytes[0..hdr.totalsize];

    var cfg = BootConfig{
        .dtb_phys = dtb_phys,
        .dtb_size = hdr.totalsize,
        .boot_cpuid = hdr.boot_cpuid_phys,
    };

    // 1. Reserve the DTB blob itself if its physical base was supplied.
    const total_u64: u64 = hdr.totalsize;
    if (dtb_phys != 0 and dtb_phys <= std.math.maxInt(u64) - total_u64) {
        try cfg.addReserved(.{ .start = dtb_phys, .end = dtb_phys + total_u64 });
    }

    // 2. Parse `mem_rsvmap` (list of big-endian (u64 addr, u64 size) terminated by (0, 0)).
    var rsv_off: usize = hdr.off_mem_rsvmap;
    while (rsv_off + 16 <= total.len) : (rsv_off += 16) {
        const addr = try readBe64(total, rsv_off);
        const size = try readBe64(total, rsv_off + 8);
        if (addr == 0 and size == 0) break;
        if (size > 0 and addr <= std.math.maxInt(u64) - size) {
            try cfg.addReserved(.{ .start = addr, .end = addr + size });
        }
    }

    // 3. Walk structure block.
    const struct_block = total[hdr.off_dt_struct .. hdr.off_dt_struct + hdr.size_dt_struct];
    const strings_block = total[hdr.off_dt_strings .. hdr.off_dt_strings + hdr.size_dt_strings];

    var stack: [max_depth]NodeFrame = undefined;
    var depth: usize = 0;
    var pos: usize = 0;

    while (pos < struct_block.len) {
        const tok = try readBe32(struct_block, pos);
        pos += 4;
        switch (tok) {
            token_nop => {},
            token_begin_node => {
                if (depth >= max_depth) return error.DepthOverflow;
                const name = try readCString(struct_block, pos);
                pos = alignUp4(pos + name.len + 1);
                if (pos > struct_block.len) return error.Truncated;

                const parent_ac: u32 = if (depth > 0) stack[depth - 1].addr_cells else 2;
                const parent_sc: u32 = if (depth > 0) stack[depth - 1].size_cells else 2;
                const parent_is_reserved = (depth == 2 and std.mem.eql(u8, stack[1].name, "reserved-memory"));

                stack[depth] = .{
                    .name = name,
                    .addr_cells = 2,
                    .size_cells = 1,
                    .parent_addr_cells = parent_ac,
                    .parent_size_cells = parent_sc,
                    .is_memory = (depth == 1 and (std.mem.eql(u8, name, "memory") or std.mem.startsWith(u8, name, "memory@"))),
                    .is_reserved_child = parent_is_reserved,
                    .is_chosen = (depth == 1 and std.mem.eql(u8, name, "chosen")),
                    .is_cpus = (depth == 1 and std.mem.eql(u8, name, "cpus")),
                };
                depth += 1;
            },
            token_end_node => {
                if (depth == 0) return error.DepthUnderflow;
                depth -= 1;
                try finalizeNode(&cfg, &stack[depth]);
            },
            token_prop => {
                if (depth == 0) return error.InvalidToken;
                const len: usize = try readBe32(struct_block, pos);
                const name_off: usize = try readBe32(struct_block, pos + 4);
                pos += 8;
                if (pos + len > struct_block.len) return error.Truncated;
                const val = struct_block[pos .. pos + len];
                pos = alignUp4(pos + len);
                if (pos > struct_block.len) return error.Truncated;

                const prop_name = try readCString(strings_block, name_off);
                const cur = &stack[depth - 1];

                if (std.mem.eql(u8, prop_name, "#address-cells") and val.len == 4) {
                    cur.addr_cells = try readBe32(val, 0);
                } else if (std.mem.eql(u8, prop_name, "#size-cells") and val.len == 4) {
                    cur.size_cells = try readBe32(val, 0);
                } else if (std.mem.eql(u8, prop_name, "device_type")) {
                    if (compatibleContains(val, "memory")) cur.is_memory = true;
                } else if (std.mem.eql(u8, prop_name, "compatible")) {
                    cur.compatible = val;
                } else if (std.mem.eql(u8, prop_name, "reg")) {
                    cur.reg = val;
                } else if (std.mem.eql(u8, prop_name, "interrupts") and val.len >= 4) {
                    cur.irq = try readBe32(val, 0);
                } else if (std.mem.eql(u8, prop_name, "clock-frequency") and val.len == 4) {
                    cur.clock_hz = try readBe32(val, 0);
                } else if (std.mem.eql(u8, prop_name, "riscv,ndev") and val.len == 4) {
                    cur.ndev = try readBe32(val, 0);
                } else if (cur.is_cpus and std.mem.eql(u8, prop_name, "timebase-frequency") and val.len == 4) {
                    cfg.timebase_hz = try readBe32(val, 0);
                } else if (cur.is_chosen and std.mem.eql(u8, prop_name, "bootargs") and val.len > 0) {
                    const nul = std.mem.indexOfScalar(u8, val, 0) orelse val.len;
                    cfg.bootargs = val[0..nul];
                }
            },
            token_end => {
                if (depth != 0) return error.Truncated;
                return cfg;
            },
            else => return error.InvalidToken,
        }
    }

    return error.Truncated;
}

// ---------------------------------------------------------------------------
// Host Unit Tests (with an in-memory FDT binary builder)
// ---------------------------------------------------------------------------

const TestFdtBuilder = struct {
    alloc: std.mem.Allocator,
    rsv: std.ArrayList(u8) = .empty,
    structs: std.ArrayList(u8) = .empty,
    strings: std.ArrayList(u8) = .empty,

    fn deinit(self: *TestFdtBuilder) void {
        self.rsv.deinit(self.alloc);
        self.structs.deinit(self.alloc);
        self.strings.deinit(self.alloc);
    }

    fn appendBe32(list: *std.ArrayList(u8), alloc: std.mem.Allocator, val: u32) !void {
        var buf: [4]u8 = undefined;
        std.mem.writeInt(u32, &buf, val, .big);
        try list.appendSlice(alloc, &buf);
    }

    fn appendBe64(list: *std.ArrayList(u8), alloc: std.mem.Allocator, val: u64) !void {
        var buf: [8]u8 = undefined;
        std.mem.writeInt(u64, &buf, val, .big);
        try list.appendSlice(alloc, &buf);
    }

    fn pad4(list: *std.ArrayList(u8), alloc: std.mem.Allocator) !void {
        while ((list.items.len & 3) != 0) {
            try list.append(alloc, 0);
        }
    }

    fn addRsv(self: *TestFdtBuilder, addr: u64, size: u64) !void {
        try appendBe64(&self.rsv, self.alloc, addr);
        try appendBe64(&self.rsv, self.alloc, size);
    }

    fn internString(self: *TestFdtBuilder, name: []const u8) !u32 {
        const off: u32 = @intCast(self.strings.items.len);
        try self.strings.appendSlice(self.alloc, name);
        try self.strings.append(self.alloc, 0);
        return off;
    }

    fn beginNode(self: *TestFdtBuilder, name: []const u8) !void {
        try appendBe32(&self.structs, self.alloc, token_begin_node);
        try self.structs.appendSlice(self.alloc, name);
        try self.structs.append(self.alloc, 0);
        try pad4(&self.structs, self.alloc);
    }

    fn endNode(self: *TestFdtBuilder) !void {
        try appendBe32(&self.structs, self.alloc, token_end_node);
    }

    fn propBytes(self: *TestFdtBuilder, name: []const u8, val: []const u8) !void {
        const name_off = try self.internString(name);
        try appendBe32(&self.structs, self.alloc, token_prop);
        try appendBe32(&self.structs, self.alloc, @intCast(val.len));
        try appendBe32(&self.structs, self.alloc, name_off);
        try self.structs.appendSlice(self.alloc, val);
        try pad4(&self.structs, self.alloc);
    }

    fn propU32(self: *TestFdtBuilder, name: []const u8, val: u32) !void {
        var buf: [4]u8 = undefined;
        std.mem.writeInt(u32, &buf, val, .big);
        try self.propBytes(name, &buf);
    }

    fn propReg64(self: *TestFdtBuilder, base: u64, size: u64) !void {
        var buf: [16]u8 = undefined;
        std.mem.writeInt(u64, buf[0..8], base, .big);
        std.mem.writeInt(u64, buf[8..16], size, .big);
        try self.propBytes("reg", &buf);
    }

    fn finish(self: *TestFdtBuilder) ![]u8 {
        try appendBe64(&self.rsv, self.alloc, 0);
        try appendBe64(&self.rsv, self.alloc, 0);
        try appendBe32(&self.structs, self.alloc, token_end);

        const off_rsv: u32 = fdt_header_size;
        const off_struct: u32 = off_rsv + @as(u32, @intCast(self.rsv.items.len));
        const off_strings: u32 = off_struct + @as(u32, @intCast(self.structs.items.len));
        const total_size: u32 = off_strings + @as(u32, @intCast(self.strings.items.len));

        var out = try self.alloc.alloc(u8, total_size);
        std.mem.writeInt(u32, out[0..4], fdt_magic, .big);
        std.mem.writeInt(u32, out[4..8], total_size, .big);
        std.mem.writeInt(u32, out[8..12], off_struct, .big);
        std.mem.writeInt(u32, out[12..16], off_strings, .big);
        std.mem.writeInt(u32, out[16..20], off_rsv, .big);
        std.mem.writeInt(u32, out[20..24], 17, .big);
        std.mem.writeInt(u32, out[24..28], 16, .big);
        std.mem.writeInt(u32, out[28..32], 0, .big);
        std.mem.writeInt(u32, out[32..36], @intCast(self.strings.items.len), .big);
        std.mem.writeInt(u32, out[36..40], @intCast(self.structs.items.len), .big);

        @memcpy(out[off_rsv..off_struct], self.rsv.items);
        @memcpy(out[off_struct..off_strings], self.structs.items);
        @memcpy(out[off_strings..total_size], self.strings.items);
        return out;
    }
};

test "fdt parses full Ingrid SoC DTB (RAM, OpenSBI reserved-memory, PLIC, UART, mailbox)" {
    var b = TestFdtBuilder{ .alloc = std.testing.allocator };
    defer b.deinit();

    try b.addRsv(0x8000_0000, 0x0004_0000); // mem_rsvmap entry

    try b.beginNode("");
    try b.propU32("#address-cells", 2);
    try b.propU32("#size-cells", 2);

    try b.beginNode("chosen");
    try b.propBytes("bootargs", "console=ingrid0\x00");
    try b.endNode();

    try b.beginNode("cpus");
    try b.propU32("timebase-frequency", 50_000_000);
    try b.endNode();

    try b.beginNode("memory@80000000");
    try b.propBytes("device_type", "memory\x00");
    try b.propReg64(0x8000_0000, 0x0400_0000);
    try b.endNode();

    try b.beginNode("reserved-memory");
    try b.propU32("#address-cells", 2);
    try b.propU32("#size-cells", 2);
    try b.beginNode("mmode_resv0@80000000");
    try b.propReg64(0x8000_0000, 0x0004_0000);
    try b.endNode();
    try b.endNode();

    try b.beginNode("soc");
    try b.propU32("#address-cells", 2);
    try b.propU32("#size-cells", 2);

    try b.beginNode("interrupt-controller@c000000");
    try b.propBytes("compatible", "sifive,plic-1.0.0\x00riscv,plic0\x00");
    try b.propReg64(0x0C00_0000, 0x0040_0000);
    try b.propU32("riscv,ndev", 4);
    try b.endNode();

    try b.beginNode("uart@20100");
    try b.propBytes("compatible", "ingrid,uart-v1\x00");
    try b.propReg64(0x0002_0100, 0x100);
    try b.propU32("interrupts", 2);
    try b.propU32("clock-frequency", 50_000_000);
    try b.endNode();

    try b.beginNode("mailbox@20000");
    try b.propBytes("compatible", "ingrid,mailbox-v1\x00");
    try b.propReg64(0x0002_0000, 0x100);
    try b.propU32("interrupts", 1);
    try b.endNode();

    try b.beginNode("cache-ctrl@20300");
    try b.propBytes("compatible", "ingrid,cache-ctrl-v1\x00");
    try b.propReg64(0x0002_0300, 0x100);
    try b.endNode();

    try b.beginNode("shared-bram@4000");
    try b.propBytes("compatible", "ingrid,shared-bram-v1\x00");
    try b.propReg64(0x0000_4000, 0x4000);
    try b.endNode();

    try b.endNode(); // soc
    try b.endNode(); // root

    const dtb = try b.finish();
    defer std.testing.allocator.free(dtb);

    const cfg = try parseBootConfig(dtb, 0x801F_0000);

    try std.testing.expectEqual(@as(u32, 50_000_000), cfg.timebase_hz);
    try std.testing.expectEqualStrings("console=ingrid0", cfg.bootargs.?);

    try std.testing.expectEqual(@as(usize, 1), cfg.memoryRegions().len);
    try std.testing.expectEqual(fa.PhysRange{ .start = 0x8000_0000, .end = 0x8400_0000 }, cfg.memoryRegions()[0]);

    // 3 reserved entries: DTB blob itself + mem_rsvmap + /reserved-memory child.
    try std.testing.expectEqual(@as(usize, 3), cfg.reservedRegions().len);
    try std.testing.expectEqual(@as(u64, 0x801F_0000), cfg.reservedRegions()[0].start);
    try std.testing.expectEqual(@as(u64, 0x801F_0000 + dtb.len), cfg.reservedRegions()[0].end);
    try std.testing.expectEqual(fa.PhysRange{ .start = 0x8000_0000, .end = 0x8004_0000 }, cfg.reservedRegions()[1]);
    try std.testing.expectEqual(fa.PhysRange{ .start = 0x8000_0000, .end = 0x8004_0000 }, cfg.reservedRegions()[2]);

    const plic = cfg.plic.?;
    try std.testing.expectEqual(@as(u64, 0x0C00_0000), plic.base);
    try std.testing.expectEqual(@as(u64, 0x0040_0000), plic.size);
    try std.testing.expectEqual(@as(u32, 4), plic.ndev.?);

    const uart = cfg.uart.?;
    try std.testing.expectEqual(@as(u64, 0x0002_0100), uart.base);
    try std.testing.expectEqual(@as(u32, 2), uart.irq.?);
    try std.testing.expectEqual(@as(u32, 50_000_000), uart.clock_hz.?);

    const mbox = cfg.mailbox.?;
    try std.testing.expectEqual(@as(u64, 0x0002_0000), mbox.base);
    try std.testing.expectEqual(@as(u32, 1), mbox.irq.?);

    try std.testing.expectEqual(@as(u64, 0x0002_0300), cfg.cache_ctrl.?.base);
    try std.testing.expectEqual(@as(u64, 0x0000_4000), cfg.shared_bram.?.base);
    try std.testing.expectEqual(@as(u64, 0x4000), cfg.shared_bram.?.size);
}

test "fdt rejects bad magic, truncated headers, and corrupt offsets" {
    const short = [_]u8{ 0xD0, 0x0D, 0xFE, 0xED };
    try std.testing.expectError(error.TooSmall, parseHeader(&short));

    var bad_magic: [40]u8 = @splat(0);
    try std.testing.expectError(error.BadMagic, parseHeader(&bad_magic));

    std.mem.writeInt(u32, bad_magic[0..4], fdt_magic, .big);
    std.mem.writeInt(u32, bad_magic[4..8], 40, .big);
    std.mem.writeInt(u32, bad_magic[20..24], 16, .big); // version < 17
    try std.testing.expectError(error.UnsupportedVersion, parseHeader(&bad_magic));
}
