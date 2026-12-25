const std = @import("std");
const Io = std.Io;
const Allocator = std.mem.Allocator;

// Reusable HPS-side Ingrid boot library (docs/19-hps-boot-handoff.md §9).
//
// Layering:
//   * `uio` (re-exported) provides sysfs discovery and bounds-checked MMIO.
//   * `Mbox` wraps the `ingrid-mbox` UIO device: staging registers, doorbell,
//     IRQ/CORE status, and the seq-checked wait for a core result.
//   * `Bram` wraps the `ghrd-bram` UIO device: bounds-checked staging of a
//     payload image with mandatory readback verification, plus handoff and
//     result-area readers.
//   * `boot` composes the docs/19 §6.5 ordering as one call.
//
// Ordering rules implemented here (docs/19 §6.5, §9):
//   * 64-bit register fields are two ordered 32-bit accesses, never an
//     assumed atomic 64-bit transfer (uio.Mmio).
//   * Every MMIO access is volatile and followed by `dmb sy` (uio.ioBarrier).
//   * The doorbell is a single 32-bit store issued only after the image and
//     the staging fields have been read back and verified through the same
//     mapping.
//   * The handoff record is treated as coherent only after a magic+seq match.
//
// Devices are always discovered by sysfs name (`ghrd-bram`, `ingrid-mbox`),
// never by a hard-coded /dev/uioN. Sysfs/device roots are parameters so host
// fixture tests can point the library at temporary directories. All polled
// waits have a mandatory deadline.

pub const platform = @import("platform");
pub const uio = @import("uio.zig");

// Low-level re-exports so callers can stay below the helpers when needed.
pub const Mmio = uio.Mmio;
pub const MappedMap = uio.MappedMap;
pub const MapPlan = uio.MapPlan;
pub const UioDevice = uio.UioDevice;
pub const UioMap = uio.UioMap;
pub const UioError = uio.UioError;
pub const ioBarrier = uio.ioBarrier;

/// Raw mailbox register offsets and bit positions (byte offsets from the
/// mapped base), re-exported from the generated platform module so users can
/// experiment below the typed API.
pub const regs = platform.mbox;

/// Default result-wait budget, in milliseconds.
pub const DEFAULT_TIMEOUT_MS: u64 = 2000;

/// Poll interval for every polled wait, in milliseconds.
pub const POLL_INTERVAL_MS: u64 = 1;

/// Errors shared by `Mbox.open` / `Bram.open`: UIO discovery/mapping failures
/// plus `MapWindowMismatch` when the mailbox map is not at the HPS window the
/// generated platform metadata expects.
pub const OpenError = uio.DiscoveryError || uio.OpenMapError || Io.Dir.OpenError || error{MapWindowMismatch};

/// HANDOFF.state values (docs/19 §3).
pub const handoff_state_accepted: u64 = 1;
pub const handoff_state_rejected: u64 = 2;

/// Decodes a HANDOFF.state field to a stable name.
pub fn handoffStateName(state: u64) []const u8 {
    return switch (state) {
        handoff_state_accepted => "accepted",
        handoff_state_rejected => "rejected",
        else => "unknown",
    };
}

// ============================================================================
// Mailbox protocol types
// ============================================================================

/// LAST_RESULT field of CORE_STATUS (docs/19 §4.2).
pub const CoreResult = enum(u2) {
    none = @intCast(platform.mbox.result_none),
    accepted = @intCast(platform.mbox.result_accepted),
    rejected = @intCast(platform.mbox.result_rejected),
    _,
};

/// Decodes a LAST_RESULT value to a stable name.
pub fn coreResultName(result: CoreResult) []const u8 {
    return switch (result) {
        .none => "none",
        .accepted => "accepted",
        .rejected => "rejected",
        else => "unknown",
    };
}

/// Decodes a boot-request reject/diagnostic reason code (docs/19 §6.3) to a
/// stable name. The code values come from `platform.boot_reason`.
pub fn bootReasonName(reason: u64) []const u8 {
    return switch (reason) {
        platform.boot_reason.none => "none",
        platform.boot_reason.bad_command => "bad_command",
        platform.boot_reason.bad_image => "bad_image",
        platform.boot_reason.bad_entry => "bad_entry",
        platform.boot_reason.unexpected => "unexpected",
        platform.boot_reason.payload_active => "payload_active",
        platform.boot_reason.ack_mismatch => "ack_mismatch",
        platform.boot_reason.internal => "internal",
        else => "unknown",
    };
}

/// Decoded IRQ_STATUS (docs/19 §4.2).
pub const IrqStatus = struct {
    raw: u64,
    pending: bool,
    overrun: bool,
    ack_error: bool,
    pending_seq: u64,

    pub fn decode(raw: u64) IrqStatus {
        return .{
            .raw = raw,
            .pending = (raw & (@as(u64, 1) << platform.mbox.irq_pending_bit)) != 0,
            .overrun = (raw & (@as(u64, 1) << platform.mbox.irq_overrun_bit)) != 0,
            .ack_error = (raw & (@as(u64, 1) << platform.mbox.irq_ack_error_bit)) != 0,
            .pending_seq = raw >> platform.mbox.irq_pending_seq_shift,
        };
    }
};

/// Decoded CORE_STATUS (docs/19 §4.2).
pub const CoreStatus = struct {
    raw: u64,
    ready: bool,
    busy: bool,
    result: CoreResult,
    reason: u64,
    seq: u64,

    pub fn decode(raw: u64) CoreStatus {
        const result_raw: u2 = @intCast((raw >> platform.mbox.core_status_result_shift) & platform.mbox.core_status_result_mask);
        return .{
            .raw = raw,
            .ready = (raw & (@as(u64, 1) << platform.mbox.core_status_ready_bit)) != 0,
            .busy = (raw & (@as(u64, 1) << platform.mbox.core_status_busy_bit)) != 0,
            .result = @fromBackingInt(@intCast(result_raw)),
            .reason = (raw >> platform.mbox.core_status_reason_shift) & platform.mbox.core_status_reason_mask,
            .seq = raw >> platform.mbox.core_status_seq_shift,
        };
    }

    pub fn resultName(self: CoreStatus) []const u8 {
        return coreResultName(self.result);
    }

    pub fn reasonName(self: CoreStatus) []const u8 {
        return bootReasonName(self.reason);
    }
};

// ============================================================================
// Shared helpers
// ============================================================================

fn hostPageSize() u64 {
    return @intCast(std.heap.pageSize());
}

fn castTimeoutMs(timeout_ms: u64) i64 {
    return std.math.cast(i64, timeout_ms) orelse std.math.maxInt(i64);
}

fn pollDeadline(io: Io, timeout_ms: u64) Io.Clock.Timestamp {
    return Io.Clock.Timestamp.fromNow(io, .{
        .raw = Io.Duration.fromMilliseconds(castTimeoutMs(timeout_ms)),
        .clock = .awake,
    });
}

fn deadlineReached(io: Io, deadline: Io.Clock.Timestamp) bool {
    return Io.Clock.Timestamp.now(io, deadline.clock).compare(.gte, deadline);
}

fn pollSleep(io: Io) Io.Cancelable!void {
    return Io.sleep(io, Io.Duration.fromMilliseconds(POLL_INTERVAL_MS), .awake);
}

/// Converts a core byte address inside the RAM window to an offset in the
/// BRAM UIO mapping (the mapping starts at the core RAM base).
fn ramOffset(address: u64) uio.UioError!usize {
    if (address < platform.ram_base or address > platform.ram_end) return uio.UioError.AccessOutOfBounds;
    return std.math.cast(usize, address - platform.ram_base) orelse uio.UioError.AccessOutOfBounds;
}

