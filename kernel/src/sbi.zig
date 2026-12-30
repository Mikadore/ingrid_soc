//! Minimal S-mode -> M-mode resident monitor `ecall` (SBI) ABI.
//!
//! Calling convention (`medeleg[9] == 0` routes S-mode `ecall` to M-monitor):
//!   Inputs:  `a7` = FID (`platform.sbi.fid_*`), `a0` = arg0, `a1` = arg1
//!   Outputs: `a0` = return value 0, `a1` = return value 1

const builtin = @import("builtin");
const platform = @import("platform");

pub const Result = struct {
    value: u64,
    value2: u64,
};

pub const MonitorStats = struct {
    traps: u64,
    irqs: u64,
};

pub inline fn call(fid: u64, arg0: u64, arg1: u64) Result {
    if (builtin.cpu.arch != .riscv64) {
        return .{ .value = 0, .value2 = 0 };
    }
    var out0: u64 = undefined;
    var out1: u64 = undefined;
    asm volatile ("ecall"
        : [r0] "={x10}" (out0),
          [r1] "={x11}" (out1),
        : [a0] "{x10}" (arg0),
          [a1] "{x11}" (arg1),
          [a7] "{x17}" (fid),
        : .{ .memory = true }
    );
    return .{ .value = out0, .value2 = out1 };
}

pub inline fn ping(a: u64, b: u64) u64 {
    return call(platform.sbi.fid_ping, a, b).value;
}

pub inline fn getTime() u64 {
    return call(platform.sbi.fid_get_time, 0, 0).value;
}

pub inline fn setTimer(deadline: u64) void {
    _ = call(platform.sbi.fid_set_timer, deadline, 0);
}

pub inline fn notifyHps() void {
    _ = call(platform.sbi.fid_notify_hps, 0, 0);
}

pub inline fn getMonitorStats() MonitorStats {
    const res = call(platform.sbi.fid_get_monitor_stats, 0, 0);
    return .{ .traps = res.value, .irqs = res.value2 };
}
