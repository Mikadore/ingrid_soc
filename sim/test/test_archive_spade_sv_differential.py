"""ARCHIVED opt-in architectural differential test: generated Spade core vs
the archived hand-written SystemVerilog twin (``archive_spade_sv_core``).

This suite lives under the explicit ``spade-archive-sv`` test suite only and
is never part of ``ingrid test spade`` or any default build/test path. It is
the historical architectural comparison for the archived twin in
rtl/archive/spade_sv/.

DUT: ``archive_spade_sv_diff_top`` (sim/diff/archive_spade_sv_diff_top.sv),
which instantiates ``ingrid_spade_core`` (build/spade.sv) and
``archive_spade_sv_core`` (rtl/archive/spade_sv/) side by side, each with its
own Avalon slave interface.

Latency note (registered ALU inputs, docs/17): the Spade core on this branch
spends one extra core clock in the new ``Compute`` state (Execute captures
the ALU operands and execution context into a register; Compute evaluates
the ALU and commits). The archived twin still implements the previous
single-cycle-execute core. The two implementations are therefore
deliberately NOT cycle-equivalent anymore, and the former cycle-by-cycle
comparison (valid only for the single-cycle base revision) is replaced here
by an architectural comparison: the same program is run on each core against
an identical slave model (same stall pattern, same read latency) and the
runs are compared on

* the final architectural register file (x0..x31 through the debug port),
* the full memory contents after the run,
* the sequence of accepted write transactions (address, byte-enable,
  write data -- cycle indices excluded),
* halt reason and halt PC.

Both implementations are held to the same slave-side protocol rules
(command stability under waitrequest, at most one outstanding command,
same-edge or later read responses, reset discards pending responses).

What this establishes
---------------------
For every exercised scenario the two implementations agree
architecturally, including across the extra Compute cycle: instruction
execution across the implemented RV64I subset (ALU, RV64 word ops,
loads/stores of every width and lane, branches taken and untaken, JAL/JALR,
FENCE, ECALL/EBREAK, illegal encodings), every documented fault class,
operand/control alignment across the Compute boundary (store data and
load/store addresses stay valid through the data transaction), and reset
behaviour (reset pulses of different lengths, reset mid-run, restart, and
convergence to identical final states).

What this does not establish
----------------------------
* Cycle-by-cycle equivalence: intentionally absent -- the changed core is
  one execute cycle longer by design; per-instruction cycle costs are
  documented in docs/17.
* Exhaustive equivalence: only the directed and seeded-random stimulus
  below (bounded program lengths, one outstanding bus command) was
  exercised; not a formal proof.
* Timing: simulation compares values, not delays; post-fit timing is
  measured separately with Quartus (docs/17).
* The 2-state Verilator build cannot observe X-propagation differences;
  Questa runs see matching-unknown power-up state only before the first
  reset edge, and comparisons start after the first clock edge.
* A modeling error shared by both implementations would pass here; the
  Spade benches (component suite + QEMU reference) independently pin the
  changed Spade core against its documented contract, and the twin's own
  suites pin it to the previous core (against which it is
  cycle-equivalent).
"""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import Timer

from sim.test.spade_core_harness import (
    SparseMemory,
    StallPattern,
    addi,
    b_type,
    ebreak,
    ecall,
    fence,
    i_type,
    jal,
    jalr,
    r_type,
    s_type,
    u_type,
)


async def _settle() -> None:
    await Timer(1, unit="ns")


def _int(sig) -> int:
    """Value of a cocotb handle as an int; unknown (X/Z) states compare by
    their literal representation so matching-unknown still passes (Verilator
    is 2-state; Questa 4-state runs only see unknowns before the first
    reset edge)."""
    try:
        return int(sig.value)
    except (TypeError, ValueError):
        return str(sig.value)


