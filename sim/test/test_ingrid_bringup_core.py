"""Integration simulation of the bring-up controls + Spade core wrapper.

Two independent clock generators model the 40 MHz core clock and the 50 MHz
HPS-facing register clock.  The core's Avalon memory port is driven by a
one-cycle-latency byte-enabled memory responder, and the bring-up registers are
accessed through their Avalon-MM slave.  The program loaded at address 0 is
the exact 88-byte RV64I bring-up program built for the DE10-Nano run.

Checked here (before hardware):
  - with base reset released but CORE_RELEASE still 0 (the FPGA-configuration
    default), the core issues no Avalon command even with code in memory;
  - writing CORE_RELEASE=1 crosses to the 40 MHz domain and the core starts
    fetching at address 0, then executes through the store/load checks;
  - the halt reason and PC reach the 50 MHz registers coherently (reason=3
    Ebreak, PC=0x48 success EBREAK), and the marker/result values are correct.
"""

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer


def _known_int(value):
    """int(LogicArray), or None for simulator X/Z values (early power-up)."""
    try:
        return int(value)
    except ValueError:
        return None

REG_CONTROL = 0x00
REG_STATUS = 0x04
REG_HALT_REASON = 0x08
REG_HALT_PC_LO = 0x0C
REG_HALT_PC_HI = 0x10

# Linked at 0, 32-bit RV64I instructions only; success EBREAK at 0x48.
FIRMWARE_WORDS = [
    0x01300093,  # 0x00 addi x1,x0,19
    0x01700113,  # 0x04 addi x2,x0,23
    0x002081B3,  # 0x08 add  x3,x1,x2
    0x40000213,  # 0x0c addi x4,x0,0x400
    0x00323023,  # 0x10 sd   x3,0(x4)
    0x00023283,  # 0x14 ld   x5,0(x4)
    0x02A00313,  # 0x18 addi x6,x0,42
    0x02629863,  # 0x1c bne  x5,x6,0x4c
    0x07F00393,  # 0x20 addi x7,x0,0x7f
    0x007200A3,  # 0x24 sb   x7,1(x4)
    0x00124403,  # 0x28 lbu  x8,1(x4)
    0x02741063,  # 0x2c bne  x8,x7,0x4c
    0x00023483,  # 0x30 ld   x9,0(x4)
    0x00008537,  # 0x34 lui  x10,0x8
    0xF2A50513,  # 0x38 addi x10,x10,-214
    0x00A49863,  # 0x3c bne  x9,x10,0x4c
    0x12300593,  # 0x40 addi x11,x0,0x123
    0x00B22423,  # 0x44 sw   x11,8(x4)
    0x00100073,  # 0x48 ebreak (success)
    0x45600613,  # 0x4c addi x12,x0,0x456
    0x00C22423,  # 0x50 sw   x12,8(x4)
    0x00100073,  # 0x54 ebreak (failure)
]
SUCCESS_EBREAK_PC = 0x48
RESULT_SENTINEL = 0x1122334455667788
MARKER_SENTINEL = 0xA5A5A5A5


async def clock_loop(signal, high_ns, low_ns=None, offset_ns=0):
    if low_ns is None:
        low_ns = high_ns
    signal.value = 0
    if offset_ns:
        await Timer(offset_ns, unit="ns")
    while True:
        await Timer(low_ns, unit="ns")
        signal.value = 1
        await Timer(high_ns, unit="ns")
        signal.value = 0


class ByteMemory:
    def __init__(self, size=0x1000):
        self.data = bytearray(size)

    def write_word(self, address, word):
        for lane in range(8):
            self.data[address + lane] = (word >> (8 * lane)) & 0xFF

    def read_word64(self, address):
        value = 0
        for lane in range(8):
            value |= self.data[address + lane] << (8 * lane)
        return value

    def write_bytes(self, address, byteenable, writedata):
        for lane in range(8):
            if byteenable & (1 << lane):
                self.data[address + lane] = (writedata >> (8 * lane)) & 0xFF

    def read_word32(self, address):
        return int.from_bytes(self.data[address:address + 4], "little")


