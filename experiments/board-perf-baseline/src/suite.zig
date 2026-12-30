//! Unified physical-board benchmark runner shared by S-mode and M-mode payloads.
//!
//! Measurement discipline:
//!   - Zero UART, HPS, or BRAM status writes inside any timed interval.
//!   - Before every repetition, executes `fence rw, rw` (except inside the
//!     explicit dirty-bank FENCE tests where stores occur inside the measured
//!     kernel) so `dirty_bank_mask == 0` before start counters are read.
//!   - Reads `cycle`, `instret`, and `time` immediately before and after each
//!     workload with unsigned wrap-safe subtraction (`-%`).
//!   - Runs `warmup_reps` (5) untimed warm-up repetitions followed by
//!     `timed_reps` (30) timed repetitions per case.
//!   - Verifies that every timed repetition produces an identical deterministic
//!     checksum (and matches explicit invariants for LR/SC, SC-fail, branches,
//!     and memory writes/copies).
//!   - Records every raw repetition into DDR3 (`layout.ddr_results_base`) and
//!     computes a 64-bit FNV-1a integrity digest over the entire record table.

const std = @import("std");
const platform = @import("platform");
const layout = @import("layout.zig");
const kernels = @import("kernels.zig");

// ---------------------------------------------------------------------------
// Case IDs (stable numeric contract with host analysis script)
// ---------------------------------------------------------------------------

pub const CaseId = enum(u32) {
    empty_direct = 0,
    empty_call = 1,

    // Category 1: Integer execution
    int_alu_dep = 10,
    int_alu_indep = 11,
    int_shift_logic = 12,
    branch_taken = 13,
    branch_not_taken = 14,

    // Category 2: Multiply, divide, and Zbb
    mul_low = 20,
    mul_high = 21,
    div_rem_64 = 22,
    div_rem_32 = 23,
    div_by_zero = 24,
    zbb_count_perm = 25,
    zbb_rot_logic_minmax = 26,

    // Category 3: Memory (BRAM vs DDR3, sizes, copy, checksum, stride, scatter)
    mem_bram_read_256B = 30,
    mem_bram_read_1KiB = 31,
    mem_bram_write_256B = 32,
    mem_bram_write_1KiB = 33,
    mem_bram_copy_512B = 34,
    mem_bram_checksum_1KiB = 35,
    mem_bram_stride_64B = 36,

    mem_ddr_read_1KiB = 40,
    mem_ddr_write_1KiB = 41,
    mem_ddr_copy_512B = 42,
    mem_ddr_checksum_1KiB = 43,
    mem_ddr_read_16KiB = 44,
    mem_ddr_read_64KiB = 45,
    mem_ddr_write_16KiB = 46,
    mem_ddr_write_64KiB = 47,
    mem_ddr_copy_16KiB = 48,
    mem_ddr_copy_64KiB = 49,
    mem_ddr_checksum_64KiB = 50,
    mem_ddr_stride_32B = 51,
    mem_ddr_stride_4KiB = 52,
    mem_ddr_scatter_read = 53,

    // Category 4: Atomics and ordering
    fence_noop = 59,
    fence_clean = 60,
    store1_nofence = 61,
    store1_fence = 62,
    store8_nofence = 63,
    store8_fence = 64,
    ddr_lrsc_relaxed = 65,
    ddr_lrsc_aq = 66,
    ddr_lrsc_rl = 67,
    ddr_lrsc_aqrl = 68,
    ddr_sc_fail = 69,
    ddr_amoadd_relaxed = 70,
    ddr_amoadd_aq = 71,
    ddr_amoadd_rl = 72,
    ddr_amoadd_aqrl = 73,
    ddr_amo_mixed = 74,
    bram_lrsc_relaxed = 75,
    bram_amoadd_relaxed = 76,
    bram_amoadd_aqrl = 77,

    // Category 5: System events (core-side)
    clint_timer_wfi = 80,
    sbi_ping_ecall = 82,
    umode_ecall_delegated = 83,
    uart_tx_fifo_8B = 84,
    uart_tx_stream_64B = 85,

    // Category 6: Representative end-to-end payload
    e2e_frame_pipeline = 90,
};

// ---------------------------------------------------------------------------
// Counter access (legal identically in both S-mode and M-mode)
// ---------------------------------------------------------------------------

pub const Counters = struct {
    cycle: u64,
    instret: u64,
    time: u64,
};

