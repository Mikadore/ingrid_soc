"""Architectural differential simulation: generated Spade core vs ``ingrid_svc_core``.

DUT: ``sv_core_diff_top`` (sim/diff/sv_core_diff_top.sv), which instantiates
the generated Spade core (``ingrid_spade_core`` from build/spade.sv) and the
from-scratch SystemVerilog reimplementation (``ingrid_svc_core`` from
rtl/sv_core/) under distinct names, so no renaming is needed.

Each core runs the same program against its *own* sparse memory model and its
own Avalon slave timing (identical StallPattern/read-latency parameters but
independent response/cycle state).  Cycle counts legitimately differ, so the
comparison is architectural:

* ordered accepted Avalon command sequence (directon, address, byteenable, and
  writedata for writes) identical;
* final architectural registers x0..x31 (dbg_addr/dbg_value) identical;
* final memory contents identical;
* mailbox completion reached by both cores and legacy halt outputs inactive;
* cycles-to-mailbox and instruction-fetch count recorded for CPI comparison
  (logged as ``SV_CORE_DIFF_METRIC <json>``).

Corpus: directed base/word/M/memory/control/CSR/MRET-return programs, every
documented synchronous fault cause (0,1,2,3,4,5,6,7,11), held-level interrupt
scenarios (enable matrices, priority, gating, delayed held levels across a
transaction), WFI wake trap/resume, seeded random programs, and the
QEMU-reference program corpus (sim/ref/rv64_programs.py with optional QEMU
cross-check via sim/ref/qemu_reference.py).
"""

from __future__ import annotations

import json
import random

import cocotb
from cocotb.triggers import Timer

from sim.ref import qemu_reference as qref
from sim.ref import rv64_programs as qprog
from sim.ref.reference import (
    CAUSE_BREAKPOINT,
    CAUSE_ECALL,
    CAUSE_ILLEGAL,
    CAUSE_INSN_ACCESS,
    CAUSE_LOAD_ACCESS,
    CAUSE_LOAD_MISALIGNED,
    CAUSE_STORE_ACCESS,
    CAUSE_STORE_MISALIGNED,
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
)
from sim.test.spade_core_harness import (
    DEFAULT_MAILBOX,
    TRAP_LOG_BASE,
    SparseMemory,
    StallPattern,
    addi,
    addiw,
    b_type,
    csrrci,
    csrrc,
    csrrsi,
    csrrs,
    csrrwi,
    csrrw,
    ebreak,
    ecall,
    fence,
    fence_i,
    i_type,
    jal,
    jalr,
    li_words,
    lui,
    mailbox_store,
    mtvec_setup_words,
    nop,
    r_type,
    read_trap_log,
    s_type,
    seed_word,
    slli,
    srli,
    sret,
    trap_log_handler_words,
    trap_return_handler_words,
    u_type,
    wfi,
)

#: Trap handler address and trap-log base used by trap_log_handler_words.
TRAP_HANDLER_ADDR = 0x400
RETURN_HANDLER_ADDR = 0x500
LOG_BASE = TRAP_LOG_BASE
#: Mailbox address of the QEMU-reference corpus.
QEMU_MAILBOX = 0x27F0

#: IRQ cause encodings for the machine trap handler (docs/18 section 6).
IRQ_SW_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_SOFTWARE
IRQ_TIMER_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_TIMER
IRQ_EXT_CAUSE = IRQ_CAUSE_BIT | IRQ_CODE_EXTERNAL
#: OP-IMM / OP-IMM-32 load/store opcodes.
LOAD = 0x03
STORE = 0x23

QEMU_USABLE, QEMU_REASON = qref.qemu_available()


def _u64(value: int) -> int:
    return value & MASK64


async def _settle() -> None:
    await Timer(1, unit="ns")


def _int(sig) -> int | str:
    """Known int; unknown X/Z compares by literal representation."""
    try:
        return int(sig.value)
    except (TypeError, ValueError):
        return str(sig.value)


def _short(value) -> str:
    text = repr(value)
    return text if len(text) <= 600 else text[:600] + "..."


# --- end prelude ---


