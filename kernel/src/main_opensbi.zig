//! Ingrid RV64IMAC+Zbb+Zicntr OpenSBI S-mode Zig kernel (`0x8020_0000`).
//!
//! Booted via the triple-stage boot chain:
//!   BRAM stage-0 (`0x0000`, `BOOT_FLAG_OPENSBI`) ->
//!   OpenSBI `fw_jump` (`0x8000_0000`, DTB @ `0x801F_0000`) ->
//!   S-mode Zig kernel (`0x8020_0000`, `-mcmodel=medium`, `satp = Bare`).
//!
//! Entry contract from OpenSBI:
//!   - `pc = 0x8020_0000` (`_start`), S-mode, `satp = 0` (Bare), `sstatus.SIE = 0`
//!   - `a0 = hartid` (`0` on Ingrid)
//!   - `a1 = dtb_addr` (`0x801F_0000`, with OpenSBI `/reserved-memory` patched in)
//!
//! Hardware ownership under OpenSBI + SiFive PLIC:
//!   - Early console uses SBI v2.0 `DBCN` (`opensbi.dbcnWriteBytes`) before
//!     DTB parsing or UART initialization.
//!   - All S-mode hardware addresses & IRQs are discovered dynamically from
//!     `fdt.sliceFromAddr(dtb_addr)` -> `fdt.parseBootConfig(...)`.
//!   - External IRQs (`ingrid_mailbox` IRQ 1, `ingrid_uart` IRQ 2) are claimed
//!     and completed directly in S-mode via `plic.Plic` (Context 1 = S-mode)
//!     on `SEIP` (`trap.on_external`).
//!   - Tickless timers use Zicntr `arch.readTime()` + SBI v2.0 `TIME`
//!     (`opensbi.setTimer(...)`) delivering `STIP` directly to S-mode.
//!   - Bidirectional IPC v2 (`0x5000..0x7FFF` in `cfg.shared_bram`), `RESULT`
//!     evidence (`0x4040`), and `ingrid_mailbox.HPS_NOTIFY` are driven directly
//!     by S-mode.

const std = @import("std");
const kernel = @import("kernel");
const arch = kernel.arch;
const fdt = kernel.fdt;
const frame_alloc = kernel.frame_alloc;
const ipc = kernel.ipc_v2;
const log_mod = kernel.log;
const m2s_events = kernel.m2s_events;
const mem = kernel.mem;
const mmio = kernel.mmio;
const mmu = kernel.mmu;
const opensbi = kernel.opensbi;
const panic_mod = kernel.panic;
const platform = kernel.platform;
const plic = kernel.plic;
const timer = kernel.timer;
const trap = kernel.trap;

pub const std_options: std.Options = .{
    .log_level = .debug,
    .logFn = openSbiLogFn,
};

pub const panic = std.debug.FullPanic(openSbiPanic);

const boot_log = std.log.scoped(.boot);
const fdt_log = std.log.scoped(.fdt);
const plic_log = std.log.scoped(.plic);
const mem_log = std.log.scoped(.mem);
const vm_log = std.log.scoped(.vm);
const timer_log = std.log.scoped(.timer);
const ipc_log = std.log.scoped(.ipc);
const irq_log = std.log.scoped(.irq);

// ---------------------------------------------------------------------------
// Runtime state (.bss only -- zeroed by `_start` before `kernelMain`)
// ---------------------------------------------------------------------------

export var heartbeat_counter: u64 align(8) = 0;
const heartbeat_ptr: *volatile u64 = @ptrCast(&heartbeat_counter);

var active_uart_base: u64 = 0;
var active_uart_irq: u32 = 0;
var active_mbox_base: u64 = 0;
var active_mbox_irq: u32 = 0;
var active_shared_bram_base: u64 = 0;
var active_timebase_hz: u64 = 0;
var active_plic: plic.Plic = .{ .base = 0, .context = 0, .max_irq = 0 };
var plic_ready: bool = false;
var uart_ready: bool = false;
var panicking: bool = false;

var timer_irq_due: bool = false;
var ipc_rx_due: bool = false;
var heartbeat_evt_due: bool = false;
var oneshot_fired: bool = false;
var wfi_wake_count: u64 = 0;
var sei_count: u64 = 0;
var mbox_irq_count: u64 = 0;
var uart_irq_count: u64 = 0;
var timer_queue: timer.DefaultQueue = undefined;
var result_writer: ?mem.ResultWriter = null;