pub inline fn readCycle() u64 {
    return asm volatile ("csrr %[o], cycle" : [o] "=r" (-> u64));
}

pub inline fn readInstret() u64 {
    return asm volatile ("csrr %[o], instret" : [o] "=r" (-> u64));
}

pub inline fn readTime() u64 {
    return asm volatile ("csrr %[o], time" : [o] "=r" (-> u64));
}

pub inline fn readCounters() Counters {
    var c: u64 = undefined;
    var i: u64 = undefined;
    var t: u64 = undefined;
    asm volatile (
        \\.option push
        \\.option norvc
        \\.balign 4
        \\csrr %[c], cycle
        \\csrr %[i], instret
        \\csrr %[t], time
        \\.option pop
        : [c] "=&r" (c),
          [i] "=&r" (i),
          [t] "=&r" (t),
        :
        : .{ .memory = true }
    );
    return .{ .cycle = c, .instret = i, .time = t };
}

pub inline fn fullFence() void {
    asm volatile ("fence rw, rw" ::: .{ .memory = true });
}

// ---------------------------------------------------------------------------
// Mode-specific system event callbacks
// ---------------------------------------------------------------------------

pub const TimerWakeResult = struct {
    cycles: u64,
    instret: u64,
    time_ticks: u64,
    wake_latency_ticks: u64, // t_trap_entry -% deadline
    checksum: u64,
};

pub const ModeHooks = struct {
    mode: u64,
    full_suite: bool,
    runTimerWfi: *const fn (delay_ticks: u64) TimerWakeResult,
    runSbiPing: ?*const fn (seed: u64, iters: u64) u64,
    runUmodeEcall: ?*const fn (seed: u64, iters: u64) u64,
    notifyHps: *const fn () void,
};

// ---------------------------------------------------------------------------
// Guard bands & integrity validation
// ---------------------------------------------------------------------------

extern const _payload_base: u8;
extern const _bench_image_end: u8;
extern var _stack_guard_bottom: u64;
extern const _stack_guard_top: u64;

fn writeGuardBand(base: u64, word_count: usize, tag: u64) void {
    const ptr: [*]volatile u64 = @ptrFromInt(base);
    var i: usize = 0;
    while (i < word_count) : (i += 1) {
        ptr[i] = layout.guardWord(tag +% @as(u64, @intCast(i)));
    }
}

fn checkGuardBand(base: u64, word_count: usize, tag: u64) bool {
    const ptr: [*]const volatile u64 = @ptrFromInt(base);
    var i: usize = 0;
    while (i < word_count) : (i += 1) {
        if (ptr[i] != layout.guardWord(tag +% @as(u64, @intCast(i)))) return false;
    }
    return true;
}

pub fn initGuards() void {
    // 64 B stack guard (8 x u64)
    const sg_base: u64 = @intFromPtr(&_stack_guard_bottom);
    writeGuardBand(sg_base, 8, 0x1000);
    // BRAM guard bands A (16 u64), B (32 u64), C (8 u64), D (32 u64)
    writeGuardBand(layout.bram_guard_a, 16, 0x2000);
    writeGuardBand(layout.bram_guard_b, 32, 0x3000);
    writeGuardBand(layout.bram_guard_c, 8, 0x4000);
    writeGuardBand(layout.bram_guard_d, 32, 0x5000);
}

pub fn checkStackGuard() bool {
    return checkGuardBand(@intFromPtr(&_stack_guard_bottom), 8, 0x1000);
}

pub fn checkBramGuards() bool {
    return checkGuardBand(layout.bram_guard_a, 16, 0x2000) and
        checkGuardBand(layout.bram_guard_b, 32, 0x3000) and
        checkGuardBand(layout.bram_guard_c, 8, 0x4000) and
        checkGuardBand(layout.bram_guard_d, 32, 0x5000);
}

fn checkBounds() bool {
    const img_start: u64 = @intFromPtr(&_payload_base);
    const img_end: u64 = @intFromPtr(&_bench_image_end);
    const sg_start: u64 = @intFromPtr(&_stack_guard_bottom);
    const sg_end: u64 = @intFromPtr(&_stack_guard_top);
    if (img_start != platform.payload_base) return false;
    if (img_end > layout.ddr_image_limit) return false;
    if (layout.ddr_e2e_base + layout.ddr_e2e_size > sg_start) return false;
    if (sg_end > platform.ddr_core_end) return false;
    return true;
}

