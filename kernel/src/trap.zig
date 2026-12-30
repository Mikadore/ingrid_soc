//! Direct-mode M-mode trap entry, full 31-GPR + CSR `TrapFrame`, and static
//! interrupt/exception dispatcher (Milestone 4).
//!
//! Hardware contract (`src/csr.spade`, `docs/core-overview/csr-and-traps.md`):
//!   - `mtvec` supports Direct mode only (`mtvec[1:0] == 2'b00`, 4-byte aligned).
//!   - Traps run non-nested (`mstatus.MIE` cleared on trap entry, restored from
//!     `frame.mstatus.MPIE` by `mret`; PR #65 `MPP` is preserved via
//!     `frame.mstatus`).
//!   - External interrupt (`MEI`, cause 11) is a level-sensitive wired OR of
//!     `ingrid_mailbox` and `ingrid_uart`. `dispatch` checks both sources so
//!     simultaneous interrupts are serviced cleanly without losing either.

const builtin = @import("builtin");
const std = @import("std");
const arch = @import("arch.zig");
const clint = @import("clint.zig");
const mmio = @import("mmio.zig");
const platform = @import("platform");
const uart = @import("uart.zig");

const trap_log = std.log.scoped(.trap);

pub const interrupt_bit: u64 = 1 << 63;

pub const irq_software: u64 = 3;
pub const irq_timer: u64 = 7;
pub const irq_external: u64 = 11;

pub const exc_instr_misaligned: u64 = 0;
pub const exc_instr_access_fault: u64 = 1;
pub const exc_illegal_instr: u64 = 2;
pub const exc_breakpoint: u64 = 3;
pub const exc_load_misaligned: u64 = 4;
pub const exc_load_access_fault: u64 = 5;
pub const exc_store_misaligned: u64 = 6;
pub const exc_store_access_fault: u64 = 7;
pub const exc_ecall_u: u64 = 8;
pub const exc_ecall_m: u64 = 11;

/// Full architectural register + CSR snapshot saved on the kernel stack by
/// `trapEntry` (36 x 8 B = 288 B, 16-byte aligned).
pub const TrapFrame = extern struct {
    /// Architectural GPRs `x0..x31` indexed by register number (`regs[0] == 0`,
    /// `regs[1] == ra`, `regs[2] == pre-trap sp`, `regs[10..17] == a0..a7`).
    regs: [32]u64,
    mepc: u64,
    mstatus: u64,
    mcause: u64,
    mtval: u64,

    pub fn isInterrupt(self: *const TrapFrame) bool {
        return (self.mcause & interrupt_bit) != 0;
    }

    pub fn causeCode(self: *const TrapFrame) u64 {
        return self.mcause & ~interrupt_bit;
    }
};

comptime {
    if (@sizeOf(TrapFrame) != 288) @compileError("TrapFrame size must be 288 bytes");
    if (@offsetOf(TrapFrame, "regs") != 0) @compileError("TrapFrame.regs offset mismatch");
    if (@offsetOf(TrapFrame, "mepc") != 256) @compileError("TrapFrame.mepc offset mismatch");
    if (@offsetOf(TrapFrame, "mstatus") != 264) @compileError("TrapFrame.mstatus offset mismatch");
    if (@offsetOf(TrapFrame, "mcause") != 272) @compileError("TrapFrame.mcause offset mismatch");
    if (@offsetOf(TrapFrame, "mtval") != 280) @compileError("TrapFrame.mtval offset mismatch");
}

pub const HandlerFn = *const fn (frame: *TrapFrame) void;

pub const Handlers = struct {
    on_timer: ?HandlerFn = null,
    on_software: ?HandlerFn = null,
    on_uart: ?HandlerFn = null,
    on_mailbox: ?HandlerFn = null,
    on_ecall: ?HandlerFn = null,
};

var handlers: Handlers = .{};

pub fn setHandlers(next: Handlers) void {
    handlers = next;
}

pub fn getHandlers() Handlers {
    return handlers;
}

pub fn setTimerHandler(h: ?HandlerFn) void {
    handlers.on_timer = h;
}

pub fn setSoftwareHandler(h: ?HandlerFn) void {
    handlers.on_software = h;
}

pub fn setUartHandler(h: ?HandlerFn) void {
    handlers.on_uart = h;
}

