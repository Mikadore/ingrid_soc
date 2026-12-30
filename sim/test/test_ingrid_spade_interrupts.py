"""Whole-core M-mode interrupt coverage for ``ingrid_spade_core``.

Covers docs/18 §6/§7/§9/§10.3: enable matrices, per-source/global gating,
priority external > software > timer, interrupt sampling only in FetchRequest,
held vs deasserted levels, state-targeted schedules for every core state
(FetchRequest, FetchResponse, Execute, Compute, DataRequest, DataResponse)
including stalls/delayed/same-edge responses and load/store in flight,
trap-entry masking, MRET restoration, and re-entry after MRET.

The core has no FSM-state port; state-targeted scenarios are driven by
deterministic bus-event/cycle schedules documented inline and stop at the
mailbox (docs/18 §9).
"""

from __future__ import annotations

import cocotb

from sim.ref.reference import (
    CAUSE_ECALL,
    CAUSE_LOAD_MISALIGNED,
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MIE,
    CSR_MIP,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    IRQ_CAUSE_BIT,
    IRQ_CODE_EXTERNAL,
    IRQ_CODE_SOFTWARE,
    IRQ_CODE_TIMER,
    MASK64,
    MIE_MEIE,
    MIE_MSIE,
    MIE_MTIE,
    MSTATUS_MIE_BIT,
    MSTATUS_XL_FIXED,
    csr_interrupt_cause,
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    CoreBench,
    StallPattern,
    addi,
    b_type,
    csrrw,
    csrrs,
    i_type,
    li_words,
    mailbox_store,
    mtvec_setup_words,
    r_type,
    read_trap_log,
    run_core,
    s_type,
    seed_word,
    slli,
    trap_log_handler_words,
    trap_return_handler_words,
)

TRAP_HANDLER_ADDR = 0x400
RETURN_HANDLER_ADDR = 0x500
LOG_BASE = TRAP_LOG_BASE
IRQ_SW_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE
IRQ_TIMER_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_TIMER
IRQ_EXT_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
LOAD = 0x03
STORE = 0x23
NO_IRQ = (0, 0, 0)


def _u64(value: int) -> int:
    return value & MASK64


def _handler_extra(
    extra: dict[int, int] | None,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
) -> dict[int, int]:
    out = dict(extra or {})
    words = trap_log_handler_words() if handler_words is None else handler_words
    for index, word in enumerate(words):
        address = handler_addr + 4 * index
        assert address not in out, f"handler overlaps extra word at {address:#x}"
        out[address] = word
    return out


def enable_program(
    mie_value: int,
    body_words: list[int],
    *,
    handler_addr: int = TRAP_HANDLER_ADDR,
    mode: int = 0,
    pre_body: list[int] | None = None,
    enable_global: bool = True,
) -> tuple[list[int], int]:
    """Set mtvec, mie, then (optionally) mstatus.MIE last; return (words, body_pc)."""
    words = mtvec_setup_words(handler_addr, mode=mode)
    words += list(pre_body or [])
    words += li_words(29, mie_value)
    words += [csrrw(0, CSR_MIE, 29)]
    if enable_global:
        words += li_words(30, MSTATUS_MIE_BIT)
        words += [csrrs(0, CSR_MSTATUS, 30)]
    body_pc = len(words) * 4
    words += list(body_words)
    words += [mailbox_store()]
    return words, body_pc


def _make_bench(
    dut,
    words: list[int],
    *,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    stall: StallPattern | None = None,
    read_latency: int = 1,
    completion_address: int = DEFAULT_MAILBOX,
) -> CoreBench:
    bench = CoreBench(
        dut,
        stall=stall,
        read_latency=read_latency,
        completion_address=completion_address,
    )
    bench.load_program(words)
    if seed_memory:
        bench.seed_memory(seed_memory)
    extra = _handler_extra(extra_words, handler_addr, handler_words)
    for address, word in extra.items():
        bench.load_program([word], base=address)
    return bench


async def _init_bench(
    dut, words: list[int], **kwargs
) -> CoreBench:
    bench = _make_bench(dut, words, **kwargs)
    await bench.reset()
    bench.set_irqs(software=0, timer=0, external=0)
    return bench


