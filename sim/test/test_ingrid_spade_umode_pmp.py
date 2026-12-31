"""Whole-core M/U privilege, trap, interrupt and PMP coverage.

Exercises ``ingrid_spade_core`` with real PMP CSR programming:
  - MPP WARL and MRET into U-mode;
  - U-mode ECALL cause 8 vs M-mode cause 11, U-mode MRET/CSR/WFI illegal;
  - M-mode interrupts globally enabled in U-mode even with mstatus.MIE=0;
  - PMP OFF/TOR/NA4/NAPOT matching, locked-entry M-mode enforcement,
    unlocked M-mode bypass, and multi-byte boundary straddling;
  - denied fetch/load/store exception causes (1/5/7) and mtval;
  - bus-monitor assertions that no avm_read/avm_write command is asserted for
    any PMP-denied fetch, load, or store, with protected memory unchanged.
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ECALL,
    CAUSE_ECALL_U,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_LOAD_ACCESS,
    CAUSE_LOAD_MISALIGNED,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_MISALIGNED,
    CSR_MARCHID,
    CSR_MCAUSE,
    CSR_MCONFIGPTR,
    CSR_MEPC,
    CSR_MHARTID,
    CSR_MIE,
    CSR_MIMPID,
    CSR_MISA,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    CSR_MVENDORID,
    CSR_PMPCFG0,
    CSR_PMPADDR0,
    CSR_PMPADDR1,
    CSR_PMPADDR2,
    CSR_PMPADDR3,
    MACHINE_INFO_CSRS,
    MIE_MEIE,
    MASK64,
    MSTATUS_MIE_BIT,
    MSTATUS_MPIE_BIT,
    MSTATUS_MPP_M,
    MSTATUS_MPP_U,
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    CoreResult,
    addi,
    csrrs,
    csrrw,
    ecall,
    i_type,
    jal,
    li_words,
    mailbox_store,
    mret,
    mtvec_setup_words,
    read_trap_log,
    run_core,
    s_type,
    seed_word,
    srli,
    trap_log_handler_words,
    trap_return_handler_words,
    wfi,
)

TRAP_HANDLER_ADDR = 0x400
LOG_BASE = TRAP_LOG_BASE
U_CODE = 0x600
U_DATA = 0x900
MPROT_DATA = 0x980
UART_DATA = 0x20100
MAILBOX_WORD = 0x20000

OFF = 0
TOR = 1
NA4 = 2
NAPOT = 3
L_BIT = 0x80
A_SHIFT = 3
X_BIT = 0x04
W_BIT = 0x02
R_BIT = 0x01

LOAD = 0x03
STORE = 0x23


def _u64(value: int) -> int:
    return value & MASK64


def pmp_byte(
    mode: int = OFF, *, r: int = 0, w: int = 0, x: int = 0, lock: int = 0
) -> int:
    return (
        ((mode & 3) << A_SHIFT)
        | ((x & 1) << 2)
        | ((w & 1) << 1)
        | (r & 1)
        | ((lock & 1) << 7)
    )


def pmp_addr(address_or_pmpaddr: int) -> int:
    return address_or_pmpaddr & 0x3FFFFFFF


def csr_write_words(csr: int, value: int, temp: int = 28) -> list[int]:
    return li_words(temp, value) + [csrrw(0, csr, temp)]


def configure_pmp_words(
    addr_values: dict[int, int],
    cfg0: int,
    *,
    temp: int = 28,
) -> list[int]:
    words: list[int] = []
    # Program addresses before cfg0 so a write that sets L last locks the
    # intended final address values.
    for csr in sorted(addr_values):
        words += csr_write_words(csr, addr_values[csr], temp)
    words += csr_write_words(CSR_PMPCFG0, cfg0, temp)
    return words


def drop_to_user_words(entry: int, *, temp: int = 27) -> list[int]:
    # mstatus = 0: MPP=U (0), MPIE=0, MIE=0.
    return (
        csr_write_words(CSR_MSTATUS, 0, temp)
        + csr_write_words(CSR_MEPC, entry, temp)
        + [mret()]
    )


def ld(rd: int, rs1: int, offset: int = 0) -> int:
    return i_type(offset, rs1, 3, rd, LOAD)


def sd(rs2: int, rs1: int, offset: int = 0) -> int:
    return s_type(offset, rs2, rs1, 3)


def setup_words(
    *,
    pmp_addrs: dict[int, int] | None = None,
    cfg0: int = 0,
    pre: list[int] | None = None,
    handler_words: list[int] | None = None,
) -> list[int]:
    words = mtvec_setup_words(TRAP_HANDLER_ADDR)
    words += list(pre or [])
    if pmp_addrs is not None or cfg0:
        words += configure_pmp_words(pmp_addrs or {}, cfg0)
    return words


def extra_words_for(
    base_words: list[int],
    *,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
    u_words: list[int] | None = None,
    u_base: int = U_CODE,
    extra: dict[int, int] | None = None,
) -> dict[int, int]:
    out = dict(extra or {})
    hwords = trap_log_handler_words() if handler_words is None else handler_words
    for i, word in enumerate(hwords):
        out.setdefault(handler_addr + 4 * i, word)
    if u_words:
        for i, word in enumerate(u_words):
            out.setdefault(u_base + 4 * i, word)
    return out


def assert_no_bus_activity(result: CoreResult, word_addresses: set[int], note: str = "") -> None:
    for entry in result.history:
        (
            cycle,
            wait,
            read,
            write,
            address,
            byteenable,
            writedata,
            response,
            irq,
        ) = entry
        if (read or write) and (address in word_addresses):
            raise AssertionError(
                f"{note}bus activity at denied word {address:#x} on cycle {cycle} "
                f"(read={read}, write={write})"
            )
    for cycle, kind, address, byteenable, writedata in result.command_log:
        if address in word_addresses:
            raise AssertionError(
                f"{note}accepted {kind} command at denied word {address:#x} "
                f"on cycle {cycle}"
            )


@cocotb.test()
async def u_mode_ecall_cause8_and_mret_returns_to_u(dut):
    # U code at 0x600: ECALL. PMP allows NAPOT 8 bytes at 0x600 (X only).
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NAPOT, x=1) << 0
    words = setup_words(pmp_addrs=pmp_addrs, cfg0=cfg0)
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=[ecall()]),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ECALL_U, log
    assert log["mepc"] == U_CODE, log
    assert log["mtval"] == 0, log
    assert (log["mstatus"] >> 11) & 3 == MSTATUS_MPP_U, log
    assert log["handler_pc"] == TRAP_HANDLER_ADDR + 4, log

    # Trap from U -> MRET returns to U, not M. U code: ECALL at 0x600,
    # M-CSR read at 0x604 (illegal only in U), completion store at 0x608.
    # PMP entries: NAPOT 16 bytes RX at 0x600, NAPOT 8 bytes RW at mailbox
    # completion word 0x7F0. Handler logs and MRETs with mepc += 4.
    pmp_addrs = {
        CSR_PMPADDR0: pmp_addr((U_CODE >> 2) | 1),  # 0x181: 16-byte NAPOT at 0x600
        CSR_PMPADDR1: pmp_addr(DEFAULT_MAILBOX >> 2),  # 0x1FC: 8-byte NAPOT at 0x7F0
    }
    cfg0 = (
        (pmp_byte(NAPOT, r=1, x=1) << 0)
        | (pmp_byte(NAPOT, r=1, w=1) << 8)
    )
    words = setup_words(pmp_addrs=pmp_addrs, cfg0=cfg0)
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(
            words,
            handler_words=trap_return_handler_words(mepc_delta=4),
            u_words=[ecall(), csrrs(10, CSR_MSCRATCH, 0), mailbox_store()],
        ),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ILLEGAL, (
        "MRET from U trap must return to U; M-CSR read should trap cause 2",
        log,
    )
    assert log["mepc"] == U_CODE + 4, log
    assert log["mtval"] == csrrs(10, CSR_MSCRATCH, 0), log


@cocotb.test()
async def ecall_in_m_still_cause11(dut):
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [ecall(), addi(11, 0, 99)]
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ECALL, log
    assert log["mepc"] == (len(words) - 2) * 4, log
    assert log["mtval"] == 0, log
    assert result.reg(11) == 0


@cocotb.test()
async def u_mode_mret_traps_illegal_instruction(dut):
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NA4, x=1)
    words = setup_words(pmp_addrs=pmp_addrs, cfg0=cfg0)
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=[mret()]),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ILLEGAL, log
    assert log["mepc"] == U_CODE, log
    assert log["mtval"] == mret(), log
    assert (log["mstatus"] >> 11) & 3 == MSTATUS_MPP_U, log


@cocotb.test()
async def u_mode_csr_access_traps_illegal_without_write_or_rd(dut):
    csr_op = csrrw(10, CSR_MSCRATCH, 5)
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NA4, x=1)
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg0,
        pre=csr_write_words(CSR_MSCRATCH, 0x1122334455667788)
        + li_words(5, 0x5A5A)
        + li_words(10, 0x7777),
    )
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=[csr_op]),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ILLEGAL, log
    assert log["mepc"] == U_CODE, log
    assert log["mtval"] == csr_op, log
    assert log["mscratch"] == 0x1122334455667788, log
    assert result.reg(10) == 0x7777, "illegal U CSR instruction wrote rd"
    assert (log["mstatus"] >> 11) & 3 == MSTATUS_MPP_U, log

    # A U-mode PMP CSR write also traps illegal and leaves pmpcfg0 unchanged.
    pmp_op = csrrw(10, CSR_PMPCFG0, 5)
    words = setup_words(pmp_addrs=pmp_addrs, cfg0=cfg0, pre=li_words(10, 0x7777))
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=[pmp_op]),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ILLEGAL, log
    assert log["mepc"] == U_CODE, log
    assert log["mtval"] == pmp_op, log
    assert result.reg(10) == 0x7777


@cocotb.test()
async def u_mode_wfi_traps_illegal_instead_of_waiting(dut):
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NA4, x=1)
    words = setup_words(pmp_addrs=pmp_addrs, cfg0=cfg0)
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=[wfi()]),
        max_cycles=5000,
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ILLEGAL, log
    assert log["mepc"] == U_CODE, log
    assert log["mtval"] == wfi(), log
    assert (log["mstatus"] >> 11) & 3 == MSTATUS_MPP_U, log


@cocotb.test()
async def u_mode_interrupt_taken_even_with_mstatus_mie_clear(dut):
    # mie.MEIE=1, mstatus.MIE=0, IRQ external held high throughout. In M-mode
    # before MRET the interrupt must stay gated; after MRET to U-mode it must
    # be taken at the first U FetchRequest (mepc=U_CODE, MPP saved U).
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NA4, x=1)
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg0,
        pre=li_words(29, MIE_MEIE) + [csrrw(0, CSR_MIE, 29)],
    )
    words += drop_to_user_words(U_CODE)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=[addi(0, 0, 0), jal(0, 0)]),
        irq_external=1,
        max_cycles=5000,
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == _u64((1 << 63) | 11), log
    assert log["mepc"] == U_CODE, log
    assert log["mtval"] == 0, log
    assert (log["mstatus"] >> 11) & 3 == MSTATUS_MPP_U, log
    assert (log["mstatus"] & MSTATUS_MIE_BIT) == 0, log


@cocotb.test()
async def u_mode_allowed_load_store_and_ecall(dut):
    # Entry 0: NAPOT 16-byte RX at U_CODE [0x600,0x610).
    # Entry 1: NA4 RW data at U_DATA [0x900,0x904) and entry 2 NA4 RW at
    # [0x904,0x908) so an 8-byte store at 0x900 crosses two allowing entries.
    pmp_addrs = {
        CSR_PMPADDR0: pmp_addr((U_CODE >> 2) | 1),  # NAPOT 16 bytes at 0x600
        CSR_PMPADDR1: pmp_addr(U_DATA >> 2),  # NA4 at 0x900
        CSR_PMPADDR2: pmp_addr((U_DATA + 4) >> 2),  # NA4 at 0x904
    }
    cfg0 = (
        (pmp_byte(NAPOT, r=1, x=1) << 0)
        | (pmp_byte(NA4, r=1, w=1) << 8)
        | (pmp_byte(NA4, r=1, w=1) << 16)
    )
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg0,
        pre=li_words(11, U_DATA) + li_words(12, 0xCAFEBABE12345678),
    )
    words += drop_to_user_words(U_CODE)
    u_words = [
        sd(12, 11, 0),      # allowed 8-byte store across entries 1+2
        ld(13, 11, 0),      # allowed 8-byte load across entries 1+2
        ecall(),            # return to M-mode handler with cause 8
    ]
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words, u_words=u_words),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_ECALL_U, log
    assert log["mepc"] == U_CODE + 8, log
    assert result.memory.word(U_DATA, 8) == 0xCAFEBABE12345678, (
        "allowed U-mode SD did not commit"
    )
    assert result.reg(13) == 0xCAFEBABE12345678, "allowed U-mode LD failed"
    # The store/load really emitted bus commands at the allowed data word.
    assert any(
        kind == "write" and address == U_DATA
        for _, kind, address, _, _ in result.command_log
    )
    assert any(
        kind == "read" and address == U_DATA
        for _, kind, address, _, _ in result.command_log
    )


@cocotb.test()
async def pmp_denied_fetch_load_store_causes_and_zero_bus_activity(dut):
    # Denied fetch in U: PMP allows only NA4 at U_CODE (X=1); JAL target
    # 0x800 is outside any entry so U fetch access-faults before avm_read.
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NA4, x=1)
    words = setup_words(pmp_addrs=pmp_addrs, cfg0=cfg0)
    words += drop_to_user_words(U_CODE)
    denied_fetch_target = 0x800
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(
            words,
            u_words=[jal(denied_fetch_target - U_CODE, 0)],
            extra={denied_fetch_target: addi(1, 0, 1)},
        ),
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_INSN_ACCESS, log
    assert log["mepc"] == denied_fetch_target, log
    assert log["mtval"] == denied_fetch_target, log
    assert_no_bus_activity(result, {denied_fetch_target}, "denied fetch: ")
    assert result.reg(1) == 0, "denied fetch target executed"

    # Denied load/store in U at protected BRAM and UART MMIO windows.
    for name, op_word, addr, cause, expected_memory in (
        ("denied U load BRAM", ld(1, 2, 0), MPROT_DATA, CAUSE_LOAD_ACCESS, None),
        ("denied U store BRAM", sd(1, 2, 0), MPROT_DATA, CAUSE_STORE_ACCESS, None),
        ("denied U load UART", ld(1, 2, 0), UART_DATA, CAUSE_LOAD_ACCESS, None),
        ("denied U store UART", sd(1, 2, 0), UART_DATA, CAUSE_STORE_ACCESS, None),
        ("denied U load mailbox", ld(1, 2, 0), MAILBOX_WORD, CAUSE_LOAD_ACCESS, None),
        ("denied U store mailbox", sd(1, 2, 0), MAILBOX_WORD, CAUSE_STORE_ACCESS, None),
    ):
        words = setup_words(
            pmp_addrs=pmp_addrs,
            cfg0=cfg0,
            pre=li_words(2, addr) + li_words(1, 0xDEADBEEF),
        )
        words += drop_to_user_words(U_CODE)
        seed: dict[int, int] = {}
        for base in (MPROT_DATA, UART_DATA, MAILBOX_WORD):
            seed_word(seed, base, 0x1111222233334444)
        result = await run_core(
            dut,
            words,
            extra_words=extra_words_for(words, u_words=[op_word, ecall()]),
            seed_memory=seed,
        )
        result.assert_completed()
        log = read_trap_log(result, LOG_BASE)
        assert log["mcause"] == cause, (name, log)
        assert log["mepc"] == U_CODE, (name, log)
        assert log["mtval"] == addr, (name, log)
        assert_no_bus_activity(result, {addr}, f"{name}: ")
        # Protected memory/MMIO remained untouched by the denied access.
        for base in (MPROT_DATA, UART_DATA, MAILBOX_WORD):
            assert result.memory.word(base, 8) == 0x1111222233334444, (
                f"{name}: protected word {base:#x} changed"
            )


@cocotb.test()
async def pmp_multi_byte_store_straddling_boundary_faults(dut):
    # Entry 0 OFF provides TOR lower bound pmpaddr0=0x900>>2;
    # entry 1 TOR [0x900,0x904) allows RW;
    # entry 2 TOR [0x904,0x908) denies.
    # Entry 3 NA4 at U_CODE allows U fetch.
    pmp_addrs = {
        CSR_PMPADDR0: pmp_addr(U_DATA >> 2),
        CSR_PMPADDR1: pmp_addr((U_DATA + 4) >> 2),
        CSR_PMPADDR2: pmp_addr((U_DATA + 8) >> 2),
        CSR_PMPADDR3: pmp_addr(U_CODE >> 2),
    }
    cfg0 = (
        (pmp_byte(OFF) << 0)
        | (pmp_byte(TOR, r=1, w=1) << 8)
        | (pmp_byte(TOR, r=0, w=0) << 16)
        | (pmp_byte(NA4, x=1) << 24)
    )
    for op_name, op_word, cause in (
        ("LD 8-byte straddle", ld(1, 2, 0), CAUSE_LOAD_ACCESS),
        ("SD 8-byte straddle", sd(1, 2, 0), CAUSE_STORE_ACCESS),
    ):
        words = setup_words(
            pmp_addrs=pmp_addrs,
            cfg0=cfg0,
            pre=li_words(2, U_DATA) + li_words(1, 0xA5A5A5A5),
        )
        words += drop_to_user_words(U_CODE)
        seed: dict[int, int] = {}
        seed_word(seed, U_DATA, 0x0123456789ABCDEF)
        result = await run_core(
            dut,
            words,
            extra_words=extra_words_for(words, u_words=[op_word, ecall()]),
            seed_memory=seed,
        )
        result.assert_completed()
        log = read_trap_log(result, LOG_BASE)
        assert log["mcause"] == cause, (op_name, log)
        assert log["mepc"] == U_CODE, (op_name, log)
        assert log["mtval"] == U_DATA, (op_name, log)
        assert_no_bus_activity(result, {U_DATA}, f"{op_name}: ")
        assert result.memory.word(U_DATA, 8) == 0x0123456789ABCDEF, (
            f"{op_name}: protected data changed"
        )


@cocotb.test()
async def pmp_locked_entry_enforces_m_mode_unlocked_bypasses(dut):
    # Locked NA4 at 0x900 with R=1,W=0,X=0 enforces in M-mode: load allowed,
    # store/fetch denied with zero bus activity.
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(MPROT_DATA >> 2)}
    cfg_locked = pmp_byte(NA4, r=1, w=0, x=0, lock=1)
    # M-mode store denied by locked entry.
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg_locked,
        pre=li_words(2, MPROT_DATA) + li_words(1, 0xFEED),
    )
    words += [sd(1, 2, 0), mailbox_store()]
    seed: dict[int, int] = {}
    seed_word(seed, MPROT_DATA, 0x1111222233334444)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words),
        seed_memory=seed,
    )
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_STORE_ACCESS, log
    assert log["mepc"] == (len(words) - 2) * 4, log
    assert log["mtval"] == MPROT_DATA, log
    assert_no_bus_activity(result, {MPROT_DATA}, "locked M store: ")
    assert result.memory.word(MPROT_DATA, 8) == 0x1111222233334444

    # M-mode load allowed by locked R=1 entry emits a read and succeeds.
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg_locked,
        pre=li_words(2, MPROT_DATA),
    )
    words += [ld(1, 2, 0), mailbox_store()]
    seed = {}
    seed_word(seed, MPROT_DATA, 0x1111222233334444)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words),
        seed_memory=seed,
    )
    result.assert_completed()
    assert result.reg(1) == 0x1111222233334444
    assert any(
        kind == "read" and address == MPROT_DATA
        for _, kind, address, _, _ in result.command_log
    )

    # Locked X=0 entry denies M-mode instruction fetch at the target.
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg_locked,
        pre=li_words(2, MPROT_DATA),
    )
    # jalr x0, x2, 0 -> jump to MPROT_DATA
    jalr_word = (2 << 15) | 0x67
    words += [jalr_word]
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(
            words,
            extra={MPROT_DATA: addi(3, 0, 1)},
        ),
    )
    # mailbox_store was not reached; trap handler completes with cause 1.
    result.assert_completed()
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == CAUSE_INSN_ACCESS, log
    assert log["mepc"] == MPROT_DATA, log
    assert_no_bus_activity(result, {MPROT_DATA}, "locked M fetch: ")
    assert result.reg(3) == 0

    # Unlocked deny-everything entry is bypassed in M-mode (positive control).
    cfg_unlocked = pmp_byte(NA4, r=0, w=0, x=0, lock=0)
    words = setup_words(
        pmp_addrs=pmp_addrs,
        cfg0=cfg_unlocked,
        pre=li_words(2, MPROT_DATA) + li_words(1, 0xFEED),
    )
    words += [sd(1, 2, 0), mailbox_store()]
    seed = {}
    seed_word(seed, MPROT_DATA, 0x1111222233334444)
    result = await run_core(
        dut,
        words,
        extra_words=extra_words_for(words),
        seed_memory=seed,
    )
    result.assert_completed()
    assert result.memory.word(MPROT_DATA, 8) == 0xFEED
    log = read_trap_log(result, LOG_BASE)
    assert log["mcause"] == 0 and log["handler_pc"] == 0, log


@cocotb.test()
async def u_mode_machine_info_and_misa_csrs_trap_illegal(dut):
    """U-mode access to 0xF11..0xF15 and 0x301 (even pure csrr) traps cause 2 without writing rd."""
    pmp_addrs = {CSR_PMPADDR0: pmp_addr(U_CODE >> 2)}
    cfg0 = pmp_byte(NA4, x=1)
    for csr_addr in MACHINE_INFO_CSRS + (CSR_MISA,):
        for csr_op, label in (
            (csrrs(10, csr_addr, 0), f"csrr x10, {csr_addr:#x}"),
            (csrrw(10, csr_addr, 5), f"csrrw x10, {csr_addr:#x}, x5"),
        ):
            words = setup_words(
                pmp_addrs=pmp_addrs,
                cfg0=cfg0,
                pre=li_words(5, 0x5A5A) + li_words(10, 0x7777),
            )
            words += drop_to_user_words(U_CODE)
            result = await run_core(
                dut,
                words,
                extra_words=extra_words_for(words, u_words=[csr_op]),
            )
            result.assert_completed()
            log = read_trap_log(result, LOG_BASE)
            assert log["mcause"] == CAUSE_ILLEGAL, (label, log)
            assert log["mepc"] == U_CODE, (label, log)
            assert log["mtval"] == csr_op, (label, log)
            assert result.reg(10) == 0x7777, f"{label}: U-mode trap modified rd"
            assert (log["mstatus"] >> 11) & 3 == MSTATUS_MPP_U, (label, log)


@cocotb.test()
async def pmp_misaligned_multi_granule_access_fault_precedence(dut):
    """DataMisalignPmp preserves Access Fault > Misaligned precedence across 2- and 3-granule spans."""
    # Entry 0 OFF sets TOR lower bound U_DATA (0x900);
    # Entry 1 TOR [0x900, 0x908) allows RW (covers g0=0x900 and g1=0x904);
    # Entry 2 TOR [0x908, 0x90C) denies (g2=0x908);
    # Entry 3 NA4 at U_CODE allows U-mode fetch.
    pmp_addrs_deny_g2 = {
        CSR_PMPADDR0: pmp_addr(U_DATA >> 2),
        CSR_PMPADDR1: pmp_addr((U_DATA + 8) >> 2),
        CSR_PMPADDR2: pmp_addr((U_DATA + 12) >> 2),
        CSR_PMPADDR3: pmp_addr(U_CODE >> 2),
    }
    cfg_deny_g2 = (
        (pmp_byte(OFF) << 0)
        | (pmp_byte(TOR, r=1, w=1) << 8)
        | (pmp_byte(TOR, r=0, w=0) << 16)
        | (pmp_byte(NA4, x=1) << 24)
    )
    # 3-granule misaligned LD/SD at U_DATA+1 (0x901..0x908 hits denied g2=0x908)
    # and 2-granule misaligned LD at U_DATA+4 (0x904..0x90B hits denied g1=0x908)
    # must trap Access Fault (5/7), never Misaligned (4/6), with zero bus activity.
    for op_name, addr, op_word, expected_cause in (
        ("LD 3-granule deny g2", U_DATA + 1, ld(1, 2, 0), CAUSE_LOAD_ACCESS),
        ("SD 3-granule deny g2", U_DATA + 1, sd(1, 2, 0), CAUSE_STORE_ACCESS),
        ("LD 2-granule +4 deny g1", U_DATA + 4, ld(1, 2, 0), CAUSE_LOAD_ACCESS),
    ):
        words = setup_words(
            pmp_addrs=pmp_addrs_deny_g2,
            cfg0=cfg_deny_g2,
            pre=li_words(2, addr) + li_words(1, 0xCAFEBABE),
        )
        words += drop_to_user_words(U_CODE)
        seed: dict[int, int] = {}
        seed_word(seed, U_DATA, 0x1122334455667788)
        seed_word(seed, U_DATA + 8, 0x99AABBCCDDEEFF00)
        result = await run_core(
            dut,
            words,
            extra_words=extra_words_for(words, u_words=[op_word, ecall()]),
            seed_memory=seed,
        )
        result.assert_completed()
        log = read_trap_log(result, LOG_BASE)
        assert log["mcause"] == expected_cause, (op_name, log)
        assert log["mepc"] == U_CODE, (op_name, log)
        assert log["mtval"] == addr, (op_name, log)
        assert_no_bus_activity(result, {U_DATA, U_DATA + 8}, f"{op_name}: ")

    # Positive control: when [0x900, 0x90C) is all RW, the same misaligned
    # 3-granule LD/SD at U_DATA+1 must trap Misaligned (4/6), with zero bus activity.
    cfg_allow_all = (
        (pmp_byte(OFF) << 0)
        | (pmp_byte(TOR, r=1, w=1) << 8)
        | (pmp_byte(TOR, r=1, w=1) << 16)
        | (pmp_byte(NA4, x=1) << 24)
    )
    for op_name, op_word, expected_cause in (
        ("LD 3-granule allow -> misaligned", ld(1, 2, 0), CAUSE_LOAD_MISALIGNED),
        ("SD 3-granule allow -> misaligned", sd(1, 2, 0), CAUSE_STORE_MISALIGNED),
    ):
        words = setup_words(
            pmp_addrs=pmp_addrs_deny_g2,
            cfg0=cfg_allow_all,
            pre=li_words(2, U_DATA + 1) + li_words(1, 0xCAFEBABE),
        )
        words += drop_to_user_words(U_CODE)
        result = await run_core(
            dut,
            words,
            extra_words=extra_words_for(words, u_words=[op_word, ecall()]),
        )
        result.assert_completed()
        log = read_trap_log(result, LOG_BASE)
        assert log["mcause"] == expected_cause, (op_name, log)
        assert log["mepc"] == U_CODE, (op_name, log)
        assert log["mtval"] == U_DATA + 1, (op_name, log)
        assert_no_bus_activity(result, {U_DATA, U_DATA + 8}, f"{op_name}: ")