class MemoryResponder:
    """One-cycle-latency Avalon-MM memory model (the core board RAM contract)."""

    def __init__(self, dut):
        self.dut = dut
        self.mem = ByteMemory()
        for index, word in enumerate(FIRMWARE_WORDS):
            self.mem.write_word(4 * index, word)
        self.mem.write_word(0x400, RESULT_SENTINEL)
        self.mem.write_word(0x408, MARKER_SENTINEL)
        self.commands = []
        self.writes = []
        self.pending_read = None
        self.task = cocotb.start_soon(self.run())

    async def run(self):
        d = self.dut
        d.avm_waitrequest.value = 0
        d.avm_readdata.value = 0
        d.avm_readdatavalid.value = 0
        while True:
            await FallingEdge(d.clk40)
            # The previous response (if any) was sampled at the last rising
            # edge; schedule the next one for the following rising edge.
            d.avm_readdatavalid.value = 0
            if self.pending_read is not None:
                d.avm_readdata.value = self.pending_read
                d.avm_readdatavalid.value = 1
                self.pending_read = None

            read = _known_int(d.avm_read.value)
            write = _known_int(d.avm_write.value)
            if read is None or write is None:
                continue
            assert not (read and write), "core asserted read and write together"
            if read or write:
                address = _known_int(d.avm_address.value)
                byteenable = _known_int(d.avm_byteenable.value)
                writedata = _known_int(d.avm_writedata.value)
                assert address is not None and byteenable is not None and writedata is not None
                self.commands.append((address, read, write, byteenable, writedata))
                base = address & ~0x7
                assert address % 8 == 0, f"core issued unaligned word address {address:#x}"
                if read:
                    assert self.pending_read is None, "core issued a command with a read pending"
                    self.pending_read = self.mem.read_word64(base)
                else:
                    self.mem.write_bytes(base, byteenable, writedata)
                    self.writes.append((base, byteenable, writedata))


class BringupBus:
    def __init__(self, dut):
        self.dut = dut
        self.drive_idle()

    def drive_idle(self):
        d = self.dut
        d.s0_address.value = 0
        d.s0_read.value = 0
        d.s0_write.value = 0
        d.s0_writedata.value = 0
        d.s0_byteenable.value = 0xF

    async def write(self, address, value, byteenable=0xF):
        d = self.dut
        d.s0_address.value = address
        d.s0_writedata.value = value
        d.s0_byteenable.value = byteenable
        d.s0_write.value = 1
        d.s0_read.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk50)
        await Timer(1, unit="ns")
        d.s0_write.value = 0
        d.s0_address.value = 0

    async def read(self, address):
        d = self.dut
        d.s0_address.value = address
        d.s0_read.value = 1
        d.s0_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk50)
        await Timer(1, unit="ns")
        value = int(d.s0_readdata.value)
        d.s0_read.value = 0
        d.s0_address.value = 0
        return value


class IntegrationBench:
    def __init__(self, dut, clk40_offset_ns=0):
        self.dut = dut
        self.clk40_offset_ns = clk40_offset_ns
        dut.clk50.value = 0
        dut.clk40.value = 0
        dut.base_reset.value = 1
        dut.s0_address.value = 0
        dut.s0_read.value = 0
        dut.s0_write.value = 0
        dut.s0_writedata.value = 0
        dut.s0_byteenable.value = 0xF
        dut.avm_waitrequest.value = 0
        dut.avm_readdata.value = 0
        dut.avm_readdatavalid.value = 0
        cocotb.start_soon(clock_loop(dut.clk50, 10, 10))
        # 25 ns average period (12 ns high / 13 ns low) = 40 MHz, integer ns
        # steps keep the same per-cycle content usable under Questa's 1 ns
        # precision as well as Verilator.
        cocotb.start_soon(clock_loop(dut.clk40, 12, 13, clk40_offset_ns))
        self.memory = MemoryResponder(dut)
        self.bus = BringupBus(dut)

    async def reset(self, cycles=4):
        d = self.dut
        d.base_reset.value = 1
        for _ in range(cycles):
            await RisingEdge(d.clk50)
        await Timer(1, unit="ns")
        d.base_reset.value = 0
        for _ in range(4):
            await RisingEdge(d.clk50)
        await Timer(1, unit="ns")

    async def poll_status(self, mask, expected, max_clk50_cycles=4000):
        for _ in range(max_clk50_cycles):
            status = await self.bus.read(REG_STATUS)
            if (status & mask) == expected:
                return status
        raise AssertionError(
            f"bounded poll timed out waiting for STATUS & {mask:#x} == {expected:#x}"
        )