fn addOffset(base: usize, delta: u64) uio.UioError!usize {
    const d = std.math.cast(usize, delta) orelse return uio.UioError.AccessOutOfBounds;
    return std.math.add(usize, base, d) catch uio.UioError.AccessOutOfBounds;
}

/// Sequences persist only in the 32-bit REQ_META [63:32] field and the
/// matching CORE_STATUS / PENDING_SEQ fields, so anything wider is an error
/// rather than a silent truncation.
fn checkSequence(seq: u64) error{SequenceOutOfRange}!void {
    if (seq > std.math.maxInt(u32)) return error.SequenceOutOfRange;
}

const OpenedDevice = struct {
    mapped: uio.MappedMap,
    index: usize,
    plan: MapPlan,
};

/// Discovers `device_name` in <sysfs_root>/class/uio, plans its map
/// `map_index`, and maps `resource_length` bytes from <dev_root>/uioN.
fn openDeviceMap(
    allocator: Allocator,
    io: Io,
    sysfs_root: []const u8,
    dev_root: []const u8,
    device_name: []const u8,
    map_index: usize,
    resource_length: u64,
) OpenError!OpenedDevice {
    var sysfs = try Io.Dir.openDirAbsolute(io, sysfs_root, .{});
    defer sysfs.close(io);

    const devices = try uio.discoverUioDevices(allocator, io, sysfs);
    defer {
        for (devices) |*device| device.deinit(allocator);
        allocator.free(devices);
    }

    const device_index = try uio.findDeviceByName(devices, device_name);
    const device = devices[device_index];
    const map = try uio.findMapByIndex(device, map_index);
    const page_size = hostPageSize();
    const plan = try uio.planMap(map, page_size);
    var mapped = try uio.openMapIn(dev_root, device, map_index, page_size, resource_length);
    errdefer mapped.deinit();

    return .{ .mapped = mapped, .index = device.index, .plan = plan };
}

// ============================================================================
// Mailbox device
// ============================================================================

/// The `ingrid-mbox` UIO device (docs/19 §4): HPS-owned request staging, the
/// doorbell, and the core-owned IRQ/CORE status registers.
///
/// `mmio` is a bounds-checked window of exactly `platform.mbox.core_span`
/// bytes over the register file (the device-tree node claims a full page, but
/// the registers are smaller). Low-level experimentation is expected: use
/// `mmio` with `regs`, or the decoded helpers below.
pub const Mbox = struct {
    pub const DEVICE_NAME = "ingrid-mbox";
    pub const MAP_INDEX: usize = 0;

    /// Discovery/open options; fixture tests override the roots.
    pub const Options = struct {
        sysfs_root: []const u8 = uio.SYSFS_DEFAULT,
        dev_root: []const u8 = uio.DEV_DEFAULT,
        device_name: []const u8 = DEVICE_NAME,
    };

    pub const MboxError = error{ NotIngridMbox, StagingMismatch, SequenceOutOfRange } || uio.UioError;

    /// Result-wait failures: a real deadline expiry, a result that belongs to
    /// another sequence, the sticky protocol diagnostics, or cancellation.
    pub const ResultWaitError = error{ Timeout, StaleResult, DoorbellOverrun, AckError, Canceled, SequenceOutOfRange } || uio.UioError;

    /// The mapped UIO region; null for Mmio-backed (test/advanced) instances.
    mapped: ?uio.MappedMap = null,
    /// Bounds-checked view of the register file (`platform.mbox.core_span`).
    mmio: Mmio,
    /// UIO index of the opened device, for messages.
    index: usize = 0,
    /// Validated access plan of the opened map (null for Mmio-backed).
    plan: ?MapPlan = null,

    /// Opens the mailbox by sysfs name and maps map 0 with
    /// `resource_length = platform.mbox.core_span`. The map must be the
    /// mailbox HPS window the generated platform metadata publishes.
    ///
    /// Opening does not touch the device registers; call `id()`/`caps()` to
    /// sanity-check the identity before staging anything.
    pub fn open(allocator: Allocator, io: Io, options: Options) OpenError!Mbox {
        var opened = try openDeviceMap(
            allocator,
            io,
            options.sysfs_root,
            options.dev_root,
            options.device_name,
            MAP_INDEX,
            platform.mbox.core_span,
        );
        errdefer opened.mapped.deinit();
        if (opened.plan.physical_start != platform.mbox.hps_phys_base) return error.MapWindowMismatch;
        return .{
            .mapped = opened.mapped,
            .mmio = opened.mapped.mmio,
            .index = opened.index,
            .plan = opened.plan,
        };
    }

    /// Wraps an existing MMIO window over the register file. Used by tests
    /// and by callers that mapped the device themselves. The window must
    /// cover `platform.mbox.core_span` bytes.
    pub fn initMmio(mmio: Mmio) Mbox {
        return .{ .mmio = mmio };
    }

    /// Unmaps and closes (idempotent). The instance must not be used after.
    pub fn deinit(self: *Mbox) void {
        if (self.mapped) |*mapped| mapped.deinit();
        self.mmio.len = 0;
    }

    /// Reads ID and refuses anything that is not the Ingrid mailbox.
    pub fn id(self: *Mbox) MboxError!u64 {
        const value = try self.mmio.read64(regs.id);
        if (value != platform.mbox.id_value) return error.NotIngridMbox;
        return value;
    }

    /// Decoded CAPS register (docs/19 §4.2).
    pub const Caps = struct {
        raw: u64,
        version: u16,
        stage_shadow: bool,
        seq_ack: bool,
        overrun_flag: bool,
        ack_error_flag: bool,
        doorbell_count: bool,

        pub fn decode(raw: u64) Caps {
            return .{
                .raw = raw,
                .version = @intCast(raw & 0xFFFF),
                .stage_shadow = (raw & (@as(u64, 1) << 16)) != 0,
                .seq_ack = (raw & (@as(u64, 1) << 17)) != 0,
                .overrun_flag = (raw & (@as(u64, 1) << 18)) != 0,
                .ack_error_flag = (raw & (@as(u64, 1) << 19)) != 0,
                .doorbell_count = (raw & (@as(u64, 1) << 20)) != 0,
            };
        }
    };

    /// Verifies the device identity (ID register) and the CAPS version, then
    /// returns the decoded CAPS. Feature bits are decoded, not required to
    /// equal the generated golden value.
    pub fn caps(self: *Mbox) MboxError!Caps {
        _ = try self.id();
        const decoded = Caps.decode(try self.mmio.read64(regs.caps));
        const expected_version: u16 = @intCast(platform.mbox.caps_value & 0xFFFF);
        if (decoded.version != expected_version) return error.NotIngridMbox;
        return decoded;
    }

    pub fn irqStatus(self: *Mbox) uio.UioError!IrqStatus {
        return IrqStatus.decode(try self.mmio.read64(regs.irq_status));
    }

    pub fn coreStatus(self: *Mbox) uio.UioError!CoreStatus {
        return CoreStatus.decode(try self.mmio.read64(regs.core_status));
    }

    pub fn doorbellCount(self: *Mbox) uio.UioError!u64 {
        return self.mmio.read64(regs.doorbell_count);
    }

    /// Decoded staging/shadow request fields (docs/19 §4.2). `cmd` and `seq`
    /// are the REQ_META fields.
    pub const Staging = struct {
        entry_pc: u64,
        img_base: u64,
        img_len: u64,
        cmd: u64,
        seq: u64,
    };

    /// Reads the four staging registers through ordered 32-bit accesses.
    pub fn readStaging(self: *Mbox) uio.UioError!Staging {
        const entry_pc = try self.mmio.read64(regs.entry_pc);
        const img_base = try self.mmio.read64(regs.img_base);
        const img_len = try self.mmio.read64(regs.img_len);
        const req_meta = try self.mmio.read64(regs.req_meta);
        return .{
            .entry_pc = entry_pc,
            .img_base = img_base,
            .img_len = img_len,
            .cmd = req_meta & platform.mbox.req_meta_cmd_mask,
            .seq = req_meta >> platform.mbox.req_meta_seq_shift,
        };
    }

    /// Writes the four staging fields only (no readback). This is the
    /// write-only half of `writeStaging`; prefer `writeStaging` unless you
    /// need to interleave the verification yourself. The sequence is the
    /// REQ_META [63:32] field, so only 32 bits persist: a `seq` that does not
    /// fit is refused with `error.SequenceOutOfRange` instead of silently
    /// truncating.
    pub fn stageRequest(self: *Mbox, entry_pc: u64, img_base: u64, img_len: u64, cmd: u64, seq: u64) MboxError!void {
        try checkSequence(seq);
        const req_meta = (seq << platform.mbox.req_meta_seq_shift) | (cmd & platform.mbox.req_meta_cmd_mask);
        try self.mmio.write64(regs.entry_pc, entry_pc);
        try self.mmio.write64(regs.img_base, img_base);
        try self.mmio.write64(regs.img_len, img_len);
        try self.mmio.write64(regs.req_meta, req_meta);
    }

    /// Reads the staging fields back and compares them to the values that
    /// were asked for; `error.StagingMismatch` when they differ. This readback
    /// is what orders the later doorbell store behind the field stores
    /// (docs/19 §6.5 step 3).
    pub fn verifyStaging(self: *Mbox, entry_pc: u64, img_base: u64, img_len: u64, cmd: u64, seq: u64) MboxError!void {
        try checkSequence(seq);
        const staged = try self.readStaging();
        const expected_meta = (seq << platform.mbox.req_meta_seq_shift) | (cmd & platform.mbox.req_meta_cmd_mask);
        const staged_meta = (staged.seq << platform.mbox.req_meta_seq_shift) | (staged.cmd & platform.mbox.req_meta_cmd_mask);
        if (staged.entry_pc != entry_pc or
            staged.img_base != img_base or
            staged.img_len != img_len or
            staged_meta != expected_meta)
        {
            return error.StagingMismatch;
        }
    }

    /// Writes the four staging fields (two ordered 32-bit stores each) and
    /// then reads all of them back, verifying the result. Must be followed by
    /// `ringDoorbell` only after the caller has separately verified that the
    /// payload image is committed (docs/19 §6.5).
    pub fn writeStaging(self: *Mbox, entry_pc: u64, img_base: u64, img_len: u64, cmd: u64, seq: u64) MboxError!void {
        try self.stageRequest(entry_pc, img_base, img_len, cmd, seq);
        try self.verifyStaging(entry_pc, img_base, img_len, cmd, seq);
    }

    /// Rings the doorbell: one 32-bit store. The hardware latches the four
    /// staging fields into the core-visible shadow when PENDING is clear
    /// (ignored with the sticky OVERRUN diagnostic otherwise). This is the
    /// last access of the request sequence; never re-stage an in-flight
    /// request and never ring while a previous request is pending.
    pub fn ringDoorbell(self: *Mbox) MboxError!void {
        try self.mmio.write32(regs.doorbell, 1);
    }

    /// Polls CORE_STATUS (and IRQ_STATUS) until the core publishes a result,
    /// with a real deadline. Returns the decoded result whose `seq` matches;
    /// the sticky OVERRUN/ACK_ERROR diagnostics are surfaced as errors, and
    /// an expired deadline is `error.Timeout`. A result for another sequence
    /// is `error.StaleResult` only when no matching request is still pending:
    /// the previous request's result remains in CORE_STATUS until the
    /// bootloader traps and writes BUSY, so a new request must not be
    /// misreported as stale in that window. At least one poll is always
    /// performed.
    pub fn waitResult(self: *Mbox, io: Io, seq: u64, timeout_ms: u64) ResultWaitError!CoreStatus {
        try checkSequence(seq);
        const deadline = pollDeadline(io, timeout_ms);
        while (true) {
            const status = try self.coreStatus();
            if (status.result != .none and status.seq == seq) return status;
            const irq = try self.irqStatus();
            if (irq.overrun) return error.DoorbellOverrun;
            if (irq.ack_error) return error.AckError;
            if (status.result != .none) {
                // The old result is expected to remain visible while the
                // matching request is pending, and it may also have been
                // replaced between the CORE_STATUS and IRQ_STATUS reads
                // (pending_seq still identifies the request). Only call it
                // stale when the last accepted request was a different one.
                if (irq.pending_seq != seq) return error.StaleResult;
            }
            if (deadlineReached(io, deadline)) return error.Timeout;
            try pollSleep(io);
        }
    }
};