fn cacheCtrlClean() bool {
    const st = @as(*const volatile u64, @ptrFromInt(platform.cache_ctrl.base + platform.cache_ctrl.status)).*;
    const err_mask = platform.cache_ctrl.status_err_overlap_mask |
        platform.cache_ctrl.status_err_timeout_mask |
        platform.cache_ctrl.status_err_protocol_mask |
        platform.cache_ctrl.status_err_unmapped_mask;
    return (st & err_mask) == 0;
}

// ---------------------------------------------------------------------------
// Data buffer deterministic initializers
// ---------------------------------------------------------------------------

fn initSequentialBuffer(base: u64, byte_len: usize, seed: u64) void {
    const ptr: [*]volatile u64 = @ptrFromInt(base);
    const words = byte_len / 8;
    var s: u64 = seed;
    var i: usize = 0;
    while (i < words) : (i += 1) {
        s = s *% 6364136223846793005 +% 1442695040888963407;
        ptr[i] = s;
    }
}

/// Build a deterministic 256-node pointer-chasing cycle across 1 MiB of DDR3
/// (stride across 256 distinct 4 KiB pages / SDRAM rows & banks via prime step)
/// so every load in `benchMemScatterChase` hits a different 4 KiB page + bank.
const scatter_nodes: usize = 256;
const scatter_page_stride: u64 = 4096;

fn initScatterTable(base: u64) void {
    // Visit permutation: next_idx = (idx * 73 + 41) & 255 -> full-period LCG mod 256!
    // (Since 73 == 1 mod 4 and 41 is odd, Hull-Dobell guarantees period == 256!)
    // Add small pseudo-random 64-byte line offset inside each 4 KiB page so
    // column addresses vary across rows too.
    var i: usize = 0;
    while (i < scatter_nodes) : (i += 1) {
        const cur_off: u64 = (@as(u64, @intCast(i)) * scatter_page_stride) + ((@as(u64, @intCast((i * 19) & 63))) * 64);
        const nxt_i: usize = (i * 73 + 41) & (scatter_nodes - 1);
        const nxt_off: u64 = (@as(u64, @intCast(nxt_i)) * scatter_page_stride) + ((@as(u64, @intCast((nxt_i * 19) & 63))) * 64);
        @as(*volatile u64, @ptrFromInt(base + cur_off)).* = nxt_off;
    }
}

// ---------------------------------------------------------------------------
// Telemetry writer
// ---------------------------------------------------------------------------

const Recorder = struct {
    hdr: *volatile layout.Header,
    records: [*]volatile layout.RunRecord,
    count: usize = 0,
    all_checksums_ok: bool = true,
    error_code: u64 = 0,
    error_detail: u64 = 0,

    fn init(mode: u64) Recorder {
        const hdr: *volatile layout.Header = @ptrFromInt(layout.ddr_results_base);
        const records: [*]volatile layout.RunRecord = @ptrFromInt(layout.ddr_results_base + @sizeOf(layout.Header));
        // Clear magic first so HPS never reads stale telemetry.
        hdr.magic = 0;
        hdr.version = layout.header_version;
        hdr.mode = mode;
        hdr.warmup_reps = layout.default_warmup_reps;
        hdr.timed_reps = layout.default_timed_reps;
        hdr.record_count = 0;
        hdr.error_code = 0;
        hdr.error_detail = 0;
        return .{ .hdr = hdr, .records = records };
    }

    fn record(
        self: *Recorder,
        case_id: CaseId,
        rep_idx: u32,
        cycles: u64,
        instret: u64,
        time_ticks: u64,
        checksum: u64,
        ops: u64,
        bytes: u64,
        aux: u64,
    ) void {
        if (self.count >= layout.max_records) {
            self.setError(100, @intFromEnum(case_id));
            return;
        }
        const slot = &self.records[self.count];
        slot.case_id = @intFromEnum(case_id);
        slot.rep_idx = rep_idx;
        slot.cycles = cycles;
        slot.instret = instret;
        slot.time_ticks = time_ticks;
        slot.checksum = checksum;
        slot.ops = ops;
        slot.bytes = bytes;
        slot.aux = aux;
        self.count += 1;
    }

    fn setError(self: *Recorder, code: u64, detail: u64) void {
        if (self.error_code == 0) {
            self.error_code = code;
            self.error_detail = detail;
        }
        self.all_checksums_ok = false;
    }
};

// Runtime volatile seed container so LLVM can never constant-fold arguments.
var rt_seed: u64 = layout.fixed_seed;
var rt_zero: u64 = 0;

