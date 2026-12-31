//! Ingrid RV64IM Zig kernel — Supervisor-mode (`satp=Bare`, no MMU) entry point.
//!
//! Runs strictly in S-mode behind the resident M-mode monitor in BRAM
//! `[0x0000, 0x4000)`, confined by 8-entry NAPOT PMP:
//!   - S-mode has ZERO direct access to M-mode CSRs, BRAM boot/monitor,
//!     `ingrid_mailbox`, or `ingrid_clint` (verified at boot via negative
//!     exception probes and statically enforced by `check_rv64i.py`).
//!   - Timer (`STIP`), `mtime`, and `HPS_NOTIFY` are mediated via S->M `ecall`
//!     SBI (`kernel.sbi`).
//!   - Hardware IRQs (`MEIP`: mailbox `CMD_IPC` / `CMD_EVENT`, UART RX) are
//!     classified by M-monitor into the uncached BRAM `m2s_events` SPSC queue
//!     (`0x4800..0x4FFF`) and delivered to S-mode via `mip.SSIP = 1`.
//!   - Bidirectional HPS<->kernel IPC v2 (`0x5000..0x7FFF`) remains exclusively
//!     owned by S-mode and HPS (M-monitor never consumes it).
//!
//! M-monitor S-mode handoff contract (`BOOT_FLAG_SMODE`):
//!   pc = INGRID_PAYLOAD_BASE (0x8000_0000)
//!   sp = 0 (kernel `_start` immediately switches `sp` to `_kernel_stack_top`)
//!   a0 = INGRID_HANDOFF_BASE (0x4000)
//!   a1 = INGRID_MAILBOX_BASE (0x20000)
//!   a2 = INGRID_M2S_EVENTS_BASE (0x4800)
//!   satp = 0 (Bare), sstatus.SIE = 0, sie = 0, medeleg = 0x01FF, mideleg = 0x0222

const std = @import("std");
const kernel = @import("kernel");
const arch = kernel.arch;
const clint = kernel.clint;
const ipc = kernel.ipc_v2;
const m2s_events = kernel.m2s_events;
const mailbox = kernel.mailbox;
const mem = kernel.mem;
const platform = kernel.platform;
const sbi = kernel.sbi;
const timer = kernel.timer;
const trap = kernel.trap;
const uart = kernel.uart;

pub const std_options: std.Options = .{
    .log_level = .debug,
    .logFn = kernel.log.logFn,
};

pub const panic = std.debug.FullPanic(kernel.panic.handle);

const boot_log = std.log.scoped(.boot);
const mem_log = std.log.scoped(.mem);
const trap_log = std.log.scoped(.trap);
const timer_log = std.log.scoped(.timer);
const ipc_log = std.log.scoped(.ipc);
const irq_log = std.log.scoped(.irq);

// BSS-backed liveness counter driven by the 1 ms periodic S-mode timer so
// startup's .bss clear and periodic timer wakeups are observable in RESULT.
export var heartbeat_counter: u64 align(8) = 0;
const heartbeat_ptr: *volatile u64 = @ptrCast(&heartbeat_counter);

// Runtime state: trap counters, timer queue, WFI stats, M->S / IPC wake flags, UART RX ring.
var umode_ecall_count: u64 = 0;
var ssi_count: u64 = 0;
var timer_irq_due: bool = false;
var m2s_due: bool = false;
var ipc_rx_due: bool = false;
var heartbeat_evt_due: bool = false;
var oneshot_fired: bool = false;
var wfi_wake_count: u64 = 0;
var timer_queue: timer.DefaultQueue = timer.DefaultQueue.init();
var result_writer: ?mem.ResultWriter = null;

// Boot-only negative S-mode privilege & PMP probe state (handler cleared after boot).
var expected_exc_cause: u64 = 0;
var expected_exc_tval: u64 = 0;
var check_exc_tval: bool = false;
var caught_exc_count: u64 = 0;

var uart_rx_ring: [32]u8 = @splat(0);
var uart_rx_head: usize = 0;
var uart_rx_tail: usize = 0;
var uart_rx_total: u64 = 0;