/// The high-level one-call request options (docs/19 §6.5 ordering is
/// implemented in `boot`).
pub const BootOptions = struct {
    /// Image base inside the payload region.
    base: u64 = platform.payload_base,
    /// Entry address passed to the core (defaults to the payload base).
    entry: u64 = platform.payload_base,
    /// Request sequence; echoed by CORE_STATUS and the handoff record.
    seq: u64 = 1,
    /// Result wait budget, in milliseconds.
    timeout_ms: u64 = DEFAULT_TIMEOUT_MS,
    /// Command code staged in REQ_META (BOOT = 1).
    cmd: u64 = platform.mbox.cmd_boot,
    /// Optional out-parameter that receives the first mismatching image byte
    /// offset when `error.ImageVerifyMismatch` is returned.
    first_mismatch: ?*u64 = null,
};

pub const BootError = Bram.LoadError || Mbox.MboxError || Mbox.ResultWaitError;

/// The complete ordered boot request (docs/19 §6.5): stage the image and
/// verify the readback through the same mapping, stage the request fields and
/// verify the readback, ring the doorbell, wait for the sequence-matched core
/// result. The mailbox identity is verified before anything is written.
pub fn boot(io: Io, mbox: *Mbox, bram: *Bram, payload: []const u8, options: BootOptions) BootError!CoreStatus {
    _ = try mbox.id();
    try bram.loadImage(payload, options.base, options.first_mismatch);
    try mbox.writeStaging(options.entry, options.base, payload.len, options.cmd, options.seq);
    try mbox.ringDoorbell();
    return mbox.waitResult(io, options.seq, options.timeout_ms);
}

// ============================================================================
// BRAM device
// ============================================================================

