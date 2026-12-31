"""Shared harness for the Spade RV64 core and M-mode trap MVP benches.

The harness models the memory endpoint behind the core's Avalon-MM master:

* one command at a time, ``waitrequestAllowance=0``: a command transfers on
  the rising edge where ``read``/``write`` is high and ``waitrequest`` is low;
* the command and payload are held unchanged while ``waitrequest`` is high
  (asserted by the harness, the adapter must obey);
* a read response may arrive on the acceptance edge itself (latency 0) or
  after one or more later edges; ``readdatavalid`` is asserted for exactly
  one edge per response;
* writes commit their byte-enable lanes when accepted; a reset discards any
  pending read response (the documented reset contract) while committed
  writes stay (RAM behaviour).

Completion follows docs/18 §9: a run ends when the slave model accepts a
write touching the configured completion mailbox address (default ``0x7F0``),
never on EBREAK, ECALL, or any trap. The legacy halt outputs are inactive
compatibility ports and are checked to stay ``false``/``None``/``0``.

The core's architectural state is observed through its debug read port
(``dbg_addr``/``dbg_value``), which works in every state.
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import Timer

from sim.ref.reference import (
    CSR_MCAUSE,
    CSR_MEPC,
    CSR_MIE,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_MTVAL,
    CSR_MTVEC,
    MASK64,
)

# Legacy HaltReason variant indices (inactive compatibility outputs only).
HALT_NONE = 0
HALT_ILLEGAL_INSTRUCTION = 1
HALT_ECALL = 2
HALT_EBREAK = 3
HALT_TARGET_FAULT = 4
HALT_NEXT_PC_FAULT = 5
HALT_ADDRESS_FAULT = 6
HALT_FETCH_FAULT = 7

HALT_REASON_NAMES = {
    HALT_NONE: "None",
    HALT_ILLEGAL_INSTRUCTION: "IllegalInstruction",
    HALT_ECALL: "Ecall",
    HALT_EBREAK: "Ebreak",
    HALT_TARGET_FAULT: "TargetFault",
    HALT_NEXT_PC_FAULT: "NextPcFault",
    HALT_ADDRESS_FAULT: "AddressFault",
    HALT_FETCH_FAULT: "FetchFault",
}

#: Default testbench completion mailbox (docs/18 §9).
DEFAULT_MAILBOX = 0x000007F0

# Standard trap-handler log offsets (8-byte fields) written by the shared
# handler helpers below.
TRAP_LOG_MCAUSE = 0
TRAP_LOG_MEPC = 8
TRAP_LOG_MTVAL = 16
TRAP_LOG_MSTATUS = 24
TRAP_LOG_HANDLER_PC = 32
TRAP_LOG_MSCRATCH = 40
TRAP_LOG_MIE = 48
TRAP_LOG_BASE = 0x700


class SparseMemory:
    """Byte-addressed sparse RAM; unwritten bytes read as zero."""

    def __init__(self) -> None:
        self.bytes: dict[int, int] = {}

    def read_word(self, address: int) -> int:
        """The little-endian 64-bit word at an 8-byte-aligned address."""
        assert address % 8 == 0
        value = 0
        for lane in range(8):
            value |= self.bytes.get(address + lane, 0) << (8 * lane)
        return value

    def write(self, address: int, byteenable: int, writedata: int) -> None:
        for lane in range(8):
            if byteenable & (1 << lane):
                self.bytes[address + lane] = (writedata >> (8 * lane)) & 0xFF

    def word(self, address: int, width: int) -> int:
        """Little-endian unsigned read of ``width`` bytes."""
        value = 0
        for i in range(width):
            value |= self.bytes.get(address + i, 0) << (8 * i)
        return value


# --- instruction encoders (sign-aware; explicit so tests are self-contained).
# x2/x3 are free to use in directed tests; the differential suite (which must
# agree with qemu-user's pre-set sp) zeroes them in its prologue and has its
# own rules documented there.


def _imm(value: int, bits: int) -> int:
    return value & ((1 << bits) - 1)


def i_type(imm12: int, rs1: int, funct3: int, rd: int, opcode: int) -> int:
    return (_imm(imm12, 12) << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode


def r_type(funct7: int, rs2: int, rs1: int, funct3: int, rd: int, opcode: int) -> int:
    return (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode


def s_type(imm12: int, rs2: int, rs1: int, funct3: int, opcode: int = 0x23) -> int:
    value = _imm(imm12, 12)
    return ((value >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | ((value & 31) << 7) | opcode


def b_type(offset: int, rs2: int, rs1: int, funct3: int) -> int:
    value = _imm(offset, 13)
    return (
        (((value >> 12) & 1) << 31)
        | (((value >> 5) & 0x3F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | (((value >> 1) & 0xF) << 8)
        | (((value >> 11) & 1) << 7)
        | 0x63
    )


def j_type(offset: int, rd: int) -> int:
    value = _imm(offset, 21)
    return (
        (((value >> 20) & 1) << 31)
        | (((value >> 1) & 0x3FF) << 21)
        | (((value >> 11) & 1) << 20)
        | (((value >> 12) & 0xFF) << 12)
        | (rd << 7)
        | 0x6F
    )


def u_type(imm20: int, rd: int, opcode: int) -> int:
    return (_imm(imm20, 20) << 12) | (rd << 7) | opcode


def addi(imm12: int, rs1: int, rd: int) -> int:
    return i_type(imm12, rs1, 0, rd, 0x13)


def addiw(imm12: int, rs1: int, rd: int) -> int:
    return i_type(imm12, rs1, 0, rd, 0x1B)


def slli(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return i_type(shamt, rs1, 1, rd, 0x13)


def srli(rd: int, rs1: int, shamt: int) -> int:
    assert 0 <= shamt < 64
    return i_type(shamt, rs1, 5, rd, 0x13)


def lui(rd: int, imm20: int) -> int:
    return u_type(imm20, rd, 0x37)


def add(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0, rs2, rs1, 0, rd, 0x33)


def jal(offset: int, rd: int) -> int:
    return j_type(offset, rd)


def jalr(imm12: int, rs1: int, rd: int) -> int:
    return i_type(imm12, rs1, 0, rd, 0x67)


def ebreak() -> int:
    return 0x00100073


def ecall() -> int:
    return 0x00000073


def mret() -> int:
    return 0x30200073


def sret() -> int:
    return 0x10200073


def wfi() -> int:
    return 0x10500073


def fence() -> int:
    return i_type(0, 0, 0, 0, 0x0F)


def fence_i() -> int:
    return i_type(0, 0, 1, 0, 0x0F)


def cbo_inval(rs1: int) -> int:
    return i_type(0x000, rs1, 2, 0, 0x0F)


def cbo_clean(rs1: int) -> int:
    return i_type(0x001, rs1, 2, 0, 0x0F)


def cbo_flush(rs1: int) -> int:
    return i_type(0x002, rs1, 2, 0, 0x0F)


def cbo_zero(rs1: int) -> int:
    return i_type(0x004, rs1, 2, 0, 0x0F)


def czero_eqz(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0000111, rs2, rs1, 0b101, rd, 0x33)


def czero_nez(rd: int, rs1: int, rs2: int) -> int:
    return r_type(0b0000111, rs2, rs1, 0b111, rd, 0x33)


def nop() -> int:
    return addi(0, 0, 0)


# --- CSR instruction encoders -------------------------------------------------

CSRRW_F3 = 1
CSRRS_F3 = 2
CSRRC_F3 = 3
CSRRWI_F3 = 5
CSRRSI_F3 = 6
CSRRCI_F3 = 7


def csrrw(rd: int, csr: int, rs1: int) -> int:
    return i_type(csr, rs1, CSRRW_F3, rd, 0x73)


def csrrs(rd: int, csr: int, rs1: int) -> int:
    return i_type(csr, rs1, CSRRS_F3, rd, 0x73)


def csrrc(rd: int, csr: int, rs1: int) -> int:
    return i_type(csr, rs1, CSRRC_F3, rd, 0x73)


def csrrwi(rd: int, csr: int, zimm: int) -> int:
    assert 0 <= zimm < 32
    return i_type(csr, zimm, CSRRWI_F3, rd, 0x73)


def csrrsi(rd: int, csr: int, zimm: int) -> int:
    assert 0 <= zimm < 32
    return i_type(csr, zimm, CSRRSI_F3, rd, 0x73)


def csrrci(rd: int, csr: int, zimm: int) -> int:
    assert 0 <= zimm < 32
    return i_type(csr, zimm, CSRRCI_F3, rd, 0x73)


def mailbox_store(address: int = DEFAULT_MAILBOX) -> int:
    """``sd x0, address(x0)`` (the ordinary completion mailbox store)."""
    assert 0 <= address <= 2047
    return s_type(address, 0, 0, 3)


def seed_word(memory: dict[int, int], address: int, value: int) -> None:
    """Add one little-endian 64-bit value to a ``seed_memory`` byte dict."""
    for lane in range(8):
        memory[address + lane] = (value >> (8 * lane)) & 0xFF


def li_words(rd: int, value: int) -> list[int]:
    """Encode an RV64 constant into ``rd`` using LUI/ADDIW or 11-bit chunks."""
    value &= MASK64
    if value == 0:
        return [addi(0, 0, rd)]
    v32 = value & 0xFFFFFFFF
    sign32 = v32 | (MASK64 & ~0xFFFFFFFF) if (v32 & 0x80000000) else v32
    if value == sign32:
        s32 = v32 if v32 < 0x80000000 else v32 - (1 << 32)
        hi = (s32 + 0x800) >> 12
        lo = s32 - (hi << 12)
        words: list[int] = []
        base = 0
        if hi != 0:
            words.append(lui(rd, hi & 0xFFFFF))
            base = rd
        if lo != 0 or not words:
            words.append(addiw(lo, base, rd))
        return words
    # Generic 64-bit construction with six 11-bit chunks (top is 9 bits).
    chunks = [(value >> (11 * i)) & 0x7FF for i in range(6)]
    words = [addi(chunks[5], 0, rd)]
    for i in range(4, -1, -1):
        words.append(slli(rd, rd, 11))
        if chunks[i]:
            words.append(addi(chunks[i], rd, rd))
    return words


def mtvec_setup_words(handler_address: int, *, mode: int = 0, temp: int = 28) -> list[int]:
    """Program words that write ``mtvec`` (base | WARL mode) via ``temp``."""
    assert handler_address % 4 == 0
    assert mode in (0, 1)
    value = (handler_address & ~3) | mode
    return li_words(temp, value) + [csrrw(0, CSR_MTVEC, temp)]


# --- shared trap-handler helpers ---------------------------------------------

def trap_log_handler_words(
    *, log_base: int = TRAP_LOG_BASE, mailbox: int = DEFAULT_MAILBOX
) -> list[int]:
    """A direct-mode trap handler that logs CSRs/PC and writes the mailbox.

    Uses only x28..x31 (and x0) and logs at ``log_base`` offsets 0..48.
    It finishes with the mailbox store followed by a park loop.
    """
    assert 0 <= log_base <= 2047 and 0 <= mailbox <= 2047
    return [
        addi(log_base, 0, 30),
        u_type(0, 28, 0x17),                       # auipc x28, 0
        s_type(TRAP_LOG_HANDLER_PC, 28, 30, 3),    # log handler PC
        csrrs(28, CSR_MCAUSE, 0),
        s_type(TRAP_LOG_MCAUSE, 28, 30, 3),
        csrrs(29, CSR_MEPC, 0),
        s_type(TRAP_LOG_MEPC, 29, 30, 3),
        csrrs(31, CSR_MTVAL, 0),
        s_type(TRAP_LOG_MTVAL, 31, 30, 3),
        csrrs(28, CSR_MSTATUS, 0),
        s_type(TRAP_LOG_MSTATUS, 28, 30, 3),
        csrrs(29, CSR_MSCRATCH, 0),
        s_type(TRAP_LOG_MSCRATCH, 29, 30, 3),
        csrrs(31, CSR_MIE, 0),
        s_type(TRAP_LOG_MIE, 31, 30, 3),
        s_type(mailbox, 0, 0, 3),
        jal(0, 0),
    ]


def trap_return_handler_words(
    *, log_base: int = TRAP_LOG_BASE, mepc_delta: int = 4
) -> list[int]:
    """A handler that logs trap state, adjusts mepc, and executes MRET."""
    assert 0 <= log_base <= 2047
    assert -2048 <= mepc_delta <= 2047
    return [
        addi(log_base, 0, 30),
        u_type(0, 28, 0x17),                       # auipc x28, 0
        s_type(TRAP_LOG_HANDLER_PC, 28, 30, 3),
        csrrs(28, CSR_MCAUSE, 0),
        s_type(TRAP_LOG_MCAUSE, 28, 30, 3),
        csrrs(29, CSR_MEPC, 0),
        s_type(TRAP_LOG_MEPC, 29, 30, 3),
        csrrs(31, CSR_MTVAL, 0),
        s_type(TRAP_LOG_MTVAL, 31, 30, 3),
        csrrs(28, CSR_MSTATUS, 0),
        s_type(TRAP_LOG_MSTATUS, 28, 30, 3),
        csrrs(29, CSR_MSCRATCH, 0),
        s_type(TRAP_LOG_MSCRATCH, 29, 30, 3),
        csrrs(31, CSR_MIE, 0),
        s_type(TRAP_LOG_MIE, 31, 30, 3),
        csrrs(29, CSR_MEPC, 0),
        addi(mepc_delta, 29, 29),
        csrrw(0, CSR_MEPC, 29),
        mret(),
    ]


def read_trap_log(result, log_base: int = TRAP_LOG_BASE) -> dict[str, int]:
    """Read back the fields stored by the shared trap handler helpers."""
    memory = result.memory if hasattr(result, "memory") else result
    return {
        "mcause": memory.word(log_base + TRAP_LOG_MCAUSE, 8),
        "mepc": memory.word(log_base + TRAP_LOG_MEPC, 8),
        "mtval": memory.word(log_base + TRAP_LOG_MTVAL, 8),
        "mstatus": memory.word(log_base + TRAP_LOG_MSTATUS, 8),
        "handler_pc": memory.word(log_base + TRAP_LOG_HANDLER_PC, 8),
        "mscratch": memory.word(log_base + TRAP_LOG_MSCRATCH, 8),
        "mie": memory.word(log_base + TRAP_LOG_MIE, 8),
    }


class StallPattern:
    """Deterministic waitrequest generator: stall for ``stall`` of every
    ``period`` cycles, skipping the first ``offset`` cycles of the run."""

    def __init__(self, period: int = 7, stall: int = 2, offset: int = 0) -> None:
        self.period = period
        self.stall = stall
        self.offset = offset

    def at(self, cycle: int) -> bool:
        if cycle < self.offset:
            return False
        return cycle % self.period < self.stall


class CoreResult:
    """Final state of one program run (stopped at mailbox acceptance)."""

    def __init__(
        self,
        memory: SparseMemory,
        registers: list[int],
        writes: list[tuple[int, int, int, int]],
        commands: int,
        first_command_address: int | None,
        command_log: list[tuple[int, str, int, int, int]],
        cycle_count: int,
        completion_write: tuple[int, int, int, int] | None,
        legacy_status: tuple[int | None, int | None, int | None],
        history: list[tuple],
    ) -> None:
        self.memory = memory
        self.registers = registers
        self.writes = writes
        self.commands = commands
        self.first_command_address = first_command_address
        self.command_log = command_log
        self.cycle_count = cycle_count
        self.completion_write = completion_write
        self.completed = completion_write is not None
        self.legacy_status = legacy_status
        self.history = history
        # Compatibility names for callers that inspect the inactive ports.
        self.halt_reason = legacy_status[1] if legacy_status[1] is not None else HALT_NONE
        self.halt_pc = legacy_status[2] if legacy_status[2] is not None else 0

    def reg(self, index: int) -> int:
        return self.registers[index]

    def reason_name(self) -> str:
        return HALT_REASON_NAMES.get(self.halt_reason, str(self.halt_reason))

    def assert_legacy_inactive(self, note: str = "") -> None:
        labels = ("halt", "halt_reason", "halt_pc")
        for label, value in zip(labels, self.legacy_status):
            if value is not None and value != 0:
                raise AssertionError(
                    f"{note}legacy {label} was active ({value:#x}); the trap core "
                    "retires halt-on-fault status"
                )

    def assert_completed(self, note: str = "") -> None:
        """Assert the run ended via an accepted mailbox write, not a trap."""
        if not self.completed or self.completion_write is None:
            raise AssertionError(
                f"{note}core did not complete via the mailbox "
                f"(completion_write={self.completion_write})"
            )
        self.assert_legacy_inactive(note)


async def _settle() -> None:
    await Timer(1, unit="ns")


def _known_int(signal) -> int | None:
    try:
        return int(signal.value)
    except (TypeError, ValueError):
        return None


class CoreBench:
    """Cycle driver for one cocotb test.

    Drive ``reset()``, ``load_program()`` and either ``step()`` manually or
    ``run_until_completion()`` for whole programs. Completion is the accepted
    write touching ``completion_address`` (docs/18 §9).
    """

    def __init__(
        self,
        dut,
        *,
        stall: StallPattern | None = None,
        read_latency: int = 1,
        completion_address: int = DEFAULT_MAILBOX,
    ):
        assert completion_address % 8 == 0, "completion mailbox must be 8-byte aligned"
        self.dut = dut
        self.memory = SparseMemory()
        self.stall = stall or StallPattern(period=1000, stall=0)
        self.read_latency = read_latency
        self.completion_address = completion_address
        self.cycle = 0
        self.pending: tuple[int, int] | None = None  # (cycle, word)
        self.writes: list[tuple[int, int, int, int]] = []
        self.commands = 0
        self.command_log: list[tuple[int, str, int, int, int]] = []
        self.first_command_address: int | None = None
        self.last_command: tuple[int, int, int, int, int] | None = None
        self.history: list[tuple] = []
        self.completion_write: tuple[int, int, int, int] | None = None
        self.completed = False
        self._respond_same_edge = False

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
        if hasattr(d, "irq_m_external"):
            d.irq_m_external.value = 0
            d.irq_s_external.value = 0
        else:
            d.irq_external.value = 0
        if hasattr(d, "mtime_value"):
            d.mtime_value.value = 0
        if hasattr(d, "amo_allowed"):
            d.amo_allowed.value = 1
        if hasattr(d, "order_ack"):
            d.order_ack.value = 1
        if hasattr(d, "cbo_ack"):
            d.cbo_ack.value = 1
        d.dbg_addr.value = 0

    def set_irqs(
        self,
        *,
        software: int | None = None,
        timer: int | None = None,
        external: int | None = None,
        s_external: int | None = None,
    ) -> None:
        d = self.dut
        if software is not None:
            d.irq_software.value = int(software)
        if timer is not None:
            d.irq_timer.value = int(timer)
        if external is not None:
            if hasattr(d, "irq_m_external"):
                d.irq_m_external.value = int(external)
            else:
                d.irq_external.value = int(external)
        if s_external is not None and hasattr(d, "irq_s_external"):
            d.irq_s_external.value = int(s_external)

    async def reset(self, edges: int = 2) -> None:
        """Hold the core in reset; also drops any pending read response
        (the documented reset contract: the slave discards old responses)."""
        self.pending = None
        self.cycle = 0
        self.commands = 0
        self.command_log = []
        self.writes = []
        self.first_command_address = None
        self.last_command = None
        self.history = []
        self.completion_write = None
        self.completed = False
        self.drive_defaults(rst=1)
        for _ in range(edges):
            await _settle()
            self.dut.clk.value = 1
            await _settle()
            self.dut.clk.value = 0
        self.dut.rst.value = 0
        await _settle()

    def load_program(self, words: list[int], *, base: int = 0) -> None:
        assert base % 2 == 0
        for index, word in enumerate(words):
            for lane in range(4):
                self.memory.bytes[base + 4 * index + lane] = (word >> (8 * lane)) & 0xFF

    def load_bytes(self, data: bytes | bytearray, *, base: int = 0) -> None:
        for offset, byte in enumerate(data):
            self.memory.bytes[base + offset] = byte & 0xFF

    def seed_memory(self, data: dict[int, int]) -> None:
        self.memory.bytes.update(data)

    async def read_register(self, index: int) -> int:
        self.dut.dbg_addr.value = index
        await _settle()
        return int(self.dut.dbg_value.value)

    async def read_registers(self) -> list[int]:
        values = [await self.read_register(i) for i in range(32)]
        self.dut.dbg_addr.value = 0
        return values

    # -- cycle driver -----------------------------------------------------

    async def step(
        self,
        *,
        irq_software: int | None = None,
        irq_timer: int | None = None,
        irq_external: int | None = None,
        irq_s_external: int | None = None,
        mtime_value: int | None = None,
        amo_allowed: int | None = None,
        amo_allowed_fn=None,
    ) -> bool:
        """One clock cycle. Returns True once the mailbox write was accepted."""
        dut = self.dut
        self.set_irqs(
            software=irq_software,
            timer=irq_timer,
            external=irq_external,
            s_external=irq_s_external,
        )
        if mtime_value is not None and hasattr(dut, "mtime_value"):
            dut.mtime_value.value = mtime_value & MASK64
        if amo_allowed_fn is not None and hasattr(dut, "amo_allowed") and hasattr(dut, "amo_addr"):
            await _settle()
            dut.amo_allowed.value = int(bool(amo_allowed_fn(int(dut.amo_addr.value))))
        elif amo_allowed is not None and hasattr(dut, "amo_allowed"):
            dut.amo_allowed.value = int(bool(amo_allowed))
        wait = self.stall.at(self.cycle)
        dut.avm_waitrequest.value = int(wait)
        response = self.pending is not None and self.pending[0] == self.cycle
        if response:
            dut.avm_readdata.value = self.pending[1]
            dut.avm_readdatavalid.value = 1
            self.pending = None
        else:
            dut.avm_readdatavalid.value = 0
        self._respond_same_edge = False
        await _settle()

        read = int(dut.avm_read.value)
        write = int(dut.avm_write.value)
        address = int(dut.avm_address.value)
        byteenable = int(dut.avm_byteenable.value)
        writedata = int(dut.avm_writedata.value)
        command = read or write
        irq_tuple = (
            int(dut.irq_software.value),
            int(dut.irq_timer.value),
            int(dut.irq_m_external.value) if hasattr(dut, "irq_m_external") else int(dut.irq_external.value),
        )

        assert not (read and write), "read and write asserted together"
        if command and wait and self.last_command is not None:
            # The same command was asserted last cycle under waitrequest:
            # Avalon requires it to be held stable until acceptance.
            assert self.last_command == (read, write, address, byteenable, writedata), (
                f"command changed during waitrequest at cycle {self.cycle}: "
                f"{self.last_command} vs {(read, write, address, byteenable, writedata)}"
            )
        self.last_command = (read, write, address, byteenable, writedata) if command else None
        self.history.append(
            (
                self.cycle,
                int(wait),
                read,
                write,
                address,
                byteenable,
                writedata,
                response,
                irq_tuple,
            )
        )
        if self.pending is not None:
            assert not command, (
                f"new command at cycle {self.cycle} while a read response is pending "
                f"(pending={self.pending})\n"
                f"history: {self.history[-12:]}"
            )
        if command and not wait:
            # Acceptance edge: waitrequest is low, the transfer completes.
            assert address % 8 == 0, f"bus address {address:#x} is not word aligned"
            assert 0 <= byteenable <= 0xFF
            self.commands += 1
            self.command_log.append(
                (self.cycle, "read" if read else "write", address, byteenable, writedata)
            )
            if self.first_command_address is None:
                self.first_command_address = address
            if read:
                assert self.pending is None
                if self.read_latency == 0:
                    # Same-cycle response: assert it inside this edge's
                    # settle window, after the command has been observed.
                    dut.avm_readdata.value = self.memory.read_word(address)
                    dut.avm_readdatavalid.value = 1
                    await _settle()
                    self._respond_same_edge = True
                else:
                    self.pending = (self.cycle + self.read_latency, self.memory.read_word(address))
            else:
                self.memory.write(address, byteenable, writedata)
                self.writes.append((self.cycle, address, byteenable, writedata))
                if (
                    (address & ~7) == (self.completion_address & ~7)
                    and byteenable != 0
                ):
                    self.completion_write = (self.cycle, address, byteenable, writedata)
                    self.completed = True

        dut.clk.value = 1
        await _settle()
        dut.clk.value = 0
        await _settle()
        if self._respond_same_edge:
            dut.avm_readdatavalid.value = 0
        self.cycle += 1
        return self.completed

    async def snapshot_result(self) -> CoreResult:
        registers = await self.read_registers()
        legacy = (
            _known_int(self.dut.halt),
            _known_int(self.dut.halt_reason),
            _known_int(self.dut.halt_pc),
        )
        return CoreResult(
            self.memory,
            registers,
            self.writes,
            self.commands,
            self.first_command_address,
            self.command_log,
            self.cycle,
            self.completion_write,
            legacy,
            self.history,
        )

    async def _diagnostics(self) -> str:
        registers = await self.read_registers()
        legacy = (
            _known_int(self.dut.halt),
            _known_int(self.dut.halt_reason),
            _known_int(self.dut.halt_pc),
        )
        return (
            f"cycle={self.cycle} commands={self.commands} "
            f"first_command={self.first_command_address} pending={self.pending} "
            f"last_command={self.last_command}\n"
            f"  writes(last 8)={self.writes[-8:]}\n"
            f"  history(last 16)={self.history[-16:]}\n"
            f"  legacy(halt,reason,pc)={legacy}\n"
            f"  registers={[f'x{i}={v:#x}' for i, v in enumerate(registers)]}"
        )

    async def run_until_completion(
        self,
        max_cycles: int = 20000,
        *,
        mtime_fn=None,
        amo_allowed_fn=None,
    ) -> CoreResult:
        for _ in range(max_cycles):
            mt = mtime_fn(self.cycle) if mtime_fn is not None else None
            if await self.step(mtime_value=mt, amo_allowed_fn=amo_allowed_fn):
                break
        else:
            diag = await self._diagnostics()
            raise AssertionError(
                f"core did not reach mailbox {self.completion_address:#x} within "
                f"{max_cycles} cycles\n  {diag}"
            )
        return await self.snapshot_result()


async def run_core(
    dut,
    words: list[int],
    *,
    stall: StallPattern | None = None,
    read_latency: int = 1,
    max_cycles: int = 20000,
    seed_memory: dict[int, int] | None = None,
    extra_words: dict[int, int] | None = None,
    program_bytes: bytes | None = None,
    extra_bytes: dict[int, bytes] | None = None,
    completion_address: int = DEFAULT_MAILBOX,
    irq_software: int = 0,
    irq_timer: int = 0,
    irq_external: int = 0,
    mtime_fn=None,
    amo_allowed_fn=None,
) -> CoreResult:
    """Reset the core, run a program until the mailbox write is accepted."""
    bench = CoreBench(
        dut,
        stall=stall,
        read_latency=read_latency,
        completion_address=completion_address,
    )
    await bench.reset()
    bench.set_irqs(
        software=irq_software, timer=irq_timer, external=irq_external
    )
    if program_bytes is not None:
        bench.load_bytes(program_bytes, base=0)
    else:
        bench.load_program(words)
    if seed_memory:
        bench.seed_memory(seed_memory)
    if extra_words:
        for address, word in extra_words.items():
            assert address % 2 == 0
            bench.load_program([word], base=address)
    if extra_bytes:
        for address, chunk in extra_bytes.items():
            bench.load_bytes(chunk, base=address)
    return await bench.run_until_completion(
        max_cycles=max_cycles,
        mtime_fn=mtime_fn,
        amo_allowed_fn=amo_allowed_fn,
    )
