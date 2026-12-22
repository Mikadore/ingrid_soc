"""Shared harness for the Spade RV64 core benches.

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

The core's architectural state is observed through its debug read port
(``dbg_addr``/``dbg_value``), which works in every state, and through the
``halt``/``halt_reason``/``halt_pc`` status outputs (see the completion
contract in ``src/main.spade``).
"""

from __future__ import annotations

import cocotb
from cocotb.triggers import Timer

# Variant indices of `HaltReason` in src/common.spade (declaration order).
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


def jal(offset: int, rd: int) -> int:
    return j_type(offset, rd)


def jalr(imm12: int, rs1: int, rd: int) -> int:
    return i_type(imm12, rs1, 0, rd, 0x67)


def ebreak() -> int:
    return 0x00100073


def ecall() -> int:
    return 0x00000073


def fence() -> int:
    return i_type(0, 0, 0, 0, 0x0F)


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
    """Final state of one program run."""

    def __init__(
        self,
        memory: SparseMemory,
        registers: list[int],
        halt_reason: int,
        halt_pc: int,
        writes: list[tuple[int, int, int, int]],
        commands: int,
        first_command_address: int | None,
    ) -> None:
        self.memory = memory
        self.registers = registers
        self.halt_reason = halt_reason
        self.halt_pc = halt_pc
        #: (cycle, address, byteenable, writedata) of every accepted write
        self.writes = writes
        self.commands = commands
        self.first_command_address = first_command_address

    def reg(self, index: int) -> int:
        return self.registers[index]

    def reason_name(self) -> str:
        return HALT_REASON_NAMES.get(self.halt_reason, str(self.halt_reason))

    def assert_halted_ok(self, note: str = "") -> None:
        """Clean stop convention: tests end with EBREAK (or ECALL), which is
        a deliberate stop, not a fault."""
        if self.halt_reason not in (HALT_NONE, HALT_EBREAK, HALT_ECALL):
            raise AssertionError(
                f"{note}unexpected halt: {self.reason_name()} at pc={self.halt_pc:#x}"
            )


async def _settle() -> None:
    await Timer(1, unit="ns")


class CoreBench:
    """Cycle driver for one cocotb test.

    Drive ``reset()``, ``load_program()`` and either ``step()`` manually or
    ``run_until_halt()`` for whole programs.
    """

    def __init__(self, dut, *, stall: StallPattern | None = None, read_latency: int = 1):
        self.dut = dut
        self.memory = SparseMemory()
        self.stall = stall or StallPattern(period=1000, stall=0)
        self.read_latency = read_latency
        self.cycle = 0
        self.pending: tuple[int, int] | None = None  # (cycle, word)
        self.writes: list[tuple[int, int, int, int]] = []
        self.commands = 0
        self.first_command_address: int | None = None
        self.last_command: tuple[int, int, int, int, int] | None = None
        self.history: list[tuple] = []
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
        d.irq_external.value = 0
        d.dbg_addr.value = 0

    async def reset(self, edges: int = 2) -> None:
        """Hold the core in reset; also drops any pending read response
        (the documented reset contract: the slave discards old responses)."""
        self.pending = None
        self.cycle = 0
        self.commands = 0
        self.writes = []
        self.first_command_address = None
        self.last_command = None
        self.drive_defaults(rst=1)
        for _ in range(edges):
            await _settle()
            self.dut.clk.value = 1
            await _settle()
            self.dut.clk.value = 0
        self.dut.rst.value = 0
        await _settle()

    def load_program(self, words: list[int], *, base: int = 0) -> None:
        assert base % 4 == 0
        for index, word in enumerate(words):
            for lane in range(4):
                self.memory.bytes[base + 4 * index + lane] = (word >> (8 * lane)) & 0xFF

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

    async def step(self) -> bool:
        """One clock cycle. Returns True when the core is halted."""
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
        self._respond_same_edge = False
        await _settle()

        read = int(dut.avm_read.value)
        write = int(dut.avm_write.value)
        address = int(dut.avm_address.value)
        byteenable = int(dut.avm_byteenable.value)
        writedata = int(dut.avm_writedata.value)
        command = read or write

        assert not (read and write), "read and write asserted together"
        if command and wait and self.last_command is not None:
            # The same command was asserted last cycle under waitrequest:
            # Avalon requires it to be held stable until acceptance.
            assert self.last_command == (read, write, address, byteenable, writedata), (
                f"command changed during waitrequest at cycle {self.cycle}: "
                f"{self.last_command} vs {(read, write, address, byteenable, writedata)}"
            )
        self.last_command = (read, write, address, byteenable, writedata) if command else None
        self.history.append((self.cycle, int(wait), read, write, address, byteenable))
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

        dut.clk.value = 1
        await _settle()
        dut.clk.value = 0
        await _settle()
        if self._respond_same_edge:
            dut.avm_readdatavalid.value = 0
        self.cycle += 1
        return bool(int(dut.halt.value))

    async def run_until_halt(self, max_cycles: int = 20000, expect_halt: bool = True) -> CoreResult:
        halted = False
        for _ in range(max_cycles):
            halted = await self.step()
            if halted:
                break
        else:
            raise AssertionError(
                f"core did not halt within {max_cycles} cycles "
                f"(commands={self.commands}, pending={self.pending is not None})"
            )
        if not expect_halt:
            raise AssertionError("core halted while a running check expected progress")
        return CoreResult(
            self.memory,
            await self.read_registers(),
            int(self.dut.halt_reason.value),
            int(self.dut.halt_pc.value),
            self.writes,
            self.commands,
            self.first_command_address,
        )


async def run_core(
    dut,
    words: list[int],
    *,
    stall: StallPattern | None = None,
    read_latency: int = 1,
    max_cycles: int = 20000,
    seed_memory: dict[int, int] | None = None,
    extra_words: dict[int, int] | None = None,
) -> CoreResult:
    """Reset the core, run a program until it halts, return the final state.

    ``words`` are instruction words fetched from address 0.  ``extra_words``
    can pre-load instruction words at other addresses (tests that jump far
    away).  ``seed_memory`` pre-fills data bytes.
    """
    bench = CoreBench(dut, stall=stall, read_latency=read_latency)
    await bench.reset()
    bench.load_program(words)
    if seed_memory:
        bench.seed_memory(seed_memory)
    if extra_words:
        for address, word in extra_words.items():
            assert address % 4 == 0
            bench.load_program([word], base=address)
    return await bench.run_until_halt(max_cycles=max_cycles)
