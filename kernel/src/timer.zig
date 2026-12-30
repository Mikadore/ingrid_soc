//! Tickless CLINT deadline timer queue (Milestone 5).
//!
//! Fixed-capacity slot table (zero heap allocation, host-testable) supporting
//! one-shot timers, periodic timers, and generation-checked cancellation.
//! Hardware `MTIMECMP` is always programmed to the earliest active deadline
//! (or disarmed to `maxInt(u64)` when no timers are armed).
//!
//! Intended ISR hygiene:
//!   - `onTimer` ISR only sets a pending flag and disarms `MTIMECMP` so `MTI`
//!     drops cleanly before `mret`.
//!   - The main kernel loop calls `fireDue(clint.readMtime())` in normal
//!     context and reprograms `MTIMECMP` via `syncHardware`.

const std = @import("std");
const clint = @import("clint.zig");

pub const default_capacity: usize = 16;

pub const Callback = *const fn (now: u64, ctx: usize) void;

pub const Handle = struct {
    slot: u8,
    gen: u16,
};

pub const TimerError = error{
    QueueFull,
    ZeroPeriod,
};

pub fn msToTicks(ms: u64, tick_hz: u64) u64 {
    return (ms * tick_hz) / 1000;
}

pub fn usToTicks(us: u64, tick_hz: u64) u64 {
    return (us * tick_hz) / 1_000_000;
}

pub fn TimerQueue(comptime capacity: usize) type {
    comptime {
        if (capacity == 0 or capacity > 255) {
            @compileError("TimerQueue capacity must be in 1..255");
        }
    }

    // All fields default to zero/null so a static `TimerQueue` lives in
    // `NOLOAD` `.bss` instead of `.data` (narrowing blast radius against an
    // accidental identical-image BRAM restage; `allocSlot` bumps `gen` before
    // returning, so issued handles still never carry `gen == 0`).
    const Slot = struct {
        active: bool = false,
        gen: u16 = 0,
        deadline: u64 = 0,
        period: u64 = 0, // 0 => one-shot, >0 => periodic
        cb: ?Callback = null,
        ctx: usize = 0,

        fn bumpGen(self: *@This()) void {
            self.gen +%= 1;
            if (self.gen == 0) self.gen = 1;
        }
    };

    return struct {
        const Self = @This();

        slots: [capacity]Slot = @splat(.{}),

        pub fn init() Self {
            return .{};
        }

        pub fn activeCount(self: *const Self) usize {
            var count: usize = 0;
            for (&self.slots) |*s| {
                if (s.active) count += 1;
            }
            return count;
        }

        fn allocSlot(
            self: *Self,
            deadline: u64,
            period: u64,
            cb: Callback,
            ctx: usize,
        ) TimerError!Handle {
            for (&self.slots, 0..) |*s, idx| {
                if (!s.active) {
                    s.bumpGen();
                    s.active = true;
                    s.deadline = deadline;
                    s.period = period;
                    s.cb = cb;
                    s.ctx = ctx;
                    return .{ .slot = @intCast(idx), .gen = s.gen };
                }
            }
            return error.QueueFull;
        }

        pub fn scheduleOnce(
            self: *Self,
            deadline_ticks: u64,
            cb: Callback,
            ctx: usize,
        ) TimerError!Handle {
            return self.allocSlot(deadline_ticks, 0, cb, ctx);
        }

        pub fn scheduleAfter(
            self: *Self,
            now_ticks: u64,
            delay_ticks: u64,
            cb: Callback,
            ctx: usize,
        ) TimerError!Handle {
            return self.allocSlot(now_ticks +| delay_ticks, 0, cb, ctx);
        }

        pub fn schedulePeriodic(
            self: *Self,
            now_ticks: u64,
            period_ticks: u64,
            cb: Callback,
            ctx: usize,
        ) TimerError!Handle {
            if (period_ticks == 0) return error.ZeroPeriod;
            return self.allocSlot(now_ticks +| period_ticks, period_ticks, cb, ctx);
        }

        pub fn cancel(self: *Self, handle: Handle) bool {
            if (handle.slot >= capacity) return false;
            const s = &self.slots[handle.slot];
            if (!s.active or s.gen != handle.gen) return false;
            s.active = false;
            s.cb = null;
            s.bumpGen();
            return true;
        }

        /// Return the earliest armed deadline across all slots, or `null` when
        /// the queue is empty.
        pub fn nextDeadline(self: *const Self) ?u64 {
            var earliest: ?u64 = null;
            for (&self.slots) |*s| {
                if (!s.active) continue;
                if (earliest == null or s.deadline < earliest.?) {
                    earliest = s.deadline;
                }
            }
            return earliest;
        }

        /// Fire all timers with `deadline <= now_ticks` in earliest-deadline
        /// order (bounded to `capacity` firings per call so a zero-delay
        /// rescheduling callback cannot starve the main loop).
        pub fn fireDue(self: *Self, now_ticks: u64) u32 {
            var fired: u32 = 0;
            while (fired < capacity) {
                var best_idx: ?usize = null;
                var best_deadline: u64 = 0;
                for (&self.slots, 0..) |*s, idx| {
                    if (!s.active or s.deadline > now_ticks) continue;
                    if (best_idx == null or s.deadline < best_deadline) {
                        best_idx = idx;
                        best_deadline = s.deadline;
                    }
                }
                const idx = best_idx orelse break;
                const s = &self.slots[idx];
                const cb = s.cb.?;
                const ctx = s.ctx;
                if (s.period == 0) {
                    s.active = false;
                    s.cb = null;
                    s.bumpGen();
                } else {
                    var next = s.deadline +| s.period;
                    if (next <= now_ticks) {
                        next = now_ticks +| s.period;
                    }
                    s.deadline = next;
                }
                cb(now_ticks, ctx);
                fired += 1;
            }
            return fired;
        }
    };
}