async def run_irq_case(
    dut,
    words: list[int],
    *,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    irq_software: int = 0,
    irq_timer: int = 0,
    irq_external: int = 0,
    **kwargs,
):
    extra = _handler_extra(extra_words, handler_addr, handler_words)
    return await run_core(
        dut,
        words,
        extra_words=extra,
        seed_memory=seed_memory,
        irq_software=irq_software,
        irq_timer=irq_timer,
        irq_external=irq_external,
        **kwargs,
    )


def assert_irq_trap(
    result,
    *,
    cause: int,
    mepc: int,
    tval: int = 0,
    handler_addr: int = TRAP_HANDLER_ADDR,
    log_base: int = LOG_BASE,
) -> dict[str, int]:
    result.assert_completed()
    log = read_trap_log(result, log_base)
    assert log["mcause"] == _u64(cause), (
        f"mcause {log['mcause']:#x} != expected {_u64(cause):#x}"
    )
    assert log["mepc"] == _u64(mepc), (
        f"mepc {log['mepc']:#x} != expected {_u64(mepc):#x}"
    )
    assert log["mtval"] == _u64(tval), (
        f"mtval {log['mtval']:#x} != expected {_u64(tval):#x}"
    )
    assert log["handler_pc"] == handler_addr + 4, (
        f"handler redirected to {log['handler_pc']:#x}, "
        f"expected {handler_addr + 4:#x}"
    )
    return log


def assert_no_trap(result, note: str = "") -> None:
    result.assert_completed()
    log = read_trap_log(result)
    assert log["handler_pc"] == 0 and log["mcause"] == 0, (
        f"{note}unexpected trap handler execution: {log}"
    )


async def _advance_to_body_fetch(bench: CoreBench, body_pc: int, max_cycles: int = 20000) -> None:
    """Step with IRQ low until the body instruction's fetch command is accepted.

    Every instruction before the body is an instruction fetch (setup only uses
    register ALU/CSR instructions), so the body fetch is read command
    ``body_pc / 4 + 1``.
    """
    target_reads = body_pc // 4 + 1
    for _ in range(max_cycles):
        await bench.step()
        reads = sum(1 for c in bench.command_log if c[1] == "read")
        if reads >= target_reads:
            return
    raise AssertionError(
        f"body fetch command at pc {body_pc:#x} not reached within {max_cycles} cycles; "
        f"commands={bench.command_log[-8:]}"
    )


async def _run_held_from_body(
    dut,
    words: list[int],
    body_pc: int,
    *,
    irq_software: int = 0,
    irq_timer: int = 0,
    irq_external: int = 0,
    handler_addr: int = TRAP_HANDLER_ADDR,
    handler_words: list[int] | None = None,
    seed_memory: dict[int, int] | None = None,
    stall: StallPattern | None = None,
    read_latency: int = 1,
    max_cycles: int = 20000,
):
    """IRQ is sampled only once the body fetch has been issued; then held high.

    This covers IRQ arrival during FetchResponse/Execute/Compute/DataRequest/
    DataResponse (and stalls/delayed or same-edge responses) with a subsequent
    boundary trap after the body instruction retires (or after its synchronous
    trap, which takes precedence).
    """
    bench = await _init_bench(
        dut,
        words,
        handler_addr=handler_addr,
        handler_words=handler_words,
        seed_memory=seed_memory,
        stall=stall,
        read_latency=read_latency,
    )
    await _advance_to_body_fetch(bench, body_pc, max_cycles)
    for _ in range(max_cycles):
        await bench.step(
            irq_software=irq_software,
            irq_timer=irq_timer,
            irq_external=irq_external,
        )
        if bench.completed:
            return await bench.snapshot_result()
    diag = await bench._diagnostics()
    raise AssertionError(
        f"held-IRQ run did not complete within {max_cycles} cycles\n  {diag}"
    )