pub fn setMailboxHandler(h: ?HandlerFn) void {
    handlers.on_mailbox = h;
}

pub fn setEcallHandler(h: ?HandlerFn) void {
    handlers.on_ecall = h;
}

/// Hardware abstraction injected into `dispatch` so the full interrupt demux
/// and storm-protection logic is unit-testable on the host.
pub const DispatchOps = struct {
    uartPendingActive: *const fn () bool,
    mailboxPendingActive: *const fn () bool,
    maskTimer: *const fn () void,
    maskSoftware: *const fn () void,
    maskUart: *const fn () void,
    maskExternal: *const fn () void,
    onUnhandledException: *const fn (frame: *TrapFrame) void,
};

fn hwUartPendingActive() bool {
    return (uart.readIrqPending() & uart.readIrqEnable()) != 0;
}

fn hwMailboxPendingActive() bool {
    const irq_status = mmio.read64(platform.mbox.base + platform.mbox.irq_status);
    return ((irq_status >> platform.mbox.irq_pending_bit) & 1) != 0;
}

fn hwMaskTimer() void {
    arch.clearMieBits(arch.mie_mtie_mask);
    clint.disarmTimer();
}

fn hwMaskSoftware() void {
    clint.writeMsip(false);
    arch.clearMieBits(arch.mie_msie_mask);
}

fn hwMaskUart() void {
    uart.setIrqEnable(0);
}

fn hwMaskExternal() void {
    arch.clearMieBits(arch.mie_meie_mask);
}

fn hwUnhandledException(frame: *TrapFrame) void {
    trap_log.err(
        "unhandled sync trap cause={d} mepc=0x{x} mtval=0x{x} mstatus=0x{x} ra=0x{x} sp=0x{x}",
        .{
            frame.causeCode(),
            frame.mepc,
            frame.mtval,
            frame.mstatus,
            frame.regs[1],
            frame.regs[2],
        },
    );
    @panic("unhandled synchronous trap");
}

pub const hw_ops: DispatchOps = .{
    .uartPendingActive = &hwUartPendingActive,
    .mailboxPendingActive = &hwMailboxPendingActive,
    .maskTimer = &hwMaskTimer,
    .maskSoftware = &hwMaskSoftware,
    .maskUart = &hwMaskUart,
    .maskExternal = &hwMaskExternal,
    .onUnhandledException = &hwUnhandledException,
};

/// Core trap dispatcher (used directly by `kernelTrapDispatch` and host tests).
pub fn dispatch(frame: *TrapFrame, h: Handlers, ops: DispatchOps) void {
    const code = frame.causeCode();
    if (frame.isInterrupt()) {
        switch (code) {
            irq_timer => {
                if (h.on_timer) |cb| {
                    cb(frame);
                } else {
                    trap_log.warn("unhandled timer IRQ; masking MTIE", .{});
                    ops.maskTimer();
                }
            },
            irq_software => {
                if (h.on_software) |cb| {
                    cb(frame);
                } else {
                    trap_log.warn("unhandled software IRQ; clearing MSIP/MSIE", .{});
                    ops.maskSoftware();
                }
            },
            irq_external => {
                const uart_active = ops.uartPendingActive();
                const mbox_active = ops.mailboxPendingActive();
                var serviced = false;

                if (uart_active) {
                    if (h.on_uart) |cb| {
                        cb(frame);
                        serviced = true;
                    } else {
                        trap_log.warn("unhandled UART IRQ; masking UART IRQ_ENABLE", .{});
                        ops.maskUart();
                        serviced = true;
                    }
                }
                if (mbox_active) {
                    if (h.on_mailbox) |cb| {
                        cb(frame);
                        serviced = true;
                    } else {
                        trap_log.warn("unhandled mailbox IRQ; masking MEIE", .{});
                        ops.maskExternal();
                        serviced = true;
                    }
                }
                if (!serviced) {
                    trap_log.warn("spurious MEI with no active UART/mailbox source; masking MEIE", .{});
                    ops.maskExternal();
                }
            },
            else => {
                trap_log.warn("unknown interrupt cause={d}; masking global IRQs", .{code});
                arch.disableInterrupts();
            },
        }
        return;
    }

    // Synchronous exceptions.
    if ((code == exc_ecall_m or code == exc_ecall_u) and h.on_ecall != null) {
        h.on_ecall.?(frame);
        return;
    }
    ops.onUnhandledException(frame);
}