inline fn loadSeed() u64 {
    return @as(*const volatile u64, @ptrCast(&rt_seed)).*;
}

inline fn loadZero() u64 {
    return @as(*const volatile u64, @ptrCast(&rt_zero)).*;
}

// Generic repetition driver for 2-arg naked kernels (`fn(a0, a1) u64`).
noinline fn runCase2(
    rec: *Recorder,
    case_id: CaseId,
    func: *const fn (u64, u64) callconv(.c) u64,
    a0: u64,
    a1: u64,
    ops: u64,
    bytes: u64,
    reset_addr: ?u64,
    expected_exact: ?u64,
) void {
    const total = layout.default_warmup_reps + layout.default_timed_reps;
    var first_csum: u64 = 0;
    var r: u32 = 0;
    while (r < total) : (r += 1) {
        if (reset_addr) |addr| {
            @as(*volatile u64, @ptrFromInt(addr)).* = 0;
        }
        fullFence();
        const t0 = readCounters();
        const csum = func(a0, a1);
        const t1 = readCounters();

        if (expected_exact) |exp| {
            if (csum != exp) rec.setError(200 + @intFromEnum(case_id), csum);
        }
        if (r == 0) {
            first_csum = csum;
        } else if (csum != first_csum) {
            rec.setError(300 + @intFromEnum(case_id), csum);
        }
        if (r >= layout.default_warmup_reps) {
            rec.record(
                case_id,
                r - layout.default_warmup_reps,
                t1.cycle -% t0.cycle,
                t1.instret -% t0.instret,
                t1.time -% t0.time,
                csum,
                ops,
                bytes,
                0,
            );
        }
    }
}

// Generic repetition driver for 3-arg naked kernels (`fn(a0, a1, a2) u64`).
noinline fn runCase3(
    rec: *Recorder,
    case_id: CaseId,
    func: *const fn (u64, u64, u64) callconv(.c) u64,
    a0: u64,
    a1: u64,
    a2: u64,
    ops: u64,
    bytes: u64,
) void {
    const total = layout.default_warmup_reps + layout.default_timed_reps;
    var first_csum: u64 = 0;
    var r: u32 = 0;
    while (r < total) : (r += 1) {
        fullFence();
        const t0 = readCounters();
        const csum = func(a0, a1, a2);
        const t1 = readCounters();

        if (r == 0) {
            first_csum = csum;
        } else if (csum != first_csum) {
            rec.setError(300 + @intFromEnum(case_id), csum);
        }
        if (r >= layout.default_warmup_reps) {
            rec.record(
                case_id,
                r - layout.default_warmup_reps,
                t1.cycle -% t0.cycle,
                t1.instret -% t0.instret,
                t1.time -% t0.time,
                csum,
                ops,
                bytes,
                0,
            );
        }
    }
}

noinline fn runEmptyDirect(rec: *Recorder) void {
    const total = layout.default_warmup_reps + layout.default_timed_reps;
    var r: u32 = 0;
    while (r < total) : (r += 1) {
        fullFence();
        const t0 = readCounters();
        const t1 = readCounters();
        if (r >= layout.default_warmup_reps) {
            rec.record(
                .empty_direct,
                r - layout.default_warmup_reps,
                t1.cycle -% t0.cycle,
                t1.instret -% t0.instret,
                t1.time -% t0.time,
                0,
                0,
                0,
                0,
            );
        }
    }
}

noinline fn runEmptyCall(rec: *Recorder) void {
    const seed = loadSeed();
    runCase2(rec, .empty_call, &kernels.benchEmptyCall, seed, 0, 0, 0, null, seed);
}

noinline fn runFenceClean(rec: *Recorder) void {
    runCase2(rec, .fence_noop, &kernels.benchFenceNoOp, 64, 0, 64, 0, null, 64);
    runCase2(rec, .fence_clean, &kernels.benchFenceClean, 64, 0, 64, 0, null, 64);
}