/// The `ghrd-bram` UIO device: the 128 KiB on-chip RAM shared with the core
/// (docs/19 §3). HPS software may write only inside the payload region; the
/// staging helpers enforce that before touching the device, and the
/// bootloader independently revalidates on the core side.
pub const Bram = struct {
    pub const DEVICE_NAME = "ghrd-bram";
    pub const MAP_INDEX: usize = 0;

    /// Discovery/open options; fixture tests override the roots.
    pub const Options = struct {
        sysfs_root: []const u8 = uio.SYSFS_DEFAULT,
        dev_root: []const u8 = uio.DEV_DEFAULT,
        device_name: []const u8 = DEVICE_NAME,
    };

    pub const LoadError = error{ ImageEmpty, ImageOutOfPayloadRegion, ImageVerifyMismatch } || uio.UioError;
    pub const HandoffWaitError = error{ Timeout, Canceled } || uio.UioError;

    /// The mapped UIO region; null for Mmio-backed (test/advanced) instances.
    mapped: ?uio.MappedMap = null,
    /// Bounds-checked view over the whole RAM (`platform.ram_size` bytes).
    mmio: Mmio,
    /// UIO index of the opened device, for messages.
    index: usize = 0,
    /// Validated access plan of the opened map (null for Mmio-backed).
    plan: ?MapPlan = null,

    /// Opens the BRAM by sysfs name and maps map 0 with
    /// `resource_length = platform.ram_size`.
    pub fn open(allocator: Allocator, io: Io, options: Options) OpenError!Bram {
        var opened = try openDeviceMap(
            allocator,
            io,
            options.sysfs_root,
            options.dev_root,
            options.device_name,
            MAP_INDEX,
            platform.ram_size,
        );
        errdefer opened.mapped.deinit();
        return .{
            .mapped = opened.mapped,
            .mmio = opened.mapped.mmio,
            .index = opened.index,
            .plan = opened.plan,
        };
    }

    /// Wraps an existing MMIO window over the whole RAM. Used by tests and by
    /// callers that mapped the device themselves. The window must cover the
    /// payload region.
    pub fn initMmio(mmio: Mmio) Bram {
        return .{ .mmio = mmio };
    }

    /// Unmaps and closes (idempotent). The instance must not be used after.
    pub fn deinit(self: *Bram) void {
        if (self.mapped) |*mapped| mapped.deinit();
        self.mmio.len = 0;
    }

    /// Validates that [base, base + len) lies inside the payload region
    /// without wrapping, before any device access. Public so callers can
    /// pre-check a request; this matches the bootloader's accept rule for a
    /// non-empty image (docs/19 §6.3).
    pub fn validatePayloadRange(base: u64, len: u64) LoadError!void {
        if (len == 0) return error.ImageEmpty;
        if (base < platform.payload_base) return error.ImageOutOfPayloadRegion;
        if (base > platform.payload_end) return error.ImageOutOfPayloadRegion;
        const available = platform.payload_end - base; // safe: base <= payload_end
        if (len > available) return error.ImageOutOfPayloadRegion;
    }

    /// Writes `bytes` at the payload-relative image base `base` and then
    /// reads everything back through the same mapping, comparing it to the
    /// staged bytes. `error.ImageVerifyMismatch` is returned on any mismatch;
    /// when `first_mismatch` is provided it receives the byte offset of the
    /// first differing byte inside `bytes`.
    ///
    /// When the image base is 4-byte aligned the body is written as 32-bit
    /// word stores (the HPS bridge is 32-bit and a 64-bit access is never
    /// assumed atomic); otherwise (and for the tail) byte-enable stores are
    /// used so nothing outside `[base, base + bytes.len)` is ever touched.
    pub fn loadImage(self: *Bram, bytes: []const u8, base: u64, first_mismatch: ?*u64) LoadError!void {
        try validatePayloadRange(base, bytes.len);
        const offset = try ramOffset(base);
        try writeImageBytes(self.mmio, offset, bytes);
        try verifyImageBytes(self.mmio, offset, bytes, first_mismatch);
    }

    /// Verifies an already staged image by reading it back through this
    /// mapping, without writing. Same bounds and mismatch semantics as
    /// `loadImage`.
    pub fn verifyImage(self: *Bram, bytes: []const u8, base: u64, first_mismatch: ?*u64) LoadError!void {
        try validatePayloadRange(base, bytes.len);
        const offset = try ramOffset(base);
        try verifyImageBytes(self.mmio, offset, bytes, first_mismatch);
    }

    /// Reads `buf.len` bytes starting at `offset` relative to the payload
    /// region base, bounded by the payload region.
    pub fn readPayload(self: *Bram, offset: u64, buf: []u8) uio.UioError!void {
        const len: u64 = buf.len;
        if (offset > platform.payload_size or len > platform.payload_size - offset) {
            return uio.UioError.AccessOutOfBounds;
        }
        const start = try ramOffset(platform.payload_base + offset);
        var i: usize = 0;
        while (i < buf.len) : (i += 1) {
            buf[i] = try self.mmio.read8(start + i);
        }
    }

    /// Reads a little-endian 64-bit value at payload-relative `offset`
    /// (4-byte aligned) as two ordered 32-bit accesses, bounded by the
    /// payload region.
    pub fn peek64(self: *Bram, offset: u64) uio.UioError!u64 {
        if (offset > platform.payload_size or 8 > platform.payload_size - offset) {
            return uio.UioError.AccessOutOfBounds;
        }
        if (offset % 4 != 0) return uio.UioError.AccessMisaligned;
        return self.mmio.read64(try ramOffset(platform.payload_base + offset));
    }

    /// Reads and decodes the bootloader-to-HPS HANDOFF record (docs/19 §3).
    /// The record is only coherent after a magic+seq match; prefer
    /// `waitHandoff`.
    pub fn handoff(self: *Bram) uio.UioError!Handoff {
        const base = try ramOffset(platform.handoff.base);
        return .{
            .magic = try self.mmio.read64(try addOffset(base, platform.handoff.magic_offset)),
            .seq = try self.mmio.read64(try addOffset(base, platform.handoff.seq_offset)),
            .state = try self.mmio.read64(try addOffset(base, platform.handoff.state_offset)),
            .reason = try self.mmio.read64(try addOffset(base, platform.handoff.reason_offset)),
            .entry_pc = try self.mmio.read64(try addOffset(base, platform.handoff.entry_pc_offset)),
            .img_base = try self.mmio.read64(try addOffset(base, platform.handoff.img_base_offset)),
            .img_len = try self.mmio.read64(try addOffset(base, platform.handoff.img_len_offset)),
            .mailbox_base = try self.mmio.read64(try addOffset(base, platform.handoff.mailbox_base_offset)),
        };
    }

    /// Polls the handoff record with a real deadline until both the magic and
    /// the requested sequence match (bounds the cross-port visibility race of
    /// docs/19 §6.5). At least one poll is always performed.
    pub fn waitHandoff(self: *Bram, io: Io, seq: u64, timeout_ms: u64) HandoffWaitError!Handoff {
        const deadline = pollDeadline(io, timeout_ms);
        while (true) {
            const record = try self.handoff();
            if (record.magic == platform.handoff.magic and record.seq == seq) return record;
            if (deadlineReached(io, deadline)) return error.Timeout;
            try pollSleep(io);
        }
    }

    /// Reads the payload-written RESULT area (docs/19 §3): an example-payload
    /// convention, not hardware. A magic mismatch means the payload has not
    /// published evidence there.
    pub fn resultArea(self: *Bram) uio.UioError!ResultArea {
        const base = try ramOffset(platform.result.base);
        return .{
            .magic = try self.mmio.read64(try addOffset(base, platform.result.magic_offset)),
            .counter = try self.mmio.read64(try addOffset(base, platform.result.counter_offset)),
        };
    }
};

/// Decoded HANDOFF record (docs/19 §3). `reason` is a `platform.boot_reason`
/// code; `state` is `handoff_state_accepted`/`handoff_state_rejected`.
pub const Handoff = struct {
    magic: u64,
    seq: u64,
    state: u64,
    reason: u64,
    entry_pc: u64,
    img_base: u64,
    img_len: u64,
    mailbox_base: u64,

    pub fn isAccepted(self: Handoff) bool {
        return self.state == handoff_state_accepted;
    }

    pub fn isRejected(self: Handoff) bool {
        return self.state == handoff_state_rejected;
    }

    pub fn stateName(self: Handoff) []const u8 {
        return handoffStateName(self.state);
    }

    pub fn reasonName(self: Handoff) []const u8 {
        return bootReasonName(self.reason);
    }
};

