// sw/umode-payload/umode-payload.zig -- U-mode + PMP end-to-end smoke payload.
//
// Boots in M-mode, installs a trap handler, and configures eight PMP entries:
//   entry 0 OFF (pmpaddr0 = TOR lower bound for entry 1)
//   entry 1 TOR RX  [__umode_text_start, __umode_text_end)
//   entry 2 OFF (pmpaddr2 = TOR lower bound for entry 3)
//   entry 3 TOR RW  [__umode_data_start, __umode_data_end)
//   entry 4 NAPOT locked deny [0x6000, 0x7000) protected kernel BRAM
//   entry 5 OFF (pmpaddr5 = TOR lower bound for entry 6)
//   entry 6 TOR deny [0x20000, 0x30000) mailbox/UART/CLINT MMIO
//   entry 7 OFF
// Default for unmatched addresses is M-mode allow / U-mode deny.
//
// Drops to U-mode via MRET (mstatus.MPP=U), then exercises:
//   - allowed U-mode data store/load in .umode_data;
//   - U-mode ECALL -> cause 8;
//   - denied U-mode load/store on protected BRAM (0x6000) -> causes 5/7;
//   - denied U-mode load/store on UART DATA MMIO (0x20100) -> causes 5/7;
//   - denied U-mode M-CSR write (csrw mscratch) -> cause 2, no write;
//   - denied U-mode MRET and WFI -> cause 2;
//   - denied U-mode instruction fetch at 0x4200 -> cause 1.
// The M-mode trap handler validates each cause/mtval/mepc and advances
// mepc+4 back to U-mode for resumable stages. The final denied fetch trap
// writes RESULT magic INGRIDOK and counter 9, then parks in M-mode WFI with
// mie=0 so no further Avalon transactions occur.

const std = @import("std");
const firmware = @import("firmware");
const arch = firmware.arch;
const evidence = firmware.evidence;
const platform = firmware.platform;
const pmp = firmware.pmp;

extern const __umode_text_start: u8;
extern const __umode_text_end: u8;

// U-mode RW data region (dedicated linker section, M-zeroed at startup).
export var user_data: [8]u64 align(16) linksection(".umode_data") = [_]u64{ 0, 0, 0, 0, 0, 0, 0, 0 };

// M-mode-only handler state; not inside any U-mode PMP entry.
var stage_storage: u64 = 0;
const stage_ptr: *volatile u64 = @ptrCast(&stage_storage);

const PROTECTED_BRAM: u64 = 0x6000;
const UART_DATA: u64 = 0x20100;
const DENIED_FETCH_TARGET: u64 = 0x4200;
const MSCRATCH_SENTINEL: u64 = 0x1234;
const CSRRW_X0_MSCRATCH_T1: u64 = 0x34031073;
const MRET_INSN: u64 = 0x30200073;
const WFI_INSN: u64 = 0x10500073;
const EXPECTED_STAGES: u64 = 9;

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
        ++ "call payloadMain",
    .{@as(u64, platform.boot_stack_top)},
);

export fn _start() linksection(".text.entry") callconv(.naked) noreturn {
    asm volatile (startup_asm);
}

// U-mode entry point in the dedicated RX PMP region. All U-mode instructions
// live here; each faulting instruction is resumed at mepc+4 by the M handler
// (or the final denied fetch enters the M handler and completes the test).
export fn user_entry() linksection(".umode_text") callconv(.naked) noreturn {
    asm volatile (
        // Allowed U-mode RW data store then load; mismatch traps as EBREAK
        // (unexpected cause 3 -> panic).
        "la t0, __umode_data_start\n"
        ++ "li t1, 0x12345678\n"
        ++ "sd t1, 0(t0)\n"
        ++ "ld t2, 0(t0)\n"
        ++ "beq t2, t1, 1f\n"
        ++ "ebreak\n"
        ++ "1:\n"
        // Stage 0: U-mode ECALL -> cause 8.
        ++ "ecall\n"
        // Stage 1: denied U load protected BRAM -> cause 5.
        ++ "li t0, 0x6000\n"
        ++ "ld t1, 0(t0)\n"
        // Stage 2: denied U store protected BRAM -> cause 7.
        ++ "li t0, 0x6000\n"
        ++ "sd t1, 0(t0)\n"
        // Stage 3: denied U load UART DATA MMIO -> cause 5.
        ++ "li t0, 0x20100\n"
        ++ "ld t1, 0(t0)\n"
        // Stage 4: denied U store UART DATA MMIO -> cause 7.
        ++ "li t0, 0x20100\n"
        ++ "sd t1, 0(t0)\n"
        // Stage 5: denied U M-CSR write -> cause 2, no mscratch write.
        ++ "li t1, 0\n"
        ++ "csrw mscratch, t1\n"
        // Stage 6: denied U MRET -> cause 2.
        ++ "mret\n"
        // Stage 7: denied U WFI -> cause 2.
        ++ "wfi\n"
        // Stage 8: denied U instruction fetch at 0x4200 -> cause 1; the
        // handler validates and publishes PASS.
        ++ "li t0, 0x4200\n"
        ++ "jalr x0, 0(t0)\n"
        ++ "j .\n"
    );
}