const umode_ecall_count_ptr: *volatile u64 = @ptrCast(&umode_ecall_count);
const ssi_count_ptr: *volatile u64 = @ptrCast(&ssi_count);
const timer_irq_due_ptr: *volatile bool = @ptrCast(&timer_irq_due);
const m2s_due_ptr: *volatile bool = @ptrCast(&m2s_due);
const ipc_rx_due_ptr: *volatile bool = @ptrCast(&ipc_rx_due);
const heartbeat_evt_due_ptr: *volatile bool = @ptrCast(&heartbeat_evt_due);
const oneshot_fired_ptr: *volatile bool = @ptrCast(&oneshot_fired);
const wfi_wake_count_ptr: *volatile u64 = @ptrCast(&wfi_wake_count);
const expected_exc_cause_ptr: *volatile u64 = @ptrCast(&expected_exc_cause);
const expected_exc_tval_ptr: *volatile u64 = @ptrCast(&expected_exc_tval);
const check_exc_tval_ptr: *volatile bool = @ptrCast(&check_exc_tval);
const caught_exc_count_ptr: *volatile u64 = @ptrCast(&caught_exc_count);
const uart_rx_head_ptr: *volatile usize = @ptrCast(&uart_rx_head);
const uart_rx_tail_ptr: *volatile usize = @ptrCast(&uart_rx_tail);
const uart_rx_total_ptr: *volatile u64 = @ptrCast(&uart_rx_total);

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (
        \\.option push
        \\.option norvc
        \\la sp, _kernel_stack_top
        \\la t0, __bss_start
        \\la t1, __bss_end
        \\1:
        \\bgeu t0, t1, 2f
        \\sd zero, 0(t0)
        \\addi t0, t0, 8
        \\j 1b
        \\2:
        \\call kernelMain
        \\.option pop
    );
}

/// Minimal U-mode stub executed in DDR3 (PMP entry 6 = RWX for S/U) to prove
/// `medeleg[8] == 1` delegates U-mode `ecall` directly to S-mode `stvec`.
export fn umodeEcallStub() align(4) callconv(.naked) noreturn {
    asm volatile (
        \\.option push
        \\.option norvc
        \\ecall
        \\1:
        \\j 1b
        \\.option pop
    );
}

/// Boot-time negative privilege test stub: attempts an M-mode CSR read from
/// S-mode and MUST trap with `scause = 2` (Illegal Instruction). Placed in its
/// own tiny `.text.smode_neg_test` section so `check_rv64i.py --privilege s`
/// audits the entire rest of the kernel for zero M-mode CSR references.
export fn probeReadMhartid() align(4) linksection(".text.smode_neg_test") callconv(.naked) void {
    asm volatile (
        \\.option push
        \\.option norvc
        \\csrr t0, mhartid
        \\ret
        \\.option pop
    );
}

/// Boot-time negative PMP confinement test stub: attempts an 8-byte load from
/// an M-only physical address and MUST trap with `scause = 5` (Load Access Fault).
export fn probeLoadU64() align(4) callconv(.naked) void {
    asm volatile (
        \\.option push
        \\.option norvc
        \\ld t0, 0(a0)
        \\ret
        \\.option pop
    );
}

/// Boot-time negative MMIO atomic probe: `LR.D` on peripheral MMIO (`!amo_allowed`)
/// MUST trap pre-bus with `scause = 5` (Load Access Fault).
export fn probeLrD() align(4) callconv(.naked) void {
    asm volatile (
        \\.option push
        \\.option norvc
        \\lr.d t0, (a0)
        \\ret
        \\.option pop
    );
}

/// Boot-time negative MMIO atomic probe: `AMOADD.D` on peripheral MMIO (`!amo_allowed`)
/// MUST trap pre-bus with `scause = 7` (Store/AMO Access Fault).
export fn probeAmoAddD() align(4) callconv(.naked) void {
    asm volatile (
        \\.option push
        \\.option norvc
        \\amoadd.d t0, zero, (a0)
        \\ret
        \\.option pop
    );
}

noinline fn runLrFaultProbe(addr: u64) void {
    asm volatile ("call probeLrD"
        :
        : [addr] "{x10}" (addr),
        : .{ .x1 = true, .x5 = true, .memory = true }
    );
}

noinline fn runAmoFaultProbe(addr: u64) void {
    asm volatile ("call probeAmoAddD"
        :
        : [addr] "{x10}" (addr),
        : .{ .x1 = true, .x5 = true, .memory = true }
    );
}

noinline fn invokeDelegatedUmodeEcall(a: u64, b: u64) u64 {
    const stub_addr: u64 = @intFromPtr(&umodeEcallStub);
    var result: u64 = undefined;
    asm volatile (
        \\csrw sscratch, sp
        \\csrw sepc, %[stub]
        \\csrc sstatus, %[spp_sie]
        \\la x12, 1f
        \\mv x13, sp
        \\sret
        \\1:
        : [ret] "={x10}" (result),
        : [arg0] "{x10}" (a),
          [arg1] "{x11}" (b),
          [stub] "r" (stub_addr),
          [spp_sie] "r" (@as(u64, arch.sstatus_spp_mask | arch.sstatus_sie_mask | arch.sstatus_spie_mask)),
        : .{ .x12 = true, .x13 = true, .memory = true }
    );
    return result;
}