noinline fn runUartCase(
    rec: *Recorder,
    case_id: CaseId,
    func: *const fn (u64, u64) callconv(.c) u64,
    seed: u64,
    ops: u64,
    bytes: u64,
) void {
    const total = layout.default_warmup_reps + layout.default_timed_reps;
    var first_csum: u64 = 0;
    var r: u32 = 0;
    while (r < total) : (r += 1) {
        kernels.uartWaitIdle();
        fullFence();
        const t0 = readCounters();
        const csum = func(seed, 0);
        const t1 = readCounters();
        kernels.uartWaitIdle();
        if (r == 0) {
            first_csum = csum;
        } else if (csum != first_csum) {
            rec.setError(300 + @intFromEnum(case_id), csum);
        }
        if (r >= layout.default_warmup_reps) {
            rec.record(
                case_id,
                r - layout.default_warmup_reps,
                t1.cycle -% t0.cycle,
                t1.instret -% t0.instret,
                t1.time -% t0.time,
                csum,
                ops,
                bytes,
                0,
            );
        }
    }
}

noinline fn runUartCases(rec: *Recorder, full_suite: bool) void {
    const seed = loadSeed();
    if (full_suite) {
        runUartCase(rec, .uart_tx_fifo_8B, &kernels.benchUartFifoBurst8, seed, 8, 8);
    }
    runUartCase(rec, .uart_tx_stream_64B, &kernels.benchUartStream64, seed, 64, 64);
}

noinline fn runE2eCase(rec: *Recorder) void {
    const seed = loadSeed();
    kernels.initE2eScratch(layout.ddr_e2e_base, seed);
    runCase2(
        rec,
        .e2e_frame_pipeline,
        &kernels.benchE2eFramePipeline,
        layout.ddr_e2e_base,
        seed,
        kernels.e2e_frame_count,
        kernels.e2e_total_bytes * 2,
        null,
        null,
    );
}

noinline fn runTimerCase(rec: *Recorder, hooks: ModeHooks) void {
    const delay_ticks: u64 = 5000; // 100 us at 50 MHz (guarantees core enters WFI before firing)
    const total = layout.default_warmup_reps + layout.default_timed_reps;
    var r: u32 = 0;
    while (r < total) : (r += 1) {
        fullFence();
        const res = hooks.runTimerWfi(delay_ticks);
        if (res.checksum != 1) {
            rec.setError(380, res.checksum);
        }
        if (r >= layout.default_warmup_reps) {
            rec.record(
                .clint_timer_wfi,
                r - layout.default_warmup_reps,
                res.cycles,
                res.instret,
                res.time_ticks,
                res.checksum,
                1,
                0,
                res.wake_latency_ticks,
            );
        }
    }
}

noinline fn runHookBench(
    rec: *Recorder,
    case_id: CaseId,
    func: *const fn (u64, u64) u64,
    iters: u64,
) void {
    const seed = loadSeed();
    const total = layout.default_warmup_reps + layout.default_timed_reps;
    var first_csum: u64 = 0;
    var r: u32 = 0;
    while (r < total) : (r += 1) {
        fullFence();
        const t0 = readCounters();
        const csum = func(seed, iters);
        const t1 = readCounters();
        if (r == 0) {
            first_csum = csum;
        } else if (csum != first_csum) {
            rec.setError(300 + @intFromEnum(case_id), csum);
        }
        if (r >= layout.default_warmup_reps) {
            rec.record(
                case_id,
                r - layout.default_warmup_reps,
                t1.cycle -% t0.cycle,
                t1.instret -% t0.instret,
                t1.time -% t0.time,
                csum,
                iters,
                0,
                0,
            );
        }
    }
}

// ---------------------------------------------------------------------------
// Public suite entrypoint
// ---------------------------------------------------------------------------