@cocotb.test()
async def interrupt_enable_matrix_and_priority(dut):
    # Global MIE=0 masks all sources regardless of mie/mip pending.
    words, body_pc = enable_program(
        0x888, [addi(55, 0, 5)], enable_global=False
    )
    result = await run_irq_case(
        dut, words, irq_software=1, irq_timer=1, irq_external=1
    )
    assert_no_trap(result, "global MIE=0: ")
    assert result.reg(5) == 55

    # mie=0 masks all sources even with global MIE=1 and all IRQ lines high.
    words, body_pc = enable_program(0, [addi(55, 0, 5)])
    result = await run_irq_case(
        dut, words, irq_software=1, irq_timer=1, irq_external=1
    )
    assert_no_trap(result, "mie=0: ")
    assert result.reg(5) == 55

    # Each source individually enabled + pending traps with its cause.
    for name, bit, cause, drive in (
        ("software", MIE_MSIE, IRQ_SW_CAUSE, {"irq_software": 1}),
        ("timer", MIE_MTIE, IRQ_TIMER_CAUSE, {"irq_timer": 1}),
        ("external", MIE_MEIE, IRQ_EXT_CAUSE, {"irq_external": 1}),
    ):
        words, body_pc = enable_program(bit, [addi(55, 0, 5)])
        result = await run_irq_case(dut, words, **drive)
        log = assert_irq_trap(result, cause=cause, mepc=body_pc)
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
        assert log["mie"] == bit
        assert result.reg(5) == 0, f"{name}: body executed after boundary trap"
        # The same enabled source does not trap when its irq input is low.
        result = await run_irq_case(dut, words)
        assert_no_trap(result, f"{name} disabled input: ")
        assert result.reg(5) == 55

    # Per-source enable mismatch: enable one source, assert another.
    for bit, drive in (
        (MIE_MSIE, {"irq_timer": 1, "irq_external": 1}),
        (MIE_MTIE, {"irq_software": 1, "irq_external": 1}),
        (MIE_MEIE, {"irq_software": 1, "irq_timer": 1}),
    ):
        words, body_pc = enable_program(bit, [addi(55, 0, 5)])
        result = await run_irq_case(dut, words, **drive)
        assert_no_trap(result, f"source mismatch bit={bit:#x}: ")
        assert result.reg(5) == 55

    # All sources enabled/pending: explicit priority external > software > timer.
    combos = (
        (1, 1, 1, IRQ_EXT_CAUSE),
        (1, 1, 0, IRQ_SW_CAUSE),
        (1, 0, 1, IRQ_EXT_CAUSE),
        (0, 1, 1, IRQ_EXT_CAUSE),
        (1, 0, 0, IRQ_SW_CAUSE),
        (0, 1, 0, IRQ_TIMER_CAUSE),
        (0, 0, 1, IRQ_EXT_CAUSE),
    )
    for sw, timer, ext, expected in combos:
        words, body_pc = enable_program(0x888, [addi(55, 0, 5)])
        result = await run_irq_case(
            dut, words, irq_software=sw, irq_timer=timer, irq_external=ext
        )
        log = assert_irq_trap(result, cause=expected, mepc=body_pc)
        assert log["mie"] == 0x888
        assert result.reg(5) == 0
        assert expected == csr_interrupt_cause(0x888, 0x888 & (
            (MIE_MSIE if sw else 0)
            | (MIE_MTIE if timer else 0)
            | (MIE_MEIE if ext else 0)
        ))


@cocotb.test()
async def interrupt_sampled_at_fetchrequest_boundary_no_fetch_issued(dut):
    words, body_pc = enable_program(
        0x888, [addi(55, 0, 5)], pre_body=[addi(0, 0, 0)]
    )
    assert body_pc % 8 == 0, "body must start on a fresh Avalon fetch word"
    bench = await _init_bench(dut, words)
    # Step with IRQ low until the final setup instruction's fetch was issued.
    setup_reads = body_pc // 4
    for _ in range(2000):
        await bench.step()
        reads = sum(1 for c in bench.command_log if c[1] == "read")
        if reads >= setup_reads:
            break
    else:
        raise AssertionError("final setup fetch not reached")
    # Assert IRQ during the setup instruction's FetchResponse/Execute so it is
    # first sampled at the following FetchRequest (body_pc); keep it held.
    for _ in range(4000):
        await bench.step(irq_software=1)
        if bench.completed:
            break
    else:
        diag = await bench._diagnostics()
        raise AssertionError(f"boundary interrupt did not complete\n  {diag}")
    result = await bench.snapshot_result()
    log = assert_irq_trap(result, cause=IRQ_SW_CAUSE, mepc=body_pc)
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
    # No fetch command may have been issued for body_pc (8-byte aligned word).
    body_reads = [
        c for c in result.command_log
        if c[1] == "read" and c[2] == (body_pc & ~7)
    ]
    assert body_reads == [], (
        f"interrupt redirect issued a fetch for body pc {body_pc:#x}: {body_reads}"
    )
    assert result.reg(5) == 0


