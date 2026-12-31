// sw/bootloader/bootloader.zig -- freestanding Zig RV64 bootloader + resident
// M-mode monitor for S-mode kernels (satp=Bare, NO MMU).
//
// Boot sequence:
//   1. Publish CORE_READY, enable MEIE, sleep in WFI.
//   2. On mailbox doorbell: validate CMD_BOOT in DDR3 [0x8000_0000, 0x8400_0000),
//      issue CACHE_CTRL.CMD.INVAL_ALL.
//   3. If REQ_META[31:8] & BOOT_FLAG_OPENSBI != 0 (OpenSBI triple-stage):
//        clear CLINT/PMP/delegations/MIE/SATP, publish HANDOFF / CORE_STATUS /
//        ACK / HPS_NOTIFY, execute FENCE.I, and jump in M-mode to entry_pc
//        (0x8000_0000) with a0 = 0 (hartid) and a1 = dtb_addr (0x801F_0000 by
//        default, or 0x8000_0000 + ((flags >> 2) << 12) when specified).
//   4. If REQ_META[31:8] & BOOT_FLAG_SMODE == 0 (legacy M-mode payload):
//        publish HANDOFF / CORE_STATUS / ACK / HPS_NOTIFY, jump to entry_pc
//        in M-mode (100% backward compatible with all legacy payloads).
//   5. If REQ_META[31:8] & BOOT_FLAG_SMODE != 0 (legacy S-mode kernel):
//        initialize M->S SPSC event queue in BRAM [0x4800, 0x5000), configure
//        8-entry NAPOT PMP (M-only BRAM boot/monitor, mailbox, CLINT; S/U RW
//        no-X shared BRAM + UART + CACHE_CTRL; S/U RWX 64 MiB DDR3), configure
//        medeleg=0x01FF and mideleg=0x0222, install resident monitorTrapEntry
//        with mscratch=0x4000 (2 KiB M-stack), publish HANDOFF / CORE_STATUS /
//        ACK / HPS_NOTIFY, and execute MRET into S-mode!
//
// Resident M-mode monitor (active while S-mode runs):
//   - Owns ingrid_mailbox (0x20000), ingrid_clint (0x20200), boot/monitor BRAM
//     (0x0000..0x3FFF), and the producer side of m2s_events (0x4800..0x4FFF).
//   - NEVER reads or consumes S-mode's IPC v2 rings (0x5000..0x7FFF).
//   - Services S->M ECALL SBI (PING, GET_TIME, SET_TIMER, NOTIFY_HPS,
//     GET_MONITOR_STATS), MTI -> STIP timer injection, and MEI mailbox/UART-RX
//     classification into m2s_events + mip.SSIP = 1.
//
// All mutable state lives in .bss (zero-initialized on warm restart); .data
// and .sdata remain empty (enforced by link.ld and check_rv64i.py).

const std = @import("std");
const firmware = @import("firmware");
const platform = firmware.platform;
const arch = firmware.arch;
const cache_ctrl = firmware.cache_ctrl;
const clint = firmware.clint;
const mailbox = firmware.mailbox;
const mmio = firmware.mmio;
const pmp = firmware.pmp;
const uart = firmware.uart;

const m2s = platform.m2s_events;
const sbi = platform.sbi;

/// Boot mode flag bit 1 in REQ_META[31:8]: clean M-mode jump to OpenSBI
/// (`a0 = 0` hartid, `a1 = dtb_addr`, `a2 = 0`).
/// Optional upper bits `flags >> 2` encode a 4 KiB-aligned DDR3 page offset
/// for the DTB (`0` => default `0x801F_0000`).
const boot_flag_opensbi: u64 = 1 << 1;
const opensbi_default_dtb_addr: u64 = platform.ddr_core_base + 0x001F_0000;

// ---------------------------------------------------------------------------
// Resident M-mode monitor state (.bss only -- zeroed on every warm restart)
// ---------------------------------------------------------------------------

