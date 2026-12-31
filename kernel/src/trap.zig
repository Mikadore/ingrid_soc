//! Direct-mode S-mode trap entry, full 31-GPR + CSR `TrapFrame`, and static
//! interrupt/exception dispatcher (`satp=Bare`, no MMU).
//!
//! Hardware contract (`src/csr.spade`, `docs/core-overview/csr-and-traps.md`):
//!   - `stvec` uses Direct mode (`stvec[1:0] == 2'b00`, 4-byte aligned).
//!   - Traps from S-mode (`sscratch == 0`, `sstatus.SPP == 1`) push `TrapFrame`
//!     directly onto the S-mode kernel stack.
//!   - Delegated traps from U-mode (`sscratch == kernel_sp`, `sstatus.SPP == 0`)
//!     swap onto `kernel_sp` on entry and save user `sp` in `frame.regs[2]`.
//!   - Exits strictly via `sret` (zero M-mode CSRs or `mret`).

const builtin = @import("builtin");
const std = @import("std");
const arch = @import("arch.zig");
const clint = @import("clint.zig");

const trap_log = std.log.scoped(.trap);

pub const interrupt_bit: u64 = 1 << 63;

// Delegated Supervisor interrupt causes (`mideleg = 0x0222`).
pub const irq_software: u64 = 1; // SSI (SSIP)
pub const irq_timer: u64 = 5; // STI (STIP)
pub const irq_external: u64 = 9; // SEI (SEIP)

// Synchronous exception causes (`medeleg = 0x01FF`).
pub const exc_instr_misaligned: u64 = 0;
pub const exc_instr_access_fault: u64 = 1;
pub const exc_illegal_instr: u64 = 2;
pub const exc_breakpoint: u64 = 3;
pub const exc_load_misaligned: u64 = 4;
pub const exc_load_access_fault: u64 = 5;
pub const exc_store_misaligned: u64 = 6;
pub const exc_store_access_fault: u64 = 7;
pub const exc_ecall_u: u64 = 8;
pub const exc_ecall_s: u64 = 9;
pub const exc_instr_page_fault: u64 = 12;
pub const exc_load_page_fault: u64 = 13;
pub const exc_store_page_fault: u64 = 15;

/// Full architectural register + S-mode CSR snapshot saved on the kernel stack
/// by `trapEntry` (36 x 8 B = 288 B, 16-byte aligned).
pub const TrapFrame = extern struct {
    /// Architectural GPRs `x0..x31` indexed by register number (`regs[0] == 0`,
    /// `regs[1] == ra`, `regs[2] == pre-trap sp`, `regs[10..17] == a0..a7`).
    regs: [32]u64,
    sepc: u64,
    sstatus: u64,
    scause: u64,
    stval: u64,

    pub fn isInterrupt(self: *const TrapFrame) bool {
        return (self.scause & interrupt_bit) != 0;
    }

    pub fn causeCode(self: *const TrapFrame) u64 {
        return self.scause & ~interrupt_bit;
    }
};

comptime {
    if (@sizeOf(TrapFrame) != 288) @compileError("TrapFrame size must be 288 bytes");
    if (@offsetOf(TrapFrame, "regs") != 0) @compileError("TrapFrame.regs offset mismatch");
    if (@offsetOf(TrapFrame, "sepc") != 256) @compileError("TrapFrame.sepc offset mismatch");
    if (@offsetOf(TrapFrame, "sstatus") != 264) @compileError("TrapFrame.sstatus offset mismatch");
    if (@offsetOf(TrapFrame, "scause") != 272) @compileError("TrapFrame.scause offset mismatch");
    if (@offsetOf(TrapFrame, "stval") != 280) @compileError("TrapFrame.stval offset mismatch");
}

pub const HandlerFn = *const fn (frame: *TrapFrame) void;
/// Optional exception interceptor returning `true` when the exception was
/// handled (used for boot-time negative privilege/PMP self-tests).
pub const ExceptionFn = *const fn (frame: *TrapFrame) bool;