/// Decoded RESULT area (docs/19 §3).
pub const ResultArea = struct {
    magic: u64,
    counter: u64,
};

// ============================================================================
// Image staging internals
// ============================================================================

fn writeImageBytes(mmio: Mmio, offset: usize, bytes: []const u8) uio.UioError!void {
    var i: usize = 0;
    if (mmio.validateRange(offset, bytes.len, 4)) |_| {
        // Aligned run: whole 32-bit stores through the 32-bit HPS bridge.
        while (i + 4 <= bytes.len) : (i += 4) {
            try mmio.write32(offset + i, std.mem.readInt(u32, bytes[i..][0..4], .little));
        }
    } else |_| {}
    // Tail bytes, or the whole image when it cannot be word-addressed. Byte
    // enables keep every access inside the staged range.
    while (i < bytes.len) : (i += 1) {
        try mmio.write8(offset + i, bytes[i]);
    }
}

fn verifyImageBytes(mmio: Mmio, offset: usize, bytes: []const u8, first_mismatch: ?*u64) Bram.LoadError!void {
    var i: usize = 0;
    if (mmio.validateRange(offset, bytes.len, 4)) |_| {
        while (i + 4 <= bytes.len) : (i += 4) {
            const expected = std.mem.readInt(u32, bytes[i..][0..4], .little);
            const actual = try mmio.read32(offset + i);
            if (actual != expected) {
                // Locate the first differing byte for a precise diagnostic.
                var j: usize = 0;
                while (j < 4) : (j += 1) {
                    if (try mmio.read8(offset + i + j) != bytes[i + j]) break;
                }
                if (first_mismatch) |ptr| ptr.* = @intCast(i + j);
                return error.ImageVerifyMismatch;
            }
        }
    } else |_| {}
    while (i < bytes.len) : (i += 1) {
        if (try mmio.read8(offset + i) != bytes[i]) {
            if (first_mismatch) |ptr| ptr.* = @intCast(i);
            return error.ImageVerifyMismatch;
        }
    }
}

// ============================================================================
// Tests
// ============================================================================

const testing = std.testing;

fn fixtureRoot(io: Io, dir: Io.Dir, buf: []u8) ![]const u8 {
    var dir_path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dir_len = try dir.realPath(io, &dir_path_buf);
    return std.fmt.bufPrint(buf, "{s}", .{dir_path_buf[0..dir_len]});
}

fn fixtureDevRoot(io: Io, dir: Io.Dir, buf: []u8) ![]const u8 {
    var dir_path_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const dir_len = try dir.realPath(io, &dir_path_buf);
    return std.fmt.bufPrint(buf, "{s}/dev", .{dir_path_buf[0..dir_len]});
}

fn writeFixtureU64(io: Io, file: Io.File, offset: u64, value: u64) !void {
    var bytes: [8]u8 = undefined;
    std.mem.writeInt(u64, &bytes, value, .little);
    try file.writePositionalAll(io, &bytes, offset);
}

/// Sysfs fixture for the real mailbox binding: uio0 "ingrid-mbox" at the
/// verified HPS window 0xff208000 (one page) with a backing uio0 file that
/// answers ID and CAPS.
fn fixtureMbox(io: Io, dir: Io.Dir) !void {
    try dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = Mbox.DEVICE_NAME ++ "\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/dev", .data = "253:0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff208000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x1000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "0x0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/name", .data = "mbox\n" });

    try dir.createDirPath(io, "dev");
    const file = try dir.createFile(io, "dev/uio0", .{ .read = true, .truncate = true });
    defer file.close(io);
    try file.setLength(io, 0x1000);
    try writeFixtureU64(io, file, regs.id, platform.mbox.id_value);
    try writeFixtureU64(io, file, regs.caps, platform.mbox.caps_value);
}

/// Sysfs fixture for the reviewed BRAM binding: uio0 "ghrd-bram" at
/// 0xff220000, 128 KiB span, backed by a 128 KiB file.
fn fixtureBram(io: Io, dir: Io.Dir) !void {
    try dir.createDirPath(io, "class/uio/uio0/maps/map0");
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/name", .data = Bram.DEVICE_NAME ++ "\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/dev", .data = "253:0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff220000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/size", .data = "0x20000\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/offset", .data = "0x0\n" });
    try dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/name", .data = "bram\n" });

    try dir.createDirPath(io, "dev");
    const file = try dir.createFile(io, "dev/uio0", .{ .read = true, .truncate = true });
    defer file.close(io);
    try file.setLength(io, platform.ram_size);
}

/// 4-byte aligned fake RAM for Mmio-backed tests.
fn fakeRam(allocator: Allocator) ![]align(4) u8 {
    const words = try allocator.alloc(u32, @intCast(platform.ram_size / 4));
    return std.mem.sliceAsBytes(words);
}

/// 4-byte aligned fake mailbox register file.
fn fakeMboxWindow(allocator: Allocator) ![]align(4) u8 {
    const words = try allocator.alloc(u32, @intCast(platform.mbox.core_span / 4));
    return std.mem.sliceAsBytes(words);
}

test "payload range validation rejects before, after, overflow, and zero length" {
    try Bram.validatePayloadRange(platform.payload_base, 1);
    try Bram.validatePayloadRange(platform.payload_end - 1, 1);
    try Bram.validatePayloadRange(platform.payload_base, platform.payload_size);

    try testing.expectError(error.ImageEmpty, Bram.validatePayloadRange(platform.payload_base, 0));
    try testing.expectError(error.ImageOutOfPayloadRegion, Bram.validatePayloadRange(platform.payload_base - 1, 1));
    try testing.expectError(error.ImageOutOfPayloadRegion, Bram.validatePayloadRange(platform.payload_end, 1));
    try testing.expectError(error.ImageOutOfPayloadRegion, Bram.validatePayloadRange(platform.payload_end + 1, 1));
    try testing.expectError(error.ImageOutOfPayloadRegion, Bram.validatePayloadRange(platform.payload_end - 4, 8));
    try testing.expectError(error.ImageOutOfPayloadRegion, Bram.validatePayloadRange(platform.payload_base, platform.payload_size + 1));
    try testing.expectError(error.ImageOutOfPayloadRegion, Bram.validatePayloadRange(platform.payload_base, std.math.maxInt(u64)));
}

test "loadImage stages the image with 32-bit word stores and verifies the readback" {
    const allocator = testing.allocator;
    const ram_bytes = try fakeRam(allocator);
    defer allocator.free(ram_bytes);
    @memset(ram_bytes, 0xAA);

    var bram = Bram.initMmio(.{ .base = ram_bytes.ptr, .len = ram_bytes.len });
    const image = [_]u8{ 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xFE };
    try bram.loadImage(&image, platform.payload_base, null);

    const start: usize = @intCast(platform.payload_base - platform.ram_base);
    try testing.expectEqualSlices(u8, &image, ram_bytes[start .. start + image.len]);
    // Neighboring bytes stay untouched (tail after the image, byte before it).
    try testing.expectEqual(@as(u8, 0xAA), ram_bytes[start + image.len]);
    try testing.expectEqual(@as(u8, 0xAA), ram_bytes[start - 1]);
    // The first word went through the 32-bit store little-endian.
    try testing.expectEqual(@as(u32, 0x44332211), try bram.mmio.read32(start));

    // An unaligned base still works, byte by byte, without touching neighbors.
    @memset(ram_bytes, 0xAA);
    const unaligned = platform.payload_base + 2;
    try bram.loadImage(&image, unaligned, null);
    const ustart: usize = @intCast(unaligned - platform.ram_base);
    try testing.expectEqualSlices(u8, &image, ram_bytes[ustart .. ustart + image.len]);
    try testing.expectEqual(@as(u8, 0xAA), ram_bytes[ustart - 1]);
    try testing.expectEqual(@as(u8, 0xAA), ram_bytes[ustart + image.len]);
}