class CoreDriver:
    """Drives one core of the differential top to architectural completion.

    The Avalon slave model mirrors sim/test/spade_core_harness.py:
    waitrequestAllowance=0, commands transfer on the edge where
    read/write is high and waitrequest low, reads respond on the
    acceptance edge or later, reset discards pending responses.
    """

    def __init__(self, dut, prefix: str, *, stall: StallPattern | None = None,
                 read_latency: int = 1, latency_rng: random.Random | None = None):
        self.dut = dut
        self.p = prefix
        self.memory = SparseMemory()
        self.stall = stall or StallPattern(period=1000, stall=0)
        self.read_latency = read_latency
        self.latency_rng = latency_rng
        self.cycle = 0
        self.pending: tuple[int, int] | None = None
        self.writes: list[tuple[int, int, int]] = []  # (addr, byteenable, data)
        self.commands = 0
        self.last_command = None
        self.first_edge_done = False

    def _sig(self, name: str):
        return getattr(self.dut, f"{self.p}_{name}")

    def _in(self, name: str, value) -> None:
        getattr(self.dut, f"{self.p}_{name}").value = value

    def drive_defaults(self, *, rst: int = 0) -> None:
        self._in("waitrequest", 0)
        self._in("readdata", 0)
        self._in("readdatavalid", 0)
        getattr(self.dut, f"{self.p}_rst").value = rst

    def hold_reset(self) -> None:
        """Keep this core in reset while the other one runs."""
        getattr(self.dut, f"{self.p}_rst").value = 1
        self._in("waitrequest", 0)
        self._in("readdata", 0)
        self._in("readdatavalid", 0)

    async def reset(self, edges: int = 2) -> None:
        self.pending = None
        self.cycle = 0
        self.commands = 0
        self.writes = []
        self.last_command = None
        self.drive_defaults(rst=1)
        for _ in range(edges):
            self.dut.clk.value = 1
            await _settle()
            self.first_edge_done = True
            self.dut.clk.value = 0
            await _settle()
        getattr(self.dut, f"{self.p}_rst").value = 0
        await _settle()

    def load_program(self, words: list[int], *, base: int = 0) -> None:
        assert base % 4 == 0
        for index, word in enumerate(words):
            for lane in range(4):
                self.memory.bytes[base + 4 * index + lane] = (word >> (8 * lane)) & 0xFF

    def seed_memory(self, data: dict[int, int]) -> None:
        self.memory.bytes.update(data)

    async def read_registers(self) -> list[int]:
        values = []
        for index in range(32):
            self.dut.dbg_addr.value = index
            await _settle()
            values.append(_int(self._sig("dbg_value")))
        self.dut.dbg_addr.value = 0
        return values

    async def step(self) -> bool:
        dut = self.dut
        wait = self.stall.at(self.cycle)
        self._in("waitrequest", int(wait))
        response = self.pending is not None and self.pending[0] == self.cycle
        if response:
            self._in("readdata", self.pending[1])
            self._in("readdatavalid", 1)
            self.pending = None
        else:
            self._in("readdatavalid", 0)
        await _settle()

        read = _int(self._sig("avm_read"))
        write = _int(self._sig("avm_write"))
        address = _int(self._sig("avm_address"))
        byteenable = _int(self._sig("avm_byteenable"))
        writedata = _int(self._sig("avm_writedata"))
        command = read or write

        assert not (read and write), "read and write asserted together"
        if command and wait and self.last_command is not None:
            assert self.last_command == (read, write, address, byteenable, writedata), (
                f"[{self.p}] command changed during waitrequest at cycle {self.cycle}"
            )
        self.last_command = (read, write, address, byteenable, writedata) if command else None
        if self.pending is not None:
            assert not command, f"[{self.p}] new command while a response is pending"
        if command and not wait:
            assert address % 8 == 0, f"[{self.p}] bus address {address:#x} not word aligned"
            assert 0 <= byteenable <= 0xFF
            self.commands += 1
            if read:
                assert self.pending is None
                latency = self.read_latency
                if self.latency_rng is not None:
                    latency = self.latency_rng.randint(0, 3)
                if latency == 0:
                    self._in("readdata", self.memory.read_word(address))
                    self._in("readdatavalid", 1)
                    await _settle()
                else:
                    self.pending = (self.cycle + latency,
                                    self.memory.read_word(address))
            else:
                self.memory.write(address, byteenable, writedata)
                self.writes.append((address, byteenable, writedata))

        dut.clk.value = 1
        await _settle()
        self.first_edge_done = True
        dut.clk.value = 0
        await _settle()
        self.cycle += 1
        return bool(_int(self._sig("halt")))

    async def run_until_halt(self, max_cycles: int = 8000) -> None:
        for _ in range(max_cycles):
            if await self.step():
                return
        raise AssertionError(
            f"[{self.p}] core did not halt within {max_cycles} cycles "
            f"(commands={self.commands})"
        )

    async def snapshot(self) -> dict:
        registers = await self.read_registers()
        return {
            "registers": registers,
            "halt_reason": _int(self._sig("halt_reason")),
            "halt_pc": _int(self._sig("halt_pc")),
            "memory": dict(self.memory.bytes),
            "writes": list(self.writes),
            "commands": self.commands,
        }