pub fn runAll(hooks: ModeHooks) bool {
    var rec = Recorder.init(hooks.mode);

    // Check handoff magic (read-only) and snapshot m2s_events header magic (if S-mode).
    const ho_magic = @as(*const volatile u64, @ptrFromInt(platform.handoff.base)).*;
    const m2s_magic_before = @as(*const volatile u64, @ptrFromInt(platform.m2s_events.base)).*;
    const bounds_ok = checkBounds();
    initGuards();

    // Pre-populate deterministic source buffers outside all timed loops.
    const seed = loadSeed();
    initSequentialBuffer(layout.bram_buf_a, layout.bram_buf_a_size, seed ^ 0xB001);
    initSequentialBuffer(layout.ddr_buf_a, 65536, seed ^ 0xD001);
    initSequentialBuffer(layout.ddr_buf_b, 65536, seed ^ 0xD002);
    // Stride 4 KiB accesses 256 words across 1 MiB (0..1 MiB) of ddr_buf_a:
    {
        var idx: usize = 0;
        while (idx < 256) : (idx += 1) {
            @as(*volatile u64, @ptrFromInt(layout.ddr_buf_a + @as(u64, @intCast(idx)) * 4096)).* =
                seed ^ (@as(u64, @intCast(idx)) *% 0x9E37_79B9_7F4A_7C15);
        }
    }
    // Scatter pointer-chase table in upper 1 MiB of ddr_buf_a (`ddr_buf_a + 1 MiB`):
    const scatter_base: u64 = layout.ddr_buf_a + 0x0010_0000;
    initScatterTable(scatter_base);

    // Suite-level counter snapshot.
    fullFence();
    const s0 = readCounters();
    rec.hdr.suite_start_cycle = s0.cycle;
    rec.hdr.suite_start_time = s0.time;
    rec.hdr.suite_start_instret = s0.instret;

    // --- Category 0: Empty measurement envelopes ---
    runEmptyDirect(&rec);
    runEmptyCall(&rec);

    // --- Category 1: Integer execution ---
    runCase2(&rec, .int_alu_dep, &kernels.benchIntAluDep, seed, 128, 1024, 0, null, null);
    runCase2(&rec, .int_alu_indep, &kernels.benchIntAluIndep, seed, 128, 1024, 0, null, null);
    if (hooks.full_suite) {
        runCase2(&rec, .int_shift_logic, &kernels.benchIntShiftLogic, seed, 128, 1280, 0, null, null);
    }
    runCase2(&rec, .branch_taken, &kernels.benchBranchTaken, seed, 256, 1024, 0, null, seed +% 256);
    runCase2(&rec, .branch_not_taken, &kernels.benchBranchNotTaken, seed, 256, 1024, 0, null, seed +% 256);

    // --- Category 2: Multiply, divide, and Zbb ---
    runCase2(&rec, .mul_low, &kernels.benchMulLow, seed, 64, 512, 0, null, null);
    if (hooks.full_suite) {
        runCase2(&rec, .mul_high, &kernels.benchMulHigh, seed, 64, 512, 0, null, null);
    }
    runCase2(&rec, .div_rem_64, &kernels.benchDivRem64, seed, 64, 256, 0, null, null);
    if (hooks.full_suite) {
        runCase2(&rec, .div_rem_32, &kernels.benchDivRem32, seed, 64, 256, 0, null, null);
        runCase3(&rec, .div_by_zero, &kernels.benchDivByZero, seed, 64, loadZero(), 256, 0);
    }
    runCase2(&rec, .zbb_count_perm, &kernels.benchZbbCountPerm, seed, 128, 1024, 0, null, null);
    if (hooks.full_suite) {
        runCase2(&rec, .zbb_rot_logic_minmax, &kernels.benchZbbRotLogicMinMax, seed, 100, 1000, 0, null, null);
    }

    // --- Category 3: Memory (BRAM vs DDR3) ---
    if (hooks.full_suite) {
        runCase2(&rec, .mem_bram_read_256B, &kernels.benchMemReadSeq, layout.bram_buf_a, 256, 32, 256, null, null);
    }
    runCase2(&rec, .mem_bram_read_1KiB, &kernels.benchMemReadSeq, layout.bram_buf_a, 1024, 128, 1024, null, null);
    if (hooks.full_suite) {
        runCase3(&rec, .mem_bram_write_256B, &kernels.benchMemWriteSeq, layout.bram_buf_a, 256, seed, 32, 256);
    }
    runCase3(&rec, .mem_bram_write_1KiB, &kernels.benchMemWriteSeq, layout.bram_buf_a, 1024, seed, 128, 1024);
    if (hooks.full_suite) {
        // Re-seed BRAM source cleanly before copy/checksum/stride.
        initSequentialBuffer(layout.bram_buf_a, layout.bram_buf_a_size, seed ^ 0xB002);
        runCase3(&rec, .mem_bram_copy_512B, &kernels.benchMemCopySeq, layout.bram_copy_dst, layout.bram_copy_src, 512, 128, 1024);
        runCase2(&rec, .mem_bram_checksum_1KiB, &kernels.benchMemChecksum64, layout.bram_buf_a, 1024, 128, 1024, null, null);
        runCase3(&rec, .mem_bram_stride_64B, &kernels.benchMemReadStride, layout.bram_buf_a, 64, 16, 16, 128);
    }

    // DDR3 memory workloads
    runCase2(&rec, .mem_ddr_read_1KiB, &kernels.benchMemReadSeq, layout.ddr_buf_a, 1024, 128, 1024, null, null);
    runCase3(&rec, .mem_ddr_write_1KiB, &kernels.benchMemWriteSeq, layout.ddr_buf_b, 1024, seed, 128, 1024);
    if (hooks.full_suite) {
        runCase3(&rec, .mem_ddr_copy_512B, &kernels.benchMemCopySeq, layout.ddr_buf_b, layout.ddr_buf_a, 512, 128, 1024);
        runCase2(&rec, .mem_ddr_checksum_1KiB, &kernels.benchMemChecksum64, layout.ddr_buf_a, 1024, 128, 1024, null, null);
        runCase2(&rec, .mem_ddr_read_16KiB, &kernels.benchMemReadSeq, layout.ddr_buf_a, 16384, 2048, 16384, null, null);
    }
    runCase2(&rec, .mem_ddr_read_64KiB, &kernels.benchMemReadSeq, layout.ddr_buf_a, 65536, 8192, 65536, null, null);
    if (hooks.full_suite) {
        runCase3(&rec, .mem_ddr_write_16KiB, &kernels.benchMemWriteSeq, layout.ddr_buf_b, 16384, seed, 2048, 16384);
        runCase3(&rec, .mem_ddr_write_64KiB, &kernels.benchMemWriteSeq, layout.ddr_buf_b, 65536, seed, 8192, 65536);
        runCase3(&rec, .mem_ddr_copy_16KiB, &kernels.benchMemCopySeq, layout.ddr_buf_b, layout.ddr_buf_a, 16384, 4096, 32768);
    }
    runCase3(&rec, .mem_ddr_copy_64KiB, &kernels.benchMemCopySeq, layout.ddr_buf_b, layout.ddr_buf_a, 65536, 16384, 131072);
    if (hooks.full_suite) {
        runCase2(&rec, .mem_ddr_checksum_64KiB, &kernels.benchMemChecksum64, layout.ddr_buf_a, 65536, 8192, 65536, null, null);
        runCase3(&rec, .mem_ddr_stride_32B, &kernels.benchMemReadStride, layout.ddr_buf_a, 32, 256, 256, 2048);
    }
    runCase3(&rec, .mem_ddr_stride_4KiB, &kernels.benchMemReadStride, layout.ddr_buf_a, 4096, 256, 256, 2048);
    if (hooks.full_suite) {
        runCase3(&rec, .mem_ddr_scatter_read, &kernels.benchMemScatterChase, scatter_base, 0, 256, 256, 2048);
    }

    // --- Category 4: Atomics and Ordering (single-hart, HPS idle) ---
    runFenceClean(&rec);
    runCase2(&rec, .store1_nofence, &kernels.benchStore1NoFence, layout.ddr_atomic_base, 64, 64, 512, null, 65);
    runCase2(&rec, .store1_fence, &kernels.benchStore1Fence, layout.ddr_atomic_base, 64, 64, 512, null, 65);
    if (hooks.full_suite) {
        runCase2(&rec, .store8_nofence, &kernels.benchStore8BanksNoFence, layout.ddr_atomic_base, 16, 128, 1024, null, 17);
        runCase2(&rec, .store8_fence, &kernels.benchStore8BanksFence, layout.ddr_atomic_base, 16, 128, 1024, null, 17);
    }
    runCase2(&rec, .ddr_lrsc_relaxed, &kernels.benchLrScRelaxed, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, 64);
    if (hooks.full_suite) {
        runCase2(&rec, .ddr_lrsc_aq, &kernels.benchLrScAq, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, 64);
        runCase2(&rec, .ddr_lrsc_rl, &kernels.benchLrScRl, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, 64);
        runCase2(&rec, .ddr_lrsc_aqrl, &kernels.benchLrScAqRl, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, 64);
        runCase2(&rec, .ddr_sc_fail, &kernels.benchScFail, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, 64);
    }
    runCase2(&rec, .ddr_amoadd_relaxed, &kernels.benchAmoAddRelaxed, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, null);
    if (hooks.full_suite) {
        runCase2(&rec, .ddr_amoadd_aq, &kernels.benchAmoAddAq, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, null);
        runCase2(&rec, .ddr_amoadd_rl, &kernels.benchAmoAddRl, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, null);
    }
    runCase2(&rec, .ddr_amoadd_aqrl, &kernels.benchAmoAddAqRl, layout.ddr_atomic_base, 64, 64, 0, layout.ddr_atomic_base, null);
    if (hooks.full_suite) {
        runCase2(&rec, .ddr_amo_mixed, &kernels.benchAmoMixed, layout.ddr_atomic_base, 32, 128, 0, layout.ddr_atomic_base, null);
        runCase2(&rec, .bram_lrsc_relaxed, &kernels.benchLrScRelaxed, layout.bram_atomic_base, 64, 64, 0, layout.bram_atomic_base, 64);
        runCase2(&rec, .bram_amoadd_relaxed, &kernels.benchAmoAddRelaxed, layout.bram_atomic_base, 64, 64, 0, layout.bram_atomic_base, null);
        runCase2(&rec, .bram_amoadd_aqrl, &kernels.benchAmoAddAqRl, layout.bram_atomic_base, 64, 64, 0, layout.bram_atomic_base, null);
    }

    // --- Category 5: System Events (CLINT timer + WFI, SBI/U-mode ecall, UART TX) ---
    runTimerCase(&rec, hooks);
    if (hooks.runSbiPing) |fn_sbi| {
        runHookBench(&rec, .sbi_ping_ecall, fn_sbi, 64);
    }
    if (hooks.runUmodeEcall) |fn_umode| {
        runHookBench(&rec, .umode_ecall_delegated, fn_umode, 32);
    }
    runUartCases(&rec, hooks.full_suite);

    // --- Category 6: Representative End-to-End Payload ---
    runE2eCase(&rec);

    // Final suite counter snapshot.
    fullFence();
    const s1 = readCounters();
    rec.hdr.suite_end_cycle = s1.cycle;
    rec.hdr.suite_end_time = s1.time;
    rec.hdr.suite_end_instret = s1.instret;
    rec.hdr.record_count = @intCast(rec.count);

    // Verify all integrity invariants.
    var flags: u64 = 0;
    if (ho_magic == platform.handoff.magic and
        @as(*const volatile u64, @ptrFromInt(platform.handoff.base)).* == platform.handoff.magic)
    {
        flags |= layout.integrity_handoff_ok;
    }
    if (checkStackGuard()) flags |= layout.integrity_stack_guard_ok;
    if (checkBramGuards()) flags |= layout.integrity_bram_guards_ok;
    const m2s_magic_after = @as(*const volatile u64, @ptrFromInt(platform.m2s_events.base)).*;
    if (m2s_magic_after == m2s_magic_before) flags |= layout.integrity_m2s_untouched_ok;
    if (cacheCtrlClean()) flags |= layout.integrity_cache_ctrl_clean;
    if (rec.all_checksums_ok) flags |= layout.integrity_all_checksums_ok;
    if (bounds_ok) flags |= layout.integrity_bounds_ok;

    // Compute FNV-1a digest over all written RunRecord bytes so HPS verifies readback.
    const rec_bytes_len: usize = rec.count * @sizeOf(layout.RunRecord);
    const rec_bytes_ptr: [*]const u8 = @ptrFromInt(layout.ddr_results_base + @sizeOf(layout.Header));
    const digest = layout.fnv1a64(rec_bytes_ptr[0..rec_bytes_len]);

    rec.hdr.integrity_flags = flags;
    rec.hdr.records_fnv1a = digest;
    rec.hdr.error_code = rec.error_code;
    rec.hdr.error_detail = rec.error_detail;
    fullFence();

    const expected_all_flags = layout.integrity_handoff_ok |
        layout.integrity_stack_guard_ok |
        layout.integrity_bram_guards_ok |
        layout.integrity_m2s_untouched_ok |
        layout.integrity_cache_ctrl_clean |
        layout.integrity_all_checksums_ok |
        layout.integrity_bounds_ok;

    const ok = (flags == expected_all_flags) and (rec.error_code == 0);
    rec.hdr.magic = if (ok) layout.header_magic else layout.fail_magic;
    fullFence();

    // Publish normal BRAM RESULT evidence (auto-drains DDR before BRAM write).
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x10)).* = hooks.mode;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x18)).* = flags;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x20)).* = digest;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x28)).* = rec.error_code;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x30)).* = rec.error_detail;
    @as(*volatile u64, @ptrFromInt(platform.result.base + 0x38)).* = layout.ddr_results_base;
    @as(*volatile u64, @ptrFromInt(platform.result.base + platform.result.counter_offset)).* = @intCast(rec.count);
    @as(*volatile u64, @ptrFromInt(platform.result.base + platform.result.magic_offset)).* =
        if (ok) platform.result.magic else layout.fail_magic;

    hooks.notifyHps();
    return ok;
}