class DiffDriver:
    """Drive one core instance of sv_core_diff_top to mailbox completion.

    Owns its own sparse memory and Avalon timing.  Every accepted command is
    appended to ``command_log`` in architectural (cycle-independent) form:
    ``("read"|"write", address, byteenable, writedata-for-write-or-None)``.
    """

    def __init__(
        self,
        dut,
        prefix: str,
        *,
        stall: StallPattern | None = None,
        read_latency: int | None = 1,
        latency_seed: int | None = None,
        completion_address: int = DEFAULT_MAILBOX,
    ):
        assert prefix in ("spade", "sv")
        self.dut = dut
        self.prefix = prefix
        self.memory = SparseMemory()
        self.stall = stall or StallPattern(period=1000, stall=0)
        self.read_latency = read_latency
        self.latency_seed = latency_seed
        self.latency_rng = random.Random(latency_seed) if latency_seed is not None else None
        self.completion_address = completion_address
        self.cycle = 0
        self.pending: tuple[int, int] | None = None
        self.writes: list[tuple[int, int, int, int]] = []
        self.command_log: list[tuple[str, int, int, int | None]] = []
        self.commands = 0
        self.last_command: tuple[int, int, int, int, int] | None = None
        self.completion_write: tuple[int, int, int, int] | None = None
        self.completed = False
        self.code_addresses: set[int] = set()
        self.history: list[tuple] = []

    def _sig(self, name: str):
        return getattr(self.dut, f"{self.prefix}_{name}")

    def _in(self, name: str, value) -> None:
        getattr(self.dut, f"{self.prefix}_{name}").value = value

    def _drive_defaults(self, *, rst: int = 0, irq=(0, 0, 0)) -> None:
        self._in("rst", rst)
        self._in("waitrequest", 0)
        self._in("readdata", 0)
        self._in("readdatavalid", 0)
        self._in("irq_software", irq[0])
        self._in("irq_timer", irq[1])
        self._in("irq_external", irq[2])

    def _drive_irq(self, irq) -> None:
        self._in("irq_software", int(irq[0]))
        self._in("irq_timer", int(irq[1]))
        self._in("irq_external", int(irq[2]))

    def hold_reset(self) -> None:
        self._drive_defaults(rst=1)

    def load_program(self, words: list[int], *, base: int = 0) -> None:
        assert base % 4 == 0
        for index, word in enumerate(words):
            address = base + 4 * index
            self.code_addresses.add(address)
            for lane in range(4):
                self.memory.bytes[address + lane] = (word >> (8 * lane)) & 0xFF

    def seed_memory(self, data: dict[int, int]) -> None:
        self.memory.bytes.update(data)

    async def reset(self, edges: int = 2) -> None:
        self.pending = None
        self.cycle = 0
        self.commands = 0
        self.command_log = []
        self.writes = []
        self.last_command = None
        self.completion_write = None
        self.completed = False
        self.history = []
        if self.latency_rng is not None:
            self.latency_rng = random.Random(self.latency_seed)
        self.dut.dbg_addr.value = 0
        self._drive_defaults(rst=1)
        for _ in range(edges):
            await _settle()
            self.dut.clk.value = 1
            await _settle()
            self.dut.clk.value = 0
            await _settle()
        self._in("rst", 0)
        await _settle()

    async def read_registers(self) -> list[int | str]:
        values = []
        for index in range(32):
            self.dut.dbg_addr.value = index
            await _settle()
            values.append(_int(self._sig("dbg_value")))
        self.dut.dbg_addr.value = 0
        return values

    async def snapshot(self) -> dict:
        registers = await self.read_registers()
        legacy = tuple(_int(self._sig(name)) for name in ("halt", "halt_reason", "halt_pc"))
        return {
            "registers": registers,
            "legacy": legacy,
            "memory": dict(self.memory.bytes),
            "command_log": list(self.command_log),
            "writes": list(self.writes),
            "completion_write": self.completion_write,
            "cycles": self.cycle,
            "fetch_word_addresses": frozenset(addr & ~7 for addr in self.code_addresses),
        }

    def latency_for_next_read(self) -> int:
        if self.latency_rng is not None:
            return self.latency_rng.randint(0, 5)
        assert self.read_latency is not None
        return self.read_latency

    async def step(self, *, irq=(0, 0, 0)) -> bool:
        """Drive one clock cycle with current IRQ levels; return completed."""
        dut = self.dut
        self._drive_irq(irq)
        wait = self.stall.at(self.cycle)
        self._in("waitrequest", int(wait))
        response = self.pending is not None and self.pending[0] == self.cycle
        if response:
            self._in("readdata", self.pending[1])
            self._in("readdatavalid", 1)
            self.pending = None
        else:
            self._in("readdatavalid", 0)
        same_edge_response = False
        await _settle()

        read = _int(self._sig("avm_read"))
        write = _int(self._sig("avm_write"))
        address = _int(self._sig("avm_address"))
        byteenable = _int(self._sig("avm_byteenable"))
        writedata = _int(self._sig("avm_writedata"))
        command = read or write

        assert not (read and write), (
            f"[{self.prefix}] read and write asserted together at cycle {self.cycle}"
        )
        if command and wait and self.last_command is not None:
            assert self.last_command == (read, write, address, byteenable, writedata), (
                f"[{self.prefix}] command changed under waitrequest at cycle "
                f"{self.cycle}: {self.last_command} vs "
                f"{(read, write, address, byteenable, writedata)}"
            )
        self.last_command = (
            (read, write, address, byteenable, writedata) if command else None
        )
        if self.pending is not None:
            assert not command, (
                f"[{self.prefix}] new command while read response pending at "
                f"cycle {self.cycle}: pending={self.pending}"
            )
        if command and not wait:
            assert address % 8 == 0, (
                f"[{self.prefix}] bus address {address:#x} not 8-byte aligned"
            )
            assert isinstance(byteenable, int) and 0 <= byteenable <= 0xFF, (
                f"[{self.prefix}] invalid byteenable {byteenable}"
            )
            self.commands += 1
            if read:
                self.command_log.append(
                    ("read", address, byteenable, None)
                )
                assert self.pending is None
                latency = self.latency_for_next_read()
                if latency == 0:
                    self._in("readdata", self.memory.read_word(address))
                    self._in("readdatavalid", 1)
                    await _settle()
                    same_edge_response = True
                else:
                    self.pending = (
                        self.cycle + latency,
                        self.memory.read_word(address),
                    )
            else:
                assert isinstance(writedata, int), f"[{self.prefix}] writedata unknown"
                self.command_log.append(
                    ("write", address, byteenable, writedata)
                )
                self.memory.write(address, byteenable, writedata)
                self.writes.append((self.cycle, address, byteenable, writedata))
                if (
                    (address & ~7) == (self.completion_address & ~7)
                    and byteenable != 0
                ):
                    self.completion_write = (
                        self.cycle, address, byteenable, writedata
                    )
                    self.completed = True
        dut.clk.value = 1
        await _settle()
        dut.clk.value = 0
        await _settle()
        if same_edge_response:
            self._in("readdatavalid", 0)
        self.cycle += 1
        self.history.append((
            self.cycle, int(wait), read, write, address, byteenable,
            writedata, irq,
        ))
        return self.completed

    async def run_until_completion(
        self,
        *,
        irq_levels=(0, 0, 0),
        irq_start_after_commands: int | None = None,
        max_cycles: int = 60000,
    ) -> dict:
        for _ in range(max_cycles):
            if irq_start_after_commands is None:
                active = irq_levels
            else:
                active = irq_levels if self.commands >= irq_start_after_commands else (0, 0, 0)
            if await self.step(irq=active):
                return await self.snapshot()
        diag = self.history[-20:]
        raise AssertionError(
            f"[{self.prefix}] no mailbox completion within {max_cycles} cycles "
            f"(commands={self.commands}, cycle={self.cycle}, history={diag})"
        )

# --- end driver ---


def _fetch_count(snapshot: dict) -> int:
    """Accepted instruction-fetch reads at statically loaded code addresses."""
    words = snapshot["fetch_word_addresses"]
    return sum(
        1 for command in snapshot["command_log"]
        if command[0] == "read" and (command[1] & ~7) in words
    )


def _record_metric(dut, label: str, spade: dict, sv: dict) -> None:
    spade_fetches = _fetch_count(spade)
    sv_fetches = _fetch_count(sv)
    entry = {
        "label": label,
        "spade_cycles": spade["cycles"],
        "sv_cycles": sv["cycles"],
        "spade_fetches": spade_fetches,
        "sv_fetches": sv_fetches,
        "spade_cpi": spade["cycles"] / spade_fetches if spade_fetches else None,
        "sv_cpi": sv["cycles"] / sv_fetches if sv_fetches else None,
    }
    dut._log.info("SV_CORE_DIFF_METRIC " + json.dumps(entry, sort_keys=True))


def _memory_mismatches(spade: dict, sv: dict, limit: int = 16) -> list[str]:
    mismatches = []
    keys = sorted(set(spade["memory"]) | set(sv["memory"]))
    for address in keys:
        a = spade["memory"].get(address, 0)
        b = sv["memory"].get(address, 0)
        if a != b:
            mismatches.append(f"{address:#x}: spade={a:#04x} sv={b:#04x}")
            if len(mismatches) >= limit:
                break
    return mismatches


def _assert_legacy_inactive(snapshot: dict, label: str, core: str) -> None:
    for port, value in zip(("halt", "halt_reason", "halt_pc"), snapshot["legacy"]):
        if value != 0 and value != "0":
            raise AssertionError(
                f"{label}[{core}]: legacy {port} active ({value!r})"
            )


def _assert_diff(dut, label: str, spade: dict, sv: dict) -> None:
    """Compare one pair of architectural snapshots and log CPI metrics."""
    _record_metric(dut, label, spade, sv)
    _assert_legacy_inactive(spade, label, "spade")
    _assert_legacy_inactive(sv, label, "sv")

    for core, snapshot in (("spade", spade), ("sv", sv)):
        assert snapshot["completion_write"] is not None, (
            f"{label}[{core}]: no mailbox completion"
        )
    assert spade["completion_write"][1:] == sv["completion_write"][1:], (
        f"{label}[completion_write]: spade={spade['completion_write']}, "
        f"sv={sv['completion_write']}"
    )
    assert spade["command_log"] == sv["command_log"], (
        f"{label}[command_log] mismatch:\n"
        f"  spade={_short(spade['command_log'])}\n"
        f"  sv   ={_short(sv['command_log'])}"
    )
    assert spade["registers"] == sv["registers"], (
        f"{label}[registers] mismatch:\n  spade={spade['registers']}\n"
        f"  sv   ={sv['registers']}"
    )
    mismatches = _memory_mismatches(spade, sv)
    assert not mismatches, (
        f"{label}[memory] mismatch: {mismatches} "
        f"spade_mem={_short(spade['memory'])} sv_mem={_short(sv['memory'])}"
    )