@cocotb.test()
async def held_irq_during_alu_all_states_traps_after_retirement(dut):
    configs = (
        ("no-stall-latency0", None, 0),
        ("stall-latency1", StallPattern(period=3, stall=2), 1),
        ("stall-latency4", StallPattern(period=5, stall=3, offset=2), 4),
    )
    for name, stall, latency in configs:
        words, body_pc = enable_program(MIE_MSIE, [addi(55, 0, 5)])
        result = await _run_held_from_body(
            dut,
            words,
            body_pc,
            irq_software=1,
            stall=stall,
            read_latency=latency,
        )
        log = assert_irq_trap(
            result, cause=IRQ_SW_CAUSE, mepc=body_pc + 4
        )
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
        assert result.reg(5) == 55, f"{name}: body ALU did not retire"
        log_data = [c for c in result.command_log if c[2] == 0x600]
        assert log_data == []


@cocotb.test()
async def held_irq_during_load_and_store_in_flight(dut):
    load_value = 0xDEADBEEFCAFEF00D
    seed: dict[int, int] = {}
    seed_word(seed, 0x600, load_value)
    for name, stall, latency in (
        ("no-stall-latency0", None, 0),
        ("stall-latency2", StallPattern(period=4, stall=2), 2),
        ("heavy-stall-latency5", StallPattern(period=5, stall=4, offset=1), 5),
    ):
        words, body_pc = enable_program(
            MIE_MSIE,
            [i_type(0x600, 0, 3, 5, LOAD)],
            pre_body=[addi(0, 0, 5)],
        )
        result = await _run_held_from_body(
            dut,
            words,
            body_pc,
            irq_software=1,
            seed_memory=dict(seed),
            stall=stall,
            read_latency=latency,
        )
        log = assert_irq_trap(
            result, cause=IRQ_SW_CAUSE, mepc=body_pc + 4
        )
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
        assert result.reg(5) == load_value, f"{name}: load did not retire"
        data_reads = [
            c for c in result.command_log
            if c[1] == "read" and c[2] == 0x600
        ]
        assert len(data_reads) == 1, (
            f"{name}: expected exactly one load command, got {data_reads}"
        )

    for name, stall, latency in (
        ("no-stall-latency0", None, 0),
        ("stall-latency3", StallPattern(period=4, stall=2, offset=1), 3),
    ):
        words, body_pc = enable_program(
            MIE_MSIE,
            [s_type(0x600, 5, 0, 3)],
            pre_body=[addi(66, 0, 5)],
        )
        result = await _run_held_from_body(
            dut,
            words,
            body_pc,
            irq_software=1,
            stall=stall,
            read_latency=latency,
        )
        log = assert_irq_trap(
            result, cause=IRQ_SW_CAUSE, mepc=body_pc + 4
        )
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
        assert result.memory.word(0x600, 8) == 66, f"{name}: store did not commit"
        writes = [
            w for w in result.writes if w[1] == 0x600
        ]
        assert len(writes) == 1, (
            f"{name}: expected one store to 0x600, got {writes}"
        )