test "loadImage rejects out-of-region staging before writing anything" {
    const allocator = testing.allocator;
    const ram_bytes = try fakeRam(allocator);
    defer allocator.free(ram_bytes);
    @memset(ram_bytes, 0xAA);

    var bram = Bram.initMmio(.{ .base = ram_bytes.ptr, .len = ram_bytes.len });
    const image = [_]u8{ 1, 2, 3, 4 };

    try testing.expectError(error.ImageOutOfPayloadRegion, bram.loadImage(&image, platform.payload_base - 1, null));
    try testing.expectError(error.ImageOutOfPayloadRegion, bram.loadImage(&image, platform.payload_end - 1, null));
    try testing.expectError(error.ImageOutOfPayloadRegion, bram.loadImage(&image, platform.payload_end, null));
    try testing.expectError(error.ImageOutOfPayloadRegion, bram.loadImage(&image, platform.payload_end + 1, null));
    try testing.expectError(error.ImageEmpty, bram.loadImage(&.{}, platform.payload_base, null));
    try testing.expectError(error.ImageOutOfPayloadRegion, bram.loadImage(&image, std.math.maxInt(u64), null));

    const oversize = try allocator.alloc(u8, @intCast(platform.payload_size + 1));
    defer allocator.free(oversize);
    @memset(oversize, 0x5A);
    try testing.expectError(error.ImageOutOfPayloadRegion, bram.loadImage(oversize, platform.payload_base, null));

    // Every rejection happened before the device was touched.
    for (ram_bytes) |byte| try testing.expectEqual(@as(u8, 0xAA), byte);
}

test "verifyImage reports the first mismatching image byte" {
    const allocator = testing.allocator;
    const ram_bytes = try fakeRam(allocator);
    defer allocator.free(ram_bytes);
    @memset(ram_bytes, 0x00);

    var bram = Bram.initMmio(.{ .base = ram_bytes.ptr, .len = ram_bytes.len });
    const image = [_]u8{ 1, 2, 3, 4, 5, 6, 7, 8 };
    try bram.loadImage(&image, platform.payload_base, null);
    try bram.verifyImage(&image, platform.payload_base, null);

    // Corrupt one byte through the same window and verify the offset report.
    const start: usize = @intCast(platform.payload_base - platform.ram_base);
    try bram.mmio.write8(start + 5, 0xFF);
    var mismatch: u64 = std.math.maxInt(u64);
    try testing.expectError(error.ImageVerifyMismatch, bram.verifyImage(&image, platform.payload_base, &mismatch));
    try testing.expectEqual(@as(u64, 5), mismatch);

    // A mismatch without the out-parameter is still reported.
    try testing.expectError(error.ImageVerifyMismatch, bram.verifyImage(&image, platform.payload_base, null));
}

test "writeStaging stores 64-bit fields as ordered 32-bit halves and readStaging assembles" {
    const allocator = testing.allocator;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    @memset(window, 0);

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });
    try mbox.writeStaging(0x8004, 0x8000, 0x18000, platform.mbox.cmd_boot, 0x11223344);

    // Low word at the register offset, high word at offset + 4.
    try testing.expectEqual(@as(u32, 0x00008004), try mbox.mmio.read32(regs.entry_pc));
    try testing.expectEqual(@as(u32, 0x00000000), try mbox.mmio.read32(regs.entry_pc + 4));
    try testing.expectEqual(@as(u32, 0x00008000), try mbox.mmio.read32(regs.img_base));
    try testing.expectEqual(@as(u32, 0x00000000), try mbox.mmio.read32(regs.img_base + 4));
    try testing.expectEqual(@as(u32, 0x00018000), try mbox.mmio.read32(regs.img_len));
    try testing.expectEqual(@as(u32, 0x00000001), try mbox.mmio.read32(regs.req_meta));
    try testing.expectEqual(@as(u32, 0x11223344), try mbox.mmio.read32(regs.req_meta + 4));

    const staged = try mbox.readStaging();
    try testing.expectEqual(@as(u64, 0x8004), staged.entry_pc);
    try testing.expectEqual(@as(u64, 0x8000), staged.img_base);
    try testing.expectEqual(@as(u64, 0x18000), staged.img_len);
    try testing.expectEqual(@as(u64, platform.mbox.cmd_boot), staged.cmd);
    try testing.expectEqual(@as(u64, 0x11223344), staged.seq);

    // A sequence wider than the 32-bit REQ_META field is refused before any
    // write instead of being silently truncated.
    try testing.expectError(error.SequenceOutOfRange, mbox.stageRequest(0, 0, 0, platform.mbox.cmd_boot, @as(u64, 1) << 32));
    try testing.expectEqual(@as(u32, 0x11223344), try mbox.mmio.read32(regs.req_meta + 4));
}

test "verifyStaging detects a staging readback mismatch" {
    const allocator = testing.allocator;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    @memset(window, 0);

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });
    try mbox.stageRequest(0x8000, 0x8000, 16, platform.mbox.cmd_boot, 3);
    try mbox.verifyStaging(0x8000, 0x8000, 16, platform.mbox.cmd_boot, 3);

    // A lost high half must fail verification, not slip through.
    try mbox.mmio.write32(regs.img_len + 4, 0xDEAD);
    try testing.expectError(error.StagingMismatch, mbox.verifyStaging(0x8000, 0x8000, 16, platform.mbox.cmd_boot, 3));
}

test "id and caps sanity reject a non-Ingrid device" {
    const allocator = testing.allocator;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    @memset(window, 0);

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });
    try testing.expectError(error.NotIngridMbox, mbox.id());

    try mbox.mmio.write64(regs.id, platform.mbox.id_value);
    try testing.expectEqual(platform.mbox.id_value, try mbox.id());
    try testing.expectError(error.NotIngridMbox, mbox.caps()); // CAPS version 0 != expected

    try mbox.mmio.write64(regs.caps, platform.mbox.caps_value);
    const caps = try mbox.caps();
    try testing.expectEqual(@as(u16, 1), caps.version);
    try testing.expect(caps.stage_shadow);
    try testing.expect(caps.seq_ack);
    try testing.expect(caps.overrun_flag);
    try testing.expect(caps.ack_error_flag);
    try testing.expect(caps.doorbell_count);
    try testing.expectEqual(platform.mbox.caps_value, caps.raw);

    // Right ID, wrong CAPS version: still not the mailbox we expect.
    try mbox.mmio.write64(regs.caps, platform.mbox.caps_value ^ 0x0002);
    try testing.expectError(error.NotIngridMbox, mbox.caps());
}