var m_prod_idx: usize = 0;
var m_next_event_seq: u32 = 0; // 0 => initialized to 1 on S-mode launch
var m_ipc_epoch: u64 = 0;
var m_prod_count: u64 = 0;
var m_overflow_count: u64 = 0;
var m_malformed_count: u64 = 0;
var m_last_mbox_seq: u64 = 0;
var m_trap_count: u64 = 0;
var m_irq_count: u64 = 0;

/// Full 31-GPR + CSR snapshot saved on the 2 KiB M-mode stack (288 B, 16 B aligned).
const MonitorTrapFrame = extern struct {
    regs: [32]u64,
    mepc: u64,
    mstatus: u64,
    mcause: u64,
    mtval: u64,
};

comptime {
    if (@sizeOf(MonitorTrapFrame) != 288) @compileError("MonitorTrapFrame size mismatch");
    if (@offsetOf(MonitorTrapFrame, "mepc") != 256) @compileError("mepc offset mismatch");
    if (@offsetOf(MonitorTrapFrame, "mstatus") != 264) @compileError("mstatus offset mismatch");
    if (@offsetOf(MonitorTrapFrame, "mcause") != 272) @compileError("mcause offset mismatch");
    if (@offsetOf(MonitorTrapFrame, "mtval") != 280) @compileError("mtval offset mismatch");
}

// ---------------------------------------------------------------------------
// Warm-restart startup (.text.entry at byte address 0)
// ---------------------------------------------------------------------------

const startup_asm = std.fmt.comptimePrint(
    "li sp, {d}\n"
        ++ "la t0, __bss_start\n"
        ++ "la t1, __bss_end\n"
        ++ "1:\n"
        ++ "bgeu t0, t1, 2f\n"
        ++ "sd zero, 0(t0)\n"
        ++ "addi t0, t0, 8\n"
        ++ "j 1b\n"
        ++ "2:\n"
        ++ "la t0, trap_handler\n"
        ++ "csrw mtvec, t0\n"
        ++ "call bootMain",
    .{@as(u64, platform.boot_stack_top)},
);

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (startup_asm);
}

inline fn zeroRegion64(base: u64, size: u64) void {
    comptime {
        if (base % 8 != 0 or size % 8 != 0) {
            @compileError("shared RAM clear region must be 8-byte aligned");
        }
    }
    var off: u64 = 0;
    while (off < size) : (off += 8) {
        mmio.write64(base + off, 0);
    }
}

fn initBootPlicContextM() void {
    // Route mailbox (source 1) and UART (source 2) to Context 0 (M-mode MEIP)
    // so stage-0 WFI and the legacy resident M-mode monitor wake on doorbells/RX.
    const base = platform.plic.base;
    mmio.write32(base + platform.plic.priority_base + @as(u64, platform.plic.irq_mailbox) * 4, 1);
    mmio.write32(base + platform.plic.priority_base + @as(u64, platform.plic.irq_uart) * 4, 1);
    const mask: u32 = (@as(u32, 1) << @intCast(platform.plic.irq_mailbox))
        | (@as(u32, 1) << @intCast(platform.plic.irq_uart));
    mmio.write32(base + platform.plic.enable_m, mask);
    mmio.write32(base + platform.plic.threshold_m, 0);
}

fn clearBootPlicContextM() void {
    const base = platform.plic.base;
    mmio.write32(base + platform.plic.enable_m, 0);
    mmio.write32(base + platform.plic.priority_base + @as(u64, platform.plic.irq_mailbox) * 4, 0);
    mmio.write32(base + platform.plic.priority_base + @as(u64, platform.plic.irq_uart) * 4, 0);
}

export fn bootMain() callconv(.c) noreturn {
    zeroRegion64(@as(u64, platform.handoff.base), @as(u64, platform.handoff.size));
    zeroRegion64(@as(u64, platform.result.base), @as(u64, platform.result.size));
    // Clear stale M->S and IPC v2 magics so HPS never observes leftover S-mode
    // queues or rings across warm restarts before the new kernel initializes them.
    mmio.write64(m2s.base + m2s.hdr_magic, 0);
    mmio.write64(platform.ipc.base, 0);
    initBootPlicContextM();
    mailbox.publishReady();
    arch.enableMieMeie();
    while (true) {
        arch.enableMstatusMie();
        arch.wfi();
    }
}