// 4 KiB two-bitmap metadata page for 64 MiB DDR3 (16,384 x 4 KiB frames) in .bss.
var frame_alloc_meta: [frame_alloc.PageSize]u8 align(frame_alloc.PageSize) = @splat(0);
var phys_alloc: frame_alloc.Allocator = undefined;
var kernel_as: mmu.AddressSpace = .{};

var uart_rx_ring: [32]u8 = @splat(0);
var uart_rx_head: usize = 0;
var uart_rx_tail: usize = 0;
var uart_rx_total: u64 = 0;

// Pending mailbox CMD_EVENT(USB_TX_DATA) captured in S-mode PLIC ISR.
const PendingUsbTx = struct {
    pending: bool = false,
    mbox_seq: u32 = 0,
    buf_offset: u64 = 0,
    len: u64 = 0,
    cookie: u64 = 0,
};
var pending_usb_tx: PendingUsbTx = .{};
var usb_tx_event_seq: u32 = 0;

const timer_irq_due_ptr: *volatile bool = @ptrCast(&timer_irq_due);
const ipc_rx_due_ptr: *volatile bool = @ptrCast(&ipc_rx_due);
const heartbeat_evt_due_ptr: *volatile bool = @ptrCast(&heartbeat_evt_due);
const oneshot_fired_ptr: *volatile bool = @ptrCast(&oneshot_fired);
const wfi_wake_count_ptr: *volatile u64 = @ptrCast(&wfi_wake_count);
const sei_count_ptr: *volatile u64 = @ptrCast(&sei_count);
const mbox_irq_count_ptr: *volatile u64 = @ptrCast(&mbox_irq_count);
const uart_irq_count_ptr: *volatile u64 = @ptrCast(&uart_irq_count);
const uart_rx_head_ptr: *volatile usize = @ptrCast(&uart_rx_head);
const uart_rx_tail_ptr: *volatile usize = @ptrCast(&uart_rx_tail);
const uart_rx_total_ptr: *volatile u64 = @ptrCast(&uart_rx_total);
const pending_usb_tx_flag_ptr: *volatile bool = @ptrCast(&pending_usb_tx.pending);

// ---------------------------------------------------------------------------
// Entry Point (`0x8020_0000`): preserves `a0 = hartid`, `a1 = dtb_addr`
// ---------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------
// Console, Logging & Panic (DBCN early, dynamic DTB UART once initialized)
// ---------------------------------------------------------------------------

fn uartWriteByteDynamic(byte: u8) void {
    const base = active_uart_base;
    while ((mmio.read64(base + platform.uart.status) & platform.uart.status_tx_space_mask) == 0) {}
    mmio.write8(base + platform.uart.data, byte);
}

fn consoleWriteBytes(bytes: []const u8) void {
    if (uart_ready) {
        for (bytes) |b| {
            uartWriteByteDynamic(b);
        }
    } else {
        // OpenSBI DBCN (`sbi_putc`) automatically translates `\n` into `\r\n`,
        // so strip `\r` immediately preceding `\n` to avoid `\r\r\n` on UART.
        for (bytes, 0..) |b, i| {
            if (b == '\r' and i + 1 < bytes.len and bytes[i + 1] == '\n') continue;
            opensbi.dbcnWriteByte(b) catch return;
        }
    }
}

fn dbcnPrintFmt(comptime format: []const u8, args: anytype) void {
    var buf: [192]u8 = undefined;
    const msg = std.fmt.bufPrint(&buf, format, args) catch buf[0..buf.len];
    opensbi.dbcnWriteBytes(msg);
}

fn openSbiLogFn(
    comptime level: std.log.Level,
    comptime scope: @EnumLiteral(),
    comptime format: []const u8,
    args: anytype,
) void {
    if (!log_mod.isEnabledRuntime(level)) return;
    var buf: [log_mod.line_buf_len]u8 = undefined;
    const line = log_mod.formatLine(
        &buf,
        arch.readTime(),
        active_timebase_hz,
        level,
        scope,
        format,
        args,
    );
    consoleWriteBytes(line);
}

fn writePanicEvidence(ra: u64, flags: u64) void {
    const res_base = active_shared_bram_base + (platform.result.base - platform.reserved_base);
    mmio.write64(res_base + panic_mod.result_panic_pc_offset, ra);
    mmio.write64(res_base + panic_mod.result_panic_flags_offset, flags);
    mmio.write64(res_base + platform.result.magic_offset, panic_mod.panic_magic);
}