noinline fn runIllegalMcsrProbe() void {
    asm volatile ("call probeReadMhartid" ::: .{ .x1 = true, .x5 = true, .memory = true });
}

noinline fn runLoadFaultProbe(addr: u64) void {
    asm volatile ("call probeLoadU64"
        :
        : [addr] "{x10}" (addr),
        : .{ .x1 = true, .x5 = true, .memory = true }
    );
}

fn onUmodeEcall(frame: *trap.TrapFrame) void {
    if (frame.causeCode() != trap.exc_ecall_u) {
        @panic("unexpected ecall cause");
    }
    if ((frame.sstatus & arch.sstatus_spp_mask) != 0) {
        @panic("umode ecall did not originate from U-mode");
    }
    frame.regs[10] = frame.regs[10] +% frame.regs[11];
    // Return directly to the S-mode resume label (`a2`) with saved kernel `sp` (`a3`).
    frame.sepc = frame.regs[12];
    frame.regs[2] = frame.regs[13];
    frame.sstatus = (frame.sstatus | arch.sstatus_spp_mask) & ~arch.sstatus_spie_mask;
    umode_ecall_count_ptr.* = umode_ecall_count_ptr.* +% 1;
}

fn onNegativeProbeException(frame: *trap.TrapFrame) bool {
    if (frame.causeCode() != expected_exc_cause_ptr.*) return false;
    if (check_exc_tval_ptr.* and frame.stval != expected_exc_tval_ptr.*) return false;
    caught_exc_count_ptr.* = caught_exc_count_ptr.* +% 1;
    // Skip the faulting 4-byte instruction so the probe stub's `ret` executes.
    frame.sepc += 4;
    return true;
}

fn onSoftware(_: *trap.TrapFrame) void {
    // CRITICAL race order: clear SSIP FIRST before marking `m2s_due = true` so
    // an M-monitor IRQ arriving after this line re-raises SSIP without loss.
    arch.clearSipSsip();
    ssi_count_ptr.* = ssi_count_ptr.* +% 1;
    m2s_due_ptr.* = true;
}

fn onTimer(_: *trap.TrapFrame) void {
    clint.disarmTimer();
    timer_irq_due_ptr.* = true;
}

fn pushUartRxByte(byte: u8) void {
    const head = uart_rx_head_ptr.*;
    const next_head = (head + 1) & (uart_rx_ring.len - 1);
    if (next_head != uart_rx_tail_ptr.*) {
        @as(*volatile u8, @ptrCast(&uart_rx_ring[head])).* = byte;
        uart_rx_head_ptr.* = next_head;
    }
    uart_rx_total_ptr.* = uart_rx_total_ptr.* +% 1;
}

fn popUartRxByte() ?u8 {
    const tail = uart_rx_tail_ptr.*;
    if (tail == uart_rx_head_ptr.*) return null;
    const byte = @as(*volatile u8, @ptrCast(&uart_rx_ring[tail])).*;
    uart_rx_tail_ptr.* = (tail + 1) & (uart_rx_ring.len - 1);
    return byte;
}

inline fn hasPendingWork(m2s_opt: ?*const m2s_events.Consumer) bool {
    if (timer_irq_due_ptr.* or
        m2s_due_ptr.* or
        ipc_rx_due_ptr.* or
        heartbeat_evt_due_ptr.* or
        (uart_rx_tail_ptr.* != uart_rx_head_ptr.*))
    {
        return true;
    }
    if (m2s_opt) |consumer| {
        return consumer.hasPendingWork() catch true;
    }
    return false;
}

/// Race-free S-mode WFI sleep: mask `sstatus.SIE` before checking both software
/// flags and the live M->S BRAM queue/epoch. M-mode IRQs still preempt S-mode
/// while `SIE == 0`, set `mip.SSIP = 1` (or `STIP = 1`), and wake `wfi`
/// immediately even with `SIE == 0`; `enableGlobalInterrupts()` then takes it.
fn waitForWork(m2s_opt: ?*const m2s_events.Consumer) void {
    arch.disableGlobalInterrupts();
    if (!hasPendingWork(m2s_opt)) {
        wfi_wake_count_ptr.* = wfi_wake_count_ptr.* +% 1;
        arch.wfi();
    }
    arch.enableGlobalInterrupts();
}

