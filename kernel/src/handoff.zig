//! Bootloader-to-kernel handoff record validation and M1 RESULT publication.

const std = @import("std");
const mmio = @import("mmio.zig");
const platform = @import("platform");

pub const panic_magic: u64 = 0x494E475249444552; // "INGRIDER"

pub const Record = struct {
    magic: u64,
    seq: u64,
    state: u64,
    reason: u64,
    entry_pc: u64,
    img_base: u64,
    img_len: u64,
    mailbox_base: u64,
};

pub const ValidationError = error{
    BadMagic,
    NotAccepted,
    BadImageRange,
    BadEntryPc,
    BadMailboxBase,
};

/// Read the 64-byte handoff record published by the bootloader in shared BRAM.
pub fn readFrom(base: u64) Record {
    return .{
        .magic = mmio.read64(base + platform.handoff.magic_offset),
        .seq = mmio.read64(base + platform.handoff.seq_offset),
        .state = mmio.read64(base + platform.handoff.state_offset),
        .reason = mmio.read64(base + platform.handoff.reason_offset),
        .entry_pc = mmio.read64(base + platform.handoff.entry_pc_offset),
        .img_base = mmio.read64(base + platform.handoff.img_base_offset),
        .img_len = mmio.read64(base + platform.handoff.img_len_offset),
        .mailbox_base = mmio.read64(base + platform.handoff.mailbox_base_offset),
    };
}

/// Validate a handoff record against the platform's payload and mailbox bounds.
pub fn validate(rec: Record) ValidationError!void {
    if (rec.magic != platform.handoff.magic) return error.BadMagic;
    if (rec.state != platform.mbox.result_accepted or rec.reason != platform.boot_reason.none) {
        return error.NotAccepted;
    }
    if (rec.img_len == 0) return error.BadImageRange;
    if (rec.img_base < platform.payload_base or rec.img_base >= platform.payload_end) {
        return error.BadImageRange;
    }
    if (rec.img_len > platform.payload_end - rec.img_base) {
        return error.BadImageRange;
    }
    if ((rec.entry_pc & 3) != 0) return error.BadEntryPc;
    if (rec.entry_pc < rec.img_base or (rec.entry_pc - rec.img_base) >= rec.img_len) {
        return error.BadEntryPc;
    }
    if (rec.mailbox_base != platform.mbox.base) return error.BadMailboxBase;
}

pub inline fn publishResultMagic(magic: u64) void {
    mmio.write64(platform.result.base + platform.result.magic_offset, magic);
}

pub inline fn publishResultOk() void {
    publishResultMagic(platform.result.magic);
}

pub inline fn publishResultCounter(counter: u64) void {
    mmio.write64(platform.result.base + platform.result.counter_offset, counter);
}

test "validate accepts a well-formed boot handoff record" {
    const rec = Record{
        .magic = platform.handoff.magic,
        .seq = 1,
        .state = platform.mbox.result_accepted,
        .reason = platform.boot_reason.none,
        .entry_pc = platform.payload_base,
        .img_base = platform.payload_base,
        .img_len = 512,
        .mailbox_base = platform.mbox.base,
    };
    try validate(rec);
}

test "validate rejects bad magic, non-accepted state, and out-of-bounds image" {
    const base_rec = Record{
        .magic = platform.handoff.magic,
        .seq = 1,
        .state = platform.mbox.result_accepted,
        .reason = platform.boot_reason.none,
        .entry_pc = platform.payload_base,
        .img_base = platform.payload_base,
        .img_len = 512,
        .mailbox_base = platform.mbox.base,
    };

    var bad = base_rec;
    bad.magic = 0;
    try std.testing.expectError(error.BadMagic, validate(bad));

    bad = base_rec;
    bad.state = platform.mbox.result_rejected;
    try std.testing.expectError(error.NotAccepted, validate(bad));

    bad = base_rec;
    bad.img_len = platform.payload_size + 4;
    try std.testing.expectError(error.BadImageRange, validate(bad));

    bad = base_rec;
    bad.entry_pc = platform.payload_base + 1;
    try std.testing.expectError(error.BadEntryPc, validate(bad));

    bad = base_rec;
    bad.mailbox_base = 0;
    try std.testing.expectError(error.BadMailboxBase, validate(bad));

    // Reject legacy BRAM-range base and sign-extended 64-bit DDR addresses.
    bad = base_rec;
    bad.img_base = 0x8000;
    bad.entry_pc = 0x8000;
    try std.testing.expectError(error.BadImageRange, validate(bad));

    bad = base_rec;
    bad.img_base = 0xFFFF_FFFF_8000_0000;
    bad.entry_pc = 0xFFFF_FFFF_8000_0000;
    try std.testing.expectError(error.BadImageRange, validate(bad));

    bad = base_rec;
    bad.entry_pc = 0xFFFF_FFFF_8000_0000;
    try std.testing.expectError(error.BadEntryPc, validate(bad));
}