async def _run_prefix(
    dut,
    prefix: str,
    label: str,
    words: list[int],
    *,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    stall: StallPattern | None = None,
    read_latency: int | None = 1,
    latency_seed: int | None = None,
    completion_address: int = DEFAULT_MAILBOX,
    irq_levels=(0, 0, 0),
    irq_start_after_commands: int | None = None,
    reset_edges: int = 2,
    max_cycles: int = 60000,
) -> dict:
    other = "sv" if prefix == "spade" else "spade"
    DiffDriver(dut, other).hold_reset()
    driver = DiffDriver(
        dut,
        prefix,
        stall=stall,
        read_latency=read_latency,
        latency_seed=latency_seed,
        completion_address=completion_address,
    )
    await driver.reset(edges=reset_edges)
    driver.load_program(words)
    if extra_words:
        for address, word in extra_words.items():
            assert address % 4 == 0
            driver.load_program([word], base=address)
    if seed_memory:
        driver.seed_memory(dict(seed_memory))
    return await driver.run_until_completion(
        irq_levels=irq_levels,
        irq_start_after_commands=irq_start_after_commands,
        max_cycles=max_cycles,
    )


async def run_case(
    dut,
    label: str,
    words: list[int],
    *,
    extra_words: dict[int, int] | None = None,
    seed_memory: dict[int, int] | None = None,
    stall: StallPattern | None = None,
    read_latency: int | None = 1,
    latency_seed: int | None = None,
    completion_address: int = DEFAULT_MAILBOX,
    irq_levels=(0, 0, 0),
    irq_start_after_commands: int | None = None,
    reset_edges: int = 2,
    max_cycles: int = 60000,
    compare: bool = True,
) -> tuple[dict, dict]:
    """Run the same program on both cores (sequentially, own memory/timing)."""
    common = dict(
        extra_words=extra_words,
        seed_memory=seed_memory,
        stall=stall,
        read_latency=read_latency,
        latency_seed=latency_seed,
        completion_address=completion_address,
        irq_levels=irq_levels,
        irq_start_after_commands=irq_start_after_commands,
        reset_edges=reset_edges,
        max_cycles=max_cycles,
    )
    spade = await _run_prefix(dut, "spade", label, words, **common)
    sv = await _run_prefix(dut, "sv", label, words, **common)
    if compare:
        _assert_diff(dut, label, spade, sv)
    return spade, sv


def _snapshot_word(snapshot: dict, address: int, width: int = 8) -> int:
    memory = snapshot["memory"]
    value = 0
    for i in range(width):
        value |= memory.get(address + i, 0) << (8 * i)
    return value


def _snapshot_trap_log(snapshot: dict, log_base: int = LOG_BASE) -> dict[str, int]:
    offsets = {
        "mcause": 0, "mepc": 8, "mtval": 16, "mstatus": 24,
        "handler_pc": 32, "mscratch": 40, "mie": 48,
    }
    return {
        name: _snapshot_word(snapshot, log_base + offset)
        for name, offset in offsets.items()
    }

# --- end helpers ---


def _directed_base_program() -> tuple[list[int], dict[int, int]]:
    """Comprehensive RV64I base/word/memory/control program (mailbox end)."""
    words: list[int] = []

    def emit(word: int) -> None:
        words.append(word)

    # RV64I ALU: register-register all ops with x5=5, x6=-4.
    emit(addi(5, 0, 5))
    emit(addi(-4, 0, 6))
    emit(r_type(0,    6, 5, 0, 7, 0x33))     # add
    emit(r_type(0x20, 6, 5, 0, 8, 0x33))     # sub
    emit(r_type(0,    6, 5, 1, 9, 0x33))     # sll (shift 60)
    emit(r_type(0,    6, 5, 2, 10, 0x33))    # slt
    emit(r_type(0,    6, 5, 3, 11, 0x33))    # sltu
    emit(r_type(0,    6, 5, 4, 12, 0x33))    # xor
    emit(r_type(0,    6, 5, 5, 13, 0x33))    # srl (shift 60)
    emit(r_type(0x20, 6, 5, 5, 14, 0x33))    # sra (shift 60)
    emit(r_type(0,    6, 5, 6, 15, 0x33))    # or
    emit(r_type(0,    6, 5, 7, 16, 0x33))    # and

    # Immediate ALU and shift-immediates (including SRAI bit30 form).
    emit(addi(0x111, 5, 18))
    emit(i_type(0x012, 5, 2, 19, 0x13))     # slti
    emit(i_type(0x012, 5, 3, 20, 0x13))     # sltiu
    emit(i_type(0x012, 5, 4, 21, 0x13))     # xori
    emit(i_type(0x012, 5, 6, 22, 0x13))     # ori
    emit(i_type(0x012, 5, 7, 23, 0x13))     # andi
    emit(slli(24, 5, 7))
    emit(srli(25, 6, 2))
    emit(i_type(0x408, 6, 5, 16, 0x13))     # srai x16, x6, 8

    # RV64 word ops: OP-IMM-32 and OP-32.
    emit(addiw(0x7FF, 6, 16))
    emit(i_type(7, 5, 1, 17, 0x1B))          # slliw
    emit(i_type(5, 5, 5, 18, 0x1B))          # srliw
    emit(i_type(0x400 | 5, 5, 5, 19, 0x1B))  # sraiw
    emit(r_type(0,    6, 5, 0, 20, 0x3B))    # addw
    emit(r_type(0x20, 6, 5, 0, 21, 0x3B))    # subw
    emit(r_type(0,    6, 5, 1, 22, 0x3B))    # sllw
    emit(r_type(0,    6, 5, 5, 23, 0x3B))    # srlw
    emit(r_type(0x20, 6, 5, 5, 24, 0x3B))    # sraw
    emit(lui(18, 0x12345))
    emit(u_type(0x12345, 19, 0x17))          # AUIPC

    # Forward branches (taken/un-taken), skipping harmless nops.
    emit(b_type(8, 6, 5, 1)); emit(nop())       # bne x5,x6 (taken)
    emit(b_type(8, 0, 0, 0)); emit(nop())       # beq x0,x0 (taken)
    emit(b_type(8, 0, 0, 1)); emit(nop())       # bne x0,x0 (not taken)
    emit(b_type(8, 5, 6, 4)); emit(nop())       # blt x6,x5 (taken)
    emit(b_type(8, 5, 6, 5)); emit(nop())       # bge x6,x5 (not taken)
    emit(b_type(8, 5, 6, 6)); emit(nop())       # bltu x6,x5 (not taken)
    emit(b_type(8, 5, 6, 7)); emit(nop())       # bgeu x6,x5 (taken)

    # JAL and JALR (AUIPC-computed target; link registers preserved).
    emit(jal(8, 1)); emit(nop())
    idx = len(words)
    emit(u_type(0, 28, 0x17))                 # AUIPC x28, 0
    emit(addi(16, 28, 28))                   # target = auipc_pc + 16
    emit(jalr(0, 28, 2))
    emit(nop())
    emit(fence())

    # Loads: all widths/lanes/signedness, including x0 destination.
    emit(lui(26, 2))                         # x26 = 0x2000
    emit(lui(27, 2))
    emit(addi(0x200, 27, 27))               # x27 = 0x2200
    emit(i_type(0,   26, 3, 8, LOAD))      # ld
    emit(i_type(0x10, 26, 2, 9, LOAD))     # lw
    emit(i_type(0x10, 26, 6, 10, LOAD))    # lwu
    emit(i_type(8,   26, 1, 11, LOAD))     # lh
    emit(i_type(8,   26, 5, 12, LOAD))     # lhu
    emit(i_type(0,   26, 0, 13, LOAD))     # lb
    emit(i_type(0,   26, 4, 14, LOAD))     # lbu
    emit(i_type(2,   26, 1, 15, LOAD))     # lh lane2
    emit(i_type(2,   26, 5, 16, LOAD))     # lhu lane2
    emit(i_type(0,   26, 3, 0, LOAD))      # x0 dest suppressed

    # Stores: every width and byte lane; x27 base 0x2200.
    for lane in range(8):
        rs2 = 5 if lane % 2 == 0 else 6
        emit(s_type(lane, rs2, 27, 0))
    emit(s_type(0x08, 6, 27, 1))
    emit(s_type(0x0A, 5, 27, 1))
    emit(s_type(0x0C, 6, 27, 1))
    emit(s_type(0x0E, 5, 27, 1))
    emit(s_type(0x10, 5, 27, 2))
    emit(s_type(0x14, 6, 27, 2))
    emit(s_type(0x20, 8, 27, 3))
    emit(s_type(0x28, 9, 27, 3))
    emit(s_type(0x30, 0, 27, 3))            # sd x0 (zero data, suppressed rd)
    emit(mailbox_store())
    seed: dict[int, int] = {}
    seed_word(seed, 0x2000, 0x0123456789ABCDEF)
    seed_word(seed, 0x2008, 0xFFFFFFFFFFFFFFFF)
    seed_word(seed, 0x2010, 0x0000000080000001)
    return words, seed