fn processDueTimers() void {
    if (!timer_irq_due_ptr.*) return;
    timer_irq_due_ptr.* = false;
    _ = timer_queue.fireDue(clint.readMtime());
    timer.syncHardware(&timer_queue);
}

fn onOneshotSelfTest(_: u64, _: usize) void {
    oneshot_fired_ptr.* = true;
}

fn onHeartbeatTimer(_: u64, _: usize) void {
    const next = heartbeat_ptr.* +% 1;
    heartbeat_ptr.* = next;
    if (result_writer) |writer| {
        writer.writeCounter(next);
    }
    heartbeat_evt_due_ptr.* = true;
}

fn verifyHeap(heap: *mem.KernelHeap) bool {
    const alloc = heap.allocator();
    const scratch = alloc.alloc(u64, 4) catch return false;
    for (scratch, 0..) |*slot, i| {
        slot.* = 0x5A00_0000_0000_0000 | @as(u64, @intCast(i));
    }
    var ok = heap.used() >= 32;
    for (scratch, 0..) |slot, i| {
        if (slot != (0x5A00_0000_0000_0000 | @as(u64, @intCast(i)))) ok = false;
    }

    // Exercise DDR heap beyond the former 96 KiB BRAM payload limit (+128 KiB
    // offset) with word + byte-lane stores/loads (O(1) bump, zero full-buffer
    // memset so RTL simulation stays fast).
    const probe_words: usize = (128 * 1024) / @sizeOf(u64) + 4;
    const probe = alloc.alloc(u64, probe_words) catch return false;
    const offsets = [_]usize{ 0, 8192, 12288, probe_words - 1 };
    for (offsets, 0..) |idx, k| {
        const ptr: *volatile u64 = @ptrCast(&probe[idx]);
        ptr.* = 0xDD00_0000_0000_5500 | @as(u64, @intCast(k));
        const byte1: *volatile u8 = @ptrFromInt(@intFromPtr(&probe[idx]) + 1);
        byte1.* = @truncate(0xA0 + k);
    }
    for (offsets, 0..) |idx, k| {
        const ptr: *volatile u64 = @ptrCast(&probe[idx]);
        const expected: u64 = 0xDD00_0000_0000_0000 | (@as(u64, @intCast(0xA0 + k)) << 8) | @as(u64, @intCast(k));
        if (ptr.* != expected) ok = false;
    }

    heap.reset();
    if (heap.used() != 0) ok = false;
    return ok;
}

// DDR3 BSS scratch words for boot-time RV64A (`LR`/`SC`/`AMO`) self-tests.
var atomic_scratch_d: u64 align(8) = 0;
var atomic_scratch_w: u32 align(4) = 0;

/// Prove S-mode `Zicntr` base counters: `scounteren == 0`, monotonic `cycle`
/// and `instret`, and `time` CSR matching CLINT `MTIME` (`sbi.getTime()`).
noinline fn runZicntrSelfTest() void {
    if (arch.readScounteren() != 0) @panic("scounteren not zero on S-mode entry");

    const c0 = arch.readCycle();
    const inst0 = arch.readInstret();
    const mt0 = sbi.getTime();
    const t0 = arch.readTime();
    const mt1 = sbi.getTime();

    var k: u32 = 0;
    while (k < 16) : (k += 1) {
        asm volatile ("" ::: .{ .memory = true });
    }

    const c1 = arch.readCycle();
    const inst1 = arch.readInstret();
    const t1 = arch.readTime();

    if (c1 <= c0) @panic("Zicntr cycle did not advance");
    if (inst1 <= inst0) @panic("Zicntr instret did not advance");
    if (t1 < t0) @panic("Zicntr time moved backwards");
    if (t0 < mt0 or t0 > mt1) @panic("Zicntr time diverges from CLINT MTIME");
}

