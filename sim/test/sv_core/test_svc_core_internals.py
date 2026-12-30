"""Internal core-internals verification through ``ingrid_svc_core_probe``.

The probe exposes the FSM state, trap selection, commit/writeback signals,
MDU request handshake, memory response flags and WFI wake condition in
addition to the exact boundary ports. Checks cover trap priority combinations,
precise no-command trap edges, fetch-address trap loops, MDU next-PC overflow
before request launch, WFI quiescence/wake gating and reset clearing.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import Timer

from sim.ref.reference import (
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CSR_MIE,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVEC,
    IRQ_CAUSE_BIT,
    IRQ_CODE_EXTERNAL,
    IRQ_CODE_SOFTWARE,
    MIE_MEIE,
    MIE_MSIE,
    MSTATUS_MIE_BIT,
)
from sim.test.spade_core_harness import (
    CoreBench,
    addi,
    csrrw,
    csrrs,
    jal,
    jalr,
    li_words,
    mailbox_store,
    mtvec_setup_words,
    r_type,
    slli,
    srli,
    trap_log_handler_words,
    wfi,
)

STATE_BOUNDARY = 0
STATE_FETCH = 1
STATE_FETCH_WAIT = 2
STATE_DECODE = 3
STATE_EXECUTE = 4
STATE_MEM = 5
STATE_MEM_ISSUE = 6
STATE_MEM_WAIT = 7
STATE_MDU_REQ = 8
STATE_MDU_RESP = 9
STATE_WFI = 10
IRQ_EXT_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
IRQ_SW_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE
OP = 0x33


async def settle() -> None:
    await Timer(1, unit="ns")


def obs(dut) -> dict[str, int]:
    return {
        "state": int(dut.state_obs.value),
        "trap_taken": int(dut.trap_taken_obs.value),
        "cause": int(dut.trap_cause_obs.value),
        "tval": int(dut.trap_tval_obs.value),
        "trap_pc": int(dut.trap_pc_obs.value),
        "mret": int(dut.mret_valid_obs.value),
        "csr_commit": int(dut.csr_commit_obs.value),
        "wb_valid": int(dut.wb_valid_obs.value),
        "wb_rd": int(dut.wb_rd_obs.value),
        "wb_data": int(dut.wb_data_obs.value),
        "mdu_valid": int(dut.mdu_req_valid_obs.value),
        "mdu_accepted": int(dut.mdu_req_accepted_obs.value),
        "wait_wake": int(dut.wait_wake_obs.value),
        "mem_rsp_valid": int(dut.mem_rsp_valid_obs.value),
        "mem_store_accepted": int(dut.mem_store_accepted_obs.value),
        "read": int(dut.avm_read.value),
        "write": int(dut.avm_write.value),
    }


def handler_extra(handler_addr=0x400):
    words = trap_log_handler_words()
    return {handler_addr + 4 * i: word for i, word in enumerate(words)}


async def init_bench(dut, words, extra=None) -> CoreBench:
    bench = CoreBench(dut, read_latency=1)
    bench.load_program(words)
    if extra:
        for address, word in extra.items():
            bench.load_program([word], base=address)
    await bench.reset()
    bench.set_irqs(software=0, timer=0, external=0)
    await settle()
    return bench


async def step_until(bench, predicate, max_cycles=8000, irq_software=None,
                     irq_timer=None, irq_external=None) -> dict[str, int]:
    for _ in range(max_cycles):
        await bench.step(
            irq_software=irq_software,
            irq_timer=irq_timer,
            irq_external=irq_external,
        )
        snap = obs(bench.dut)
        if predicate(snap):
            return snap
    raise AssertionError("probe predicate not reached")


@cocotb.test()
async def reset_and_bus_sequencing_visit_named_states(dut):
    program = [addi(11, 0, 5), mailbox_store()]
    bench = await init_bench(dut, program)
    assert obs(dut)["state"] == STATE_BOUNDARY
    visited = []
    previous_command = None
    for _ in range(4000):
        before = obs(dut)
        assert not (before["read"] and before["write"]), "read and write asserted"
        if before["read"] or before["write"]:
            command_now = (
                before["read"], before["write"],
                int(dut.avm_address.value), int(dut.avm_byteenable.value),
                int(dut.avm_writedata.value),
            )
            if int(dut.avm_waitrequest.value) and previous_command is not None:
                assert previous_command == command_now, "command changed under stall"
            previous_command = command_now
        else:
            previous_command = None
        if await bench.step():
            break
        after = obs(dut)
        assert 0 <= after["state"] <= 10
        if not visited or visited[-1] != after["state"]:
            visited.append(after["state"])
    else:
        raise AssertionError("normal program did not complete")
    assert bench.completed
    assert bench.first_command_address == 0
    for state in (STATE_BOUNDARY, STATE_FETCH, STATE_FETCH_WAIT, STATE_DECODE,
                  STATE_EXECUTE):
        assert state in visited, f"FSM never visited state {state}"
    reads = [c for c in bench.command_log if c[1] == "read"]
    writes = [c for c in bench.command_log if c[1] == "write"]
    assert len(reads) == 2 and len(writes) == 1, (
        f"expected 2 instruction reads + 1 mailbox write, got {bench.command_log}"
    )
    assert all(c[2] == 0 for c in reads)
    assert all(c[2] == 0x7F0 for c in writes)


@cocotb.test()
async def execute_illegal_wins_over_pending_irq_and_no_trap_command(dut):
    words = mtvec_setup_words(0x400)
    words += li_words(29, MIE_MSIE) + [csrrw(0, CSR_MIE, 29)]
    words += li_words(30, MSTATUS_MIE_BIT) + [csrrs(0, CSR_MSTATUS, 30)]
    body_pc = len(words) * 4
    words += [0x00000000]  # illegal body
    bench = await init_bench(dut, words, handler_extra())
    reads_needed = body_pc // 4 + 1
    for _ in range(4000):
        await bench.step(irq_software=0)
        if sum(1 for c in bench.command_log if c[1] == "read") >= reads_needed:
            break
    else:
        raise AssertionError("body fetch not reached")
    snap = await step_until(
        bench, lambda s: s["trap_taken"] == 1, max_cycles=64, irq_software=1
    )
    assert snap["state"] == STATE_EXECUTE
    assert snap["cause"] == CAUSE_ILLEGAL, f"cause={snap['cause']:#x}"
    assert snap["tval"] == 0
    assert snap["trap_pc"] == body_pc
    assert snap["csr_commit"] == 0
    assert snap["read"] == 0 and snap["write"] == 0, "trap edge issued a command"
    assert snap["wb_valid"] == 0
    await bench.step(irq_software=1)
    after = obs(dut)
    assert after["state"] == STATE_BOUNDARY
    assert after["trap_taken"] == 0


@cocotb.test()
async def csr_illegal_wins_over_next_pc_overflow_in_execute(dut):
    top_word = csrrs(10, 0x100, 0)
    words = mtvec_setup_words(0x400) + [
        addi(-4, 0, 1), srli(1, 1, 32), addi(-3, 1, 1), jalr(0, 1, 0)
    ]
    extra = handler_extra()
    extra[0xFFFFFFFC] = top_word
    bench = await init_bench(dut, words, extra)
    for _ in range(8000):
        await bench.step()
        snap = obs(dut)
        if snap["state"] == STATE_EXECUTE and snap["trap_taken"] == 1:
            assert snap["cause"] == CAUSE_ILLEGAL, f"cause={snap['cause']:#x}"
            assert snap["tval"] == top_word, f"tval={snap['tval']:#x}"
            assert snap["trap_pc"] == 0xFFFFFFFC
            assert snap["csr_commit"] == 0
            assert snap["read"] == 0 and snap["write"] == 0
            break
    else:
        raise AssertionError("target Execute trap never reached")


@cocotb.test()
async def mdu_request_overflow_traps_before_any_request(dut):
    top_word = r_type(1, 5, 5, 0, 8, OP)
    words = mtvec_setup_words(0x400) + [
        addi(-4, 0, 1), srli(1, 1, 32), addi(-3, 1, 1), jalr(0, 1, 0)
    ]
    extra = handler_extra()
    extra[0xFFFFFFFC] = top_word
    bench = await init_bench(dut, words, extra)
    for _ in range(8000):
        await bench.step()
        snap = obs(dut)
        if snap["state"] == STATE_MDU_REQ and snap["trap_taken"] == 1:
            assert snap["cause"] == CAUSE_INSN_ACCESS, f"cause={snap['cause']:#x}"
            assert snap["tval"] == 0x100000000, f"tval={snap['tval']:#x}"
            assert snap["trap_pc"] == 0xFFFFFFFC
            assert snap["mdu_valid"] == 0, "request_valid launched despite overflow"
            assert snap["mdu_accepted"] == 0
            assert snap["read"] == 0 and snap["write"] == 0
            assert snap["wb_valid"] == 0
            break
    else:
        raise AssertionError("MDU overflow trap not observed")


@cocotb.test()
async def fetch_invalid_range_trap_loop_probe(dut):
    words = [addi(1, 0, 1), slli(1, 1, 32),
             csrrw(0, CSR_MTVEC, 1), 0x00000073, addi(0, 0, 0)]
    bench = await init_bench(dut, words)
    for _ in range(600):
        await bench.step()
        snap = obs(dut)
        if snap["state"] == STATE_FETCH and snap["trap_taken"] == 1:
            assert snap["cause"] == CAUSE_INSN_ACCESS
            assert snap["tval"] == 0x100000000, f"tval={snap['tval']:#x}"
            assert snap["trap_pc"] == 0x100000000
            assert snap["read"] == 0 and snap["write"] == 0
            assert not bench.completed
            break
    else:
        raise AssertionError("fetch invalid-range trap not observed")
    assert bench.command_log and all(c[1] == "read" for c in bench.command_log)
    assert [c[2] for c in bench.command_log] == [0, 0, 8, 8]


def wfi_setup_words(*, mie=0, global_mie=False):
    words = mtvec_setup_words(0x400)
    if mie:
        words += li_words(29, mie) + [csrrw(0, CSR_MIE, 29)]
    if global_mie:
        words += li_words(30, MSTATUS_MIE_BIT) + [csrrs(0, CSR_MSTATUS, 30)]
    wfi_pc = len(words) * 4
    words += [wfi()]
    return words, wfi_pc


@cocotb.test()
async def wfi_quiescence_wake_condition_and_reset_probe(dut):
    words, wfi_pc = wfi_setup_words(mie=MIE_MEIE, global_mie=True)
    words += [addi(99, 0, 6), jal(0, 0)]
    bench = await init_bench(dut, words, handler_extra())
    snap = await step_until(
        bench, lambda s: s["state"] == STATE_WFI, max_cycles=8000
    )
    assert snap["wait_wake"] == 0 and snap["trap_taken"] == 0
    for _ in range(8):
        await bench.step()
        s = obs(dut)
        assert s["state"] == STATE_WFI
        assert s["read"] == 0 and s["write"] == 0
        assert s["wb_valid"] == 0 and s["trap_taken"] == 0
        assert bench.writes == []
    bench.set_irqs(external=1)
    await settle()
    pre = obs(dut)
    assert pre["state"] == STATE_WFI
    assert pre["wait_wake"] == 1
    assert pre["trap_taken"] == 1
    assert pre["cause"] == IRQ_EXT_CAUSE
    assert pre["tval"] == 0
    assert pre["trap_pc"] == ((wfi_pc + 4) & ((1 << 64) - 1))
    assert pre["read"] == 0 and pre["write"] == 0
    await bench.step(irq_external=1)
    s = obs(dut)
    assert s["state"] == STATE_BOUNDARY
    assert s["trap_taken"] == 0
    dut.rst.value = 1
    await bench.step(irq_external=0)
    s = obs(dut)
    assert s["state"] == STATE_BOUNDARY
    assert s["read"] == 0 and s["write"] == 0
    dut.rst.value = 0


@cocotb.test()
async def wfi_wake_independent_of_global_mie_probe(dut):
    words, wfi_pc = wfi_setup_words(mie=MIE_MEIE, global_mie=False)
    words += [addi(77, 0, 6), mailbox_store()]
    bench = await init_bench(dut, words, handler_extra())
    await step_until(bench, lambda s: s["state"] == STATE_WFI, max_cycles=8000)
    bench.set_irqs(external=1)
    await settle()
    pre = obs(dut)
    assert pre["wait_wake"] == 1, "wake rule must ignore global mstatus.MIE"
    assert pre["trap_taken"] == 0, "MIE clear wake must not take a trap"
    assert pre["read"] == 0 and pre["write"] == 0
    await bench.step(irq_external=1)
    s = obs(dut)
    assert s["state"] == STATE_BOUNDARY
    assert s["trap_taken"] == 0
    result = await bench.run_until_completion()
    assert result.completed
    assert result.reg(6) == 77