// M-mode trap handler: save caller-saved register context, dispatch, restore,
// and MRET back to U. Final PASS/panic path never returns (WFI sleep).
export fn umode_trap_handler() linksection(".text.handler") callconv(.naked) noreturn {
    asm volatile (
        "addi sp, sp, -128\n"
        ++ "sd ra, 0(sp)\n"
        ++ "sd t0, 8(sp)\n"
        ++ "sd t1, 16(sp)\n"
        ++ "sd t2, 24(sp)\n"
        ++ "sd t3, 32(sp)\n"
        ++ "sd t4, 40(sp)\n"
        ++ "sd t5, 48(sp)\n"
        ++ "sd t6, 56(sp)\n"
        ++ "sd a0, 64(sp)\n"
        ++ "sd a1, 72(sp)\n"
        ++ "sd a2, 80(sp)\n"
        ++ "sd a3, 88(sp)\n"
        ++ "sd a4, 96(sp)\n"
        ++ "sd a5, 104(sp)\n"
        ++ "sd a6, 112(sp)\n"
        ++ "sd a7, 120(sp)\n"
        ++ "call umode_trap_dispatch\n"
        ++ "ld ra, 0(sp)\n"
        ++ "ld t0, 8(sp)\n"
        ++ "ld t1, 16(sp)\n"
        ++ "ld t2, 24(sp)\n"
        ++ "ld t3, 32(sp)\n"
        ++ "ld t4, 40(sp)\n"
        ++ "ld t5, 48(sp)\n"
        ++ "ld t6, 56(sp)\n"
        ++ "ld a0, 64(sp)\n"
        ++ "ld a1, 72(sp)\n"
        ++ "ld a2, 80(sp)\n"
        ++ "ld a3, 88(sp)\n"
        ++ "ld a4, 96(sp)\n"
        ++ "ld a5, 104(sp)\n"
        ++ "ld a6, 112(sp)\n"
        ++ "ld a7, 120(sp)\n"
        ++ "addi sp, sp, 128\n"
        ++ "mret\n"
    );
}

fn fail(stage: u64) noreturn {
    evidence.writeResultCounter(stage);
    evidence.writeResultMagic(evidence.PANIC_MAGIC);
    arch.sleepForever();
}

fn check(condition: bool, stage: u64) void {
    if (!condition) fail(stage);
}