@cocotb.test()
async def deasserted_irq_in_fetch_response_not_recorded(dut):
    for latency in (0, 5):
        words, body_pc = enable_program(MIE_MSIE, [addi(55, 0, 5)])
        bench = await _init_bench(dut, words, read_latency=latency)
        await _advance_to_body_fetch(bench, body_pc)
        if latency == 0:
            # The same-edge response is presented while the core is in
            # FetchResponse; pulse IRQ for that response cycle only.
            await bench.step(irq_software=1)
        else:
            pending_cycle = bench.pending[0]
            while bench.cycle < pending_cycle:
                await bench.step(irq_software=1)
        # Deassert well before the next FetchRequest boundary.
        bench.set_irqs(software=0)
        result = await bench.run_until_completion()
        assert_no_trap(result, f"fetch-response pulse latency={latency}: ")
        assert result.reg(5) == 55


@cocotb.test()
async def deasserted_irq_in_data_response_not_recorded(dut):
    load_value = 0x0123456789ABCDEF
    seed: dict[int, int] = {}
    seed_word(seed, 0x600, load_value)
    for latency in (0, 5):
        words, body_pc = enable_program(
            MIE_MSIE, [i_type(0x600, 0, 3, 5, LOAD)]
        )
        bench = await _init_bench(
            dut, words, seed_memory=dict(seed), read_latency=latency
        )
        # Run with IRQ low until the load's data read command is accepted;
        # the core is then in DataResponse (or in Issue-adjacent DataResponse).
        for _ in range(4000):
            await bench.step()
            if any(
                c[1] == "read" and c[2] == 0x600 for c in bench.command_log
            ):
                break
        else:
            raise AssertionError("load data command not observed")
        if latency == 0:
            await bench.step(irq_software=1)
        else:
            pending_cycle = bench.pending[0]
            while bench.cycle < pending_cycle:
                await bench.step(irq_software=1)
        bench.set_irqs(software=0)
        result = await bench.run_until_completion()
        assert_no_trap(result, f"data-response pulse latency={latency}: ")
        assert result.reg(5) == load_value


@cocotb.test()
async def deasserted_irq_across_load_transaction_not_recorded(dut):
    load_value = 0xCAFEBABE12345678
    seed: dict[int, int] = {}
    seed_word(seed, 0x600, load_value)
    words, body_pc = enable_program(
        MIE_MSIE, [i_type(0x600, 0, 3, 5, LOAD)]
    )
    bench = await _init_bench(
        dut, words, seed_memory=dict(seed), read_latency=6
    )
    await _advance_to_body_fetch(bench, body_pc)
    # Hold IRQ high from immediately after the body fetch acceptance through
    # FetchResponse, Execute, Compute, DataRequest and into DataResponse, then
    # deassert before the delayed data response arrives / next FetchRequest.
    for _ in range(4000):
        await bench.step(irq_software=1)
        if any(c[1] == "read" and c[2] == 0x600 for c in bench.command_log):
            break
    else:
        raise AssertionError("load data command not observed while IRQ high")
    pending_cycle = bench.pending[0]
    while bench.cycle < pending_cycle:
        await bench.step(irq_software=1)
    bench.set_irqs(software=0)
    result = await bench.run_until_completion()
    assert_no_trap(result, "across-load pulse: ")
    assert result.reg(5) == load_value


@cocotb.test()
async def deasserted_irq_across_store_transaction_not_recorded(dut):
    words, body_pc = enable_program(
        MIE_MSIE,
        [s_type(0x600, 5, 0, 3)],
        pre_body=[addi(66, 0, 5)],
    )
    bench = await _init_bench(dut, words, read_latency=0)
    await _advance_to_body_fetch(bench, body_pc)
    # Hold IRQ high from after the body fetch acceptance through the store
    # command and its local DataResponse consumption; deassert before the
    # next FetchRequest boundary.
    for _ in range(4000):
        await bench.step(irq_software=1)
        if any(
            c[1] == "write" and c[2] == 0x600 for c in bench.command_log
        ):
            break
    else:
        raise AssertionError("store command not observed while IRQ high")
    await bench.step(irq_software=1)
    bench.set_irqs(software=0)
    result = await bench.run_until_completion()
    assert_no_trap(result, "across-store pulse: ")
    assert result.memory.word(0x600, 8) == 66
    assert result.reg(5) == 66


