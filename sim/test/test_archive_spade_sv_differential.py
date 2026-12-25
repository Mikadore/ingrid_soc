"""ARCHIVED opt-in cycle-by-cycle differential test: generated Spade core vs
the archived hand-written SystemVerilog twin (``archive_spade_sv_core``).

This suite lives under the explicit `spade-archive-sv` test suite only and is
never part of `ingrid test spade` or a default build/test path. It is the
historical comparison for the archived twin in rtl/archive/spade_sv/ and is
valid for this single-cycle Spade core revision (a later core that changes
the cycle model must compare architecture, not cycles).

DUT: ``archive_spade_sv_diff_top`` (sim/diff/archive_spade_sv_diff_top.sv),
which instantiates ``ingrid_spade_core`` (build/spade.sv, the behavioral
specification) and ``archive_spade_sv_core`` (rtl/archive/spade_sv/) side by side.
Both are driven with identical inputs; the bench compares every observable
output port (Avalon command outputs, halt status, halt_pc and the debug
register read) after every input change and every clock edge, for the entire
run.

What this establishes
---------------------
For every exercised scenario the two implementations behave identically at
their boundary, cycle by cycle, including:

* reset assertion and deassertion at arbitrary points of a run (including
  mid-transaction, and with a pending read response, which the slave
  discards per the documented reset contract);
* Avalon waitrequest stalls (deterministic and seeded-random patterns) and
  read-response latencies 0, 1, 2 and seeded-random 0..3, including
  same-edge responses on the command acceptance edge;
* instruction execution across the whole implemented RV64I subset (ALU,
  RV64 word ops, loads/stores of every width and lane, branches taken and
  untaken, JAL/JALR, FENCE, ECALL/EBREAK, illegal encodings) and every
  documented fault class (misaligned/out-of-range fetch and data targets,
  unaligned or out-of-range branch/jump targets, sequential-PC overflow,
  ECALL/EBREAK halts);
* register-file writes (including x0 suppression) observed through the
  architectural debug port.

What this does not establish
----------------------------
* Exhaustive equivalence: only the directed and seeded-random stimulus below
  (bounded program lengths, one outstanding bus command) was exercised; this
  is not a formal equivalence proof and does not cover input combinations
  outside the modeled Avalon contract (for example multi-outstanding
  responses, which the core never issues).
* Timing: simulation compares sampled values, not gate delays; post-fit
  timing is compared separately with Quartus.
* The 2-state Verilator build means X-propagation differences (in
  don't-care positions of either implementation) cannot be observed; Questa
  results would differ there, and the Spade benches already pin the
  observable behavior.
* Both implementations sharing a modeling error would pass here; the Spade
  benches (component suite + QEMU reference) independently pin the Spade
  baseline behavior, and this suite pins the twin to that baseline.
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


def _int(sig) -> int | str:
    """Value of a cocotb handle as an int; unknown (X/Z) states compare by
    their literal representation so matching-unknown still passes (Verilator
    is 2-state; Questa 4-state runs only see unknowns before the first
    reset edge)."""
    try:
        return int(sig.value)
    except (TypeError, ValueError):
        return str(sig.value)


class DualBench:
    """Drives both cores with identical inputs and compares every output.

    The memory model is a single ``SparseMemory`` shared by both cores: the
    Avalon command outputs are compared every cycle before they are applied
    to the model, so applying them once is sound for both implementations.
    """

    #: output port pairs (spade signal name, twin signal name)
    PORTS = (
        ("spade_avm_address", "sv_avm_address"),
        ("spade_avm_read", "sv_avm_read"),
        ("spade_avm_write", "sv_avm_write"),
        ("spade_avm_writedata", "sv_avm_writedata"),
        ("spade_avm_byteenable", "sv_avm_byteenable"),
        ("spade_halt", "sv_halt"),
        ("spade_halt_reason", "sv_halt_reason"),
        ("spade_halt_pc", "sv_halt_pc"),
        ("spade_dbg_value", "sv_dbg_value"),
    )

    def __init__(self, dut, *, stall: StallPattern | None = None,
                 read_latency=1, latency_rng: random.Random | None = None):
        self.dut = dut
        self.memory = SparseMemory()
        self.stall = stall or StallPattern(period=1000, stall=0)
        self.read_latency = read_latency
        self.latency_rng = latency_rng
        self.cycle = 0
        self.pending: tuple[int, int] | None = None  # (cycle, word)
        self.writes: list[tuple[int, int, int, int]] = []
        self.commands = 0
        self.last_command: tuple[int, int, int, int, int] | None = None
        self.dbg_next = 0
        # Before the first clock edge, both implementations' registers hold
        # their power-up state, which is undefined in 4-state simulators
        # (Verilator's 2-state build happens to zero it). Comparisons start
        # after the first clock edge, where the reset contract is defined.
        self.first_edge_done = False

    # -- infrastructure ---------------------------------------------------

    def drive_defaults(self, *, rst: int = 0) -> None:
        d = self.dut
        d.clk.value = 0
        d.rst.value = rst
        d.avm_waitrequest.value = 0
        d.avm_readdata.value = 0
        d.avm_readdatavalid.value = 0
        d.irq_software.value = 0
        d.irq_timer.value = 0
        d.irq_external.value = 0
        d.dbg_addr.value = self.dbg_next
        self.dbg_next = (self.dbg_next + 1) % 32

    def compare(self, phase: str) -> None:
        if not self.first_edge_done:
            return
        for spade_name, sv_name in self.PORTS:
            spade_val = _int(getattr(self.dut, spade_name))
            sv_val = _int(getattr(self.dut, sv_name))
            assert spade_val == sv_val, (
                f"{phase} cycle {self.cycle}: {spade_name}={spade_val!r} "
                f"but {sv_name}={sv_val!r}"
            )

    async def reset(self, edges: int = 2) -> None:
        """Hold both cores in reset; also drops any pending read response
        (the documented reset contract). Outputs are compared while rst is
        asserted and after deassertion."""
        self.pending = None
        self.cycle = 0
        self.commands = 0
        self.writes = []
        self.last_command = None
        self.drive_defaults(rst=1)
        await _settle()
        self.compare("reset-drive")
        for _ in range(edges):
            self.dut.clk.value = 1
            await _settle()
            self.first_edge_done = True
            self.compare("reset-edge-high")
            self.dut.clk.value = 0
            await _settle()
            self.compare("reset-edge-low")
        self.dut.rst.value = 0
        await _settle()
        self.compare("reset-deassert")

    def load_program(self, words: list[int], *, base: int = 0) -> None:
        assert base % 4 == 0
        for index, word in enumerate(words):
            for lane in range(4):
                self.memory.bytes[base + 4 * index + lane] = (word >> (8 * lane)) & 0xFF

    def seed_memory(self, data: dict[int, int]) -> None:
        self.memory.bytes.update(data)

    # -- cycle driver -----------------------------------------------------

    async def step(self) -> bool:
        """One clock cycle; returns True when both cores are halted."""
        dut = self.dut
        wait = self.stall.at(self.cycle)
        dut.avm_waitrequest.value = int(wait)
        response = self.pending is not None and self.pending[0] == self.cycle
        if response:
            dut.avm_readdata.value = self.pending[1]
            dut.avm_readdatavalid.value = 1
            self.pending = None
        else:
            dut.avm_readdatavalid.value = 0
        dut.dbg_addr.value = self.dbg_next
        self.dbg_next = (self.dbg_next + 1) % 32
        await _settle()
        self.compare("pre-edge")

        read = _int(dut.spade_avm_read)
        write = _int(dut.spade_avm_write)
        address = _int(dut.spade_avm_address)
        byteenable = _int(dut.spade_avm_byteenable)
        writedata = _int(dut.spade_avm_writedata)
        command = read or write

        # The twin must present the identical command before any side effect.
        assert read == _int(dut.sv_avm_read)
        assert write == _int(dut.sv_avm_write)
        assert address == _int(dut.sv_avm_address)
        assert byteenable == _int(dut.sv_avm_byteenable)
        assert writedata == _int(dut.sv_avm_writedata)

        assert not (read and write), "read and write asserted together"
        if command and wait and self.last_command is not None:
            assert self.last_command == (read, write, address, byteenable, writedata), (
                f"command changed during waitrequest at cycle {self.cycle}"
            )
        self.last_command = (read, write, address, byteenable, writedata) if command else None
        if self.pending is not None:
            assert not command, "new command while a read response is pending"
        if command and not wait:
            assert address % 8 == 0, f"bus address {address:#x} is not word aligned"
            assert 0 <= byteenable <= 0xFF
            self.commands += 1
            if read:
                assert self.pending is None
                if self.read_latency == 0:
                    dut.avm_readdata.value = self.memory.read_word(address)
                    dut.avm_readdatavalid.value = 1
                    await _settle()
                    self.compare("same-edge-response")
                else:
                    latency = self.read_latency
                    if self.latency_rng is not None:
                        latency = self.latency_rng.randint(0, 3)
                    if latency == 0:
                        dut.avm_readdata.value = self.memory.read_word(address)
                        dut.avm_readdatavalid.value = 1
                        await _settle()
                        self.compare("same-edge-response")
                    else:
                        self.pending = (self.cycle + latency,
                                        self.memory.read_word(address))
            else:
                self.memory.write(address, byteenable, writedata)
                self.writes.append((self.cycle, address, byteenable, writedata))

        dut.clk.value = 1
        await _settle()
        self.first_edge_done = True
        self.compare("post-edge-high")
        dut.clk.value = 0
        await _settle()
        self.compare("post-edge-low")
        self.cycle += 1
        return bool(_int(dut.spade_halt)) and bool(_int(dut.sv_halt))

    async def run_until_halt(self, max_cycles: int = 4000,
                             expect_halt: bool = True) -> None:
        halted = False
        for _ in range(max_cycles):
            halted = await self.step()
            if halted:
                break
        else:
            raise AssertionError(
                f"cores did not halt within {max_cycles} cycles "
                f"(commands={self.commands})"
            )
        if not expect_halt:
            raise AssertionError("cores halted while a running check expected progress")

    async def run_program(self, words: list[int], *, stall=None,
                          read_latency=None, max_cycles: int = 4000,
                          seed_memory: dict[int, int] | None = None,
                          extra_words: dict[int, int] | None = None,
                          latency_rng: random.Random | None = None) -> None:
        bench = self if stall is None and read_latency is None and latency_rng is None else DualBench(
            self.dut,
            stall=self.stall if stall is None else stall,
            read_latency=self.read_latency if read_latency is None else read_latency,
            latency_rng=self.latency_rng if latency_rng is None else latency_rng,
        )
        # Every run starts from a clean sparse memory (like a fresh CoreBench).
        bench.memory = SparseMemory()
        await bench.reset()
        bench.load_program(words)
        if seed_memory:
            bench.seed_memory(seed_memory)
        if extra_words:
            for address, word in extra_words.items():
                assert address % 4 == 0
                bench.load_program([word], base=address)
        await bench.run_until_halt(max_cycles=max_cycles)


# --- directed programs ------------------------------------------------------


def _alu_branch_data_program() -> list[int]:
    # addi/add/sub/shift/logic/slt, a taken and an untaken branch, a word op,
    # a load and a store of each width, then EBREAK.
    return [
        addi(24, 0, 5),                                   # x5 = 24
        addi(-4, 0, 6),                                   # x6 = -4
        r_type(0, 6, 5, 0, 7, 0x33),                      # ADD  x7 = x5+x6
        r_type(0x20, 6, 5, 0, 8, 0x33),                   # SUB  x8 = x5-x6
        r_type(0, 6, 5, 1, 9, 0x33),                      # SLL
        r_type(0, 6, 5, 5, 10, 0x33),                     # SRL
        r_type(0x20, 6, 5, 5, 11, 0x33),                  # SRA
        r_type(0, 6, 5, 2, 12, 0x33),                     # SLT
        r_type(0, 6, 5, 3, 13, 0x33),                     # SLTU
        r_type(0, 6, 5, 4, 14, 0x33),                     # XOR
        r_type(0, 6, 5, 6, 15, 0x33),                     # OR
        r_type(0, 6, 5, 7, 16, 0x33),                     # AND
        i_type(0x7FF, 5, 0, 17, 0x13),                    # ADDI boundary imm
        r_type(0, 5, 7, 0, 18, 0x3B),                     # ADDW
        r_type(0x20, 5, 7, 0, 19, 0x3B),                  # SUBW
        r_type(0, 5, 7, 1, 20, 0x3B),                     # SLLW
        r_type(0, 5, 7, 5, 21, 0x3B),                     # SRLW
        r_type(0x20, 5, 7, 5, 22, 0x3B),                  # SRAW
        u_type(0xDEADB, 23, 0x37),                        # LUI
        u_type(0x12345, 24, 0x17),                        # AUIPC
        b_type(8, 5, 5, 0),                               # BEQ taken (x5==x5)
        addi(1, 0, 25),                                   # skipped
        addi(0, 0, 26),                                   # fallthrough target
        b_type(8, 5, 6, 1),                               # BNE taken (x5!=x6)
        addi(2, 0, 27),                                   # skipped
        addi(0, 0, 28),                                   # fallthrough target
        s_type(0x100, 5, 0, 0x23),                        # SB  x5 -> 0x100
        s_type(0x104, 5, 0, 0x23),                        # SB
        s_type(0x108, 7, 0, 0x23),                        # SW
        s_type(0x110, 23, 0, 0x23),                       # SD
        s_type(0x118, 8, 0, 0x23),                        # SW of negative
        i_type(0x100, 0, 0, 29, 0x03),                    # LB
        i_type(0x100, 0, 4, 30, 0x03),                    # LBU
        i_type(0x108, 0, 1, 31, 0x03),                    # LH
        i_type(0x108, 0, 5, 1, 0x03),                     # LHU
        i_type(0x108, 0, 2, 2, 0x03),                     # LW
        i_type(0x108, 0, 6, 3, 0x03),                     # LWU
        i_type(0x110, 0, 3, 4, 0x03),                     # LD
        fence(),                                          # FENCE completes quietly
        jal(4, 8),                                        # JAL +4 (link full pc+4)
        ebreak(),                                         # skipped
        ebreak(),                                         # jump target: clean stop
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
        # JAL with a negative offset from pc 4 wraps to a huge target.
        ("jal-out-of-range", [
            addi(123, 0, 5),
            jal(-8, 5),
            ebreak(),
        ], 4, 4, {}),
        ("branch-misaligned", [b_type(2, 0, 0, 0), ebreak()], 4, 0, {}),
        # Taken branch wrapping out of range from a low PC.
        ("branch-out-of-range", [
            addi(0, 0, 1),
            b_type(-4096, 0, 1, 0),
            ebreak(),
        ], 4, 4, {}),
        ("branch-not-taken-continues", [
            addi(1, 0, 1),              # x1 = 1, x2 stays 0
            b_type(2, 0, 1, 0),         # beq x1, x2, +2 -> not taken (1 != 0)
            addi(0, 0, 0),
            ebreak(),
        ], 3, 12, {}),
        ("jalr-misaligned", [
            addi(0x16, 0, 1),   # x1 = 22 (bit 1 set)
            jalr(0, 1, 6),      # target 22 & ~1 = 22 -> misaligned, no link
            ebreak(),
        ], 4, 4, {}),
        ("jalr-out-of-range", [
            addi(-1, 0, 1),
            i_type(63, 1, 1, 1, 0x13),   # x1 = 0x8000000000000000
            jalr(0, 1, 2),
            ebreak(),
        ], 4, 8, {}),
        ("load-misaligned", [
            i_type(0x101, 0, 2, 5, 0x03),   # LW at 0x101
            ebreak(),
        ], 6, 0, {}),
        ("store-misaligned", [
            s_type(0x102, 0, 0, 0x23),      # SW at 0x102
            ebreak(),
        ], 6, 0, {}),
        ("load-out-of-range", [
            addi(2, 0, 1),
            i_type(31, 1, 1, 1, 0x13),      # x1 = 0x100000000
            i_type(0, 1, 3, 10, 0x03),      # LD at 0x100000000 -> out of range
            ebreak(),
        ], 6, 8, {}),
        ("store-out-of-range", [
            addi(2, 0, 1),
            i_type(31, 1, 1, 1, 0x13),
            s_type(0, 1, 1, 3),             # SD at 0x100000000 -> out of range
            ebreak(),
        ], 6, 8, {}),
        ("next-pc-overflow", [
            addi(-4, 0, 1),                     # x1 = 0xFFFFFFFFFFFFFFFC
            i_type(32, 1, 5, 1, 0x13),          # srli x1, x1, 32 -> 0xFFFFFFFF
            addi(-3, 1, 1),                     # x1 = 0xFFFFFFFC
            jalr(0, 1, 2),                      # x2 = 16; pc -> 0xFFFFFFFC
            ebreak(),
        ], 5, 0xFFFFFFFC, {0xFFFFFFFC: addi(55, 0, 8)}),
        ("x0-writes-suppressed", [
            addi(7, 0, 0),                  # write attempt to x0
            addi(3, 0, 5),
            ebreak(),
        ], 3, 8, {}),
    ]
    return cases


def _jump_far_program() -> list[int]:
    # Jump far away, execute there, jump back.
    far = 0x2000
    words = [
        jal(far, 5),
        ebreak(),                          # must not execute
    ]
    far_words = [
        addi(0x2A, 0, 6),
        jal(-far - 4, 7),                  # back to the instruction after JAL
        addi(0, 0, 0),
        ebreak(),
    ]
    extra = {far + 4 * i: w for i, w in enumerate(far_words)}
    return words, extra  # type: ignore[return-value]


@cocotb.test()
async def directed_programs_and_faults_match_cycle_by_cycle(dut):
    """Directed corpus: full programs, every fault class, stall patterns."""
    # Happy path with stalls and default latency.
    bench = DualBench(dut, stall=StallPattern(period=7, stall=2), read_latency=1)
    program, extra = _jump_far_program()
    await bench.run_program(
        _alu_branch_data_program(), seed_memory={0x110: 0x0123456789ABCDEF},
        extra_words=extra, stall=StallPattern(period=7, stall=2),
    )

    # Same program, no stalls, same-edge read responses.
    await bench.run_program(
        _alu_branch_data_program(), read_latency=0,
        stall=StallPattern(period=1, stall=0),
    )

    # Same program, deeper read latency, heavier stalls.
    await bench.run_program(
        _alu_branch_data_program(), read_latency=3,
        stall=StallPattern(period=3, stall=1),
    )

    # Same program with seeded-random read latency 0..3 per access.
    await bench.run_program(
        _alu_branch_data_program(),
        latency_rng=random.Random(0xD1FFE),
        stall=StallPattern(period=5, stall=1, offset=3),
    )

    for name, program, reason, pc_expected, extras in _fault_corpus():
        await bench.run_program(program, extra_words=extras)
        halted_reason = _int(dut.spade_halt_reason)
        halted_pc = _int(dut.spade_halt_pc)
        assert halted_reason == reason, (
            f"{name}: halt reason {halted_reason}, expected {reason}"
        )
        assert halted_pc == pc_expected, (
            f"{name}: halt pc {halted_pc:#x}, expected {pc_expected:#x}"
        )


@cocotb.test()
async def reset_at_arbitrary_points_matches(dut):
    """Reset asserted at different run phases; outputs must match through
    the reset and the restart."""
    bench = DualBench(dut, stall=StallPattern(period=7, stall=2), read_latency=1)
    program = _alu_branch_data_program()

    # Varying reset pulse lengths, outputs compared during reset.
    for edges in (1, 2, 5):
        await bench.reset(edges=edges)
    # Reset while a read response is pending (mid data transaction).
    await bench.reset()
    bench.load_program(program)
    for _ in range(12):
        await bench.step()
    bench.dut.rst.value = 1
    await _settle()
    bench.compare("mid-run-reset-drive")
    bench.pending = None  # the slave discards any pending response
    for _ in range(2):
        bench.dut.clk.value = 1
        await _settle()
        bench.compare("mid-run-reset-high")
        bench.dut.clk.value = 0
        await _settle()
        bench.compare("mid-run-reset-low")
    bench.dut.rst.value = 0
    await _settle()
    bench.compare("mid-run-reset-deassert")
    await bench.run_until_halt()

    # Reset during the fetch wait state, then a full clean restart.
    await bench.reset()
    bench.load_program([ebreak()])
    await bench.step()
    bench.dut.rst.value = 1
    await _settle()
    bench.compare("fetch-reset-drive")
    bench.dut.clk.value = 1
    await _settle()
    bench.compare("fetch-reset-high")
    bench.dut.clk.value = 0
    await _settle()
    bench.compare("fetch-reset-low")
    bench.dut.rst.value = 0
    await _settle()
    bench.compare("fetch-reset-deassert")
    await bench.run_until_halt()


@cocotb.test()
async def seeded_random_programs_match_cycle_by_cycle(dut):
    """Seeded random programs from a bounded-safe opcode pool."""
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
        # Loads/stores through a nonzero base register with small offsets;
        # both implementations see the same memory model, so any address the
        # program computes is exercised identically (including faults).
        rs1 = rng.randint(0, 31)
        imm = rng.choice([0, 4, 8, 0x40, 0x100, 1, 3])  # includes misaligned
        rd = rng.randint(1, 31)
        rs2 = rng.randint(0, 31)
        if rng.random() < 0.5:
            return i_type(imm, rs1, rng.choice([0, 1, 2, 3, 4, 5, 6]), rd, 0x03)
        return s_type(imm, rs2, rs1, rng.choice([0, 1, 2, 3]))

    def rand_branch(index: int, length: int):
        # Forward-only branches keep every random program loop-free: some
        # land past the EBREAK (fetches zeros -> illegal), some are misaligned
        # (fault when taken); both are exercised identically by both cores.
        span = min(4, length - index)
        offset = rng.choice([4 * s for s in range(2, max(2, span + 1))] + [2])
        return b_type(offset, rng.randint(0, 31), rng.randint(0, 31),
                      rng.choice([0, 1, 4, 5, 6, 7]))

    for run in range(24):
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
                # Forward-only JAL (never past +16) keeps programs loop-free.
                words.append(jal(rng.choice([4, 8, 12, 16]), rng.randint(1, 31)))
            else:
                words.append(fence())
        words.append(ebreak())
        seed = {0x200 + 8 * i: rng.getrandbits(64) for i in range(16)}
        period = rng.randint(2, 9)
        stall = rng.randint(0, min(2, period - 1))
        bench = DualBench(
            dut,
            stall=StallPattern(period=period, stall=stall,
                               offset=rng.randint(0, 4)),
            read_latency=rng.choice([0, 1, 2]),
        )
        await bench.run_program(words, seed_memory=seed)


@cocotb.test()
async def reset_held_long_and_release_matches(dut):
    """A long held reset, then observation across the release edge."""
    bench = DualBench(dut, read_latency=1)
    bench.drive_defaults(rst=1)
    for _ in range(10):
        bench.dut.clk.value = 1
        await _settle()
        bench.compare("held-reset-high")
        bench.dut.clk.value = 0
        await _settle()
        bench.compare("held-reset-low")
    bench.dut.rst.value = 0
    await _settle()
    bench.compare("release")
    bench.load_program([ecall(), ebreak()])
    await bench.run_until_halt()
    assert _int(dut.spade_halt_reason) == 2  # ECALL