/// Prove RV64C (`Zca`), RV64 `Zbb`, and RV64A (`Zaamo` + `Zalrsc`) executing
/// on real DDR3 main memory before BRAM `RESULT` / mailbox handoff.
noinline fn runIsaExtensionSelfTests() void {
    // 1. RV64C (`Zca`) compressed sequence: ((10 + 7) << 1) + 8 == 42.
    var c_val: u64 = 10;
    const c_add: u64 = 8;
    asm volatile (
        \\.option push
        \\.option rvc
        \\c.addi %[x], 7
        \\c.slli %[x], 1
        \\c.add %[x], %[y]
        \\.option pop
        : [x] "+r" (c_val),
        : [y] "r" (c_add),
    );
    if (c_val != 42) @panic("RV64C self-test failed");

    // 2. RV64 `Zbb` bitmanip instructions (unary, byte-perm, rotate, logic/minmax).
    const z_in: u64 = 0x0000_0001_0000_0000;
    var r_clz: u64 = undefined;
    var r_ctz: u64 = undefined;
    var r_cpop: u64 = undefined;
    var r_rev8: u64 = undefined;
    var r_rol: u64 = undefined;
    var r_andn: u64 = undefined;
    var r_sextb: u64 = undefined;
    asm volatile ("clz %[o], %[i]" : [o] "=r" (r_clz) : [i] "r" (z_in));
    asm volatile ("ctz %[o], %[i]" : [o] "=r" (r_ctz) : [i] "r" (z_in));
    asm volatile ("cpop %[o], %[i]" : [o] "=r" (r_cpop) : [i] "r" (@as(u64, 0x00FF_00FF_0F0F_5555)));
    asm volatile ("rev8 %[o], %[i]" : [o] "=r" (r_rev8) : [i] "r" (@as(u64, 0x0123_4567_89AB_CDEF)));
    asm volatile ("rol %[o], %[i], %[s]" : [o] "=r" (r_rol) : [i] "r" (@as(u64, 0x8000_0000_0000_0001)), [s] "r" (@as(u64, 1)));
    asm volatile ("andn %[o], %[a], %[b]" : [o] "=r" (r_andn) : [a] "r" (@as(u64, 0xFF00)), [b] "r" (@as(u64, 0x0F00)));
    asm volatile ("sext.b %[o], %[i]" : [o] "=r" (r_sextb) : [i] "r" (@as(u64, 0x80)));
    if (r_clz != 31 or
        r_ctz != 32 or
        r_cpop != 32 or
        r_rev8 != 0xEFCD_AB89_6745_2301 or
        r_rol != 3 or
        r_andn != 0xF000 or
        r_sextb != 0xFFFF_FFFF_FFFF_FF80)
    {
        @panic("RV64 Zbb self-test failed");
    }

    // 3. RV64A (`Zalrsc` + `Zaamo`) in DDR3: LR/SC success & unreserved fail + AMO.W/D.
    const ptr_d: *volatile u64 = @ptrCast(&atomic_scratch_d);
    const ptr_w: *volatile u32 = @ptrCast(&atomic_scratch_w);
    ptr_d.* = 0x1122_3344_5566_7700;
    ptr_w.* = 0x8000_0001;

    // 3a. LR.D + SC.D inside one asm block (zero intervening stores).
    var old_d: u64 = undefined;
    var sc_ok: u64 = undefined;
    var sc_fail: u64 = undefined;
    asm volatile (
        \\lr.d %[old], (%[p])
        \\sc.d %[st1], %[v1], (%[p])
        \\sc.d %[st2], %[v2], (%[p])
        : [old] "=&r" (old_d),
          [st1] "=&r" (sc_ok),
          [st2] "=&r" (sc_fail),
        : [p] "r" (ptr_d),
          [v1] "r" (@as(u64, 0xCAFE_0000_0000_0010)),
          [v2] "r" (@as(u64, 0xDEAD_BEEF_DEAD_BEEF)),
        : .{ .memory = true }
    );
    if (old_d != 0x1122_3344_5566_7700 or sc_ok != 0 or sc_fail == 0 or ptr_d.* != 0xCAFE_0000_0000_0010) {
        @panic("RV64A LR.D/SC.D self-test failed");
    }

    // 3b. LR.W (sign-extended) + SC.W in DDR3.
    var old_w: u64 = undefined;
    var scw_ok: u64 = undefined;
    asm volatile (
        \\lr.w %[old], (%[p])
        \\sc.w %[st], %[v], (%[p])
        : [old] "=&r" (old_w),
          [st] "=&r" (scw_ok),
        : [p] "r" (ptr_w),
          [v] "r" (@as(u64, 0x7FFF_FF00)),
        : .{ .memory = true }
    );
    if (old_w != 0xFFFF_FFFF_8000_0001 or scw_ok != 0 or ptr_w.* != 0x7FFF_FF00) {
        @panic("RV64A LR.W/SC.W self-test failed");
    }

    // 3c. AMOADD.D + AMOSWAP.D + AMOADD.W on DDR3.
    var amo_d1: u64 = undefined;
    var amo_w1: u64 = undefined;
    asm volatile ("amoadd.d %[o], %[v], (%[p])"
        : [o] "=r" (amo_d1),
        : [v] "r" (@as(u64, 0x22)),
          [p] "r" (ptr_d),
        : .{ .memory = true }
    );
    asm volatile ("amoadd.w %[o], %[v], (%[p])"
        : [o] "=r" (amo_w1),
        : [v] "r" (@as(u64, 0x105)),
          [p] "r" (ptr_w),
        : .{ .memory = true }
    );
    if (amo_d1 != 0xCAFE_0000_0000_0010 or
        ptr_d.* != 0xCAFE_0000_0000_0032 or
        amo_w1 != 0x0000_0000_7FFF_FF00 or
        ptr_w.* != 0x8000_0005)
    {
        @panic("RV64A AMO self-test failed");
    }
}