@cocotb.test()
async def deasserted_irq_during_waitrequest_stalls_not_recorded(dut):
    load_value = 0x55AA55AA12345678
    seed: dict[int, int] = {}
    seed_word(seed, 0x600, load_value)
    bodies = [
        ("alu", [addi(55, 0, 5)], None),
        ("load", [i_type(0x600, 0, 3, 5, LOAD)], load_value),
    ]
    stall = StallPattern(period=3, stall=2, offset=1)
    for name, body, expected in bodies:
        words, body_pc = enable_program(MIE_MSIE, body)
        # First run with IRQ low to find cycles where a bus command is stalled
        # by waitrequest; those cycles are always inside FetchResponse or
        # DataResponse, never FetchRequest.
        baseline = await _init_bench(
            dut,
            words,
            seed_memory=dict(seed),
            stall=stall,
            read_latency=2,
        )
        base_result = await baseline.run_until_completion()
        assert_no_trap(base_result, f"stall baseline {name}: ")
        stalled_cycles = {
            cycle
            for cycle, wait, read, write, *_ in baseline.history
            if wait and (read or write)
        }
        assert stalled_cycles, f"{name}: stall pattern never stalled a command"
        bench = await _init_bench(
            dut,
            words,
            seed_memory=dict(seed),
            stall=stall,
            read_latency=2,
        )
        for _ in range(4000):
            irq = 1 if bench.cycle in stalled_cycles else 0
            if await bench.step(irq_software=irq):
                break
        else:
            diag = await bench._diagnostics()
            raise AssertionError(
                f"{name}: replay with stalled-cycle IRQ did not complete\n  {diag}"
            )
        result = await bench.snapshot_result()
        assert_no_trap(result, f"stall replay {name}: ")
        if name == "alu":
            assert result.reg(5) == 55
        else:
            assert result.reg(5) == expected