// ---------------------------------------------------------------------------
// M->S SPSC Event Queue Producer (0x4800..0x4FFF; M produces, S consumes)
// ---------------------------------------------------------------------------

fn initM2sQueue() void {
    m_prod_idx = 0;
    m_next_event_seq = 1;
    m_ipc_epoch = 0;
    m_prod_count = 0;
    m_overflow_count = 0;
    m_malformed_count = 0;
    m_last_mbox_seq = 0;
    m_trap_count = 0;
    m_irq_count = 0;

    // Clear magic first so neither HPS nor S observes half-initialized state.
    mmio.write64(m2s.base + m2s.hdr_magic, 0);
    var off: u64 = 8;
    while (off < m2s.header_size) : (off += 8) {
        mmio.write64(m2s.base + off, 0);
    }
    mmio.write64(m2s.base + m2s.hdr_version, m2s.version);
    mmio.write64(m2s.base + m2s.hdr_slot_count, m2s.slot_count);
    mmio.write64(m2s.base + m2s.hdr_slot_size, m2s.slot_size);

    // Mark all 16 slots FREE (atomic 32-bit owner at offset 0).
    var i: u64 = 0;
    while (i < m2s.slot_count) : (i += 1) {
        const slot_base = m2s.base + m2s.slots_offset + i * m2s.slot_size;
        mmio.write32(slot_base + m2s.slot_owner, m2s.owner_free);
        mmio.write32(slot_base + m2s.slot_event_id, 0);
        mmio.write32(slot_base + m2s.slot_event_seq, 0);
        mmio.write32(slot_base + m2s.slot_mbox_seq, 0);
    }

    // Publish magic LAST once header and all slots are clean.
    mmio.write64(m2s.base + m2s.hdr_magic, m2s.magic);
}

fn enqueueM2sEvent(
    event_id: u16,
    flags: u16,
    mbox_seq: u32,
    arg0: u64,
    arg1: u64,
    arg2: u64,
    inline_bytes: ?[]const u8,
) void {
    const slot_base = m2s.base + m2s.slots_offset + (@as(u64, @intCast(m_prod_idx)) * m2s.slot_size);
    if (mmio.read32(slot_base + m2s.slot_owner) != m2s.owner_free) {
        // Queue full: never overwrite unconsumed S-mode slots.
        m_overflow_count +%= 1;
        mmio.write64(m2s.base + m2s.hdr_overflow_count, m_overflow_count);
        arch.setMipSsip();
        return;
    }

    const seq = m_next_event_seq;
    m_next_event_seq +%= 1;
    if (m_next_event_seq == 0) m_next_event_seq = 1;

    const id_flags: u32 = @as(u32, event_id) | (@as(u32, flags) << 16);
    mmio.write32(slot_base + m2s.slot_event_id, id_flags);
    mmio.write32(slot_base + m2s.slot_event_seq, seq);
    mmio.write32(slot_base + m2s.slot_mbox_seq, mbox_seq);
    mmio.write64(slot_base + m2s.slot_arg0, arg0);
    mmio.write64(slot_base + m2s.slot_arg1, arg1);
    mmio.write64(slot_base + m2s.slot_arg2, arg2);
    mmio.write64(slot_base + m2s.slot_timestamp, clint.readMtime());

    // Write inline_data[0..16] (zero-padded).
    var k: usize = 0;
    const src_len: usize = if (inline_bytes) |b| @min(b.len, 16) else 0;
    while (k < 16) : (k += 1) {
        const byte: u8 = if (k < src_len) inline_bytes.?[k] else 0;
        mmio.write8(slot_base + m2s.slot_inline_data + @as(u64, @intCast(k)), byte);
    }

    m_prod_idx = (m_prod_idx + 1) & @as(usize, @intCast(m2s.slot_count - 1));
    m_prod_count +%= 1;
    mmio.write64(m2s.base + m2s.hdr_prod_count, m_prod_count);

    // Publish owner = READY LAST so S-mode never observes a half-written slot.
    mmio.write32(slot_base + m2s.slot_owner, m2s.owner_ready);
    arch.setMipSsip();
}