export fn kernelTrapDispatch(frame: *TrapFrame) callconv(.c) void {
    dispatch(frame, handlers, hw_ops);
}

/// Direct-mode M-mode trap vector entry point (4-byte aligned).
/// Saves all 31 GPRs + CSRs into `TrapFrame`, calls `kernelTrapDispatch`,
/// restores `mepc`, `mstatus`, and all GPRs, and executes `mret`.
pub fn trapEntry() align(4) callconv(.naked) noreturn {
    if (builtin.cpu.arch != .riscv64) {
        unreachable;
    }
    asm volatile (
        \\addi sp, sp, -288
        \\sd zero, 0(sp)
        \\sd x1,   8(sp)
        \\sd x3,   24(sp)
        \\sd x4,   32(sp)
        \\sd x5,   40(sp)
        \\sd x6,   48(sp)
        \\sd x7,   56(sp)
        \\sd x8,   64(sp)
        \\sd x9,   72(sp)
        \\sd x10,  80(sp)
        \\sd x11,  88(sp)
        \\sd x12,  96(sp)
        \\sd x13,  104(sp)
        \\sd x14,  112(sp)
        \\sd x15,  120(sp)
        \\sd x16,  128(sp)
        \\sd x17,  136(sp)
        \\sd x18,  144(sp)
        \\sd x19,  152(sp)
        \\sd x20,  160(sp)
        \\sd x21,  168(sp)
        \\sd x22,  176(sp)
        \\sd x23,  184(sp)
        \\sd x24,  192(sp)
        \\sd x25,  200(sp)
        \\sd x26,  208(sp)
        \\sd x27,  216(sp)
        \\sd x28,  224(sp)
        \\sd x29,  232(sp)
        \\sd x30,  240(sp)
        \\sd x31,  248(sp)
        \\addi t0, sp, 288
        \\sd t0,   16(sp)
        \\csrr t0, mepc
        \\sd t0,   256(sp)
        \\csrr t0, mstatus
        \\sd t0,   264(sp)
        \\csrr t0, mcause
        \\sd t0,   272(sp)
        \\csrr t0, mtval
        \\sd t0,   280(sp)
        \\mv a0, sp
        \\call kernelTrapDispatch
        \\ld t0,   256(sp)
        \\csrw mepc, t0
        \\ld t0,   264(sp)
        \\csrw mstatus, t0
        \\ld x1,   8(sp)
        \\ld x3,   24(sp)
        \\ld x4,   32(sp)
        \\ld x5,   40(sp)
        \\ld x6,   48(sp)
        \\ld x7,   56(sp)
        \\ld x8,   64(sp)
        \\ld x9,   72(sp)
        \\ld x10,  80(sp)
        \\ld x11,  88(sp)
        \\ld x12,  96(sp)
        \\ld x13,  104(sp)
        \\ld x14,  112(sp)
        \\ld x15,  120(sp)
        \\ld x16,  128(sp)
        \\ld x17,  136(sp)
        \\ld x18,  144(sp)
        \\ld x19,  152(sp)
        \\ld x20,  160(sp)
        \\ld x21,  168(sp)
        \\ld x22,  176(sp)
        \\ld x23,  184(sp)
        \\ld x24,  192(sp)
        \\ld x25,  200(sp)
        \\ld x26,  208(sp)
        \\ld x27,  216(sp)
        \\ld x28,  224(sp)
        \\ld x29,  232(sp)
        \\ld x30,  240(sp)
        \\ld x31,  248(sp)
        \\ld sp,   16(sp)
        \\mret
    );
}

/// Install `trapEntry` into Direct-mode `mtvec` and return the vector address.
pub fn install() u64 {
    const addr: u64 = @intFromPtr(&trapEntry);
    arch.writeMtvec(addr & ~@as(u64, 0x3));
    return addr;
}

// ---------------------------------------------------------------------------
// Host unit tests (`ninja -f build/build.ninja test-kernel-host`)
// ---------------------------------------------------------------------------

const MockState = struct {
    uart_pending: bool = false,
    mbox_pending: bool = false,
    timer_hits: u32 = 0,
    sw_hits: u32 = 0,
    uart_hits: u32 = 0,
    mbox_hits: u32 = 0,
    ecall_hits: u32 = 0,
    unhandled_hits: u32 = 0,
    masked_timer: bool = false,
    masked_sw: bool = false,
    masked_uart: bool = false,
    masked_ext: bool = false,
};