pub const DefaultQueue = TimerQueue(default_capacity);

/// Program CLINT `MTIMECMP` to the earliest armed deadline, or disarm it when
/// the queue has no active timers.
pub fn syncHardware(queue: *const DefaultQueue) void {
    clint.writeMtimecmp(queue.nextDeadline() orelse std.math.maxInt(u64));
}

// ---------------------------------------------------------------------------
// Host unit tests (`ninja -f build/build.ninja test-kernel-host`)
// ---------------------------------------------------------------------------

const TestLog = struct {
    order: [8]usize = @splat(0),
    count: usize = 0,
    last_now: u64 = 0,

    fn record(self: *TestLog, now: u64, tag: usize) void {
        if (self.count < self.order.len) {
            self.order[self.count] = tag;
            self.count += 1;
        }
        self.last_now = now;
    }
};

var test_log: TestLog = .{};

fn testRecordCb(now: u64, ctx: usize) void {
    test_log.record(now, ctx);
}

test "msToTicks and usToTicks scale accurately at 50 MHz" {
    try std.testing.expectEqual(@as(u64, 50_000), msToTicks(1, 50_000_000));
    try std.testing.expectEqual(@as(u64, 10_000), usToTicks(200, 50_000_000));
}

test "TimerQueue fires due timers in earliest-deadline order and disarms when empty" {
    test_log = .{};
    var q = TimerQueue(4).init();
    try std.testing.expectEqual(@as(?u64, null), q.nextDeadline());

    _ = try q.scheduleOnce(300, &testRecordCb, 3);
    _ = try q.scheduleOnce(100, &testRecordCb, 1);
    _ = try q.scheduleOnce(200, &testRecordCb, 2);

    try std.testing.expectEqual(@as(?u64, 100), q.nextDeadline());
    try std.testing.expectEqual(@as(u32, 0), q.fireDue(99));
    try std.testing.expectEqual(@as(u32, 2), q.fireDue(250));
    try std.testing.expectEqual(@as(usize, 2), test_log.count);
    try std.testing.expectEqual(@as(usize, 1), test_log.order[0]);
    try std.testing.expectEqual(@as(usize, 2), test_log.order[1]);
    try std.testing.expectEqual(@as(?u64, 300), q.nextDeadline());

    try std.testing.expectEqual(@as(u32, 1), q.fireDue(300));
    try std.testing.expectEqual(@as(usize, 3), test_log.order[2]);
    try std.testing.expectEqual(@as(?u64, null), q.nextDeadline());
    try std.testing.expectEqual(@as(usize, 0), q.activeCount());
}

test "TimerQueue periodic timers reschedule cleanly and catch up without storming" {
    test_log = .{};
    var q = TimerQueue(4).init();
    try std.testing.expectError(error.ZeroPeriod, q.schedulePeriodic(0, 0, &testRecordCb, 1));

    const h = try q.schedulePeriodic(1000, 100, &testRecordCb, 7);
    try std.testing.expectEqual(@as(?u64, 1100), q.nextDeadline());

    // Normal firing at 1100 advances deadline cleanly to 1200.
    try std.testing.expectEqual(@as(u32, 1), q.fireDue(1100));
    try std.testing.expectEqual(@as(?u64, 1200), q.nextDeadline());

    // Jumping far ahead to 5000 fires once and clamps next deadline to 5100.
    try std.testing.expectEqual(@as(u32, 1), q.fireDue(5000));
    try std.testing.expectEqual(@as(?u64, 5100), q.nextDeadline());
    try std.testing.expectEqual(@as(usize, 2), test_log.count);

    try std.testing.expect(q.cancel(h));
    try std.testing.expectEqual(@as(?u64, null), q.nextDeadline());
}

test "TimerQueue generation handles prevent stale cancel and enforce capacity" {
    test_log = .{};
    var q = TimerQueue(2).init();

    const h1 = try q.scheduleOnce(50, &testRecordCb, 1);
    const h2 = try q.scheduleOnce(60, &testRecordCb, 2);
    try std.testing.expectError(error.QueueFull, q.scheduleOnce(70, &testRecordCb, 3));

    try std.testing.expect(q.cancel(h1));
    try std.testing.expect(!q.cancel(h1)); // already canceled

    // Reusing slot 0 allocates a new generation; old handle h1 must not cancel it.
    const h3 = try q.scheduleOnce(80, &testRecordCb, 3);
    try std.testing.expectEqual(h1.slot, h3.slot);
    try std.testing.expect(h1.gen != h3.gen);
    try std.testing.expect(!q.cancel(h1));
    try std.testing.expectEqual(@as(usize, 2), q.activeCount());

    try std.testing.expect(q.cancel(h2));
    try std.testing.expect(q.cancel(h3));
    try std.testing.expectEqual(@as(usize, 0), q.activeCount());
}

test "TimerQueue is zero-initializable for .bss placement and never issues gen 0" {
    var q = DefaultQueue.init();
    for (&q.slots) |*s| {
        try std.testing.expect(!s.active);
        try std.testing.expectEqual(@as(u16, 0), s.gen);
        try std.testing.expectEqual(@as(u64, 0), s.deadline);
        try std.testing.expectEqual(@as(u64, 0), s.period);
        try std.testing.expectEqual(@as(?Callback, null), s.cb);
        try std.testing.expectEqual(@as(usize, 0), s.ctx);
    }
    const h = try q.scheduleOnce(42, &testRecordCb, 9);
    try std.testing.expectEqual(@as(u16, 1), h.gen);
    try std.testing.expect(q.cancel(h));
}