export fn umode_trap_dispatch() callconv(.c) void {
    const cause = arch.readMcause();
    const mepc = arch.readMepc();
    const mtval = arch.readMtval();
    const mstatus = arch.readMstatus();
    const mpp = (mstatus & arch.mstatus_mpp_mask) >> arch.mstatus_mpp_shift;
    const from_u = mpp == arch.privilege_mode_u;
    const stage = stage_ptr.*;

    // Every expected trap here comes from U-mode; trap entry must also have
    // cleared MIE and saved the old MIE (zero) into MPIE.
    check(from_u, stage);
    check((mstatus & arch.mstatus_mie_mask) == 0, stage);
    check((mstatus & arch.mstatus_mpie_mask) == 0, stage);

    switch (stage) {
        0 => {
            check(cause == arch.cause_ecall_from_u_mode, stage);
            check(mtval == 0, stage);
        },
        1 => {
            check(cause == arch.cause_load_access_fault, stage);
            check(mtval == PROTECTED_BRAM, stage);
        },
        2 => {
            check(cause == arch.cause_store_access_fault, stage);
            check(mtval == PROTECTED_BRAM, stage);
        },
        3 => {
            check(cause == arch.cause_load_access_fault, stage);
            check(mtval == UART_DATA, stage);
        },
        4 => {
            check(cause == arch.cause_store_access_fault, stage);
            check(mtval == UART_DATA, stage);
        },
        5 => {
            check(cause == arch.cause_illegal_instruction, stage);
            check(mtval == CSRRW_X0_MSCRATCH_T1, stage);
            check(arch.readMscratch() == MSCRATCH_SENTINEL, stage);
        },
        6 => {
            check(cause == arch.cause_illegal_instruction, stage);
            check(mtval == MRET_INSN, stage);
        },
        7 => {
            check(cause == arch.cause_illegal_instruction, stage);
            check(mtval == WFI_INSN, stage);
        },
        8 => {
            check(cause == arch.cause_instruction_access_fault, stage);
            check(mepc == DENIED_FETCH_TARGET, stage);
            check(mtval == DENIED_FETCH_TARGET, stage);
            stage_ptr.* = stage + 1;
            evidence.writeResultCounter(EXPECTED_STAGES);
            evidence.writeResultMagicDefault();
            arch.sleepForever();
        },
        else => fail(stage),
    }

    stage_ptr.* = stage + 1;
    arch.writeMepc(mepc + 4);
}

fn configurePmp() void {
    const text_start = @intFromPtr(&__umode_text_start);
    const text_end = @intFromPtr(&__umode_text_end);
    const data_start = @intFromPtr(&user_data);
    const data_end = data_start + @sizeOf(@TypeOf(user_data));

    // Program addresses before cfg0 so the final cfg write (including the
    // locked entry 4) observes the intended address values.
    pmp.writePmpaddr(0, pmp.byteAddressToPmpaddr(text_start));
    pmp.writePmpaddr(1, pmp.byteAddressToPmpaddr(text_end));
    pmp.writePmpaddr(2, pmp.byteAddressToPmpaddr(data_start));
    pmp.writePmpaddr(3, pmp.byteAddressToPmpaddr(data_end));
    pmp.writePmpaddr(4, pmp.napotAddr(PROTECTED_BRAM, 0x1000));
    pmp.writePmpaddr(5, pmp.byteAddressToPmpaddr(0x20000));
    pmp.writePmpaddr(6, pmp.byteAddressToPmpaddr(0x30000));
    pmp.writePmpaddr(7, 0);

    var cfg0: u64 = 0;
    // entry 0 OFF (TOR lower bound pmpaddr0)
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_off, false, false, false, false)) << 0;
    // entry 1 TOR RX user code
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_tor, true, false, true, false)) << 8;
    // entry 2 OFF (TOR lower bound pmpaddr2)
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_off, false, false, false, false)) << 16;
    // entry 3 TOR RW user data
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_tor, true, true, false, false)) << 24;
    // entry 4 locked NAPOT deny protected BRAM page
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_napot, false, false, false, true)) << 32;
    // entry 5 OFF (TOR lower bound pmpaddr5)
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_off, false, false, false, false)) << 40;
    // entry 6 TOR deny MMIO window [0x20000, 0x30000)
    cfg0 |= @as(u64, pmp.cfgByte(pmp.mode_tor, false, false, false, false)) << 48;
    // entry 7 OFF
    pmp.writePmpcfg0(cfg0);
}

export fn payloadMain() callconv(.c) noreturn {
    stage_ptr.* = 0;
    arch.writeMscratch(MSCRATCH_SENTINEL);
    configurePmp();
    arch.setTrapVector(@intFromPtr(&umode_trap_handler));
    // Clear inherited bootloader mie/MIE state; MPP=U, MPIE=0, MIE=0 before
    // MRET, which leaves mstatus.MPP=U, MIE=0, MPIE=1 in U-mode.
    arch.writeMie(0);
    arch.writeMstatus(0);
    arch.enterUserMode(@intFromPtr(&user_entry));
}
