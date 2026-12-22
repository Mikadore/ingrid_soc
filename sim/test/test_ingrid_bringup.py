"""Unit tests for the HPS-facing Ingrid bring-up register block.

The DUT is the real `ingrid_bringup` module on its 50 MHz clock.  The tests
verify the documented reset values, the sticky W1S CORE_RELEASE bit, and the
asynchronous status snapshot transfer (halt/reason/PC are captured coherently
only after the synchronized halt indication has settled).
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

REG_CONTROL = 0x00
REG_STATUS = 0x04
REG_HALT_REASON = 0x08
REG_HALT_PC_LO = 0x0C
REG_HALT_PC_HI = 0x10


class Bench:
    def __init__(self, dut):
        self.dut = dut
        cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
        self.drive_idle()
        dut.reset.value = 1

    def drive_idle(self):
        d = self.dut
        d.halt.value = 0
        d.halt_reason.value = 0
        d.halt_pc.value = 0
        d.core_released.value = 0
        d.s0_address.value = 0
        d.s0_read.value = 0
        d.s0_write.value = 0
        d.s0_writedata.value = 0
        d.s0_byteenable.value = 0xF

    async def reset(self, cycles=3):
        self.dut.reset.value = 1
        self.drive_idle()
        for _ in range(cycles):
            await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")
        self.dut.reset.value = 0
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")

    async def write(self, address, value, byteenable=0xF):
        d = self.dut
        d.s0_address.value = address
        d.s0_writedata.value = value
        d.s0_byteenable.value = byteenable
        d.s0_write.value = 1
        d.s0_read.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk)
        await Timer(1, unit="ns")
        d.s0_write.value = 0
        d.s0_address.value = 0

    async def read(self, address):
        d = self.dut
        d.s0_address.value = address
        d.s0_read.value = 1
        d.s0_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk)
        await Timer(1, unit="ns")
        value = int(d.s0_readdata.value)
        d.s0_read.value = 0
        d.s0_address.value = 0
        return value


@cocotb.test()
async def reset_values_and_avalon_reads(dut):
    bench = Bench(dut)
    await bench.reset()

    for address in (REG_CONTROL, REG_STATUS, REG_HALT_REASON, REG_HALT_PC_LO, REG_HALT_PC_HI):
        assert await bench.read(address) == 0, f"reset value at {address:#x}"
    for address in (0x14, 0x18, 0x1C):
        assert await bench.read(address) == 0, f"unmapped offset {address:#x}"
    assert int(dut.core_release.value) == 0


@cocotb.test()
async def control_is_sticky_write_one_to_set(dut):
    bench = Bench(dut)
    await bench.reset()

    # Writes with bit 0 clear, or without lane-0 byte enable, must do nothing.
    await bench.write(REG_CONTROL, 0x00000000)
    assert await bench.read(REG_CONTROL) == 0
    await bench.write(REG_CONTROL, 0x00000002)
    assert await bench.read(REG_CONTROL) == 0
    await bench.write(REG_CONTROL, 0x00000001, byteenable=0x2)
    assert await bench.read(REG_CONTROL) == 0

    # Writing bit 0 with lane 0 enabled sets the sticky release bit.
    await bench.write(REG_CONTROL, 0x00000001)
    assert await bench.read(REG_CONTROL) == 1
    assert int(dut.core_release.value) == 1

    # Writing 0 (or other bits/registers) cannot clear it.
    await bench.write(REG_CONTROL, 0x00000000)
    assert await bench.read(REG_CONTROL) == 1
    await bench.write(REG_STATUS, 0xFFFFFFFF)
    assert await bench.read(REG_CONTROL) == 1
    assert int(dut.core_release.value) == 1

    # Base reset clears the sticky release.
    await bench.reset()
    assert await bench.read(REG_CONTROL) == 0
    assert int(dut.core_release.value) == 0


@cocotb.test()
async def status_transfer_is_coherent_and_latched(dut):
    bench = Bench(dut)
    await bench.reset()

    # Status must remain zero while halt is low, regardless of payload bits.
    dut.halt_reason.value = 0b101
    dut.halt_pc.value = 0xDEADBEEFCAFEBABE
    for _ in range(4):
        await RisingEdge(dut.clk)
    assert await bench.read(REG_STATUS) == 0
    assert await bench.read(REG_HALT_REASON) == 0
    assert await bench.read(REG_HALT_PC_LO) == 0
    assert await bench.read(REG_HALT_PC_HI) == 0

    # Assert the source snapshot (as the wrapper would on a core halt edge).
    # The halt indication needs two synchronizer flops plus one extra cycle
    # before the payload is captured, so STATUS must not report halted on the
    # first destination cycle.
    dut.halt_reason.value = 0b011  # Ebreak
    dut.halt_pc.value = 0x0000000100000148
    dut.halt.value = 1
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")
    assert int(dut.halted_capture.value) == 0
    for _ in range(5):
        await RisingEdge(dut.clk)
    await Timer(1, unit="ns")

    assert await bench.read(REG_STATUS) & 1 == 1
    assert await bench.read(REG_HALT_REASON) == 3
    assert await bench.read(REG_HALT_PC_LO) == 0x00000148
    assert await bench.read(REG_HALT_PC_HI) == 0x00000001
    assert int(dut.halt_sync_d.value) == 1

    # Once captured, later source changes cannot tear the status snapshot.
    dut.halt_reason.value = 0b111
    dut.halt_pc.value = 0xFFFFFFFFFFFFFFFF
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert await bench.read(REG_STATUS) & 1 == 1
    assert await bench.read(REG_HALT_REASON) == 3
    assert await bench.read(REG_HALT_PC_LO) == 0x00000148
    assert await bench.read(REG_HALT_PC_HI) == 0x00000001

    # Base reset clears status, captured payload, and release control.
    await bench.reset()
    assert await bench.read(REG_STATUS) == 0
    assert await bench.read(REG_HALT_REASON) == 0
    assert await bench.read(REG_HALT_PC_LO) == 0
    assert await bench.read(REG_HALT_PC_HI) == 0


@cocotb.test()
async def core_released_status_is_synchronized(dut):
    bench = Bench(dut)
    await bench.reset()
    assert await bench.read(REG_STATUS) == 0

    dut.core_released.value = 1
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")
    assert not (await bench.read(REG_STATUS) & 2)
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert await bench.read(REG_STATUS) & 2 == 2

    dut.core_released.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert await bench.read(REG_STATUS) & 2 == 0