// ---------------------------------------------------------------------------
// S-Mode PMP, Delegation & Launch (BOOT_FLAG_SMODE)
// ---------------------------------------------------------------------------

fn configureSModePmp() void {
    // 7 exact naturally-aligned NAPOT entries (L=0 so M-mode keeps full RWX;
    // PMP applies identically to S and U, isolating M from S/U).
    //   0: [0x0000_0000, 0x0000_4000) BRAM boot/monitor  -> M-only (RWX=0)
    //   1: [0x0000_4000, 0x0000_8000) BRAM shared        -> S/U RW no-X
    //   2: [0x0002_0000, 0x0002_0100) ingrid_mailbox     -> M-only (RWX=0)
    //   3: [0x0002_0100, 0x0002_0200) ingrid_uart        -> S/U RW no-X
    //   4: [0x0002_0200, 0x0002_0300) ingrid_clint       -> M-only (RWX=0)
    //   5: [0x0002_0300, 0x0002_0400) ingrid_cache_ctrl  -> S/U RW no-X
    //   6: [0x8000_0000, 0x8400_0000) DDR3 main memory   -> S/U RWX
    //   7: OFF (spare; all other physical addresses default-denied to S/U).
    pmp.writePmpcfg0(0);
    pmp.writePmpaddr(0, pmp.napotAddr(platform.boot_base, platform.boot_size));
    pmp.writePmpaddr(1, pmp.napotAddr(platform.reserved_base, platform.reserved_size));
    pmp.writePmpaddr(2, pmp.napotAddr(platform.mbox.base, platform.mbox.core_span));
    pmp.writePmpaddr(3, pmp.napotAddr(platform.uart.base, platform.uart.core_span));
    pmp.writePmpaddr(4, pmp.napotAddr(platform.clint.base, platform.clint.core_span));
    pmp.writePmpaddr(5, pmp.napotAddr(platform.cache_ctrl.base, platform.cache_ctrl.core_span));
    pmp.writePmpaddr(6, pmp.napotAddr(platform.ddr_core_base, platform.ddr_size));
    pmp.writePmpaddr(7, 0);

    const cfg: u64 =
        (@as(u64, pmp.cfgByte(pmp.mode_napot, false, false, false, false)) << 0)
        | (@as(u64, pmp.cfgByte(pmp.mode_napot, true, true, false, false)) << 8)
        | (@as(u64, pmp.cfgByte(pmp.mode_napot, false, false, false, false)) << 16)
        | (@as(u64, pmp.cfgByte(pmp.mode_napot, true, true, false, false)) << 24)
        | (@as(u64, pmp.cfgByte(pmp.mode_napot, false, false, false, false)) << 32)
        | (@as(u64, pmp.cfgByte(pmp.mode_napot, true, true, false, false)) << 40)
        | (@as(u64, pmp.cfgByte(pmp.mode_napot, true, true, true, false)) << 48);
    pmp.writePmpcfg0(cfg);
}