test "irqStatus and coreStatus decode all documented fields" {
    const allocator = testing.allocator;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    @memset(window, 0);

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });

    const irq_raw: u64 = (@as(u64, 0xCAFE) << platform.mbox.irq_pending_seq_shift) |
        (@as(u64, 1) << platform.mbox.irq_pending_bit) |
        (@as(u64, 1) << platform.mbox.irq_overrun_bit);
    try mbox.mmio.write64(regs.irq_status, irq_raw);
    const irq = try mbox.irqStatus();
    try testing.expect(irq.pending);
    try testing.expect(irq.overrun);
    try testing.expect(!irq.ack_error);
    try testing.expectEqual(@as(u64, 0xCAFE), irq.pending_seq);

    const status_raw: u64 = (@as(u64, 1) << platform.mbox.core_status_ready_bit) |
        (@as(u64, 1) << platform.mbox.core_status_busy_bit) |
        (@as(u64, @backingInt(CoreResult.accepted)) << platform.mbox.core_status_result_shift) |
        (@as(u64, platform.boot_reason.unexpected) << platform.mbox.core_status_reason_shift) |
        (@as(u64, 0x42) << platform.mbox.core_status_seq_shift);
    try mbox.mmio.write64(regs.core_status, status_raw);
    const status = try mbox.coreStatus();
    try testing.expect(status.ready);
    try testing.expect(status.busy);
    try testing.expectEqual(CoreResult.accepted, status.result);
    try testing.expectEqual(@as(u64, platform.boot_reason.unexpected), status.reason);
    try testing.expectEqual(@as(u64, 0x42), status.seq);
    try testing.expectEqualStrings("accepted", status.resultName());
    try testing.expectEqualStrings("unexpected", status.reasonName());
    try testing.expectEqualStrings("bad_entry", bootReasonName(platform.boot_reason.bad_entry));
    try testing.expectEqualStrings("payload_active", bootReasonName(platform.boot_reason.payload_active));
    try testing.expectEqualStrings("internal", bootReasonName(platform.boot_reason.internal));
    try testing.expectEqualStrings("unknown", bootReasonName(0x7f));

    // An unknown 2-bit result code decodes without trapping.
    try mbox.mmio.write64(regs.core_status, @as(u64, 0x3) << platform.mbox.core_status_result_shift);
    const weird = try mbox.coreStatus();
    try testing.expectEqualStrings("unknown", weird.resultName());
}

test "handoff and result area decode from a fake MMIO buffer" {
    const allocator = testing.allocator;
    const words = try allocator.alloc(u32, 0x5000 / 4);
    defer allocator.free(words);
    const bytes = std.mem.sliceAsBytes(words);
    @memset(bytes, 0);

    var bram = Bram.initMmio(.{ .base = bytes.ptr, .len = bytes.len });
    const blank = try bram.handoff();
    try testing.expectEqual(@as(u64, 0), blank.magic);
    try testing.expect(!blank.isAccepted());
    try testing.expectEqual(@as(u64, 0), (try bram.resultArea()).magic);

    const h = platform.handoff.base;
    try bram.mmio.write64(@intCast(h + platform.handoff.magic_offset), platform.handoff.magic);
    try bram.mmio.write64(@intCast(h + platform.handoff.seq_offset), 0x99);
    try bram.mmio.write64(@intCast(h + platform.handoff.state_offset), handoff_state_accepted);
    try bram.mmio.write64(@intCast(h + platform.handoff.reason_offset), platform.boot_reason.none);
    try bram.mmio.write64(@intCast(h + platform.handoff.entry_pc_offset), 0x8000);
    try bram.mmio.write64(@intCast(h + platform.handoff.img_base_offset), 0x8000);
    try bram.mmio.write64(@intCast(h + platform.handoff.img_len_offset), 16);
    try bram.mmio.write64(@intCast(h + platform.handoff.mailbox_base_offset), platform.mbox.base);

    const record = try bram.handoff();
    try testing.expectEqual(platform.handoff.magic, record.magic);
    try testing.expectEqual(@as(u64, 0x99), record.seq);
    try testing.expect(record.isAccepted());
    try testing.expect(!record.isRejected());
    try testing.expectEqualStrings("accepted", record.stateName());
    try testing.expectEqualStrings("none", record.reasonName());
    try testing.expectEqual(@as(u64, 0x8000), record.entry_pc);
    try testing.expectEqual(@as(u64, 0x8000), record.img_base);
    try testing.expectEqual(@as(u64, 16), record.img_len);
    try testing.expectEqual(platform.mbox.base, record.mailbox_base);

    try bram.mmio.write64(@intCast(platform.result.base + platform.result.magic_offset), platform.result.magic);
    try bram.mmio.write64(@intCast(platform.result.base + platform.result.counter_offset), 1);
    const evidence = try bram.resultArea();
    try testing.expectEqual(platform.result.magic, evidence.magic);
    try testing.expectEqual(@as(u64, 1), evidence.counter);
}

test "readPayload and peek64 stay inside the payload region" {
    const allocator = testing.allocator;
    const ram_bytes = try fakeRam(allocator);
    defer allocator.free(ram_bytes);
    @memset(ram_bytes, 0);

    var bram = Bram.initMmio(.{ .base = ram_bytes.ptr, .len = ram_bytes.len });
    const image = [_]u8{ 0x93, 0x00, 0x10, 0x00, 0x73, 0x00, 0x10, 0x00 };
    try bram.loadImage(&image, platform.payload_base, null);

    var out: [8]u8 = undefined;
    try bram.readPayload(0, &out);
    try testing.expectEqualSlices(u8, &image, &out);
    try testing.expectEqual(std.mem.readInt(u64, image[0..8], .little), try bram.peek64(0));

    try testing.expectError(uio.UioError.AccessOutOfBounds, bram.readPayload(platform.payload_size - 3, &out));
    try testing.expectError(uio.UioError.AccessOutOfBounds, bram.peek64(platform.payload_size - 4));
    try testing.expectError(uio.UioError.AccessMisaligned, bram.peek64(2));
}

test "waitResult returns the decoded result, rejects stale sequences, and times out" {
    const allocator = testing.allocator;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    @memset(window, 0);
    const io = testing.io;

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });

    // No result: the poll ends on its deadline instead of spinning.
    try testing.expectError(error.Timeout, mbox.waitResult(io, 1, 1));

    const accepted: u64 = (@as(u64, 1) << platform.mbox.core_status_seq_shift) |
        (@as(u64, @backingInt(CoreResult.accepted)) << platform.mbox.core_status_result_shift) |
        (@as(u64, 1) << platform.mbox.core_status_ready_bit);
    try mbox.mmio.write64(regs.core_status, accepted);
    const status = try mbox.waitResult(io, 1, 100);
    try testing.expectEqual(CoreResult.accepted, status.result);
    try testing.expectEqual(@as(u64, 1), status.seq);
    try testing.expect(status.ready);

    // A result belonging to another sequence is refused, not misattributed.
    try testing.expectError(error.StaleResult, mbox.waitResult(io, 2, 100));

    // The previous result may still be visible while the next request is
    // pending (the bootloader writes BUSY only after trapping). That is not
    // a stale result: keep polling until the deadline.
    const pending_next: u64 = (@as(u64, 2) << platform.mbox.irq_pending_seq_shift) |
        (@as(u64, 1) << platform.mbox.irq_pending_bit);
    try mbox.mmio.write64(regs.irq_status, pending_next);
    try testing.expectError(error.Timeout, mbox.waitResult(io, 2, 1));

    // The request may complete and ACK between the CORE_STATUS and IRQ_STATUS
    // reads; pending_seq still identifies it as ours, so do not call it stale.
    const acked_next: u64 = @as(u64, 2) << platform.mbox.irq_pending_seq_shift;
    try mbox.mmio.write64(regs.irq_status, acked_next);
    try testing.expectError(error.Timeout, mbox.waitResult(io, 2, 1));

    // A pending/previous request for a different sequence is stale.
    try testing.expectError(error.StaleResult, mbox.waitResult(io, 3, 100));

    // Sticky protocol diagnostics surface from IRQ_STATUS.
    try mbox.mmio.write64(regs.core_status, 0);
    try mbox.mmio.write64(regs.irq_status, @as(u64, 1) << platform.mbox.irq_overrun_bit);
    try testing.expectError(error.DoorbellOverrun, mbox.waitResult(io, 1, 1));
}

