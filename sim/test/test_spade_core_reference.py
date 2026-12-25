"""Differential RV64I verification against the QEMU user-mode reference.

Each seeded program from ``sim/ref/rv64_programs.py`` runs on two
independent executors:

* the generated Spade core (this bench), and
* QEMU user-mode ``qemu-riscv64``, pinned and described in
  ``sim/ref/qemu_reference.py``.

The bench then compares, per program:

* every architectural register after the program body (the QEMU CPU
  dump logged before the epilogue's first store), except the two exit
  setup registers a0/a7 (x10/x17), which the core overwrites after the
  dump stores; x10/x17 are asserted explicitly instead,
* the epilogue's memory dump region: 31 ``sd`` stores of x1..x31 written
  by the core, compared word-for-word against the QEMU register state,
  which cross-checks store lanes and the debug read path,
* completion: the core stops when the slave model accepts the mailbox store
  at ``0x27F0`` (``sd x0, -16(x30)`` after the exit setup, before the Linux
  exit ECALL traps); QEMU still runs through to its exit ECALL. The legacy
  halt outputs must remain inactive (the core never executes that ECALL as a
  halt convention).

The tests skip themselves (with a logged reason) when the pinned QEMU
is not available; see ``qemu_reference.qemu_available`` for re-pinning.
"""

import cocotb

from sim.ref import qemu_reference as qref
from sim.ref import rv64_programs as programs
from sim.test.spade_core_harness import run_core

QEMU_USABLE, QEMU_REASON = qref.qemu_available()

#: Deterministic seeds; the generator is a fixed-structure
#: ``random.Random(seed)`` program, so every run produces the same
#: programs (same Python semantics, no wall-clock input).
SEEDS = tuple(range(1, 9))


@cocotb.test(skip=not QEMU_USABLE)
async def differential_programs_match_qemu(dut):
    if not QEMU_USABLE:
        raise RuntimeError(QEMU_REASON)  # unreachable when skipped
    dut._log.info(f"QEMU reference: {QEMU_REASON}")
    for seed in SEEDS:
        program = programs.generate(seed)
        words = program["words"]
        expected = qref.run_reference(words, program["first_dump_pc"])

        result = await run_core(
            dut,
            words,
            completion_address=program["mailbox_address"],
        )
        result.assert_completed(f"seed {seed}: ")
        assert program["mailbox_address"] == 0x27F0
        assert result.completion_write is not None
        assert result.completion_write[1] == program["mailbox_address"], (
            f"seed {seed}: completion write {result.completion_write} did not "
            f"hit mailbox {program['mailbox_address']:#x}"
        )
        assert result.completion_write[2] == 0xFF  # full sd word
        assert result.completion_write[3] == 0

        # x10/a0 and x17/a7 are set by the exit sequence after the dump
        # stores, so the QEMU body-state dump predates them.
        assert result.reg(17) == 93, f"seed {seed}: a7 not set up"
        assert result.reg(10) == 0, f"seed {seed}: a0 not set up"
        for index in range(32):
            if index in (10, 17):
                continue
            assert result.reg(index) == expected[index], (
                f"seed {seed}: x{index} = {result.reg(index):#x}, "
                f"reference {expected[index]:#x}"
            )

        # The core's dump region must match the reference register state
        # word for word (store lanes + debug-read cross-check).
        for reg in range(1, 32):
            address = program["dump_base"] + (reg - 1) * 8
            value = result.memory.word(address, 8)
            assert value == expected[reg], (
                f"seed {seed}: dump of x{reg} at {address:#x} = {value:#x}, "
                f"reference {expected[reg]:#x}"
            )
        # Mailbox word itself is inside the reserved data segment and was
        # written with zero by the mailbox store.
        assert result.memory.word(program["mailbox_address"], 8) == 0