@cocotb.test()
async def held_reset_default_issues_no_commands(dut):
    bench = IntegrationBench(dut)
    await bench.reset()

    # The default after configuration: release bit is 0, core is held reset.
    assert await bench.bus.read(REG_CONTROL) == 0
    assert await bench.bus.read(REG_STATUS) == 0
    assert await bench.bus.read(REG_HALT_REASON) == 0
    assert await bench.bus.read(REG_HALT_PC_LO) == 0
    assert await bench.bus.read(REG_HALT_PC_HI) == 0
    assert int(dut.core_release.value) == 0
    assert int(dut.status_core_released.value) == 0
    assert int(dut.status_halt.value) == 0

    # Even with executable code at address 0, a held-reset core must stay off
    # the Avalon bus for many cycles of both clocks.
    for _ in range(20):
        await RisingEdge(dut.clk40)
        await Timer(1, unit="ns")
    assert bench.memory.commands == [], (
        f"core issued commands while held in reset: {bench.memory.commands}"
    )
    assert bench.memory.mem.read_word32(0x408) == MARKER_SENTINEL


async def run_program_and_check(dut, clk40_offset_ns=0):
    bench = IntegrationBench(dut, clk40_offset_ns=clk40_offset_ns)
    await bench.reset()

    # Release the core through the HPS-facing register interface.
    await bench.bus.write(REG_CONTROL, 1)
    status = await bench.poll_status(0x2, 0x2)
    assert status == 0x2, f"expected CORE_RELEASED only, got {status:#x}"

    # Wait for halt through the synchronized 50 MHz status.
    status = await bench.poll_status(0x1, 0x1)
    assert status == 0x3, f"expected halted + released, got {status:#x}"
    reason = await bench.bus.read(REG_HALT_REASON)
    pc_lo = await bench.bus.read(REG_HALT_PC_LO)
    pc_hi = await bench.bus.read(REG_HALT_PC_HI)
    assert reason == 3, f"halt reason {reason} != Ebreak (3)"
    assert pc_lo == SUCCESS_EBREAK_PC, f"halt PC low {pc_lo:#x} != {SUCCESS_EBREAK_PC:#x}"
    assert pc_hi == 0, f"halt PC high {pc_hi:#x} != 0"
    # Re-read to confirm the captured snapshot is stable.
    assert await bench.bus.read(REG_HALT_REASON) == reason
    assert await bench.bus.read(REG_HALT_PC_LO) == pc_lo
    assert await bench.bus.read(REG_HALT_PC_HI) == pc_hi

    # Check the memory result and marker produced by the core.
    assert bench.memory.mem.read_word64(0x400) == 0x0000000000007F2A
    assert bench.memory.mem.read_word32(0x408) == 0x00000123
    assert bench.memory.commands, "core did not issue any commands"
    assert bench.memory.commands[0][0] == 0, (
        f"first core fetch was {bench.memory.commands[0][0]:#x}, expected 0"
    )
    # Record the expected write sequence (addresses include byte-lane selection
    # in the core adapter; the memory word base is 0x400 for all of these).
    written_bases = {base for base, _, _ in bench.memory.writes}
    assert 0x400 in written_bases and 0x408 in written_bases


@cocotb.test()
async def release_run_and_status_cdc_aligned_phase(dut):
    await run_program_and_check(dut, clk40_offset_ns=0)


@cocotb.test()
async def release_run_and_status_cdc_offset_phase(dut):
    await run_program_and_check(dut, clk40_offset_ns=3)