test "waitHandoff waits for the magic and the matching sequence" {
    const allocator = testing.allocator;
    const words = try allocator.alloc(u32, 0x5000 / 4);
    defer allocator.free(words);
    const bytes = std.mem.sliceAsBytes(words);
    @memset(bytes, 0);
    const io = testing.io;

    var bram = Bram.initMmio(.{ .base = bytes.ptr, .len = bytes.len });
    const h = platform.handoff.base;
    try bram.mmio.write64(@intCast(h + platform.handoff.magic_offset), platform.handoff.magic);
    try bram.mmio.write64(@intCast(h + platform.handoff.seq_offset), 5);

    // Right magic, wrong sequence: bounded timeout.
    try testing.expectError(error.Timeout, bram.waitHandoff(io, 9, 1));

    // Matching magic+seq is accepted immediately.
    try bram.mmio.write64(@intCast(h + platform.handoff.seq_offset), 9);
    const record = try bram.waitHandoff(io, 9, 100);
    try testing.expectEqual(@as(u64, 9), record.seq);
}

test "boot stages the image, rings the doorbell, and waits for the matching result" {
    const allocator = testing.allocator;
    const io = testing.io;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    const ram_bytes = try fakeRam(allocator);
    defer allocator.free(ram_bytes);
    @memset(window, 0);
    @memset(ram_bytes, 0xAA);

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });
    var bram = Bram.initMmio(.{ .base = ram_bytes.ptr, .len = ram_bytes.len });

    // Identity plus a core that has already accepted seq 5.
    try mbox.mmio.write64(regs.id, platform.mbox.id_value);
    try mbox.mmio.write64(regs.caps, platform.mbox.caps_value);
    const accepted: u64 = (@as(u64, 5) << platform.mbox.core_status_seq_shift) |
        (@as(u64, @backingInt(CoreResult.accepted)) << platform.mbox.core_status_result_shift) |
        (@as(u64, 1) << platform.mbox.core_status_ready_bit);
    try mbox.mmio.write64(regs.core_status, accepted);

    const image = [_]u8{ 0x13, 0x05, 0x00, 0x00, 0x6F, 0x00, 0x00, 0x00, 0xAA };
    const status = try boot(io, &mbox, &bram, &image, .{
        .base = platform.payload_base,
        .entry = platform.payload_base + 4,
        .seq = 5,
        .timeout_ms = 100,
    });
    try testing.expectEqual(CoreResult.accepted, status.result);
    try testing.expectEqual(@as(u64, 5), status.seq);

    // The image is committed...
    const start: usize = @intCast(platform.payload_base - platform.ram_base);
    try testing.expectEqualSlices(u8, &image, ram_bytes[start .. start + image.len]);
    // ...the request fields are staged and verified...
    const staged = try mbox.readStaging();
    try testing.expectEqual(@as(u64, platform.payload_base + 4), staged.entry_pc);
    try testing.expectEqual(@as(u64, platform.payload_base), staged.img_base);
    try testing.expectEqual(@as(u64, image.len), staged.img_len);
    try testing.expectEqual(@as(u64, platform.mbox.cmd_boot), staged.cmd);
    try testing.expectEqual(@as(u64, 5), staged.seq);
    // ...and the last access was the single doorbell store.
    try testing.expectEqual(@as(u32, 1), try mbox.mmio.read32(regs.doorbell));
}

test "boot refuses a mailbox that is not the Ingrid device" {
    const allocator = testing.allocator;
    const io = testing.io;
    const window = try fakeMboxWindow(allocator);
    defer allocator.free(window);
    const ram_bytes = try fakeRam(allocator);
    defer allocator.free(ram_bytes);
    @memset(window, 0);
    @memset(ram_bytes, 0xAA);

    var mbox = Mbox.initMmio(.{ .base = window.ptr, .len = window.len });
    var bram = Bram.initMmio(.{ .base = ram_bytes.ptr, .len = ram_bytes.len });

    const image = [_]u8{ 1, 2, 3, 4 };
    try testing.expectError(error.NotIngridMbox, boot(io, &mbox, &bram, &image, .{
        .base = platform.payload_base,
        .entry = platform.payload_base,
        .seq = 1,
        .timeout_ms = 10,
    }));

    // The identity check ran before anything was written to either device.
    for (ram_bytes) |byte| try testing.expectEqual(@as(u8, 0xAA), byte);
    try testing.expectEqual(@as(u64, 0), try mbox.mmio.read64(regs.entry_pc));
}

test "Mbox.open maps the fixture mailbox and verifies its identity" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureMbox(io, tmp.dir);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    var mbox = try Mbox.open(testing.allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
    });
    defer mbox.deinit();

    try testing.expectEqual(@as(usize, @intCast(platform.mbox.core_span)), mbox.mmio.len);
    try testing.expectEqual(platform.mbox.id_value, try mbox.id());
    const caps = try mbox.caps();
    try testing.expectEqual(@as(u16, 1), caps.version);
    try testing.expect(mbox.plan != null);

    mbox.deinit(); // idempotent double close
}

test "Mbox.open refuses a map outside the mailbox HPS window" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureMbox(io, tmp.dir);
    try tmp.dir.writeFile(io, .{ .sub_path = "class/uio/uio0/maps/map0/addr", .data = "0xff200000\n" });

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    try testing.expectError(error.MapWindowMismatch, Mbox.open(testing.allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
    }));
}

test "open reports a device that is missing by name" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureMbox(io, tmp.dir);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    try testing.expectError(uio.UioError.DeviceNotFound, Mbox.open(testing.allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
        .device_name = "not-the-mailbox",
    }));
    try testing.expectError(uio.UioError.DeviceNotFound, Bram.open(testing.allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
    }));
}

test "Bram.open stages an image end-to-end through the mapping" {
    const io = testing.io;
    var tmp = testing.tmpDir(.{});
    defer tmp.cleanup();
    try fixtureBram(io, tmp.dir);

    var sysfs_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    var dev_buf: [Io.Dir.max_path_bytes]u8 = undefined;
    const sysfs_root = try fixtureRoot(io, tmp.dir, &sysfs_buf);
    const dev_root = try fixtureDevRoot(io, tmp.dir, &dev_buf);

    var bram = try Bram.open(testing.allocator, io, .{
        .sysfs_root = sysfs_root,
        .dev_root = dev_root,
    });
    defer bram.deinit();

    try testing.expectEqual(@as(usize, @intCast(platform.ram_size)), bram.mmio.len);

    const image = [_]u8{ 0x93, 0x00, 0x10, 0x00, 0x73, 0x00, 0x10, 0x00, 0x00, 0x00, 0x00, 0x00, 0x6F, 0x00 };
    try bram.loadImage(&image, platform.payload_base, null);

    // The staged bytes landed in the backing UIO fixture file.
    const file = try tmp.dir.openFile(io, "dev/uio0", .{});
    defer file.close(io);
    var check: [image.len]u8 = undefined;
    _ = try file.readPositionalAll(io, &check, platform.payload_base);
    try testing.expectEqualSlices(u8, &image, &check);

    var read_back: [image.len]u8 = undefined;
    try bram.readPayload(0, &read_back);
    try testing.expectEqualSlices(u8, &image, &read_back);
}