fn runNegativeConfinementProbes() void {
    caught_exc_count_ptr.* = 0;
    trap.setExceptionHandler(&onNegativeProbeException);
    defer trap.setExceptionHandler(null);

    // 1. Direct M-mode CSR read (`mhartid`) must trap with Illegal Instruction (2).
    expected_exc_cause_ptr.* = trap.exc_illegal_instr;
    check_exc_tval_ptr.* = false;
    runIllegalMcsrProbe();
    if (caught_exc_count_ptr.* != 1) @panic("S-mode M-CSR confinement probe failed");

    // 2. PMP-denied M-only physical regions must trap with Load Access Fault (5) + stval == addr.
    const denied_addrs = [_]u64{
        platform.boot_base,
        platform.mbox.base,
        platform.clint.base,
    };
    expected_exc_cause_ptr.* = trap.exc_load_access_fault;
    check_exc_tval_ptr.* = true;
    for (denied_addrs, 0..) |addr, idx| {
        expected_exc_tval_ptr.* = addr;
        runLoadFaultProbe(addr);
        if (caught_exc_count_ptr.* != @as(u64, @intCast(idx + 2))) {
            @panic("S-mode PMP confinement probe failed");
        }
    }

    // 3. Peripheral MMIO (`UART.STATUS`, PMP-allowed RW, `!amo_allowed`) must
    //    reject `LR.D` (cause 5) and `AMOADD.D` (cause 7) pre-bus with zero side effects.
    const uart_status_addr: u64 = platform.uart.base + platform.uart.status;
    expected_exc_cause_ptr.* = trap.exc_load_access_fault;
    expected_exc_tval_ptr.* = uart_status_addr;
    runLrFaultProbe(uart_status_addr);
    if (caught_exc_count_ptr.* != 5) @panic("MMIO LR.D confinement probe failed");

    expected_exc_cause_ptr.* = trap.exc_store_access_fault;
    expected_exc_tval_ptr.* = uart_status_addr;
    runAmoFaultProbe(uart_status_addr);
    if (caught_exc_count_ptr.* != 6) @panic("MMIO AMOADD.D confinement probe failed");
}

