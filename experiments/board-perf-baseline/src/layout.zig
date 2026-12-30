//! Explicit safe memory map, bounds verification, and binary telemetry structs
//! for the Ingrid SoC physical-board performance baseline.
//!
//! All addresses are derived strictly from `build/generated/ingrid_platform.zig`
//! and checked against reserved BRAM (`boot`, `handoff`, `result`, `m2s_events`,
//! `ipc`) and DDR (`image`, `stack_guard`, `stack`) regions.

const std = @import("std");
const platform = @import("platform");

pub const header_magic: u64 = 0x3146_5245_5047_4E49; // "INGPERF1" little-endian
pub const header_version: u64 = 1;
pub const fail_magic: u64 = 0x4652_4550_4441_4221; // "!BADPERF"
pub const interactive_magic: u64 = 0x3154_5249_5047_4E49; // "INGPIRT1"

pub const mode_smode: u64 = 1;
pub const mode_mmode: u64 = 3;

pub const default_warmup_reps: u32 = 5;
pub const default_timed_reps: u32 = 30;
pub const fixed_seed: u64 = 0x517C_C1B7_2722_0A95;

// ---------------------------------------------------------------------------
// Explicitly safe BRAM scratch layout inside [0x4080, 0x4800) (1,920 B gap)
//   0x4000..0x403F : HANDOFF (reserved, read-only)
//   0x4040..0x407F : RESULT  (reserved, status reporting only)
//   0x4080..0x40FF : Guard band A (128 B, canary checked)
//   0x4100..0x44FF : BRAM_BUF_A (1,024 B: sequential read/write/checksum/stride)
//                    Also split for copy: [0x4100..0x4300) -> [0x4300..0x4500)
//   0x4500..0x45FF : Guard band B (256 B, canary checked)
//   0x4600..0x463F : BRAM_ATOMIC_SCRATCH (64 B: dedicated single-hart BRAM atomics)
//   0x4640..0x467F : Guard band C (64 B, canary checked)
//   0x4680..0x46FF : INTERACTIVE_REPLY (128 B: S-mode mailbox/clock reply struct)
//   0x4700..0x47FF : Guard band D (256 B before m2s_events at 0x4800)
//   0x4800..0x4FFF : m2s_events + USB_TX_BUF (reserved, never touched by mem bench)
//   0x5000..0x7FFF : IPC v2 (reserved, never touched by mem bench)
// ---------------------------------------------------------------------------

pub const bram_guard_a: u64 = platform.bram_base + 0x4080;
pub const bram_buf_a: u64 = platform.bram_base + 0x4100;
pub const bram_buf_a_size: u64 = 1024;
pub const bram_copy_src: u64 = bram_buf_a;
pub const bram_copy_dst: u64 = bram_buf_a + 512;
pub const bram_copy_size: u64 = 512;
pub const bram_guard_b: u64 = platform.bram_base + 0x4500;
pub const bram_atomic_base: u64 = platform.bram_base + 0x4600;
pub const bram_atomic_size: u64 = 64;
pub const bram_guard_c: u64 = platform.bram_base + 0x4640;
pub const bram_interactive_reply: u64 = platform.bram_base + 0x4680;
pub const bram_interactive_size: u64 = 128;
pub const bram_guard_d: u64 = platform.bram_base + 0x4700;

// ---------------------------------------------------------------------------
// Explicitly safe DDR3 regions inside [0x8000_0000, 0x8400_0000) (64 MiB)
// ---------------------------------------------------------------------------

pub const ddr_image_limit: u64 = platform.ddr_core_base + 0x0010_0000;
pub const ddr_results_base: u64 = platform.ddr_core_base + 0x0010_0000;
pub const ddr_results_size: u64 = 0x0010_0000; // 1 MiB
pub const ddr_buf_a: u64 = platform.ddr_core_base + 0x0020_0000;
pub const ddr_buf_a_size: u64 = 0x0020_0000; // 2 MiB
pub const ddr_buf_b: u64 = platform.ddr_core_base + 0x0040_0000;
pub const ddr_buf_b_size: u64 = 0x0020_0000; // 2 MiB
pub const ddr_atomic_base: u64 = platform.ddr_core_base + 0x0060_0000;
pub const ddr_atomic_size: u64 = 0x0001_0000; // 64 KiB
pub const ddr_e2e_base: u64 = platform.ddr_core_base + 0x0070_0000;
pub const ddr_e2e_size: u64 = 0x0010_0000; // 1 MiB