def _directed_m_program() -> tuple[list[int], dict[int, int]]:
    """All RV64M multiply/divide ops incl. signed halves and edge cases."""
    words: list[int] = []

    def emit(word: int) -> None:
        words.append(word)

    emit(lui(28, 2))                         # x28 = 0x2000 pointer
    emit(i_type(0x00, 28, LOAD, 5, LOAD))
    emit(i_type(0x08, 28, LOAD, 6, LOAD))
    emit(i_type(0x10, 28, LOAD, 7, LOAD))
    emit(i_type(0x18, 28, LOAD, 8, LOAD))
    emit(i_type(0x28, 28, LOAD, 10, LOAD))
    emit(i_type(0x30, 28, LOAD, 11, LOAD))

    def mop(funct3: int, rs1: int, rs2: int, rd: int, opcode: int = 0x33) -> None:
        emit(r_type(1, rs2, rs1, funct3, rd, opcode))

    mop(0, 5, 6, 12)          # mul
    mop(1, 7, 6, 13)          # mulh
    mop(2, 7, 8, 14)          # mulhsu
    mop(3, 8, 8, 15)          # mulhu
    mop(0, 5, 6, 16, 0x3B)    # mulw
    mop(4, 5, 6, 17)          # div
    mop(5, 8, 6, 18)          # divu
    mop(6, 7, 6, 19)          # rem
    mop(7, 8, 6, 20)          # remu
    mop(4, 5, 10, 21)         # div by zero
    mop(5, 5, 10, 22)         # divu by zero
    mop(6, 5, 10, 23)         # rem by zero
    mop(7, 5, 10, 24)         # remu by zero
    mop(4, 11, 8, 25, 0x3B)   # divw INT32_MIN/-1 overflow
    mop(5, 11, 6, 26, 0x3B)   # divuw
    mop(6, 11, 8, 27, 0x3B)   # remw
    mop(7, 11, 6, 31, 0x3B)   # remuw
    emit(mailbox_store())

    seed: dict[int, int] = {}
    seed_word(seed, 0x2000, 0x0000000000000004)
    seed_word(seed, 0x2008, 0x0000000000000003)
    seed_word(seed, 0x2010, 0x8000000000000000)
    seed_word(seed, 0x2018, 0xFFFFFFFFFFFFFFFF)
    seed_word(seed, 0x2028, 0x0000000000000000)
    seed_word(seed, 0x2030, 0x0000000080000000)
    return words, seed


def _directed_csr_program() -> tuple[list[int], dict[int, int]]:
    """CSR ops/WARL masks through core (adapted from trap-MVP CSR suite)."""
    seed: dict[int, int] = {}
    full = 0xFEDCBA9876543210
    seed_word(seed, 0x200, full)
    seed_word(seed, 0x208, MASK64)
    seed_word(seed, 0x210, 0x123456789ABCDEF3)
    seed_word(seed, 0x218, 0x123456789ABCDEF1)
    seed_word(seed, 0x220, 0x123456789ABCDEF7)
    program = [
        i_type(0x200, 0, 3, 1, LOAD),
        csrrw(0, CSR_MSCRATCH, 1),
        csrrs(2, CSR_MSCRATCH, 0),
        csrrw(3, CSR_MSCRATCH, 0),
        csrrs(4, CSR_MSCRATCH, 0),
        csrrs(5, CSR_MSCRATCH, 1),
        csrrs(6, CSR_MSCRATCH, 0),
        csrrc(7, CSR_MSCRATCH, 1),
        csrrsi(8, CSR_MSCRATCH, 0),
        csrrwi(9, CSR_MSCRATCH, 0x15),
        csrrs(10, CSR_MSCRATCH, 0),
        csrrci(11, CSR_MSCRATCH, 5),
        csrrs(12, CSR_MSCRATCH, 0),
        csrrwi(13, CSR_MSCRATCH, 0),
        csrrs(14, CSR_MSCRATCH, 0),
        i_type(0x208, 0, 3, 15, LOAD),
        csrrw(0, CSR_MSTATUS, 15),
        csrrs(16, CSR_MSTATUS, 0),
        csrrw(0, CSR_MIE, 15),
        csrrs(17, CSR_MIE, 0),
        i_type(0x210, 0, 3, 18, LOAD),
        csrrw(0, CSR_MTVEC, 18),
        csrrs(19, CSR_MTVEC, 0),
        i_type(0x218, 0, 3, 20, LOAD),
        csrrw(0, CSR_MTVEC, 20),
        csrrs(21, CSR_MTVEC, 0),
        i_type(0x220, 0, 3, 22, LOAD),
        csrrw(0, CSR_MEPC, 22),
        csrrs(23, CSR_MEPC, 0),
        csrrw(0, CSR_MCAUSE, 1),
        csrrs(24, CSR_MCAUSE, 0),
        csrrw(0, CSR_MTVAL, 1),
        csrrs(25, CSR_MTVAL, 0),
        csrrw(0, CSR_MIP, 15),              # read-only ignored write
        csrrs(26, CSR_MIP, 0),
        mailbox_store(),
    ]
    return program, seed