class ArchDiffBench:
    """Runs the same program on both cores (sequentially, each against its
    own identical slave model) and compares architectural outcomes."""

    def __init__(self, dut, *, stall=None, read_latency=1,
                 latency_rng=None, max_cycles: int = 8000):
        self.dut = dut
        self.stall = stall
        self.read_latency = read_latency
        self.latency_rng = latency_rng
        self.max_cycles = max_cycles

    async def _run_core(self, prefix: str, words: list[int], *,
                        seed_memory=None, extra_words=None, reset_edges=2,
                        mid_run_reset_at=None) -> dict:
        # Hold the other core in reset: the two cores have separate Avalon
        # slave interfaces and separate resets, and the inactive core must
        # not run (or restart) against stale inputs while this one executes.
        other = "sv" if prefix == "spade" else "spade"
        CoreDriver(self.dut, other).hold_reset()
        driver = CoreDriver(self.dut, prefix, stall=self.stall,
                            read_latency=self.read_latency,
                            latency_rng=self.latency_rng)
        await driver.reset(edges=reset_edges)
        driver.load_program(words)
        if seed_memory:
            driver.seed_memory(seed_memory)
        if extra_words:
            for address, word in extra_words.items():
                assert address % 4 == 0
                driver.load_program([word], base=address)
        if mid_run_reset_at is not None:
            for _ in range(mid_run_reset_at):
                await driver.step()
            # Documented reset contract: the slave discards the pending
            # response; the core restarts the program from reset.
            await driver.reset()
            driver.load_program(words)
            if seed_memory:
                driver.seed_memory(seed_memory)
        await driver.run_until_halt(max_cycles=self.max_cycles)
        return await driver.snapshot()

    async def compare(self, words: list[int], *, seed_memory=None,
                      extra_words=None, reset_edges=2,
                      mid_run_reset_at=None, note: str = "") -> tuple[dict, dict]:
        spade = await self._run_core("spade", words, seed_memory=seed_memory,
                                     extra_words=extra_words,
                                     reset_edges=reset_edges,
                                     mid_run_reset_at=mid_run_reset_at)
        sv = await self._run_core("sv", words, seed_memory=seed_memory,
                                  extra_words=extra_words,
                                  reset_edges=reset_edges,
                                  mid_run_reset_at=mid_run_reset_at)
        for key in ("registers", "halt_reason", "halt_pc", "memory", "writes"):
            assert spade[key] == sv[key], (
                f"{note}[{key}] mismatch:\n  spade={_short(spade[key])}\n"
                f"  sv   ={_short(sv[key])}"
            )
        return spade, sv


def _short(value) -> str:
    text = repr(value)
    return text if len(text) <= 400 else text[:400] + "..."


# --- programs (directed + random corpus covering RV64I and faults) -------


def _alu_branch_data_program() -> list[int]:
    return [
        addi(24, 0, 5),
        addi(-4, 0, 6),
        r_type(0, 6, 5, 0, 7, 0x33),
        r_type(0x20, 6, 5, 0, 8, 0x33),
        r_type(0, 6, 5, 1, 9, 0x33),
        r_type(0, 6, 5, 5, 10, 0x33),
        r_type(0x20, 6, 5, 5, 11, 0x33),
        r_type(0, 6, 5, 2, 12, 0x33),
        r_type(0, 6, 5, 3, 13, 0x33),
        r_type(0, 6, 5, 4, 14, 0x33),
        r_type(0, 6, 5, 6, 15, 0x33),
        r_type(0, 6, 5, 7, 16, 0x33),
        i_type(0x7FF, 5, 0, 17, 0x13),
        r_type(0, 5, 7, 0, 18, 0x3B),
        r_type(0x20, 5, 7, 0, 19, 0x3B),
        r_type(0, 5, 7, 1, 20, 0x3B),
        r_type(0, 5, 7, 5, 21, 0x3B),
        r_type(0x20, 5, 7, 5, 22, 0x3B),
        u_type(0xDEADB, 23, 0x37),
        u_type(0x12345, 24, 0x17),
        b_type(8, 5, 5, 0),
        addi(1, 0, 25),
        addi(0, 0, 26),
        b_type(8, 5, 6, 1),
        addi(2, 0, 27),
        addi(0, 0, 28),
        s_type(0x100, 5, 0, 0x23),
        s_type(0x104, 5, 0, 0x23),
        s_type(0x108, 7, 0, 0x23),
        s_type(0x110, 23, 0, 0x23),
        s_type(0x118, 8, 0, 0x23),
        i_type(0x100, 0, 0, 29, 0x03),
        i_type(0x100, 0, 4, 30, 0x03),
        i_type(0x108, 0, 1, 31, 0x03),
        i_type(0x108, 0, 5, 1, 0x03),
        i_type(0x108, 0, 2, 2, 0x03),
        i_type(0x108, 0, 6, 3, 0x03),
        i_type(0x110, 0, 3, 4, 0x03),
        fence(),
        jal(4, 8),
        ebreak(),
        ebreak(),
    ]