fn launchSupervisorMode(req: mailbox.BootRequest, reason: u64) noreturn {
    initM2sQueue();
    clint.disarmTimer();
    clint.clearSoftwareInterrupt();
    configureSModePmp();

    // Delegate sync exceptions 0..8 (incl. U-mode ECALL=8) to S-mode; keep
    // S-mode ECALL (9) and M-mode ECALL (11) in M-mode for the SBI monitor.
    arch.writeMedeleg(0x01FF);
    // Delegate SSIP (1), STIP (5), SEIP (9) to S-mode.
    arch.writeMideleg(0x0222);

    // Zicntr: enable cycle/time/instret (CY|TM|IR) for S-mode; leave U-mode
    // disabled unless S-mode kernel explicitly opts in via scounteren.
    arch.writeMcountinhibit(0);
    arch.writeMcounteren(arch.counteren_cy_tm_ir_mask);
    arch.writeScounteren(0);

    // Clean S-mode CSR state (Bare-only satp=0; interrupts masked until kernel installs stvec).
    arch.writeStvec(0);
    arch.writeSscratch(0);
    arch.writeSepc(0);
    arch.writeScause(0);
    arch.writeStval(0);
    arch.writeSie(0);
    arch.writeSatp(0);
    arch.writeMip(0);

    // Install resident M-mode monitor trap vector & dedicated 2 KiB M-stack top.
    arch.writeMscratch(@as(u64, platform.boot_stack_top));
    arch.setTrapVector(@intFromPtr(&monitorTrapEntry) & ~@as(u64, 0x3));
    arch.writeMie(arch.mie_meie_mask);

    // Publish HANDOFF, CORE_STATUS=Accepted, ACK, and HPS_NOTIFY before MRET.
    mailbox.publishBootResult(req, true, reason);
    arch.enterSupervisorMode(req.entry_pc);
}

// ---------------------------------------------------------------------------
// OpenSBI M-Mode Handoff (BOOT_FLAG_OPENSBI)
// ---------------------------------------------------------------------------

fn resolveOpenSbiDtbAddr(flags: u64) ?u64 {
    const page_off = flags >> 2;
    if (page_off == 0) return opensbi_default_dtb_addr;
    // 64 MiB DDR3 = 0x4000 4 KiB pages (14 bits); reject out-of-window offsets.
    if (page_off >= (platform.ddr_size >> 12)) return null;
    return platform.ddr_core_base + (page_off << 12);
}

fn handoffToOpenSbi(entry: u64, dtb_addr: u64) noreturn {
    asm volatile (
        std.fmt.comptimePrint("li sp, {d}\n", .{@as(u64, platform.boot_stack_top)})
            ++ "fence.i\n"
            ++ "jr t0"
        :
        : [entry] "{x5}" (entry),
          [_a0] "{x10}" (@as(u64, 0)),
          [_a1] "{x11}" (dtb_addr),
          [_a2] "{x12}" (@as(u64, 0)),
        : .{ .sp = true, .memory = true }
    );
    unreachable;
}

fn launchOpenSbi(req: mailbox.BootRequest, reason: u64, dtb_addr: u64) noreturn {
    clearBootPlicContextM();
    clint.disarmTimer();
    clint.clearSoftwareInterrupt();
    pmp.writePmpcfg0(0);
    arch.writeMedeleg(0);
    arch.writeMideleg(0);
    arch.writeMie(0);
    arch.writeMip(0);
    arch.writeMscratch(0);
    arch.writeStvec(0);
    arch.writeSscratch(0);
    arch.writeSepc(0);
    arch.writeScause(0);
    arch.writeStval(0);
    arch.writeSie(0);
    arch.writeSatp(0);
    arch.writeMstatus(0);

    // Publish HANDOFF, CORE_STATUS=Accepted, ACK, and HPS_NOTIFY before jumping
    // into OpenSBI in M-mode (`a0 = 0` hartid, `a1 = dtb_addr`).
    mailbox.publishBootResult(req, true, reason);
    handoffToOpenSbi(req.entry_pc, dtb_addr);
}

// ---------------------------------------------------------------------------
// Resident M-Mode Monitor Trap Entry & Dispatcher
// ---------------------------------------------------------------------------