def _directed_mret_program() -> tuple[list[int], dict[int, int]]:
    """ECALL trap -> handler logs/adjusts mepc/MRET returns to continued main."""
    words = mtvec_setup_words(RETURN_HANDLER_ADDR)
    words += li_words(1, MSTATUS_MIE_BIT)
    words += [csrrs(0, CSR_MSTATUS, 1)]
    fault_pc = len(words) * 4
    words += [
        ecall(),
        addi(77, 0, 5),
        csrrs(6, CSR_MSTATUS, 0),
        mailbox_store(),
    ]
    extra_words = {}
    for index, word in enumerate(trap_return_handler_words(mepc_delta=4)):
        extra_words[RETURN_HANDLER_ADDR + 4 * index] = word
    return words, extra_words

# --- end directed programs ---


def _merge_handler(extra: dict[int, int] | None = None) -> dict[int, int]:
    out = dict(extra or {})
    for index, word in enumerate(trap_log_handler_words()):
        address = TRAP_HANDLER_ADDR + 4 * index
        assert address not in out, f"handler overlaps extra word at {address:#x}"
        out[address] = word
    return out


def _seed_sentinels() -> dict[int, int]:
    """Sentinel data words at 0x300/0x308 for misaligned-access suppression."""
    seed: dict[int, int] = {}
    seed_word(seed, 0x300, 0x1122334455667788)
    seed_word(seed, 0x308, 0x99AABBCCDDEEFF00)
    return seed


def _fault_program_cases() -> list[dict]:
    """Every documented synchronous fault class (causes 0..7 and 11).

    Each case traps into the shared trap-log handler, which writes the mailbox
    and stops the run (docs/18 section 9); main-program side effects that must
    stay suppressed are visible in the compared register/memory snapshots.
    """
    cases: list[dict] = []
    setup = lambda: mtvec_setup_words(TRAP_HANDLER_ADDR)
    u64 = lambda value: value & MASK64

    def add_case(label: str, words: list[int], *, extra=None, seed=None,
                 cause=None, mepc=None, tval=None) -> None:
        cases.append({
            "label": label,
            "words": words,
            "extra_words": _merge_handler(extra),
            "seed_memory": seed or {},
            "cause": cause,
            "mepc": mepc,
            "tval": tval,
        })

    # cause 0 -- instruction address misaligned: bad branch/jump target.
    words = setup() + [addi(77, 0, 5)]
    pc = len(words) * 4
    add_case("target-misaligned-jal", words + [jal(2, 5)],
             cause=0, mepc=pc, tval=u64(pc + 2))
    words = setup() + [addi(77, 0, 5), addi(22, 0, 1)]
    pc = len(words) * 4
    add_case("target-misaligned-jalr-bit1", words + [jalr(0, 1, 5)],
             cause=0, mepc=pc, tval=0x16)
    words = setup() + [addi(77, 0, 5)]
    pc = len(words) * 4
    add_case("target-misaligned-branch", words + [b_type(2, 0, 0, 0)],
             cause=0, mepc=pc, tval=u64(pc + 2))
    words = setup() + [addi(77, 0, 5), addi(1, 0, 1), slli(1, 1, 63),
                       addi(1, 1, 1), addi(1, 1, 1)]
    pc = len(words) * 4
    add_case("target-misaligned-out-of-range-jalr", words + [jalr(0, 1, 5)],
             cause=0, mepc=pc, tval=0x8000000000000002)

    # cause 1 -- instruction access fault: out-of-range target/next pc/fetch.
    words = setup() + [addi(77, 0, 5)]
    pc = len(words) * 4
    add_case("target-out-of-range-jal", words + [jal(-16, 5)],
             cause=CAUSE_INSN_ACCESS, mepc=pc, tval=u64(pc - 16))
    words = setup()
    pc = len(words) * 4
    add_case("target-out-of-range-branch", words + [b_type(-4096, 0, 0, 0)],
             cause=CAUSE_INSN_ACCESS, mepc=pc, tval=u64(pc - 4096))
    words = setup() + [addi(77, 0, 5), addi(1, 0, 1), slli(1, 1, 63),
                       addi(1, 1, 1)]
    pc = len(words) * 4
    add_case("target-out-of-range-jalr", words + [jalr(0, 1, 5)],
             cause=CAUSE_INSN_ACCESS, mepc=pc, tval=0x8000000000000000)
    prefix = setup() + [addi(-4, 0, 1), srli(1, 1, 32), addi(-3, 1, 1),
                        jalr(0, 1, 0)]
    add_case("next-pc-overflow-alu", prefix,
             extra={0xFFFFFFFC: addi(55, 0, 8)},
             cause=CAUSE_INSN_ACCESS, mepc=0xFFFFFFFC, tval=0x100000000)
    add_case("wfi-pc4-overflow", prefix,
             extra={0xFFFFFFFC: wfi()},
             cause=CAUSE_INSN_ACCESS, mepc=0xFFFFFFFC, tval=0x100000000)
    words = setup()
    words += li_words(1, 0x1880)
    words += [csrrw(0, CSR_MSTATUS, 1)]
    words += [addi(1, 0, 2), slli(2, 2, 32)]
    words += [csrrw(0, CSR_MEPC, 2)]
    pc = len(words) * 4
    add_case("mret-out-of-range-target", words + [0x30200073],
             cause=CAUSE_INSN_ACCESS, mepc=pc, tval=0x100000000)

    # cause 2 -- illegal encodings / FENCE.I / reserved M / unsupported CSR.
    illegal_words = [
        ("illegal-zero-word", 0x00000000),
        ("illegal-custom-word", 0x0000007B),
        ("illegal-fence-i", fence_i()),
        ("illegal-reserved-op32", 0x023312BB),
        ("illegal-reserved-op-funct7", 0x04A00033),
        ("illegal-csr-access", csrrs(10, 0x100, 0)),
    ]
    for label, word in illegal_words:
        words = setup() + [addi(1000, 0, 5)]
        pc = len(words) * 4
        add_case(label, words + [word],
                 cause=CAUSE_ILLEGAL, mepc=pc, tval=u64(word))

    # cause 3 -- breakpoint (EBREAK).
    words = setup() + [addi(77, 0, 5)]
    pc = len(words) * 4
    add_case("ebreak-breakpoint", words + [ebreak()],
             cause=CAUSE_BREAKPOINT, mepc=pc, tval=0)

    # cause 11 -- ECALL direct and vectored (sync exceptions use base).
    for label, mode in (("ecall-direct", 0), ("ecall-vectored", 1)):
        words = mtvec_setup_words(TRAP_HANDLER_ADDR, mode=mode) + [addi(123, 0, 5)]
        pc = len(words) * 4
        add_case(label, words + [ecall()],
                 cause=CAUSE_ECALL, mepc=pc, tval=0)

    # causes 4/6 -- misaligned loads/stores (no data bus command).
    for label, funct3, width in (("load-misaligned-lh", 1, "lh"),
                                 ("load-misaligned-lw", 2, "lw"),
                                 ("load-misaligned-ld", 3, "ld")):
        address = {"lh": 0x301, "lw": 0x302, "ld": 0x304}[width]
        words = setup() + [addi(address, 0, 2), addi(77, 0, 10)]
        pc = len(words) * 4
        add_case(label, words + [i_type(0, 2, funct3, 10, LOAD)],
                 cause=CAUSE_LOAD_MISALIGNED, mepc=pc, tval=address,
                 seed=_seed_sentinels())
    for label, funct3, width in (("store-misaligned-sh", 1, "sh"),
                                 ("store-misaligned-sw", 2, "sw"),
                                 ("store-misaligned-sd", 3, "sd")):
        address = {"sh": 0x301, "sw": 0x302, "sd": 0x304}[width]
        words = setup() + [addi(address, 0, 2), addi(66, 0, 5)]
        pc = len(words) * 4
        add_case(label, words + [s_type(0, 5, 2, funct3)],
                 cause=CAUSE_STORE_MISALIGNED, mepc=pc, tval=address,
                 seed=_seed_sentinels())

    # causes 5/7 -- out-of-range loads/stores (no data bus command).
    for label, value in (("load-access-fault-aligned", 0x100000000),
                         ("load-access-fault-misaligned", 0x100000003)):
        words = setup() + [addi(77, 0, 10)]
        words += [addi(1, 0, 2), slli(2, 2, 32)]
        if value != 0x100000000:
            words += [addi(3, 2, 2)]
        pc = len(words) * 4
        add_case(label, words + [i_type(0, 2, 3, 10, LOAD)],
                 cause=CAUSE_LOAD_ACCESS, mepc=pc, tval=value)
    for label, value in (("store-access-fault-aligned", 0x100000000),
                         ("store-access-fault-misaligned", 0x100000003)):
        words = setup() + [addi(66, 0, 5)]
        words += [addi(1, 0, 2), slli(2, 2, 32)]
        if value != 0x100000000:
            words += [addi(3, 2, 2)]
        pc = len(words) * 4
        add_case(label, words + [s_type(0, 5, 2, 3)],
                 cause=CAUSE_STORE_ACCESS, mepc=pc, tval=value)
    return cases