fn openSbiPanic(msg: []const u8, ret_addr: ?usize) noreturn {
    @branchHint(.cold);
    arch.disableInterrupts();

    const sp = arch.readSp();
    const ra: u64 = @intCast(ret_addr orelse @returnAddress());

    if (panicking) {
        writePanicEvidence(ra, panic_mod.packFlags(.bad, true, sp));
        while (true) {
            arch.wfi();
        }
    }
    panicking = true;

    const guard_state = panic_mod.checkRegisteredGuard();
    writePanicEvidence(ra, panic_mod.packFlags(guard_state, false, sp));

    var buf: [160]u8 = undefined;
    const report = panic_mod.formatReport(&buf, msg, ra, sp, guard_state);
    consoleWriteBytes(report);

    while (true) {
        arch.wfi();
    }
}

// ---------------------------------------------------------------------------
// Direct S-Mode Mailbox & UART Helpers (discovered from DTB)
// ---------------------------------------------------------------------------

inline fn notifyHpsDirect() void {
    if (active_mbox_base == 0) return;
    mmio.write64(
        active_mbox_base + platform.mbox.hps_notify,
        @as(u64, 1) << platform.mbox.hps_notify_pending_bit,
    );
}

inline fn ackMailboxDirect(seq: u64) void {
    mmio.write64(
        active_mbox_base + platform.mbox.ack,
        (seq & 0xFFFF_FFFF) << platform.mbox.req_meta_seq_shift,
    );
}

fn rejectPayloadActiveDirect(seq: u64) void {
    const mbox_base = active_mbox_base;
    const entry_pc = mmio.read64(mbox_base + platform.mbox.entry_pc);
    const img_base = mmio.read64(mbox_base + platform.mbox.img_base);
    const img_len = mmio.read64(mbox_base + platform.mbox.img_len);

    const reason: u64 = platform.boot_reason.payload_active;
    const rejected: u64 = platform.mbox.result_rejected;
    const ho_base = active_shared_bram_base + (platform.handoff.base - platform.reserved_base);
    mmio.write64(ho_base + platform.handoff.magic_offset, platform.handoff.magic);
    mmio.write64(ho_base + platform.handoff.seq_offset, seq);
    mmio.write64(ho_base + platform.handoff.state_offset, rejected);
    mmio.write64(ho_base + platform.handoff.reason_offset, reason);
    mmio.write64(ho_base + platform.handoff.entry_pc_offset, entry_pc);
    mmio.write64(ho_base + platform.handoff.img_base_offset, img_base);
    mmio.write64(ho_base + platform.handoff.img_len_offset, img_len);
    mmio.write64(ho_base + platform.handoff.mailbox_base_offset, mbox_base);

    var status: u64 = @as(u64, 1) << platform.mbox.core_status_ready_bit;
    status |= (rejected & platform.mbox.core_status_result_mask) << platform.mbox.core_status_result_shift;
    status |= (reason & platform.mbox.core_status_reason_mask) << platform.mbox.core_status_reason_shift;
    status |= (seq & 0xFFFF_FFFF) << platform.mbox.core_status_seq_shift;
    mmio.write64(mbox_base + platform.mbox.core_status, status);

    ackMailboxDirect(seq);
    notifyHpsDirect();
}