def _fault_corpus() -> list[tuple[str, list[int], int, int, dict[int, int]]]:
    """(name, program, expected halt reason, expected absolute halt pc,
    extra program words at absolute addresses)."""
    cases: list[tuple[str, list[int], int, int, dict[int, int]]] = [
        ("illegal-opcode", [0x00000000, ebreak()], 1, 0, {}),
        ("ecall", [ecall(), ebreak()], 2, 0, {}),
        ("ebreak", [ebreak()], 3, 0, {}),
        ("csr-illegal", [i_type(0x300, 0, 1, 0, 0x73), ebreak()], 1, 0, {}),
        ("mret-illegal", [0x30200073, ebreak()], 1, 0, {}),
        ("fence-i-illegal", [i_type(0, 0, 1, 0, 0x0F), ebreak()], 1, 0, {}),
        ("jal-misaligned", [jal(2, 1), ebreak()], 4, 0, {}),
        ("jal-out-of-range", [
            addi(123, 0, 5),
            jal(-8, 5),
            ebreak(),
        ], 4, 4, {}),
        ("branch-misaligned", [b_type(2, 0, 0, 0), ebreak()], 4, 0, {}),
        ("branch-out-of-range", [
            addi(0, 0, 1),
            b_type(-4096, 0, 1, 0),
            ebreak(),
        ], 4, 4, {}),
        ("branch-not-taken-continues", [
            addi(1, 0, 1),
            b_type(2, 0, 1, 0),
            addi(0, 0, 0),
            ebreak(),
        ], 3, 12, {}),
        ("jalr-misaligned", [
            addi(0x16, 0, 1),
            jalr(0, 1, 6),
            ebreak(),
        ], 4, 4, {}),
        ("jalr-out-of-range", [
            addi(-1, 0, 1),
            i_type(63, 1, 1, 1, 0x13),
            jalr(0, 1, 2),
            ebreak(),
        ], 4, 8, {}),
        ("load-misaligned", [
            i_type(0x101, 0, 2, 5, 0x03),
            ebreak(),
        ], 6, 0, {}),
        ("store-misaligned", [
            s_type(0x102, 0, 0, 0x23),
            ebreak(),
        ], 6, 0, {}),
        ("load-out-of-range", [
            addi(2, 0, 1),
            i_type(31, 1, 1, 1, 0x13),
            i_type(0, 1, 3, 10, 0x03),
            ebreak(),
        ], 6, 8, {}),
        ("store-out-of-range", [
            addi(2, 0, 1),
            i_type(31, 1, 1, 1, 0x13),
            s_type(0, 1, 1, 3),
            ebreak(),
        ], 6, 8, {}),
        ("next-pc-overflow", [
            addi(-4, 0, 1),
            i_type(32, 1, 5, 1, 0x13),
            addi(-3, 1, 1),
            jalr(0, 1, 2),
            ebreak(),
        ], 5, 0xFFFFFFFC, {0xFFFFFFFC: addi(55, 0, 8)}),
        ("x0-writes-suppressed", [
            addi(7, 0, 0),
            addi(3, 0, 5),
            ebreak(),
        ], 3, 8, {}),
    ]
    return cases


def _jump_far_program() -> tuple[list[int], dict[int, int]]:
    far = 0x2000
    words = [
        jal(far, 5),
        ebreak(),
    ]
    far_words = [
        addi(0x2A, 0, 6),
        jal(-far - 4, 7),
        addi(0, 0, 0),
        ebreak(),
    ]
    extra = {far + 4 * i: w for i, w in enumerate(far_words)}
    return words, extra