export fn monitorTrapEntry() align(4) callconv(.naked) noreturn {
    asm volatile (
        \\csrrw sp, mscratch, sp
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
        \\csrr t0, mscratch
        \\sd t0,   16(sp)
        \\addi t0, sp, 288
        \\csrw mscratch, t0
        \\csrr t0, mepc
        \\sd t0,   256(sp)
        \\csrr t0, mstatus
        \\sd t0,   264(sp)
        \\csrr t0, mcause
        \\sd t0,   272(sp)
        \\csrr t0, mtval
        \\sd t0,   280(sp)
        \\mv a0, sp
        \\call monitorTrapDispatch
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

fn handleMonitorMailbox() void {
    const raw_irq = mailbox.readIrqStatus();
    if (!mailbox.pending(raw_irq)) return;

    const seq = raw_irq >> platform.mbox.irq_pending_seq_shift;
    const req = mailbox.readRequest();
    const cmd = mailbox.requestCmd(req.req_meta);
    const flags = mailbox.requestFlags(req.req_meta);

    m_last_mbox_seq = seq;
    mmio.write64(m2s.base + m2s.hdr_last_mbox_seq, m_last_mbox_seq);

    if (cmd == platform.mbox.cmd_boot) {
        // Preserve boot protection: reject stray CMD_BOOT with PAYLOAD_ACTIVE.
        mailbox.rejectPayloadActive();
        return;
    }

    if (cmd == platform.mbox.cmd_ipc) {
        // Coalesced IPC v2 wakeup: ACK doorbell, bump epoch, raise SSIP.
        // M-mode NEVER reads or consumes 0x5000..0x7FFF!
        mailbox.ackSeq(seq);
        m_ipc_epoch +%= 1;
        mmio.write64(m2s.base + m2s.hdr_ipc_doorbell_epoch, m_ipc_epoch);
        arch.setMipSsip();
        return;
    }

    if (cmd == platform.mbox.cmd_event) {
        // Always ACK hardware doorbell first so mailbox never stalls.
        mailbox.ackSeq(seq);

        // Only M2S_EVENT_USB_TX_DATA (2) is accepted over CMD_EVENT;
        // 0, M2S_EVENT_UART_RX (3), and all other IDs are rejected as malformed.
        // Staging mapping: IMG_BASE = arg0 (buf_offset), IMG_LEN = arg1 (len),
        // ENTRY_PC = arg2 (transfer_cookie). No executable pointers allowed.
        const buf_offset = req.img_base;
        const len = req.img_len;
        const cookie = req.entry_pc;
        const id_ok = flags == @as(u64, m2s.event_usb_tx_data);
        const len_ok = (len >= 1) and (len <= m2s.usb_tx_buf_size);
        const off_ok = len_ok and (buf_offset <= (m2s.usb_tx_buf_size - len));
        if (!id_ok or !off_ok) {
            m_malformed_count +%= 1;
            mmio.write64(m2s.base + m2s.hdr_malformed_count, m_malformed_count);
            return;
        }
        enqueueM2sEvent(
            m2s.event_usb_tx_data,
            0,
            @truncate(seq),
            buf_offset,
            len,
            cookie,
            null,
        );
        return;
    }

    // Unknown runtime mailbox command: ACK and count malformed.
    mailbox.ackSeq(seq);
    m_malformed_count +%= 1;
    mmio.write64(m2s.base + m2s.hdr_malformed_count, m_malformed_count);
}

fn handleMonitorUartRx() void {
    var rx_buf: [16]u8 = @splat(0);
    var count: usize = 0;
    while (count < rx_buf.len) {
        if ((uart.readStatus() & platform.uart.status_rx_ready_mask) == 0) break;
        rx_buf[count] = uart.readByte();
        count += 1;
    }
    const pending_err = uart.readIrqPending() & (platform.uart.irq_pending_rx_overrun_mask | platform.uart.irq_pending_frame_error_mask);
    if (pending_err != 0) {
        uart.clearErrors(pending_err);
    }
    if (count > 0) {
        enqueueM2sEvent(
            m2s.event_uart_rx,
            @intCast(count),
            0,
            @as(u64, @intCast(count)),
            0,
            0,
            rx_buf[0..count],
        );
    }
}

export fn monitorTrapDispatch(frame: *MonitorTrapFrame) callconv(.c) void {
    m_trap_count +%= 1;
    const cause = frame.mcause;

    if (cause == arch.cause_ecall_from_s_mode) {
        const fid = frame.regs[17]; // a7
        const arg0 = frame.regs[10]; // a0
        const arg1 = frame.regs[11]; // a1
        frame.mepc += 4;

        if (fid == sbi.fid_ping) {
            frame.regs[10] = arg0 +% arg1;
            frame.regs[11] = 0;
        } else if (fid == sbi.fid_get_time) {
            frame.regs[10] = clint.readMtime();
            frame.regs[11] = 0;
        } else if (fid == sbi.fid_set_timer) {
            clint.writeMtimecmp(arg0);
            arch.clearMipStip();
            if (arg0 == std.math.maxInt(u64)) {
                arch.disableMieMtie();
            } else {
                arch.enableMieMtie();
            }
            frame.regs[10] = 0;
            frame.regs[11] = 0;
        } else if (fid == sbi.fid_notify_hps) {
            mailbox.notifyHps();
            frame.regs[10] = 0;
            frame.regs[11] = 0;
        } else if (fid == sbi.fid_get_monitor_stats) {
            frame.regs[10] = m_trap_count;
            frame.regs[11] = m_irq_count;
        } else {
            frame.regs[10] = std.math.maxInt(u64);
            frame.regs[11] = 0;
        }
        return;
    }

    if (cause == arch.machine_timer_cause) {
        m_irq_count +%= 1;
        // Mask MTI until S-mode calls SBI_SET_TIMER, and inject STIP.
        arch.disableMieMtie();
        arch.setMipStip();
        return;
    }

    if (cause == arch.machine_external_cause) {
        m_irq_count +%= 1;
        while (true) {
            var serviced = false;
            if (mailbox.pending(mailbox.readIrqStatus())) {
                handleMonitorMailbox();
                serviced = true;
            }
            if (uart.hasActive()) {
                handleMonitorUartRx();
                serviced = true;
            }
            if (!serviced) break;
        }
        return;
    }

    // Unexpected non-delegated M-mode trap: publish diagnostic and park safely.
    mailbox.publishUnexpectedTrap();
    arch.sleepForever();
}

// ---------------------------------------------------------------------------
// Boot-phase direct-mode trap handler (4-byte aligned .text.handler)
// ---------------------------------------------------------------------------

export fn trap_handler() linksection(".text.handler") callconv(.c) noreturn {
    if (arch.readMcause() == arch.machine_external_cause) {
        while (true) {
            const irq_status = mailbox.readIrqStatus();
            if (mailbox.pending(irq_status)) {
                mailbox.markBootBusy();
                const req = mailbox.readRequest();
                const reason = mailbox.validateRequest(req);
                const accepted = reason == @as(u64, platform.boot_reason.none);
                if (accepted) {
                    const flags = mailbox.requestFlags(req.req_meta);
                    if ((flags & boot_flag_opensbi) != 0) {
                        if ((flags & platform.mbox.boot_flag_smode) != 0) {
                            mailbox.publishBootResult(req, false, @as(u64, platform.boot_reason.bad_command));
                            continue;
                        }
                        const dtb_addr = resolveOpenSbiDtbAddr(flags) orelse {
                            mailbox.publishBootResult(req, false, @as(u64, platform.boot_reason.bad_image));
                            continue;
                        };
                        cache_ctrl.invalidateAll();
                        launchOpenSbi(req, reason, dtb_addr);
                    }
                    // Invalidate L1 cache before jumping to newly staged DDR
                    // payload (clears valid mask with zero DDR traffic).
                    cache_ctrl.invalidateAll();
                    if ((flags & platform.mbox.boot_flag_smode) != 0) {
                        launchSupervisorMode(req, reason);
                    }
                }
                mailbox.publishBootResult(req, accepted, reason);
                if (accepted) {
                    arch.handoffTo(req.entry_pc);
                }
                continue;
            }
            if (uart.hasActive()) {
                _ = uart.serviceActive(false);
                continue;
            }
            break;
        }
        arch.mretBoot();
    } else {
        mailbox.publishUnexpectedTrap();
        arch.mretBoot();
    }
}