pub const Handlers = struct {
    on_timer: ?HandlerFn = null,
    on_software: ?HandlerFn = null,
    on_external: ?HandlerFn = null,
    on_ecall: ?HandlerFn = null,
    on_exception: ?ExceptionFn = null,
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

pub fn setExternalHandler(h: ?HandlerFn) void {
    handlers.on_external = h;
}

pub fn setEcallHandler(h: ?HandlerFn) void {
    handlers.on_ecall = h;
}

pub fn setExceptionHandler(h: ?ExceptionFn) void {
    handlers.on_exception = h;
}

/// Hardware abstraction injected into `dispatch` so interrupt routing and
/// storm-protection logic remain unit-testable on the host.
pub const DispatchOps = struct {
    maskTimer: *const fn () void,
    maskSoftware: *const fn () void,
    maskExternal: *const fn () void,
    onUnhandledException: *const fn (frame: *TrapFrame) void,
};

fn hwMaskTimer() void {
    arch.clearSieBits(arch.sie_stie_mask);
    clint.disarmTimer();
}

fn hwMaskSoftware() void {
    arch.clearSipSsip();
    arch.clearSieBits(arch.sie_ssie_mask);
}

fn hwMaskExternal() void {
    arch.clearSieBits(arch.sie_seie_mask);
}

fn hwUnhandledException(frame: *TrapFrame) void {
    trap_log.err(
        "unhandled S-mode sync trap cause={d} sepc=0x{x} stval=0x{x} sstatus=0x{x} ra=0x{x} sp=0x{x}",
        .{
            frame.causeCode(),
            frame.sepc,
            frame.stval,
            frame.sstatus,
            frame.regs[1],
            frame.regs[2],
        },
    );
    @panic("unhandled synchronous trap");
}

pub const hw_ops: DispatchOps = .{
    .maskTimer = &hwMaskTimer,
    .maskSoftware = &hwMaskSoftware,
    .maskExternal = &hwMaskExternal,
    .onUnhandledException = &hwUnhandledException,
};

/// Core S-mode trap dispatcher (used by `kernelTrapDispatch` and host tests).
pub fn dispatch(frame: *TrapFrame, h: Handlers, ops: DispatchOps) void {
    const code = frame.causeCode();
    if (frame.isInterrupt()) {
        switch (code) {
            irq_timer => {
                if (h.on_timer) |cb| {
                    cb(frame);
                } else {
                    trap_log.warn("unhandled STI; masking STIE", .{});
                    ops.maskTimer();
                }
            },
            irq_software => {
                if (h.on_software) |cb| {
                    cb(frame);
                } else {
                    trap_log.warn("unhandled SSI; clearing SSIP/SSIE", .{});
                    ops.maskSoftware();
                }
            },
            irq_external => {
                if (h.on_external) |cb| {
                    cb(frame);
                } else {
                    trap_log.warn("unhandled SEI; masking SEIE", .{});
                    ops.maskExternal();
                }
            },
            else => {
                trap_log.warn("unknown S-mode interrupt cause={d}; masking S IRQs", .{code});
                arch.disableInterrupts();
            },
        }
        return;
    }

    // Synchronous exceptions delegated to S-mode.
    if (code == exc_ecall_u and h.on_ecall != null) {
        h.on_ecall.?(frame);
        return;
    }
    if (h.on_exception) |cb| {
        if (cb(frame)) return;
    }
    ops.onUnhandledException(frame);
}

export fn kernelTrapDispatch(frame: *TrapFrame) callconv(.c) void {
    dispatch(frame, handlers, hw_ops);
}

/// Direct-mode S-mode trap vector entry point (4-byte aligned).
/// Supports both S-mode traps (`sscratch == 0`) and delegated U-mode traps
/// (`sscratch == kernel_sp`, `sstatus.SPP == 0`), returning cleanly via `sret`.
pub fn trapEntry() align(4) callconv(.naked) noreturn {
    if (builtin.cpu.arch != .riscv64) {
        unreachable;
    }
    asm volatile (
        \\.option push
        \\.option norvc
        \\csrrw sp, sscratch, sp
        \\bnez sp, 1f
        \\csrrw sp, sscratch, sp
        \\1:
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
        \\csrr t0, sstatus
        \\andi t1, t0, 256
        \\bnez t1, 2f
        \\csrrw t1, sscratch, zero
        \\sd t1,   16(sp)
        \\j 3f
        \\2:
        \\addi t1, sp, 288
        \\sd t1,   16(sp)
        \\3:
        \\csrr t1, sepc
        \\sd t1,   256(sp)
        \\sd t0,   264(sp)
        \\csrr t1, scause
        \\sd t1,   272(sp)
        \\csrr t1, stval
        \\sd t1,   280(sp)
        \\mv a0, sp
        \\call kernelTrapDispatch
        \\ld t0,   264(sp)
        \\andi t1, t0, 256
        \\bnez t1, 4f
        \\addi t1, sp, 288
        \\csrw sscratch, t1
        \\4:
        \\ld t1,   256(sp)
        \\csrw sepc, t1
        \\csrw sstatus, t0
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
        \\sret
        \\.option pop
    );
}

/// Install `trapEntry` into Direct-mode `stvec` (with `sscratch = 0`) and
/// return the vector address.
pub fn install() u64 {
    arch.writeSscratch(0);
    const addr: u64 = @intFromPtr(&trapEntry);
    arch.writeStvec(addr & ~@as(u64, 0x3));
    return addr;
}

// ---------------------------------------------------------------------------
// Host unit tests (`ninja -f build/build.ninja test-kernel-host`)
// ---------------------------------------------------------------------------

const MockState = struct {
    timer_hits: u32 = 0,
    sw_hits: u32 = 0,
    ext_hits: u32 = 0,
    ecall_hits: u32 = 0,
    exc_hits: u32 = 0,
    unhandled_hits: u32 = 0,
    masked_timer: bool = false,
    masked_sw: bool = false,
    masked_ext: bool = false,
};

var mock: MockState = .{};

fn mockMaskTimer() void {
    mock.masked_timer = true;
}
fn mockMaskSw() void {
    mock.masked_sw = true;
}
fn mockMaskExt() void {
    mock.masked_ext = true;
}
fn mockUnhandled(_: *TrapFrame) void {
    mock.unhandled_hits += 1;
}

const mock_ops: DispatchOps = .{
    .maskTimer = &mockMaskTimer,
    .maskSoftware = &mockMaskSw,
    .maskExternal = &mockMaskExt,
    .onUnhandledException = &mockUnhandled,
};

fn mockOnTimer(_: *TrapFrame) void {
    mock.timer_hits += 1;
}
fn mockOnSw(_: *TrapFrame) void {
    mock.sw_hits += 1;
}
fn mockOnExt(_: *TrapFrame) void {
    mock.ext_hits += 1;
}
fn mockOnEcall(frame: *TrapFrame) void {
    mock.ecall_hits += 1;
    frame.regs[10] = frame.regs[10] +% frame.regs[11];
    frame.sepc += 4;
}
fn mockOnExc(frame: *TrapFrame) bool {
    if (frame.causeCode() == exc_load_access_fault) {
        mock.exc_hits += 1;
        frame.sepc += 4;
        return true;
    }
    return false;
}

fn emptyFrame(scause: u64) TrapFrame {
    return .{
        .regs = @splat(0),
        .sepc = 0x8000_0100,
        .sstatus = 0x0000_0002_0000_0120,
        .scause = scause,
        .stval = 0,
    };
}

test "dispatch routes S-mode STI, SSI, and SEI interrupts" {
    mock = .{};
    const h = Handlers{
        .on_timer = &mockOnTimer,
        .on_software = &mockOnSw,
        .on_external = &mockOnExt,
    };

    var f_timer = emptyFrame(interrupt_bit | irq_timer);
    dispatch(&f_timer, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.timer_hits);

    var f_sw = emptyFrame(interrupt_bit | irq_software);
    dispatch(&f_sw, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.sw_hits);

    var f_ext = emptyFrame(interrupt_bit | irq_external);
    dispatch(&f_ext, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.ext_hits);
}

test "dispatch masks unhandled S-mode interrupt sources to prevent storms" {
    mock = .{};
    const empty_h = Handlers{};

    var f_timer = emptyFrame(interrupt_bit | irq_timer);
    dispatch(&f_timer, empty_h, mock_ops);
    try std.testing.expect(mock.masked_timer);

    var f_sw = emptyFrame(interrupt_bit | irq_software);
    dispatch(&f_sw, empty_h, mock_ops);
    try std.testing.expect(mock.masked_sw);

    var f_ext = emptyFrame(interrupt_bit | irq_external);
    dispatch(&f_ext, empty_h, mock_ops);
    try std.testing.expect(mock.masked_ext);
}

test "dispatch handles delegated U-mode ecall and exception hooks" {
    mock = .{};
    const h = Handlers{
        .on_ecall = &mockOnEcall,
        .on_exception = &mockOnExc,
    };

    var f_ecall = emptyFrame(exc_ecall_u);
    f_ecall.regs[10] = 40;
    f_ecall.regs[11] = 2;
    dispatch(&f_ecall, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.ecall_hits);
    try std.testing.expectEqual(@as(u64, 42), f_ecall.regs[10]);
    try std.testing.expectEqual(@as(u64, 0x8000_0104), f_ecall.sepc);

    var f_pmp = emptyFrame(exc_load_access_fault);
    dispatch(&f_pmp, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.exc_hits);
    try std.testing.expectEqual(@as(u64, 0x8000_0104), f_pmp.sepc);

    var f_illegal = emptyFrame(exc_illegal_instr);
    dispatch(&f_illegal, h, mock_ops);
    try std.testing.expectEqual(@as(u32, 1), mock.unhandled_hits);
}
