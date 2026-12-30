"""Directed WFI coverage for ``ingrid_spade_core`` (docs/19 section 5).

WFI is implemented in the Spade core: ``0x10500073`` decodes to
``SystemOp::Wfi`` (index 10), resolves in Execute (pc+4 range check, then the
new Wait state), and wakes on a locally enabled pending interrupt
``(mie & mip) != 0`` independent of ``mstatus.MIE``.  This suite covers:

* (a) the wake trap with ``mepc = WFI pc + 4``, ``mcause = 0x8000...0B``,
  ``mtval = 0`` and MRET resuming at WFI+4 (with waitrequest stalls);
* (b) wake with ``mstatus.MIE`` clear: resume at WFI+4 with no trap and the
  enabled pending interrupt still pending;
* (c) no Avalon command, register change, or PC advance while waiting;
* (d) an already-pending locally enabled interrupt completes immediately;
* (e) a pending but locally disabled source does not wake the core;
* (f) wake priority external > timer (docs/18 section 6);
* (g) MRET re-entry while the level stays high, and clean continuation once it
  drops (architectural behavior);
* (h) reset during Wait returns to FetchRequest with PC 0 and no bus traffic;
* (i) a load/store immediately before/after WFI complete normally, and a WFI
  whose pc+4 is out of range traps with cause 1 instead of waiting.

Completion follows docs/18 section 9: every run ends through the mailbox
(handler or continued program), never on a trap as "success"; test (h)'s
reset observation is a documented bounded expectation followed by a mailbox
completion of the re-run.
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_INSN_ACCESS,
    CSR_MCAUSE,
    CSR_MIE,
    CSR_MIP,
    CSR_MSTATUS,
    IRQ_CAUSE_BIT,
    IRQ_CODE_EXTERNAL,
    IRQ_CODE_TIMER,
    MASK64,
    MIE_MEIE,
    MIE_MTIE,
    MSTATUS_MIE_BIT,
    MSTATUS_XL_FIXED,
)
from sim.test.spade_core_harness import (
    TRAP_LOG_BASE,
    CoreBench,
    StallPattern,
    addi,
    csrrw,
    csrrs,
    i_type,
    jal,
    jalr,
    li_words,
    mailbox_store,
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
IRQ_EXT_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
IRQ_TIMER_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_TIMER
LOAD = 0x03

# Data addresses used by the memory-transaction test (8-byte aligned).
LOAD_ADDR = 0x600
STORE_ADDR = 0x608
COPY_ADDR = 0x610


def _u64(value: int) -> int:
    return value & MASK64


def _with_handler(
    handler_addr: int,
    handler_words: list[int] | None = None,
    extra: dict[int, int] | None = None,
) -> dict[int, int]:
    """Handler words at ``handler_addr`` merged with extra instruction words."""
    out = dict(extra or {})
    words = trap_log_handler_words() if handler_words is None else handler_words
    for index, word in enumerate(words):
        address = handler_addr + 4 * index
        assert address not in out, f"handler overlaps extra word at {address:#x}"
        out[address] = word
    return out


def wfi_setup_words(
    *,
    mie: int = 0,
    global_mie: bool = False,
    handler_addr: int = TRAP_HANDLER_ADDR,
    pre: list[int] | None = None,
    pre_wfi: list[int] | None = None,
) -> tuple[list[int], int]:
    """Setup program ending in WFI; returns ``(words, wfi_pc)``.

    ``pre`` is inserted after ``mtvec`` setup, ``pre_wfi`` immediately before
    WFI (after the mie/mstatus writes).  Every instruction before WFI is a
    plain fetch, so the accepted read count when the WFI fetch lands is
    ``wfi_pc // 4 + 1``.
    """
    words = mtvec_setup_words(handler_addr)
    words += list(pre or [])
    if mie:
        words += li_words(29, mie)
        words += [csrrw(0, CSR_MIE, 29)]
    if global_mie:
        words += li_words(30, MSTATUS_MIE_BIT)
        words += [csrrs(0, CSR_MSTATUS, 30)]
    words += list(pre_wfi or [])
    wfi_pc = len(words) * 4
    words += [wfi()]
    return words, wfi_pc


async def _init_bench(
    dut,
    words: list[int],
    *,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    stall: StallPattern | None = None,
    read_latency: int = 1,
) -> CoreBench:
    bench = CoreBench(dut, stall=stall, read_latency=read_latency)
    bench.load_program(words)
    if seed_memory:
        bench.seed_memory(seed_memory)
    for address, word in _with_handler(handler_addr, handler_words, extra_words).items():
        bench.load_program([word], base=address)
    await bench.reset()
    bench.set_irqs(software=0, timer=0, external=0)
    return bench


def _read_count(bench: CoreBench) -> int:
    return sum(1 for c in bench.command_log if c[1] == "read")


def _commands_from(bench: CoreBench, cycle: int) -> list[tuple]:
    return [c for c in bench.command_log if c[0] >= cycle]


async def _advance_to_wfi_fetch(bench: CoreBench, wfi_pc: int, max_cycles: int = 20000) -> int:
    """Step with IRQs low until the WFI fetch command is accepted.

    Returns the cycle in which that read command was accepted.  Nothing may
    have been fetched at or beyond WFI before that, so raising an IRQ after
    this point can only be consumed by the Wait wake rule.
    """
    target = wfi_pc // 4 + 1
    for _ in range(max_cycles):
        await bench.step()
        if _read_count(bench) >= target:
            return bench.command_log[-1][0]
    raise AssertionError(
        f"WFI fetch at pc {wfi_pc:#x} not accepted within {max_cycles} cycles; "
        f"commands={bench.command_log[-8:]}"
    )


@cocotb.test()
async def wfi_wake_traps_with_external_irq_then_mret_resumes(dut):
    """(a) WFI is legal: an enabled external IRQ taken on the wake uses
    mepc = WFI pc + 4, mcause = 0x8000_0000_0000_000B, mtval = 0; the handler
    MRETs and the instruction after WFI then executes."""
    for name, stall, latency in (
        ("no-stall", None, 1),
        ("stall-latency2", StallPattern(period=3, stall=1), 2),
    ):
        words, wfi_pc = wfi_setup_words(mie=MIE_MEIE, global_mie=True)
        words += [
            addi(0x2A, 0, 5),              # runs only after MRET
            s_type(COPY_ADDR, 5, 0, 3),    # marker store at WFI+8
            mailbox_store(),
        ]
        bench = await _init_bench(
            dut,
            words,
            handler_words=trap_return_handler_words(mepc_delta=0),
            stall=stall,
            read_latency=latency,
        )
        await _advance_to_wfi_fetch(bench, wfi_pc)
        # Raise the IRQ only after the WFI fetch was accepted, then hold it
        # until the handler's first fetch proves the wake trap was taken.
        for _ in range(4000):
            await bench.step(irq_external=1)
            if any(
                c[1] == "read" and c[2] == (TRAP_HANDLER_ADDR & ~7)
                for c in bench.command_log
            ):
                break
        else:
            diag = await bench._diagnostics()
            raise AssertionError(f"{name}: handler fetch never observed\n  {diag}")
        # The trap is recorded; drop the level so MRET does not re-enter.
        bench.set_irqs(external=0)
        result = await bench.run_until_completion()
        result.assert_completed()
        log = read_trap_log(result)
        assert log["mcause"] == _u64(IRQ_EXT_CAUSE), (
            f"{name}: mcause {log['mcause']:#x} != {_u64(IRQ_EXT_CAUSE):#x}"
        )
        assert log["mepc"] == _u64(wfi_pc + 4), (
            f"{name}: mepc {log['mepc']:#x} != WFI+4 = {_u64(wfi_pc + 4):#x}"
        )
        assert log["mtval"] == 0, f"{name}: mtval {log['mtval']:#x} != 0"
        assert log["handler_pc"] == TRAP_HANDLER_ADDR + 4, (
            f"{name}: handler redirected to {log['handler_pc']:#x}"
        )
        assert result.memory.word(COPY_ADDR, 8) == 0x2A, (
            f"{name}: the instruction after WFI did not run after MRET"
        )
        assert result.reg(5) == 0x2A, f"{name}: marker register x5={result.reg(5):#x}"


@cocotb.test()
async def wfi_wake_with_mie_clear_resumes_without_trap(dut):
    """(b) mie.MEIE set, mstatus.MIE clear: the wake resumes at WFI+4 with no
    trap entry and the enabled external interrupt stays pending."""
    words, wfi_pc = wfi_setup_words(mie=MIE_MEIE, global_mie=False)
    words += [
        csrrs(6, CSR_MSTATUS, 0),   # x6: no trap entry touched MIE/MPIE
        csrrs(7, CSR_MCAUSE, 0),    # x7: no trap recorded
        csrrs(8, CSR_MIP, 0),       # x8: external still pending
        mailbox_store(),
    ]
    bench = await _init_bench(dut, words)
    await _advance_to_wfi_fetch(bench, wfi_pc)
    wait_start = bench.cycle
    for _ in range(10):
        await bench.step()          # level low: the core must stay in Wait
    assert _commands_from(bench, wait_start) == [], "core resumed before any wake"
    bench.set_irqs(external=1)
    result = await bench.run_until_completion()
    result.assert_completed()
    log = read_trap_log(result)
    assert log["handler_pc"] == 0 and log["mcause"] == 0, (
        f"unexpected trap with MIE clear: {log}"
    )
    assert result.reg(6) == (MSTATUS_XL_FIXED | 0x1800), (
        f"mstatus {result.reg(6):#x} != {(MSTATUS_XL_FIXED | 0x1800):#x}: MIE must stay clear, no trap entry"
    )
    assert result.reg(7) == 0, f"mcause {result.reg(7):#x} != 0"
    assert result.reg(8) == MIE_MEIE, (
        f"mip {result.reg(8):#x} != {MIE_MEIE:#x}: "
        "the enabled interrupt must remain pending after the resume"
    )
    assert not any(
        c[1] == "read" and c[2] == (TRAP_HANDLER_ADDR & ~7)
        for c in result.command_log
    ), "no handler fetch may occur on the MIE-clear wake"


@cocotb.test()
async def wait_issues_no_bus_command_and_holds_pc_and_registers(dut):
    """(c) While waiting, no fetch/read/write command is issued and no register
    or PC advances; the first command after the wake fetches WFI+4."""
    words, wfi_pc = wfi_setup_words(
        mie=MIE_MEIE, global_mie=False, pre=[addi(0x5A, 0, 5)]
    )
    words += [addi(99, 0, 6), mailbox_store()]
    bench = await _init_bench(dut, words)
    await _advance_to_wfi_fetch(bench, wfi_pc)
    wait_start = bench.cycle             # first cycle after WFI fetch acceptance
    writes_before = len(bench.writes)
    x5_before = await bench.read_register(5)
    assert x5_before == 0x5A
    for _ in range(25):
        await bench.step()               # IRQ held low: no wake condition
    assert _commands_from(bench, wait_start) == [], (
        f"bus command while waiting: {_commands_from(bench, wait_start)}"
    )
    assert len(bench.writes) == writes_before, "store committed while waiting"
    assert await bench.read_register(5) == x5_before, (
        "architectural register changed while waiting"
    )
    # Wake it; the first command must be the fetch of the instruction at WFI+4.
    bench.set_irqs(external=1)
    for _ in range(4000):
        await bench.step()
        if _commands_from(bench, wait_start):
            break
    else:
        raise AssertionError("core did not wake after the enabled IRQ arrived")
    first_after = _commands_from(bench, wait_start)
    assert first_after[0][1] == "read", first_after
    assert first_after[0][2] == (wfi_pc + 4) & ~7, (
        f"first command after wake is at {first_after[0][2]:#x}, "
        f"expected the WFI+4 fetch word {(wfi_pc + 4) & ~7:#x}"
    )
    result = await bench.run_until_completion()
    result.assert_completed()
    assert result.reg(6) == 99, "execution must continue at WFI+4"
    log = read_trap_log(result)
    assert log["handler_pc"] == 0 and log["mcause"] == 0


@cocotb.test()
async def wfi_with_already_pending_enabled_irq_completes_without_stall(dut):
    """(d) An enabled pending interrupt already present when WFI executes
    completes immediately with mstatus.MIE clear: one Wait cycle, then WFI+4
    with no trap and no extra stall."""
    words, wfi_pc = wfi_setup_words(mie=MIE_MEIE, global_mie=False)
    words += [addi(77, 0, 6), mailbox_store()]
    bench = await _init_bench(dut, words)
    bench.set_irqs(external=1)           # held enabled IRQ for the whole run
    wfi_cycle = await _advance_to_wfi_fetch(bench, wfi_pc)
    for _ in range(20000):
        await bench.step()
        new = [c for c in bench.command_log if c[0] > wfi_cycle]
        if new:
            break
    else:
        raise AssertionError("core never resumed after WFI with pending IRQ")
    assert new[0][1] == "read", new
    assert new[0][2] == (wfi_pc + 4) & ~7, (
        f"resumed at {new[0][2]:#x}, expected the WFI+4 fetch word"
    )
    # Direct path: WFI fetch -> WaitRead/Respond -> Execute -> Wait -> fetch,
    # so the next fetch lands 6 cycles after the WFI fetch here; anything much
    # larger would mean the already-pending interrupt did not complete it.
    gap = new[0][0] - wfi_cycle
    assert gap <= 7, (
        f"WFI+4 fetch took {gap} cycles after the WFI fetch; "
        "an already-pending enabled interrupt must complete immediately"
    )
    result = await bench.run_until_completion()
    result.assert_completed()
    assert result.reg(6) == 77
    log = read_trap_log(result)
    assert log["handler_pc"] == 0 and log["mcause"] == 0, f"trap taken: {log}"


@cocotb.test()
async def locally_disabled_pending_irq_does_not_wake(dut):
    """(e) A pending but locally disabled source (mie bit clear) does not wake
    the core: it stays in Wait with no bus command while the raw level is high,
    then wakes on a second, enabled source with the correct cause."""
    words, wfi_pc = wfi_setup_words(mie=MIE_MTIE, global_mie=True)
    words += [addi(99, 0, 6), jal(0, 0)]     # never reached; handler completes
    bench = await _init_bench(dut, words)
    await _advance_to_wfi_fetch(bench, wfi_pc)
    wait_start = bench.cycle
    for _ in range(30):
        await bench.step(irq_external=1)     # pending but mie.MEIE == 0
    assert _commands_from(bench, wait_start) == [], (
        "a locally disabled pending level woke the core"
    )
    for _ in range(4000):
        await bench.step(irq_external=1, irq_timer=1)  # timer IS enabled
        if bench.completed:
            break
    else:
        diag = await bench._diagnostics()
        raise AssertionError(f"enabled timer source did not wake the core\n  {diag}")
    result = await bench.snapshot_result()
    result.assert_completed()
    log = read_trap_log(result)
    assert log["mcause"] == _u64(IRQ_TIMER_CAUSE), (
        f"mcause {log['mcause']:#x} != {_u64(IRQ_TIMER_CAUSE):#x}"
    )
    assert log["mepc"] == _u64(wfi_pc + 4)
    assert log["mtval"] == 0
    assert result.reg(6) == 0, "post-WFI body must not run before the trap"


@cocotb.test()
async def wake_priority_external_over_timer(dut):
    """(f) With timer and external both enabled and pending at the wake, the
    trap cause is external (11) > timer (7) per docs/18 section 6."""
    cases = (
        ("external-and-timer", {"irq_external": 1, "irq_timer": 1}, IRQ_EXT_CAUSE),
        ("timer-only", {"irq_timer": 1}, IRQ_TIMER_CAUSE),
    )
    for name, drive, expected in cases:
        words, wfi_pc = wfi_setup_words(
            mie=MIE_MEIE | MIE_MTIE, global_mie=True
        )
        words += [addi(99, 0, 6), jal(0, 0)]
        bench = await _init_bench(dut, words)
        await _advance_to_wfi_fetch(bench, wfi_pc)
        for _ in range(4000):
            await bench.step(**drive)
            if bench.completed:
                break
        else:
            diag = await bench._diagnostics()
            raise AssertionError(f"{name}: wake trap never completed\n  {diag}")
        result = await bench.snapshot_result()
        result.assert_completed()
        log = read_trap_log(result)
        assert log["mcause"] == _u64(expected), (
            f"{name}: mcause {log['mcause']:#x} != {_u64(expected):#x}"
        )
        assert log["mepc"] == _u64(wfi_pc + 4), f"{name}: mepc {log['mepc']:#x}"
        assert log["mtval"] == 0, f"{name}: mtval {log['mtval']:#x}"
        assert result.reg(6) == 0, f"{name}: body ran before the trap"


@cocotb.test()
async def mret_reenters_while_level_held_then_continues_after_deassert(dut):
    """(g) After the wake trap, MRET returns to WFI+4; with the level still
    high and MIE restored the interrupt is taken again with mepc = WFI+4.
    After the level drops, no further trap and the program continues."""
    words, wfi_pc = wfi_setup_words(mie=MIE_MEIE, global_mie=True)
    words += [
        addi(0x2A, 0, 5),
        s_type(COPY_ADDR, 5, 0, 3),
        mailbox_store(),
    ]
    bench = await _init_bench(
        dut, words, handler_words=trap_return_handler_words(mepc_delta=0)
    )
    await _advance_to_wfi_fetch(bench, wfi_pc)
    for _ in range(8000):
        await bench.step(irq_external=1)
        if bench.completed:
            break
        if sum(1 for _, address, _, _ in bench.writes if address == LOG_BASE) >= 2:
            break
    else:
        diag = await bench._diagnostics()
        raise AssertionError(f"no second trap entry after MRET\n  {diag}")
    # The second handler entry is in progress with MIE cleared; dropping the
    # level now makes its MRET return to WFI+4 and continue the program.
    bench.set_irqs(external=0)
    result = await bench.run_until_completion()
    result.assert_completed()
    log = read_trap_log(result)
    assert log["mcause"] == _u64(IRQ_EXT_CAUSE)
    assert log["mepc"] == _u64(wfi_pc + 4), (
        f"re-entry mepc {log['mepc']:#x} != WFI+4 = {_u64(wfi_pc + 4):#x}"
    )
    assert log["mtval"] == 0
    assert result.memory.word(COPY_ADDR, 8) == 0x2A, "program did not continue"
    entries = sum(1 for _, address, _, _ in result.writes if address == LOG_BASE)
    assert entries == 2, f"expected exactly two trap entries, saw {entries}"


@cocotb.test()
async def reset_during_wait_returns_to_fetchrequest_pc_zero(dut):
    """(h) Reset asserted while the core is in Wait returns to FetchRequest
    with PC 0, issues no bus command during reset, and clears the register
    file; the program then re-runs and completes through the handler mailbox."""
    words, wfi_pc = wfi_setup_words(
        mie=MIE_MEIE, global_mie=True, pre=[addi(0x5A, 0, 5)]
    )
    words += [mailbox_store()]
    bench = await _init_bench(dut, words)
    await _advance_to_wfi_fetch(bench, wfi_pc)
    for _ in range(4):
        await bench.step()               # settle through Execute into Wait
    assert await bench.read_register(5) == 0x5A
    reset_start = bench.cycle
    bench.dut.rst.value = 1
    for _ in range(3):
        await bench.step()
    assert _commands_from(bench, reset_start) == [], (
        "Avalon command issued while reset was asserted in Wait"
    )
    bench.dut.rst.value = 0
    for _ in range(6):
        await bench.step()
    after = _commands_from(bench, reset_start)
    assert after, "core did not re-fetch after reset"
    assert after[0][1] == "read" and after[0][2] == 0, (
        f"first command after reset must fetch PC 0: {after[:3]}"
    )
    assert await bench.read_register(5) == 0, "register file must reset"
    # Bounded completion: the re-run reaches WFI again; wake it through the
    # handler mailbox (docs/18 section 9).
    target = 2 * (wfi_pc // 4 + 1)
    for _ in range(4000):
        await bench.step()
        if _read_count(bench) >= target:
            break
    else:
        raise AssertionError("program did not re-run to the WFI fetch")
    for _ in range(4000):
        await bench.step(irq_external=1)
        if bench.completed:
            break
    else:
        diag = await bench._diagnostics()
        raise AssertionError(f"post-reset WFI wake did not complete\n  {diag}")
    result = await bench.snapshot_result()
    result.assert_completed()
    log = read_trap_log(result)
    assert log["mcause"] == _u64(IRQ_EXT_CAUSE)
    assert log["mepc"] == _u64(wfi_pc + 4)
    assert log["mtval"] == 0


@cocotb.test()
async def load_before_wfi_and_store_after_complete_normally(dut):
    """(i) A load and a store immediately before WFI retire normally, and a
    load/store immediately after it execute once the core wakes (enabled
    external interrupt held, mstatus.MIE clear: no trap)."""
    value = 0x1122334455667788
    seed: dict[int, int] = {}
    seed_word(seed, LOAD_ADDR, value)
    words, wfi_pc = wfi_setup_words(
        mie=MIE_MEIE,
        global_mie=False,
        pre_wfi=[
            i_type(LOAD_ADDR, 0, 3, 5, LOAD),   # x5 = memory[0x600]
            s_type(COPY_ADDR, 5, 0, 3),         # memory[0x610] = x5, then WFI
        ],
    )
    words += [
        i_type(COPY_ADDR, 0, 3, 6, LOAD),       # x6 = memory[0x610] after wake
        s_type(STORE_ADDR, 6, 0, 3),            # memory[0x608] = x6
        mailbox_store(),
    ]
    result = await run_core(
        dut,
        words,
        seed_memory=seed,
        irq_external=1,
        extra_words=_with_handler(TRAP_HANDLER_ADDR),
    )
    result.assert_completed()
    assert result.reg(5) == value, f"pre-WFI load x5={result.reg(5):#x}"
    assert result.reg(6) == value, f"post-WFI load x6={result.reg(6):#x}"
    assert result.memory.word(COPY_ADDR, 8) == value, "pre-WFI store did not commit"
    assert result.memory.word(STORE_ADDR, 8) == value, "post-WFI store did not commit"
    load_reads = [c for c in result.command_log if c[1] == "read" and c[2] == LOAD_ADDR]
    copy_reads = [c for c in result.command_log if c[1] == "read" and c[2] == COPY_ADDR]
    copy_writes = [c for c in result.command_log if c[1] == "write" and c[2] == COPY_ADDR]
    assert len(load_reads) == 1, f"expected one pre-WFI load command, got {load_reads}"
    assert len(copy_reads) == 1, f"expected one post-WFI load command, got {copy_reads}"
    assert len(copy_writes) == 1, f"expected one pre-WFI store command, got {copy_writes}"
    log = read_trap_log(result)
    assert log["handler_pc"] == 0 and log["mcause"] == 0, f"unexpected trap: {log}"


@cocotb.test()
async def wfi_with_out_of_range_pc_plus_four_traps_cause1(dut):
    """(i) WFI at 0xFFFFFFFC has pc+4 = 0x1_0000_0000 outside the 32-bit
    physical space: it traps like other Execute-resolved instructions with
    cause 1 and mtval = pc+4 instead of entering Wait."""
    prefix = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        addi(-4, 0, 1),
        srli(1, 1, 32),
        addi(-3, 1, 1),                 # x1 = 0xFFFFFFFC
        jalr(0, 1, 0),
    ]
    extra = _with_handler(TRAP_HANDLER_ADDR, extra={0xFFFFFFFC: wfi()})
    result = await run_core(dut, prefix, extra_words=extra)
    result.assert_completed()
    log = read_trap_log(result)
    assert log["mcause"] == _u64(CAUSE_INSN_ACCESS), (
        f"mcause {log['mcause']:#x} != cause 1"
    )
    assert log["mepc"] == _u64(0xFFFFFFFC), f"mepc {log['mepc']:#x}"
    assert log["mtval"] == _u64(0x100000000), f"mtval {log['mtval']:#x}"
    assert log["handler_pc"] == TRAP_HANDLER_ADDR + 4
    assert result.reg(1) == 0xFFFFFFFC