@cocotb.test()
async def held_irq_sync_trap_wins_over_pending_interrupt(dut):
    # ECALL in Execute.
    words, body_pc = enable_program(MIE_MSIE, [0x00000073])
    result = await _run_held_from_body(
        dut, words, body_pc, irq_software=1
    )
    log = assert_irq_trap(
        result, cause=CAUSE_ECALL, mepc=body_pc, tval=0
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
    assert log["mcause"] != IRQ_SW_CAUSE

    # Misaligned load in DataResponse, with IRQ held from FetchResponse onward.
    seed: dict[int, int] = {}
    seed_word(seed, 0x300, 0x1122334455667788)
    words, body_pc = enable_program(
        MIE_MSIE,
        [i_type(0, 2, 1, 10, LOAD)],
        pre_body=[addi(0x301, 0, 2), addi(77, 0, 10)],
    )
    result = await _run_held_from_body(
        dut, words, body_pc, irq_software=1, seed_memory=seed
    )
    log = assert_irq_trap(
        result,
        cause=CAUSE_LOAD_MISALIGNED,
        mepc=body_pc,
        tval=0x301,
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
    assert result.reg(10) == 77
    assert not any(c[2] == 0x300 for c in result.command_log)


@cocotb.test()
async def mret_restores_mie_and_returns_without_reentry_when_irq_drops(dut):
    handler_addr = RETURN_HANDLER_ADDR
    words, body_pc = enable_program(
        MIE_MSIE,
        [
            addi(77, 0, 5),
            csrrs(6, CSR_MSTATUS, 0),
        ],
        handler_addr=handler_addr,
    )
    bench = await _init_bench(
        dut,
        words,
        handler_addr=handler_addr,
        handler_words=trap_return_handler_words(mepc_delta=0),
    )
    bench.set_irqs(software=1)
    # Run until the handler's first log store is accepted; the handler still
    # has CSR reads/mret left, so deasserting IRQ now is well before MRET.
    for _ in range(4000):
        await bench.step()
        if any(address == LOG_BASE for _, address, _, _ in bench.writes):
            break
    else:
        diag = await bench._diagnostics()
        raise AssertionError(f"handler log store not observed\n  {diag}")
    bench.set_irqs(software=0)
    result = await bench.run_until_completion()
    log = assert_irq_trap(
        result,
        cause=IRQ_SW_CAUSE,
        mepc=body_pc,
        tval=0,
        handler_addr=handler_addr,
    )
    assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880), "trap entry must clear MIE and set MPIE"
    assert log["mie"] == MIE_MSIE
    assert result.reg(5) == 77, "MRET must return to mepc and continue"
    assert result.reg(6) == (MSTATUS_XL_FIXED | 0x0088), (
        "MRET must restore MIE from MPIE, set MPIE=1, and set MPP=U (0)"
    )
    # Main program, not the handler, wrote the mailbox.
    assert result.completion_write is not None
    assert result.completion_write[1] == DEFAULT_MAILBOX


@cocotb.test()
async def mret_reenters_while_irq_held_then_handler_disables_source(dut):
    handler_addr = RETURN_HANDLER_ADDR
    # Handler at 0x500: increment x27, log counter@0x720 and mcause/mepc;
    # if x27 != 2, MRET immediately (same mepc -> re-entry); on the second
    # entry clear mie, then MRET so the interrupted instruction finally runs.
    handler = [
        addi(LOG_BASE, 0, 30),
        addi(1, 27, 27),
        s_type(0x20, 27, 30, 3),                # 0x720 = count
        csrrs(28, CSR_MCAUSE, 0),
        s_type(0, 28, 30, 3),
        csrrs(29, CSR_MEPC, 0),
        s_type(8, 29, 30, 3),
        addi(2, 0, 29),
        b_type(8, 29, 27, 1),                   # bne x27, x29, +8 -> mret
        csrrw(0, CSR_MIE, 0),                   # second entry: disable mie
        0x30200073,                             # mret
    ]
    words, body_pc = enable_program(
        MIE_MSIE,
        [
            addi(55, 0, 5),
            csrrs(6, CSR_MSTATUS, 0),
        ],
        handler_addr=handler_addr,
    )
    result = await run_irq_case(
        dut,
        words,
        handler_addr=handler_addr,
        handler_words=handler,
        irq_software=1,
    )
    result.assert_completed()
    assert read_trap_log(result)["mcause"] == IRQ_SW_CAUSE
    assert read_trap_log(result)["mepc"] == body_pc
    assert result.memory.word(0x720, 8) == 2, "interrupt must re-enter after MRET"
    assert result.reg(27) == 2
    assert result.reg(5) == 55
    assert result.reg(6) == (MSTATUS_XL_FIXED | 0x0088)
    allowed = {
        LOG_BASE, LOG_BASE + 8, 0x720, DEFAULT_MAILBOX
    }
    assert {address for _, address, _, _ in result.writes} <= allowed


@cocotb.test()
async def held_irq_during_mdu_mul_and_div_traps_after_retirement(dut):
    # Interrupts are sampled only at FetchRequest, so an IRQ arriving during
    # MduRequest or the 64-cycle MduResponse wait must let MUL/DIV commit its
    # result intact and then trap at pc+4.
    cases = (
        ("mul", r_type(1, 2, 1, 0, 5, 0x33), 0, (-17 * 5) & MASK64),
        ("div-immediate", r_type(1, 2, 1, 4, 5, 0x33), 0, (-3) & MASK64),
        ("div-mid-calc", r_type(1, 2, 1, 4, 5, 0x33), 16, (-3) & MASK64),
    )
    for label, instr, delay_cycles, expected_x5 in cases:
        words, body_pc = enable_program(
            MIE_MSIE,
            [instr],
            pre_body=[addi(-17, 0, 1), addi(5, 0, 2), addi(0, 0, 5)],
        )
        bench = await _init_bench(dut, words, read_latency=1)
        await _advance_to_body_fetch(bench, body_pc)
        for _ in range(delay_cycles):
            await bench.step()
        bench.set_irqs(software=1)
        result = await bench.run_until_completion()
        log = assert_irq_trap(result, cause=IRQ_SW_CAUSE, mepc=body_pc + 4)
        assert log["mstatus"] == (MSTATUS_XL_FIXED | 0x1880)
        assert result.reg(5) == expected_x5, (
            f"{label}: x5={result.reg(5):#018x}, expected {expected_x5:#018x}"
        )