// Compile-time safety assertions against platform map boundaries.
comptime {
    if (bram_guard_a < platform.result.base + platform.result.size) {
        @compileError("BRAM scratch overlaps RESULT");
    }
    if (bram_guard_d + 256 > platform.m2s_events.base) {
        @compileError("BRAM scratch overlaps m2s_events");
    }
    if (bram_buf_a + bram_buf_a_size > bram_guard_b) {
        @compileError("BRAM buf A overlaps guard B");
    }
    if (bram_copy_dst + bram_copy_size > bram_guard_b) {
        @compileError("BRAM copy dst overlaps guard B");
    }
    if (bram_atomic_base + bram_atomic_size > bram_guard_c) {
        @compileError("BRAM atomic overlaps guard C");
    }
    if (bram_interactive_reply + bram_interactive_size > bram_guard_d) {
        @compileError("BRAM interactive reply overlaps guard D");
    }
    if (ddr_e2e_base + ddr_e2e_size > platform.ddr_core_end - 0x0010_0000) {
        @compileError("DDR scratch approaches top-of-DDR stack");
    }
    if ((ddr_buf_a & 0xFFF) != 0 or (ddr_buf_b & 0xFFF) != 0 or (ddr_atomic_base & 0xFFF) != 0) {
        @compileError("DDR buffers must be 4 KiB aligned (SDRAM bank aligned)");
    }
}

pub const integrity_handoff_ok: u64 = 1 << 0;
pub const integrity_stack_guard_ok: u64 = 1 << 1;
pub const integrity_bram_guards_ok: u64 = 1 << 2;
pub const integrity_m2s_untouched_ok: u64 = 1 << 3;
pub const integrity_cache_ctrl_clean: u64 = 1 << 4;
pub const integrity_all_checksums_ok: u64 = 1 << 5;
pub const integrity_bounds_ok: u64 = 1 << 6;

pub const guard_canary_magic: u64 = 0xA55A_5AA5_C33C_3CC3;
pub const guard_step_mix: u64 = 0x9E37_79B9_7F4A_7C15;

pub const Header = extern struct {
    magic: u64,
    version: u64,
    mode: u64,
    warmup_reps: u64,
    timed_reps: u64,
    record_count: u64,
    suite_start_cycle: u64,
    suite_end_cycle: u64,
    suite_start_time: u64,
    suite_end_time: u64,
    suite_start_instret: u64,
    suite_end_instret: u64,
    integrity_flags: u64,
    records_fnv1a: u64,
    error_code: u64,
    error_detail: u64,
};

pub const RunRecord = extern struct {
    case_id: u32,
    rep_idx: u32,
    cycles: u64,
    instret: u64,
    time_ticks: u64,
    checksum: u64,
    ops: u64,
    bytes: u64,
    aux: u64,
};

pub const InteractiveReply = extern struct {
    magic: u64, // +0x00: interactive_magic
    seq: u64, // +0x08: monotonic reply counter (written LAST)
    cookie: u64, // +0x10: echoed HPS cookie
    event_seq: u32, // +0x18
    mbox_seq: u32, // +0x1C
    len: u64, // +0x20: payload len (or wait target ticks for cal)
    checksum: u64, // +0x28: FNV-1a (or 0 for cal)
    m_timestamp: u64, // +0x30: m2s slot timestamp (CLINT mtime at M-monitor enqueue)
    t_wake: u64, // +0x38: rdtime() immediately at S-mode wakeup
    c_wake: u64, // +0x40: rdcycle() at S-mode wakeup
    i_wake: u64, // +0x48: rdinstret() at S-mode wakeup
    t_done: u64, // +0x50: rdtime() right before SBI_NOTIFY_HPS
    c_done: u64, // +0x58: rdcycle() right before SBI_NOTIFY_HPS
    i_done: u64, // +0x60: rdinstret() right before SBI_NOTIFY_HPS
    aux0: u64, // +0x68: extra (e.g. post-notify cycles or cal d_cycle)
    aux1: u64, // +0x70: extra (e.g. cal d_time)
    aux2: u64, // +0x78: extra (e.g. cal d_instret)
};

comptime {
    if (@sizeOf(Header) != 128) @compileError("Header must be 128 bytes");
    if (@sizeOf(RunRecord) != 64) @compileError("RunRecord must be 64 bytes");
    if (@sizeOf(InteractiveReply) != 128) @compileError("InteractiveReply must be 128 bytes");
}

pub const max_records: usize = (ddr_results_size - @sizeOf(Header)) / @sizeOf(RunRecord);

pub fn fnv1a64(bytes: []const u8) u64 {
    var h: u64 = 0xcbf29ce484222325;
    for (bytes) |b| {
        h ^= b;
        h *%= 0x00000100000001b3;
    }
    return h;
}

pub fn guardWord(index: u64) u64 {
    return guard_canary_magic ^ (index *% guard_step_mix);
}