# --- end faults ---


def _enable_program(
    mie_value: int,
    body_words: list[int],
    *,
    global_enable: bool = True,
    mode: int = 0,
    handler_addr: int = TRAP_HANDLER_ADDR,
) -> tuple[list[int], int]:
    """Set mtvec/mie/MIE then execute body -> mailbox; return (words, body_pc)."""
    words = mtvec_setup_words(handler_addr, mode=mode)
    if mie_value:
        words += li_words(29, mie_value)
        words += [csrrw(0, CSR_MIE, 29)]
    if global_enable:
        words += li_words(30, MSTATUS_MIE_BIT)
        words += [csrrs(0, CSR_MSTATUS, 30)]
    body_pc = len(words) * 4
    words += body_words
    words += [mailbox_store()]
    return words, body_pc


def _interrupt_scenarios() -> list[dict]:
    """Held-level interrupt scenarios (no scheduling/IRQ deassert) plus WFI."""
    scenarios: list[dict] = []
    handler_extra = _merge_handler()

    def add(label, words, *, irq_levels, start_after=None, extra=None,
            expected_cause=None, expected_mepc=None, expected_mie=None) -> None:
        extra_words = dict(handler_extra)
        if extra:
            extra_words.update(extra)
        scenarios.append({
            "label": label,
            "words": words,
            "extra_words": extra_words,
            "irq_levels": irq_levels,
            "irq_start_after_commands": start_after,
            "expected_cause": expected_cause,
            "expected_mepc": expected_mepc,
            "expected_mie": expected_mie,
        })

    body = [addi(55, 0, 5)]
    # Gating: global MIE=0 / mie=0 with all held high => no trap.
    sw = 1
    timer = 1
    ext = 1
    all_levels = (1, 1, 1)
    words, body_pc = _enable_program(0x888, body, global_enable=False)
    add("held-global-mie-off", words, irq_levels=all_levels)
    words, body_pc = _enable_program(0, body, global_enable=True)
    add("held-mie-zero", words, irq_levels=all_levels)

    # Each single enabled source held high (priority/MEI>MSI>MTI among enabled).
    for name, bit, cause in (
        ("software", MIE_MSIE, IRQ_SW_CAUSE),
        ("timer", MIE_MTIE, IRQ_TIMER_CAUSE),
        ("external", MIE_MEIE, IRQ_EXT_CAUSE),
    ):
        words, body_pc = _enable_program(bit, body)
        add(f"held-single-{name}", words, irq_levels=all_levels,
            expected_cause=cause, expected_mepc=body_pc, expected_mie=bit)

    # Source-enable mismatch held high => no trap.
    words, body_pc = _enable_program(MIE_MSIE, body)
    add("held-enable-mismatch-sw-only", words,
        irq_levels=(0, 1, 1))
    words, body_pc = _enable_program(MIE_MTIE, body)
    add("held-enable-mismatch-timer-only", words,
        irq_levels=(1, 0, 0))
    words, body_pc = _enable_program(MIE_MEIE, body)
    add("held-enable-mismatch-ext-only", words,
        irq_levels=(1, 1, 0))

    # All three sources enabled, all held-level combinations: external >
    # software > timer priority; every enabled source is pending in mip/mie.
    combos = (
        (1, 1, 1, IRQ_EXT_CAUSE),
        (1, 1, 0, IRQ_SW_CAUSE),
        (1, 0, 1, IRQ_EXT_CAUSE),
        (0, 1, 1, IRQ_EXT_CAUSE),
        (1, 0, 0, IRQ_SW_CAUSE),
        (0, 1, 0, IRQ_TIMER_CAUSE),
        (0, 0, 1, IRQ_EXT_CAUSE),
    )
    for sw_l, timer_l, ext_l, cause in combos:
        words, body_pc = _enable_program(0x888, body)
        add(f"held-priority-{sw_l}{timer_l}{ext_l}", words,
            irq_levels=(sw_l, timer_l, ext_l),
            expected_cause=cause, expected_mepc=body_pc, expected_mie=0x888)

    # Held interrupt asserted architecturally after the body fetch is accepted;
    # it must trap at the next boundary after body retirement (mepc=body_pc+4).
    for name, bit, cause, levels in (
        ("software", MIE_MSIE, IRQ_SW_CAUSE, (1, 0, 0)),
        ("timer", MIE_MTIE, IRQ_TIMER_CAUSE, (0, 1, 0)),
        ("external", MIE_MEIE, IRQ_EXT_CAUSE, (0, 0, 1)),
    ):
        words, body_pc = _enable_program(bit, body)
        add(f"held-across-body-{name}", words,
            irq_levels=levels, start_after=body_pc // 4 + 1,
            expected_cause=cause, expected_mepc=body_pc + 4,
            expected_mie=bit)

    # WFI wake trap when MIE set (held external asserted during WFI wait) and
    # WFI wake resume with MIE clear (still-pending interrupt ignored after).
    handler_extra = _merge_handler()
    words = mtvec_setup_words(TRAP_HANDLER_ADDR)
    words += li_words(29, MIE_MEIE)
    words += [csrrw(0, CSR_MIE, 29)]
    words += li_words(30, MSTATUS_MIE_BIT)
    words += [csrrs(0, CSR_MSTATUS, 30)]
    wfi_pc = len(words) * 4
    words += [wfi()]
    add("wfi-held-wake-trap", words,
        irq_levels=(0, 0, 1), start_after=wfi_pc // 4 + 1,
        expected_cause=IRQ_EXT_CAUSE, expected_mepc=wfi_pc + 4,
        expected_mie=MIE_MEIE)
    words = mtvec_setup_words(TRAP_HANDLER_ADDR)
    words += li_words(29, MIE_MEIE)
    words += [csrrw(0, CSR_MIE, 29)]
    wfi_pc = len(words) * 4
    words += [wfi(), mailbox_store()]
    add("wfi-held-wake-resume-mie-clear", words,
        irq_levels=(0, 0, 1), start_after=wfi_pc // 4 + 1)
    return scenarios


def _mip_live_program() -> tuple[list[int], dict[int, int]]:
    """Read-only live mip/writes ignored while all three IRQ held high (MIE=0)."""
    seed: dict[int, int] = {}
    seed_word(seed, 0x200, MASK64)
    words = mtvec_setup_words(TRAP_HANDLER_ADDR) + [
        i_type(0x200, 0, 3, 2, LOAD),
        csrrs(1, CSR_MIP, 0),
        csrrw(0, CSR_MIP, 2),
        csrrs(3, CSR_MIP, 0),
        mailbox_store(),
    ]
    return words, seed


# --- end scenarios ---


#: Random generator opcode pools (M included; valid encodings only).
_REG_OPS_33 = [
    (0, 0), (0x20, 0), (0, 1), (0, 2), (0, 3), (0, 4), (0, 5), (0, 6),
    (0, 7),                           # RV64I OP
    (1, 0), (1, 1), (1, 2), (1, 3), (1, 4), (1, 5), (1, 6), (1, 7),  # RV64M OP
]
_REG_OPS_3B = [
    (0, 0), (0x20, 0), (0, 1), (0, 5), (0x20, 5),  # addw/subw/sllw/srlw/sraw
    (1, 0), (1, 4), (1, 5), (1, 6), (1, 7),              # mulw/divw/divuw/remw/remuw
]


def _seeded_random_programs(count: int = 12) -> list[dict]:
    """Bounded forward-only seeded random programs covering RV64I/M/memory."""
    rng = random.Random(0x5EEDC0DE)
    programs = []
    value_regs = list(range(1, 28))

    for run in range(count):
        words: list[int] = []
        # Pointer bases 0x300/0x310/0x320 (data region away from code).
        for rd, base in ((28, 0x300), (29, 0x310), (30, 0x320)):
            words.append(addi(base, 0, rd))
        length = rng.randint(8, 16)

        def random_safe() -> int:
            rd = rng.choice(value_regs)
            f7, f3 = rng.choice(_REG_OPS_33)
            return r_type(f7, rng.choice(value_regs), rng.choice(value_regs),
                          f3, rd, 0x33)

        for index in range(length):
            pick = rng.random()
            if pick < 0.18:
                # OP/OP-32 including M ops.
                rd = rng.choice(value_regs)
                rs1 = rng.choice(value_regs)
                rs2 = rng.choice(value_regs)
                if rng.random() < 0.65:
                    f7, f3 = rng.choice(_REG_OPS_33)
                    words.append(r_type(f7, rs2, rs1, f3, rd, 0x33))
                else:
                    f7, f3 = rng.choice(_REG_OPS_3B)
                    words.append(r_type(f7, rs2, rs1, f3, rd, 0x3B))
            elif pick < 0.32:
                # OP-IMM / shifts / OP-IMM-32.
                rd = rng.choice(value_regs)
                rs1 = rng.choice(value_regs)
                if rng.random() < 0.55:
                    f3 = rng.choice([0, 2, 3, 4, 6, 7])
                    imm = rng.randrange(-2048, 2048)
                    words.append(i_type(imm, rs1, f3, rd, 0x13))
                else:
                    word = rng.random() < 0.45
                    opcode = 0x1B if word else 0x13
                    kind = rng.choice(("sll", "srl", "sra"))
                    if kind == "sll":
                        imm = rng.randrange(0, 32 if word else 64)
                        words.append(i_type(imm, rs1, 1, rd, opcode))
                    elif kind == "srl":
                        imm = rng.randrange(0, 32 if word else 64)
                        words.append(i_type(imm, rs1, 5, rd, opcode))
                    else:
                        imm = rng.randrange(0, 32 if word else 64)
                        words.append(i_type(0x400 | imm, rs1, 5, rd, opcode))
            elif pick < 0.37:
                rd = rng.choice(value_regs)
                words.append(addiw(rng.randrange(-2048, 2048),
                                   rng.choice(value_regs), rd))
            elif pick < 0.52:
                # Memory load/store with aligned width/offset.
                width = rng.choice(("sb", "sh", "sw", "sd"))
                size = {"sb": 1, "sh": 2, "sw": 4, "sd": 8}[width]
                base = rng.choice((28, 29, 30))
                offset = rng.randrange(0, 8) * size
                if rng.random() < 0.5:
                    words.append(s_type(offset, rng.choice(value_regs),
                                        base, {"sb": 0, "sh": 1, "sw": 2, "sd": 3}[width]))
                else:
                    load = rng.choice(("lb", "lbu", "lh", "lhu", "lw", "lwu", "ld"))
                    lsize = {"lb": 1, "lbu": 1, "lh": 2, "lhu": 2, "lw": 4, "lwu": 4, "ld": 8}[load]
                    off = rng.randrange(0, 8) * lsize
                    f3 = {"lb": 0, "lh": 1, "lw": 2, "ld": 3, "lbu": 4, "lhu": 5, "lwu": 6}[load]
                    words.append(i_type(off, base, f3, rng.choice(value_regs), LOAD))
            elif pick < 0.64:
                # Forward branch over 1..2 safe fillers.
                skip = rng.randint(1, 2)
                f3 = rng.choice([0, 1, 4, 5, 6, 7])
                words.append(b_type((skip + 1) * 4,
                                    rng.choice(value_regs), rng.choice(value_regs), f3))
                for _ in range(skip):
                    words.append(random_safe())
            elif pick < 0.72:
                # Forward JAL over one filler.
                rd = rng.choice(value_regs)
                words.append(jal(8, rd))
                words.append(random_safe())
            elif pick < 0.78:
                words.append(fence())
            else:
                # Additional safe ALU filler.
                words.append(random_safe())
        words.append(mailbox_store())
        seed: dict[int, int] = {}
        for i in range(8):
            seed_word(seed, 0x300 + i * 8, rng.getrandbits(64))
        programs.append({
            "label": f"random-{run}",
            "words": words,
            "seed_memory": seed,
        })
    return programs


# --- end random ---


# --- cocotb tests ---------------------------------------------------------


@cocotb.test()
async def directed_corpus_matches_architecturally(dut):
    """Directed base/word/M/memory/control/CSR/MRET-return corpus across
    distinct bus-timing configurations (including latency-0 same-edge)."""
    base_words, base_seed = _directed_base_program()
    m_words, m_seed = _directed_m_program()
    csr_words, csr_seed = _directed_csr_program()
    mret_words, mret_extra = _directed_mret_program()

    configs = [
        ("base-nostall-lat0", base_words, base_seed, None, 0),
        ("base-stalled-lat2",
         base_words, base_seed, StallPattern(period=5, stall=2), 2),
        ("m-stalled-lat3", m_words, m_seed,
         StallPattern(period=7, stall=2, offset=1), 3),
        ("csr-stalled-lat0", csr_words, csr_seed,
         StallPattern(period=4, stall=1), 0),
        ("mret-stalled-lat1", mret_words, mret_extra,
         StallPattern(period=6, stall=2), 1),
    ]
    for label, words, seed, stall, latency in configs:
        extra_words = None
        seed_memory = seed
        if label.startswith("mret-"):
            # mret_extra is handler code at 0x500, not seed bytes.
            extra_words = seed_memory
            seed_memory = {}
        spade, sv = await run_case(
            dut, label, words, extra_words=extra_words,
            seed_memory=seed_memory, stall=stall, read_latency=latency,
        )


@cocotb.test()
async def fault_class_corpus_matches_architecturally(dut):
    """Every documented synchronous fault class: causes 0,1,2,3,4,5,6,7,11."""
    stall = StallPattern(period=7, stall=2)
    cases = _fault_program_cases()
    assert {case["cause"] for case in cases if case["cause"] is not None} >= {
        CAUSE_LOAD_MISALIGNED, CAUSE_LOAD_ACCESS, CAUSE_ILLEGAL,
        CAUSE_BREAKPOINT, CAUSE_STORE_MISALIGNED, CAUSE_STORE_ACCESS, CAUSE_ECALL,
    }
    assert any(case["cause"] == 0 for case in cases)
    assert any(case["cause"] == CAUSE_INSN_ACCESS for case in cases)

    for case in cases:
        label = case["label"]
        spade, sv = await run_case(
            dut, label, case["words"],
            extra_words=case["extra_words"],
            seed_memory=case["seed_memory"],
            stall=stall, read_latency=1,
        )
        reason = case.get("cause")
        if reason is not None:
            for core, snap in (("spade", spade), ("sv", sv)):
                log = _snapshot_trap_log(snap)
                assert log["mcause"] == _u64(reason), (
                    f"{label}[{core}]: mcause {log['mcause']:#x} != {_u64(reason):#x}"
                )
                assert log["mepc"] == _u64(case["mepc"]), (
                    f"{label}[{core}]: mepc {log['mepc']:#x} != "
                    f"{_u64(case['mepc']):#x}"
                )
                assert log["mtval"] == _u64(case["tval"]), (
                    f"{label}[{core}]: mtval {log['mtval']:#x} != "
                    f"{_u64(case['tval']):#x}"
                )
                assert log["handler_pc"] == TRAP_HANDLER_ADDR + 4, (
                    f"{label}[{core}]: handler_pc {log['handler_pc']:#x}"
                )


@cocotb.test()
async def held_level_interrupt_scenarios_match_architecturally(dut):
    """Held-level interrupt matrices, priority, gating, delayed-held levels
    across a transaction, WFI wake trap/resume and live read-only mip."""
    stall = StallPattern(period=5, stall=1, offset=2)
    for scenario in _interrupt_scenarios():
        label = scenario["label"]
        spade, sv = await run_case(
            dut, label, scenario["words"],
            extra_words=scenario["extra_words"],
            stall=stall, read_latency=2,
            irq_levels=scenario["irq_levels"],
            irq_start_after_commands=scenario.get("irq_start_after_commands"),
        )
        expected_cause = scenario.get("expected_cause")
        if expected_cause is not None:
            for core, snap in (("spade", spade), ("sv", sv)):
                log = _snapshot_trap_log(snap)
                assert log["mcause"] == _u64(expected_cause), (
                    f"{label}[{core}]: mcause {log['mcause']:#x}"
                )
                assert log["mepc"] == _u64(scenario["expected_mepc"]), (
                    f"{label}[{core}]: mepc {log['mepc']:#x}"
                )
                assert log["handler_pc"] == TRAP_HANDLER_ADDR + 4
                if scenario.get("expected_mie") is not None:
                    assert log["mie"] == scenario["expected_mie"]
        else:
            for core, snap in (("spade", spade), ("sv", sv)):
                log = _snapshot_trap_log(snap)
                assert log["mcause"] == 0 and log["handler_pc"] == 0, (
                    f"{label}[{core}]: unexpected trap log {log}"
                )

    # Live mip read (read-only ignored writes) while all IRQ lines held high;
    # MIE and mie reset 0 so no trap fires.
    words, seed = _mip_live_program()
    spade, sv = await run_case(
        dut, "mip-live-held-high", words, seed_memory=seed,
        stall=stall, read_latency=1, irq_levels=(1, 1, 1),
    )
    for core, snap in (("spade", spade), ("sv", sv)):
        assert snap["registers"][1] == 0x888, f"mip-live[{core}] mip not live"
        assert snap["registers"][3] == 0x888
        log = _snapshot_trap_log(snap)
        assert log["mcause"] == 0 and log["handler_pc"] == 0

# --- end directed tests ---


@cocotb.test()
async def seeded_random_programs_match_architecturally(dut):
    """Seeded forward-only random RV64I/M/memory programs under seeded stall
    and random Avalon read-latency schedules."""
    config_rng = random.Random(0xF00D)
    for index, program in enumerate(_seeded_random_programs(10)):
        period = config_rng.randint(2, 8)
        stall_len = config_rng.randint(0, min(3, period - 1))
        offset = config_rng.randint(0, period - 1)
        stall = StallPattern(period=period, stall=stall_len, offset=offset)
        label = program["label"]
        spade, sv = await run_case(
            dut, label, program["words"], seed_memory=program["seed_memory"],
            stall=stall, read_latency=None, latency_seed=0xD1FFE + index,
        )
        # run_case already compared/logged; both completed mailbox.
        assert spade["completion_write"] is not None
        assert sv["completion_write"] is not None


@cocotb.test()
async def qemu_reference_programs_match_architecturally(dut):
    """QEMU-reference program corpus (sim/ref/rv64_programs.py seeds 1..8):
    both cores must match architecturally; if the pinned QEMU user-mode
    reference is installed, both snapshots are also checked against it."""
    if QEMU_USABLE:
        dut._log.info(f"QEMU reference: {QEMU_REASON}")
    else:
        dut._log.info(f"QEMU reference unavailable, running differential-only: {QEMU_REASON}")

    for seed in range(1, 9):
        program = qprog.generate(seed)
        words = program["words"]
        label = f"qemu-seed-{seed}"
        spade, sv = await run_case(
            dut, label, words, completion_address=program["mailbox_address"],
            stall=None, read_latency=1, max_cycles=60000,
        )
        assert spade["completion_write"] is not None
        assert sv["completion_write"] is not None
        if not QEMU_USABLE:
            continue
        expected = qref.run_reference(words, program["first_dump_pc"])
        for core, snap in (("spade", spade), ("sv", sv)):
            registers = snap["registers"]
            assert registers[17] == 93, f"seed {seed}[{core}]: a7 not set up"
            assert registers[10] == 0, f"seed {seed}[{core}]: a0 not set up"
            for index in range(32):
                if index in (10, 17):
                    continue
                assert registers[index] == expected[index], (
                    f"seed {seed}[{core}]: x{index} = {registers[index]!r}, "
                    f"reference {expected[index]:#x}"
                )
            for reg in range(1, 32):
                address = program["dump_base"] + (reg - 1) * 8
                value = _snapshot_word(snap, address)
                assert value == expected[reg], (
                    f"seed {seed}[{core}]: dump of x{reg} at {address:#x} = "
                    f"{value:#x}, reference {expected[reg]:#x}"
                )
            assert _snapshot_word(snap, program["mailbox_address"]) == 0, (
                f"seed {seed}[{core}]: mailbox word not zeroed by completion store"
            )

# --- end qemu tests ---