fn handleMailboxIrq() void {
    mbox_irq_count_ptr.* = mbox_irq_count_ptr.* +% 1;
    const raw_irq = mmio.read64(active_mbox_base + platform.mbox.irq_status);
    if ((raw_irq & (@as(u64, 1) << platform.mbox.irq_pending_bit)) == 0) return;

    const seq = raw_irq >> platform.mbox.irq_pending_seq_shift;
    const req_meta = mmio.read64(active_mbox_base + platform.mbox.req_meta);
    const cmd = req_meta & platform.mbox.req_meta_cmd_mask;
    const flags = (req_meta >> platform.mbox.req_meta_flags_shift) & platform.mbox.req_meta_flags_mask;

    if (cmd == platform.mbox.cmd_boot) {
        rejectPayloadActiveDirect(seq);
        return;
    }

    if (cmd == platform.mbox.cmd_ipc) {
        ackMailboxDirect(seq);
        ipc_rx_due_ptr.* = true;
        return;
    }

    if (cmd == platform.mbox.cmd_event) {
        const buf_offset = mmio.read64(active_mbox_base + platform.mbox.img_base);
        const len = mmio.read64(active_mbox_base + platform.mbox.img_len);
        const cookie = mmio.read64(active_mbox_base + platform.mbox.entry_pc);
        ackMailboxDirect(seq);
        if (flags == platform.m2s_events.event_usb_tx_data and !pending_usb_tx_flag_ptr.*) {
            pending_usb_tx.mbox_seq = @truncate(seq);
            pending_usb_tx.buf_offset = buf_offset;
            pending_usb_tx.len = len;
            pending_usb_tx.cookie = cookie;
            pending_usb_tx_flag_ptr.* = true;
        }
        return;
    }

    // Unknown runtime command: ACK so level-triggered PLIC gateway clears cleanly.
    ackMailboxDirect(seq);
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

fn handleUartIrq() void {
    uart_irq_count_ptr.* = uart_irq_count_ptr.* +% 1;
    const base = active_uart_base;
    while ((mmio.read64(base + platform.uart.status) & platform.uart.status_rx_ready_mask) != 0) {
        const byte: u8 = @truncate(mmio.read64(base + platform.uart.data));
        pushUartRxByte(byte);
    }
    const pending_err = mmio.read64(base + platform.uart.irq_pending) &
        (platform.uart.irq_pending_rx_overrun_mask | platform.uart.irq_pending_frame_error_mask);
    if (pending_err != 0) {
        mmio.write64(base + platform.uart.irq_clear, pending_err);
    }
}

// ---------------------------------------------------------------------------
// S-Mode Trap Handlers (PLIC SEIP, OpenSBI TIME STIP, SSIP)
// ---------------------------------------------------------------------------

fn syncOpenSbiTimer() void {
    const next = timer_queue.nextDeadline() orelse std.math.maxInt(u64);
    opensbi.setTimer(next) catch {};
}

fn onTimer(_: *trap.TrapFrame) void {
    opensbi.setTimer(std.math.maxInt(u64)) catch {};
    timer_irq_due_ptr.* = true;
}

fn onSoftware(_: *trap.TrapFrame) void {
    arch.clearSipSsip();
}

fn onExternal(_: *trap.TrapFrame) void {
    sei_count_ptr.* = sei_count_ptr.* +% 1;
    if (!plic_ready) {
        arch.clearSieBits(arch.sie_seie_mask);
        return;
    }
    while (true) {
        const irq_id = active_plic.claim();
        if (irq_id == 0) break;
        if (irq_id == active_mbox_irq) {
            handleMailboxIrq();
        } else if (irq_id == active_uart_irq) {
            handleUartIrq();
        }
        active_plic.complete(irq_id);
    }
}

fn processDueTimers() void {
    if (!timer_irq_due_ptr.*) return;
    timer_irq_due_ptr.* = false;
    _ = timer_queue.fireDue(arch.readTime());
    syncOpenSbiTimer();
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

inline fn hasPendingWork() bool {
    return timer_irq_due_ptr.* or
        ipc_rx_due_ptr.* or
        heartbeat_evt_due_ptr.* or
        pending_usb_tx_flag_ptr.* or
        (uart_rx_tail_ptr.* != uart_rx_head_ptr.*);
}

fn waitForWork() void {
    arch.disableGlobalInterrupts();
    if (!hasPendingWork()) {
        wfi_wake_count_ptr.* = wfi_wake_count_ptr.* +% 1;
        arch.wfi();
    }
    arch.enableGlobalInterrupts();
}

// ---------------------------------------------------------------------------
// Kernel Main (`a0 = hartid`, `a1 = dtb_addr` from OpenSBI)
// ---------------------------------------------------------------------------

export fn kernelMain(hartid: u64, dtb_addr: u64) callconv(.c) noreturn {
    arch.disableInterrupts();
    active_shared_bram_base = platform.reserved_base;
    active_timebase_hz = platform.clint.tick_hz;
    timer_queue = timer.DefaultQueue.init();
    opensbi.setTimer(std.math.maxInt(u64)) catch {};

    // 1. Immediate early console banner via OpenSBI DBCN (before DTB/UART init).
    // OpenSBI `sbi_putc` translates `\n` -> `\r\n`, so pass LF only.
    opensbi.dbcnWriteBytes("INGRID KERNEL OPENSBI S-MODE\n");

    const spec = opensbi.getSpecVersion() catch opensbi.SpecVersion{ .major = 0, .minor = 0 };
    const impl_id = opensbi.getImplId() catch 0;
    const has_dbcn = opensbi.probeExtension(opensbi.eid_dbcn);
    const has_time = opensbi.probeExtension(opensbi.eid_time);
    const has_srst = opensbi.probeExtension(opensbi.eid_srst);
    dbcnPrintFmt(
        "SBI spec={d}.{d} impl_id={d} hart={d} dtb=0x{x} ext[dbcn={d} time={d} srst={d}]\n",
        .{
            spec.major,
            spec.minor,
            impl_id,
            hartid,
            dtb_addr,
            @as(u8, @intFromBool(has_dbcn)),
            @as(u8, @intFromBool(has_time)),
            @as(u8, @intFromBool(has_srst)),
        },
    );

    if (!has_time) @panic("OpenSBI TIME extension unavailable");

    // 2. Parse Flattened Device Tree passed in `a1` (`dtb_addr`).
    const dtb_slice = fdt.sliceFromAddr(dtb_addr) catch @panic("FDT header invalid");
    const cfg = fdt.parseBootConfig(dtb_slice, dtb_addr) catch @panic("FDT parse failed");

    if (cfg.timebase_hz != 0) {
        active_timebase_hz = cfg.timebase_hz;
    }

    const uart_info = cfg.uart orelse @panic("FDT missing ingrid,uart-v1");
    const mbox_info = cfg.mailbox orelse @panic("FDT missing ingrid,mailbox-v1");
    const plic_info = cfg.plic orelse @panic("FDT missing sifive,plic-1.0.0");
    const bram_info = cfg.shared_bram orelse @panic("FDT missing ingrid,shared-bram-v1");

    active_uart_base = uart_info.base;
    active_uart_irq = uart_info.irq orelse @panic("FDT uart missing irq");
    active_mbox_base = mbox_info.base;
    active_mbox_irq = mbox_info.irq orelse @panic("FDT mailbox missing irq");
    active_shared_bram_base = bram_info.base;

    // Initialize discovered UART in polled mode before switching `std.log` to it.
    mmio.write64(active_uart_base + platform.uart.irq_enable, 0);
    mmio.write64(
        active_uart_base + platform.uart.irq_clear,
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
    uart_ready = true;

    // 3. Log discovered FDT hardware map (RAM, OpenSBI /reserved-memory, peripherals).
    for (cfg.memoryRegions(), 0..) |r, i| {
        fdt_log.info("ram[{d}]=0x{x}..0x{x} ({d} MiB)", .{ i, r.start, r.end, (r.end - r.start) / (1024 * 1024) });
    }
    for (cfg.reservedRegions(), 0..) |r, i| {
        fdt_log.info("reserved[{d}]=0x{x}..0x{x}", .{ i, r.start, r.end });
    }
    fdt_log.info(
        "timebase={d}Hz plic=0x{x}(ndev={d}) uart=0x{x}(irq={d}) mbox=0x{x}(irq={d})",
        .{
            active_timebase_hz,
            plic_info.base,
            plic_info.ndev orelse 4,
            uart_info.base,
            active_uart_irq,
            mbox_info.base,
            active_mbox_irq,
        },
    );
    if (cfg.cache_ctrl) |cc| {
        fdt_log.info("cache_ctrl=0x{x}..0x{x} shared_bram=0x{x}..0x{x}", .{
            cc.base,
            cc.base + cc.size,
            bram_info.base,
            bram_info.base + bram_info.size,
        });
    } else {
        fdt_log.info("shared_bram=0x{x}..0x{x}", .{ bram_info.base, bram_info.base + bram_info.size });
    }

    // 4. Validate DDR/BRAM layout, arm stack guard, and derive dynamic BRAM sub-windows.
    var handles = mem.init() catch @panic("mem init failed");
    panic_mod.registerStackGuard(handles.stack_guard);

    const res_offset = platform.result.base - platform.reserved_base;
    const ipc_offset = platform.ipc.base - platform.reserved_base;
    if (res_offset + platform.result.size > bram_info.size or
        ipc_offset + platform.ipc.size > bram_info.size)
    {
        @panic("FDT shared_bram too small for RESULT/IPC");
    }
    const dyn_result = mem.ResultWriter{
        .region = .{ .base = bram_info.base + res_offset, .size = platform.result.size },
    };
    var dyn_ipc = mem.SharedRegion{
        .region = .{ .base = bram_info.base + ipc_offset, .size = platform.ipc.size },
    };
    result_writer = dyn_result;

    mem_log.info(
        "img=0x{x}..0x{x} heap=0x{x}..0x{x} stack=0x{x}..0x{x} ipc=0x{x}..0x{x} guard={s}",
        .{
            handles.layout.image.base,
            handles.layout.image.end(),
            handles.layout.heap.base,
            handles.layout.heap.end(),
            handles.layout.stack.base,
            handles.layout.stack.end(),
            dyn_ipc.base(),
            dyn_ipc.end(),
            if (handles.stack_guard.isIntact()) "ok" else "BAD",
        },
    );
    if (!handles.stack_guard.isIntact()) @panic("stack guard corrupted");

    // 4b. Initialize physical frame allocator (user's `frame_alloc.Allocator`)
    //     over FDT RAM, reserving OpenSBI, DTB, kernel image, metadata, and stack.
    const ram_range = if (cfg.memoryRegions().len > 0)
        cfg.memoryRegions()[0]
    else
        frame_alloc.platformDdrRange();

    var reserved_buf: [fdt.max_reserved_regions + 4]frame_alloc.PhysRange = undefined;
    var reserved_len: usize = 0;
    for (cfg.reservedRegions()) |r| {
        reserved_buf[reserved_len] = r;
        reserved_len += 1;
    }
    reserved_buf[reserved_len] = .{
        .start = handles.layout.image.base,
        .end = handles.layout.image.end(),
    };
    reserved_len += 1;
    reserved_buf[reserved_len] = .{
        .start = handles.layout.stack_guard.base,
        .end = handles.layout.stack.end(),
    };
    reserved_len += 1;
    const meta_base: u64 = @intFromPtr(&frame_alloc_meta);
    reserved_buf[reserved_len] = .{
        .start = meta_base,
        .end = meta_base + frame_alloc_meta.len,
    };
    reserved_len += 1;

    phys_alloc = frame_alloc.Allocator.init(
        &frame_alloc_meta,
        ram_range,
        reserved_buf[0..reserved_len],
    ) catch @panic("frame_alloc init failed");

    const fa_stats = phys_alloc.stats();
    vm_log.info(
        "frame_alloc total={d} free={d} reserved={d} alloc={d}",
        .{ fa_stats.total_pages, fa_stats.free_pages, fa_stats.reserved_pages, fa_stats.allocated_pages },
    );

    // 4c. Build identity-mapped Sv39 page tables via user's `mmu.AddressSpace`
    //     and activate live hardware Sv39 virtual memory (`satp.MODE = 8`).
    const frames = mmu.FrameSource.fromFrameAllocator(&phys_alloc);
    const phys_map = mmu.PhysMap{ .offset = 0 };
    kernel_as = mmu.AddressSpace.init(frames, phys_map) catch @panic("mmu AddressSpace init failed");

    // DDR3 main memory (`0x8000_0000..0x8400_0000`) as 2 MiB megapages:
    // megapage(s) containing the kernel image get RWX (text+rodata+bss share
    // the 0x8020_0000 megapage); all remaining DDR3 megapages stay RW (W^X).
    const kernel_rwx = mmu.MapFlags{
        .r = true,
        .w = true,
        .x = true,
        .g = true,
        .a = true,
        .d = true,
    };
    var ddr_va = ram_range.start & ~(mmu.MegapageSize - 1);
    while (ddr_va < ram_range.end) : (ddr_va += mmu.MegapageSize) {
        const seg_end = ddr_va + mmu.MegapageSize;
        const overlaps_img = ddr_va < handles.layout.image.end() and handles.layout.image.base < seg_end;
        const flags = if (overlaps_img) kernel_rwx else mmu.MapFlags.kernel_rw;
        kernel_as.map(ddr_va, ddr_va, .mib2, flags, frames) catch @panic("mmu map DDR3 failed");
    }

    // Shared BRAM (`cfg.shared_bram`, `0x4000..0x8000`) as 4 KiB `mmio_rw` pages.
    var bram_va = bram_info.base & ~(mmu.PageSize - 1);
    const bram_end = (bram_info.base + bram_info.size + mmu.PageSize - 1) & ~(mmu.PageSize - 1);
    while (bram_va < bram_end) : (bram_va += mmu.PageSize) {
        kernel_as.map(bram_va, bram_va, .kib4, mmu.MapFlags.mmio_rw, frames) catch @panic("mmu map shared BRAM failed");
    }

    // Low MMIO page(s) covering UART (`0x20100`), mailbox (`0x20000`), cache_ctrl (`0x20300`).
    const mmio_addrs = [_]u64{
        uart_info.base,
        mbox_info.base,
        if (cfg.cache_ctrl) |cc| cc.base else platform.cache_ctrl.base,
    };
    for (mmio_addrs) |raw_addr| {
        const page = raw_addr & ~(mmu.PageSize - 1);
        kernel_as.map(page, page, .kib4, mmu.MapFlags.mmio_rw, frames) catch |err| switch (err) {
            error.AlreadyMapped => {},
            else => @panic("mmu map low MMIO failed"),
        };
    }

    // SiFive PLIC (`0x0C00_0000..0x0C40_0000`) as 2 MiB `mmio_rw` megapages.
    var plic_va = plic_info.base & ~(mmu.MegapageSize - 1);
    const plic_end = (plic_info.base + plic_info.size + mmu.MegapageSize - 1) & ~(mmu.MegapageSize - 1);
    while (plic_va < plic_end) : (plic_va += mmu.MegapageSize) {
        kernel_as.map(plic_va, plic_va, .mib2, mmu.MapFlags.mmio_rw, frames) catch @panic("mmu map PLIC failed");
    }

    // Sanity-check software walk before turning on hardware Sv39 translation.
    const live_pc = arch.currentPc();
    const plic_claim_addr = plic_info.base + plic.claimCompleteOffset(plic.default_s_context);
    const pc_tr = kernel_as.translate(live_pc) catch @panic("mmu walk PC failed");
    const plic_tr = kernel_as.translate(plic_claim_addr) catch @panic("mmu walk PLIC failed");
    if (pc_tr.phys != live_pc or plic_tr.phys != plic_claim_addr) {
        @panic("mmu identity walk mismatch");
    }

    const satp_val = kernel_as.satpValue() catch @panic("mmu satpValue failed");
    arch.writeSatp(satp_val);
    arch.sfenceVmaAll();
    const live_satp = arch.readSatp();
    if ((live_satp >> 60) != arch.satp_mode_sv39 or live_satp != satp_val) {
        @panic("sv39 satp activation failed");
    }
    const post_vm_stats = phys_alloc.stats();
    vm_log.info(
        "sv39=on satp=0x{x} root=0x{x} pt_frames={d} free={d}",
        .{ live_satp, kernel_as.rootPhys(), post_vm_stats.allocated_pages, post_vm_stats.free_pages },
    );

    // 5. Initialize IPC v2 in `cfg.shared_bram` (`0x5000..0x7FFF`).
    var ipc_channel = ipc.Channel.init(&dyn_ipc) catch @panic("ipc init failed");
    ipc_log.info(
        "magic=INGRIPC1 ver={d} slots={d} slot_bytes={d} base=0x{x}",
        .{ ipc.version, ipc.slot_count, ipc.slot_size, dyn_ipc.base() },
    );

    // 6. Initialize SiFive PLIC dynamically for Context 1 (S-mode) & install S-mode trap vector.
    active_plic = plic.Plic.init(plic_info.base, plic.default_s_context, plic_info.ndev orelse 4);
    active_plic.setThreshold(0);
    active_plic.setPriority(active_mbox_irq, 1);
    active_plic.setPriority(active_uart_irq, 1);
    active_plic.enable(active_mbox_irq);
    active_plic.enable(active_uart_irq);
    plic_ready = true;

    trap.setHandlers(.{
        .on_timer = &onTimer,
        .on_software = &onSoftware,
        .on_external = &onExternal,
    });
    const stvec = trap.install();
    plic_log.info(
        "stvec=0x{x} ctx={d} thresh=0 enabled_irqs=[{d},{d}]",
        .{ stvec, plic.default_s_context, active_mbox_irq, active_uart_irq },
    );

    // Drain stale UART RX bytes and enable RX-ready interrupt into PLIC.
    while ((mmio.read64(active_uart_base + platform.uart.status) & platform.uart.status_rx_ready_mask) != 0) {
        _ = mmio.read64(active_uart_base + platform.uart.data);
    }
    mmio.write64(
        active_uart_base + platform.uart.irq_clear,
        platform.uart.irq_clear_rx_overrun_mask | platform.uart.irq_clear_frame_error_mask,
    );
    mmio.write64(active_uart_base + platform.uart.irq_enable, platform.uart.irq_enable_rx_ready_mask);

    // Enable S-mode external + timer (+ software) interrupts globally.
    arch.setSieBits(arch.sie_seie_mask | arch.sie_stie_mask | arch.sie_ssie_mask);
    arch.enableGlobalInterrupts();

    // 7. Tickless OpenSBI `TIME` + `STIP` + `WFI` self-test (200 us).
    timer_queue = timer.DefaultQueue.init();
    const oneshot_delay = timer.usToTicks(200, active_timebase_hz);
    _ = timer_queue.scheduleAfter(arch.readTime(), oneshot_delay, &onOneshotSelfTest, 0) catch {
        @panic("oneshot timer schedule failed");
    };
    syncOpenSbiTimer();
    while (!oneshot_fired_ptr.*) {
        waitForWork();
        processDueTimers();
    }
    timer_log.info("opensbi_timer=ok wfi_wakes={d}", .{wfi_wake_count_ptr.*});

    // 8. Arm 1 ms periodic heartbeat timer, publish RESULT OK + BOOT_READY, pulse HPS_NOTIFY.
    const heartbeat_period = timer.msToTicks(1, active_timebase_hz);
    _ = timer_queue.schedulePeriodic(arch.readTime(), heartbeat_period, &onHeartbeatTimer, 0) catch {
        @panic("heartbeat timer schedule failed");
    };
    syncOpenSbiTimer();

    dyn_result.writeDdrEvidence(
        arch.currentPc(),
        arch.readSp(),
        handles.layout.heap.base,
        handles.layout.heap.size,
    );
    dyn_result.writeOk();

    var boot_evt: [8]u8 = undefined;
    std.mem.writeInt(u64, &boot_evt, arch.readTime(), .little);
    _ = ipc_channel.sendEvent(ipc.op_evt_boot_ready, &boot_evt) catch @panic("ipc boot event fault");
    _ = ipc_channel.takeNotifyPending();
    notifyHpsDirect();

    boot_log.info(
        "READY hart={d} pc=0x{x} sp=0x{x} satp=0x{x}",
        .{ hartid, arch.currentPc(), arch.readSp(), arch.readSatp() },
    );

    // 9. Main S-mode event loop (PLIC SEIP + OpenSBI STIP + IPC v2 + WFI).
    var logged_rx: u64 = 0;
    while (true) {
        if (!handles.stack_guard.isIntact()) {
            @panic("stack guard corrupted");
        }
        processDueTimers();

        if (pending_usb_tx_flag_ptr.*) {
            const mbox_seq = pending_usb_tx.mbox_seq;
            const buf_offset = pending_usb_tx.buf_offset;
            const len = pending_usb_tx.len;
            const cookie = pending_usb_tx.cookie;
            pending_usb_tx_flag_ptr.* = false;

            const max_buf = platform.m2s_events.usb_tx_buf_size;
            if (len >= 1 and len <= max_buf and buf_offset <= (max_buf - len)) {
                const usb_base = active_shared_bram_base +
                    (platform.m2s_events.base - platform.reserved_base) +
                    platform.m2s_events.usb_tx_buf_offset;
                var hash: u64 = m2s_events.fnv1a_offset_basis;
                var i: u64 = 0;
                while (i < len) : (i += 1) {
                    const b = mmio.read8(usb_base + buf_offset + i);
                    hash ^= b;
                    hash *%= m2s_events.fnv1a_prime;
                }
                usb_tx_event_seq +%= 1;
                if (usb_tx_event_seq == 0) usb_tx_event_seq = 1;
                _ = ipc_channel.sendUsbTxDone(usb_tx_event_seq, mbox_seq, cookie, len, hash) catch {
                    @panic("ipc usb_tx_done fault");
                };
                irq_log.info(
                    "usb_tx done seq={d} mbox={d} cookie=0x{x} len={d} fnv=0x{x}",
                    .{ usb_tx_event_seq, mbox_seq, cookie, len, hash },
                );
            }
        }

        var heartbeat_ticked = false;
        if (heartbeat_evt_due_ptr.*) {
            heartbeat_evt_due_ptr.* = false;
            heartbeat_ticked = true;
            var hb_evt: [16]u8 = undefined;
            std.mem.writeInt(u64, hb_evt[0..8], arch.readTime(), .little);
            std.mem.writeInt(u64, hb_evt[8..16], heartbeat_ptr.*, .little);
            _ = ipc_channel.sendEvent(ipc.op_evt_heartbeat, &hb_evt) catch @panic("ipc hb event fault");
        }

        if (ipc_rx_due_ptr.* or (heartbeat_ticked and ipc_channel.isBackpressureStalled())) {
            ipc_rx_due_ptr.* = false;
            const now = arch.readTime();
            const notify_from_poll = ipc_channel.poll(
                now,
                active_timebase_hz,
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
            syncOpenSbiTimer();
            if (notify_from_poll) {
                notifyHpsDirect();
            }
        }

        if (ipc_channel.takeNotifyPending()) {
            notifyHpsDirect();
        }

        while (popUartRxByte()) |byte| {
            logged_rx +%= 1;
            irq_log.info("uart rx=0x{x} count={d}", .{ byte, logged_rx });
        }

        waitForWork();
    }
}