@cocotb.test()
async def directed_programs_and_faults_match_architecturally(dut):
    """Directed corpus across stall/latency configurations, plus the fault
    corpus with expected halt reason/PC on both implementations."""
    program, extra = _jump_far_program()
    corpus = _alu_branch_data_program()
    seed = {0x110: 0x0123456789ABCDEF}

    configs = (
        ("stalls+latency1", StallPattern(period=7, stall=2), 1, None),
        ("no-stalls+latency0", StallPattern(period=1, stall=0), 0, None),
        ("heavy-stalls+latency3", StallPattern(period=3, stall=1), 3, None),
        ("random-latency", StallPattern(period=5, stall=1, offset=3), None,
         random.Random(0xD1FFE)),
    )
    for name, stall, latency, rng in configs:
        await ArchDiffBench(dut, stall=stall, read_latency=latency,
                            latency_rng=rng).compare(
            corpus, seed_memory=seed, extra_words=extra, note=f"{name}: ")

    for name, program, reason, pc_expected, extras in _fault_corpus():
        spade, sv = await ArchDiffBench(dut).compare(
            program, extra_words=extras, note=f"{name}: ")
        # Both snapshots must also match the documented expectation.
        for label, snap in (("spade", spade), ("sv", sv)):
            assert snap["halt_reason"] == reason, (
                f"{name} [{label}]: halt reason {snap['halt_reason']}, "
                f"expected {reason}"
            )
            assert snap["halt_pc"] == pc_expected, (
                f"{name} [{label}]: halt pc {snap['halt_pc']:#x}, "
                f"expected {pc_expected:#x}"
            )


@cocotb.test()
async def reset_behaviour_converges_architecturally(dut):
    """Reset pulses of varying length, reset mid-run with a pending
    response, and a long held reset: after the restart both implementations
    reach the same architectural state."""
    program = _alu_branch_data_program()

    for edges in (1, 2, 5, 10):
        await ArchDiffBench(dut, stall=StallPattern(period=7, stall=2),
                            ).compare(program, reset_edges=edges,
                                      note=f"reset{edges}: ")

    # Reset mid-run while a read response may be pending.
    for at in (5, 17):
        await ArchDiffBench(dut, stall=StallPattern(period=7, stall=2),
                            read_latency=3,
                            ).compare(program, mid_run_reset_at=at,
                                      note=f"midrun-reset{at}: ")


@cocotb.test()
async def seeded_random_programs_match_architecturally(dut):
    """Seeded random programs from a bounded-safe opcode pool; forward-only
    jumps keep every program halting."""
    rng = random.Random(0x5EEDC0DE)

    def rand_alu():
        op = rng.choice([0, 1, 2, 3, 4, 5, 6, 7])
        imm = rng.choice([0, 1, 4, 15, 31, 63, -1, -16])
        rd = rng.randint(1, 31)
        return i_type(imm, rng.randint(0, 31), op, rd, 0x13)

    def rand_word_alu():
        imm = rng.choice([0, 1, 8, 31])
        rd = rng.randint(1, 31)
        return i_type(imm, rng.randint(0, 31), rng.choice([0, 1, 5]), rd, 0x1B)

    def rand_mem_op():
        rs1 = rng.randint(0, 31)
        imm = rng.choice([0, 4, 8, 0x40, 0x100, 1, 3])
        rd = rng.randint(1, 31)
        rs2 = rng.randint(0, 31)
        if rng.random() < 0.5:
            return i_type(imm, rs1, rng.choice([0, 1, 2, 3, 4, 5, 6]), rd, 0x03)
        return s_type(imm, rs2, rs1, rng.choice([0, 1, 2, 3]))

    def rand_branch(index: int, length: int):
        span = min(4, length - index)
        offset = rng.choice([4 * s for s in range(2, max(2, span + 1))] + [2])
        return b_type(offset, rng.randint(0, 31), rng.randint(0, 31),
                      rng.choice([0, 1, 4, 5, 6, 7]))

    for _run in range(24):
        length = rng.randint(5, 40)
        words = []
        for index in range(length):
            pick = rng.random()
            if pick < 0.35:
                words.append(rand_alu())
            elif pick < 0.5:
                words.append(rand_word_alu())
            elif pick < 0.7:
                words.append(rand_mem_op())
            elif pick < 0.85:
                words.append(rand_branch(index, length))
            elif pick < 0.95:
                words.append(jal(rng.choice([4, 8, 12, 16]), rng.randint(1, 31)))
            else:
                words.append(fence())
        words.append(ebreak())
        seed = {0x200 + 8 * i: rng.getrandbits(64) for i in range(16)}
        period = rng.randint(2, 9)
        stall = rng.randint(0, min(2, period - 1))
        await ArchDiffBench(
            dut,
            stall=StallPattern(period=period, stall=stall,
                               offset=rng.randint(0, 4)),
            read_latency=rng.choice([0, 1, 2]),
        ).compare(words, seed_memory=seed)


@cocotb.test()
async def ecall_stops_architecturally(dut):
    """A minimal clean-stop program end-to-end on both implementations."""
    spade, sv = await ArchDiffBench(dut).compare([ecall(), ebreak()],
                                                 note="ecall: ")
    assert spade["halt_reason"] == 2
    assert sv["halt_reason"] == 2