var mock: MockState = .{};

fn mockUartPending() bool {
    return mock.uart_pending;
}
fn mockMboxPending() bool {
    return mock.mbox_pending;
}
fn mockMaskTimer() void {
    mock.masked_timer = true;
}
fn mockMaskSw() void {
    mock.masked_sw = true;
}
fn mockMaskUart() void {
    mock.masked_uart = true;
}
fn mockMaskExt() void {
    mock.masked_ext = true;
}
fn mockUnhandled(_: *TrapFrame) void {
    mock.unhandled_hits += 1;
}

const mock_ops: DispatchOps = .{
    .uartPendingActive = &mockUartPending,
    .mailboxPendingActive = &mockMboxPending,
    .maskTimer = &mockMaskTimer,
    .maskSoftware = &mockMaskSw,
    .maskUart = &mockMaskUart,
    .maskExternal = &mockMaskExt,
    .onUnhandledException = &mockUnhandled,
};

fn mockOnTimer(_: *TrapFrame) void {
    mock.timer_hits += 1;
}
fn mockOnSw(_: *TrapFrame) void {
    mock.sw_hits += 1;
}
fn mockOnUart(_: *TrapFrame) void {
    mock.uart_hits += 1;
}
fn mockOnMbox(_: *TrapFrame) void {
    mock.mbox_hits += 1;
}
fn mockOnEcall(frame: *TrapFrame) void {
    mock.ecall_hits += 1;
    frame.regs[10] = frame.regs[10] +% frame.regs[11];
    frame.mepc += 4;
}

fn emptyFrame(mcause: u64) TrapFrame {
    return .{
        .regs = @splat(0),
        .mepc = 0x8100,
        .mstatus = 0x1880,
        .mcause = mcause,
        .mtval = 0,
    };
}

test "dispatch routes timer, software, and simultaneous MEI UART+mailbox IRQs" {
    mock = .{ .uart_pending = true, .mbox_pending = true };
    const h = Handlers{
        .on_timer = &mockOnTimer,
        .on_software = &mockOnSw,
        .on_uart = &mockOnUart,
        .on_mailbox = &mockOnMbox,
    };

    var f_timer = emptyFrame(interrupt_bit | irq_timer);
    dispatch(&f_timer, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.timer_hits);

    var f_sw = emptyFrame(interrupt_bit | irq_software);
    dispatch(&f_sw, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.sw_hits);

    var f_ext = emptyFrame(interrupt_bit | irq_external);
    dispatch(&f_ext, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.uart_hits);
    try std.testing.expectEqual(@as(u32, 1), mock.mbox_hits);
    try std.testing.expect(!mock.masked_uart and !mock.masked_ext);
}

test "dispatch masks unhandled interrupt sources to prevent IRQ storms" {
    mock = .{ .uart_pending = true, .mbox_pending = true };
    const empty_h = Handlers{};

    var f_timer = emptyFrame(interrupt_bit | irq_timer);
    dispatch(&f_timer, empty_h, mock_ops);
    try std.testing.expect(mock.masked_timer);

    var f_sw = emptyFrame(interrupt_bit | irq_software);
    dispatch(&f_sw, empty_h, mock_ops);
    try std.testing.expect(mock.masked_sw);

    var f_ext = emptyFrame(interrupt_bit | irq_external);
    dispatch(&f_ext, empty_h, mock_ops);
    try std.testing.expect(mock.masked_uart);
    try std.testing.expect(mock.masked_ext);
}

test "dispatch handles ecall hook and escalates other synchronous traps" {
    mock = .{};
    const h = Handlers{ .on_ecall = &mockOnEcall };

    var f_ecall = emptyFrame(exc_ecall_m);
    f_ecall.regs[10] = 40;
    f_ecall.regs[11] = 2;
    dispatch(&f_ecall, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.ecall_hits);
    try std.testing.expectEqual(@as(u64, 42), f_ecall.regs[10]);
    try std.testing.expectEqual(@as(u64, 0x8104), f_ecall.mepc);

    var f_illegal = emptyFrame(exc_illegal_instr);
    dispatch(&f_illegal, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.unhandled_hits);
}