export fn kernelMain(handoff_base: u64, mbox_base: u64, m2s_base: u64) callconv(.c) noreturn {
    arch.disableInterrupts();
    clint.disarmTimer();
    uart.initPolled();

    // Verify initial Bare `satp` contract and WARL rejection of unsupported
    // modes (mode 9 = Sv48 is ignored on both Bare-only and Sv39-only cores).
    if (arch.readSatp() != 0) @panic("satp not Bare on S-mode entry");
    arch.writeSatp(@as(u64, 9) << 60);
    if (arch.readSatp() != 0) @panic("satp accepted unsupported mode");

    var handles = mem.init() catch @panic("mem init failed");
    kernel.panic.registerStackGuard(handles.stack_guard);
    result_writer = handles.result;

    if (handoff_base != handles.layout.handoff.base or
        mbox_base != platform.mbox.base or
        m2s_base != handles.layout.m2s_events.base)
    {
        @panic("invalid S-mode boot registers");
    }
    const rec = handles.handoff.readValidated() catch @panic("invalid handoff record");

    boot_log.info(
        "INGRID KERNEL S-MODE seq={d} entry=0x{x} len={d} clk={d} satp=0x{x}",
        .{ rec.seq, rec.entry_pc, rec.img_len, platform.core_clock_hz, arch.readSatp() },
    );

    const heap_ok = verifyHeap(&handles.heap);
    const guard_ok = handles.stack_guard.isIntact();

    mem_log.info(
        "heap=0x{x}..0x{x} stack=0x{x}..0x{x} m2s=0x{x}..0x{x} ipc=0x{x}..0x{x} guard={s}",
        .{
            handles.layout.heap.base,
            handles.layout.heap.end(),
            handles.layout.stack.base,
            handles.layout.stack.end(),
            handles.layout.m2s_events.base,
            handles.layout.m2s_events.end(),
            handles.layout.ipc.base,
            handles.layout.ipc.end(),
            if (guard_ok) "ok" else "BAD",
        },
    );

    if (!guard_ok) @panic("stack guard corrupted");
    if (!heap_ok) @panic("heap self-test failed");

    // Attach to M-monitor -> S-mode SPSC event queue (`0x4800..0x4FFF`).
    var m2s_consumer = m2s_events.Consumer.attach(&handles.m2s_events) catch @panic("m2s_events attach failed");

    // Initialize bidirectional 4-ring IPC v2 channel (`0x5000..0x7FFF`, HPS<->S only).
    var ipc_channel = ipc.Channel.init(&handles.ipc) catch @panic("ipc init failed");

    // Install Direct-mode S-mode trap vector and register handlers.
    trap.setHandlers(.{
        .on_timer = &onTimer,
        .on_software = &onSoftware,
        .on_ecall = &onUmodeEcall,
    });
    const stvec = trap.install();

    // 1. S->M SBI ecall self-test (not delegated; serviced by resident M-monitor).
    if (sbi.ping(40, 2) != 42) @panic("SBI ping self-test failed");
    const mon_stats = sbi.getMonitorStats();
    if (mon_stats.traps < 2) @panic("SBI monitor stats unexpected");

    // 2. Delegated U-mode ecall self-test (`medeleg[8] == 1` -> S-mode `stvec`).
    const u_ecall_res = invokeDelegatedUmodeEcall(40, 2);
    if (u_ecall_res != 42 or umode_ecall_count_ptr.* != 1) {
        @panic("delegated U-mode ecall self-test failed");
    }

    // 3. Negative S-mode privilege, PMP, and MMIO AMO confinement probes.
    runNegativeConfinementProbes();

    // 3b. Zicntr (`cycle`/`time`/`instret`) + RV64C + Zbb + RV64A (DDR3) self-tests.
    runZicntrSelfTest();
    runIsaExtensionSelfTests();

    // 4. Delegated Supervisor Software Interrupt (`SSIP`) self-test.
    arch.setSieBits(arch.sie_ssie_mask);
    arch.enableGlobalInterrupts();
    arch.setSipSsip();
    var spin: u32 = 0;
    while (ssi_count_ptr.* == 0) : (spin += 1) {
        if (spin >= 10_000) @panic("SSIP trap self-test timed out");
    }
    if ((arch.readSip() & arch.sip_ssip_mask) != 0) @panic("SSIP not cleared");
    m2s_due_ptr.* = false;

    trap_log.info(
        "stvec=0x{x} sbi=ok u_ecall=ok neg_probes={d} ssi={d} mon_traps={d}",
        .{ stvec, caught_exc_count_ptr.*, ssi_count_ptr.*, mon_stats.traps },
    );

    // 5. Tickless S-mode timer (`STIP` via SBI) + `WFI` wake self-test (200 us).
    timer_queue = timer.DefaultQueue.init();
    arch.setSieBits(arch.sie_stie_mask);
    const oneshot_delay = timer.usToTicks(200, platform.clint.tick_hz);
    _ = timer_queue.scheduleAfter(clint.readMtime(), oneshot_delay, &onOneshotSelfTest, 0) catch {
        @panic("oneshot timer schedule failed");
    };
    timer.syncHardware(&timer_queue);
    while (!oneshot_fired_ptr.*) {
        waitForWork(null);
        processDueTimers();
    }
    timer_log.info(
        "oneshot=ok wfi_wakes={d}",
        .{wfi_wake_count_ptr.*},
    );

    ipc_log.info(
        "magic=INGRIPC1 ver={d} slots={d} slot_bytes={d} h2f_req=0x{x} f2h_rsp=0x{x} f2h_req=0x{x} h2f_rsp=0x{x}",
        .{
            ipc.version,
            ipc.slot_count,
            ipc.slot_size,
            ipc_channel.h2f_req.base(),
            ipc_channel.f2h_rsp.base(),
            ipc_channel.f2h_req.base(),
            ipc_channel.h2f_rsp.base(),
        },
    );

    // Enable UART RX interrupt: M-monitor intercepts MEIP, drains UART RX FIFO,
    // and delivers `EVENT_UART_RX` via `m2s_events` + `SSIP`.
    while (uart.readByteIfReady() != null) {}
    uart.clearIrqErrors(
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
    uart.setIrqEnable(platform.uart.irq_enable_rx_ready_mask);

    // Arm the 1 ms periodic heartbeat timer (1,000 Hz) and publish RESULT + BOOT_READY.
    const heartbeat_period = timer.msToTicks(1, platform.clint.tick_hz);
    _ = timer_queue.schedulePeriodic(clint.readMtime(), heartbeat_period, &onHeartbeatTimer, 0) catch {
        @panic("heartbeat timer schedule failed");
    };
    timer.syncHardware(&timer_queue);

    handles.result.writeDdrEvidence(
        arch.currentPc(),
        arch.readSp(),
        handles.layout.heap.base,
        handles.layout.heap.size,
    );
    handles.result.writeOk();
    var boot_evt: [8]u8 = undefined;
    std.mem.writeInt(u64, &boot_evt, clint.readMtime(), .little);
    _ = ipc_channel.sendEvent(ipc.op_evt_boot_ready, &boot_evt) catch @panic("ipc boot event fault");
    if (ipc_channel.takeNotifyPending()) {
        mailbox.notifyHps();
    }

    var logged_rx: u64 = 0;
    while (true) {
        if (!handles.stack_guard.isIntact()) {
            @panic("stack guard corrupted");
        }
        processDueTimers();

        // Clear wake flag BEFORE draining so a concurrent M-monitor IRQ sets it again.
        m2s_due_ptr.* = false;

        // Drain M-monitor -> S-mode SPSC event queue (`USB_TX_DATA`, `UART_RX`).
        while (m2s_consumer.popEvent() catch @panic("m2s pop fault")) |ev| {
            switch (ev.event_id) {
                platform.m2s_events.event_usb_tx_data => {
                    if (m2s_consumer.processUsbTxData(ev) catch @panic("m2s usb_tx fault")) |rcpt| {
                        _ = ipc_channel.sendUsbTxDone(
                            rcpt.event_seq,
                            rcpt.mbox_seq,
                            rcpt.transfer_cookie,
                            rcpt.len,
                            rcpt.checksum,
                        ) catch @panic("ipc usb_tx_done fault");
                        irq_log.info(
                            "usb_tx done seq={d} mbox={d} cookie=0x{x} len={d} fnv=0x{x}",
                            .{ rcpt.event_seq, rcpt.mbox_seq, rcpt.transfer_cookie, rcpt.len, rcpt.checksum },
                        );
                    } else {
                        irq_log.warn("usb_tx malformed seq={d}", .{ev.event_seq});
                    }
                },
                platform.m2s_events.event_uart_rx => {
                    const count: usize = @min(@as(usize, @intCast(ev.arg0)), ev.inline_data.len);
                    for (ev.inline_data[0..count]) |byte| {
                        pushUartRxByte(byte);
                    }
                },
                else => {
                    irq_log.warn("m2s unknown event_id={d} seq={d}", .{ ev.event_id, ev.event_seq });
                },
            }
        }

        // Check coalesced IPC v2 doorbell epoch bumped by M-monitor.
        if (m2s_consumer.takeIpcEpochBump() catch @panic("m2s epoch fault")) {
            ipc_rx_due_ptr.* = true;
        }

        var heartbeat_ticked = false;
        if (heartbeat_evt_due_ptr.*) {
            heartbeat_evt_due_ptr.* = false;
            heartbeat_ticked = true;
            var hb_evt: [16]u8 = undefined;
            std.mem.writeInt(u64, hb_evt[0..8], clint.readMtime(), .little);
            std.mem.writeInt(u64, hb_evt[8..16], heartbeat_ptr.*, .little);
            _ = ipc_channel.sendEvent(ipc.op_evt_heartbeat, &hb_evt) catch @panic("ipc hb event fault");
        }
        if (ipc_rx_due_ptr.* or (heartbeat_ticked and ipc_channel.isBackpressureStalled())) {
            ipc_rx_due_ptr.* = false;
            const now = clint.readMtime();
            const notify_from_poll = ipc_channel.poll(
                now,
                platform.clint.tick_hz,
                .{
                    .uptime_ticks = now,
                    .heartbeat_count = heartbeat_ptr.*,
                    .heap_used = handles.heap.used(),
                    .heap_remaining = handles.heap.remaining(),
                    .wfi_wakes = wfi_wake_count_ptr.*,
                    .uart_rx_total = uart_rx_total_ptr.*,
                },
                &timer_queue,
            ) catch @panic("ipc channel fault");
            timer.syncHardware(&timer_queue);
            if (notify_from_poll) {
                mailbox.notifyHps();
            }
        }
        if (ipc_channel.takeNotifyPending()) {
            mailbox.notifyHps();
        }
        while (popUartRxByte()) |byte| {
            logged_rx +%= 1;
            irq_log.info("uart rx=0x{x} count={d}", .{ byte, logged_rx });
        }
        waitForWork(&m2s_consumer);
    }
}
