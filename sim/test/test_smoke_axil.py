"""Smoke test: AXI4-Lite register block via cocotbext-axi + Verilator.

Exercises write/read of all four registers, read-only behavior, and the
side-effect register (COUNT increments on CTRL writes).
"""

import os
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

from cocotbext.axi import AxiLiteBus, AxiLiteMaster
from pybuild.config.project import load_project

# The runner sets INGRID_ROOT so test modules can find the checkout
# regardless of the simulator's cwd; fall back to this file's repo root
# (sim/test/<file>.py -> parents[2]) for any other driver.
_ROOT = Path(os.environ.get("INGRID_ROOT", Path(__file__).resolve().parents[2]))
REGISTERS = {r.name: r for r in load_project(_ROOT).maps.registers}
ID_VALUE = REGISTERS["ID"].reset_value


def words(resp) -> list[int]:
    """Unpack little-endian 32-bit words from a read response."""
    data = resp.data
    assert len(data) % 4 == 0
    return [int.from_bytes(data[i:i+4], "little") for i in range(0, len(data), 4)]


@cocotb.test()
async def test_axil_registers(dut):
    clk = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clk.start())

    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)

    axil = AxiLiteMaster(AxiLiteBus.from_prefix(dut, "s_axil"), dut.clk,
                         dut.rst_n, reset_active_level=False)

    # ID register: read-only signature
    val = words(await axil.read(REGISTERS["ID"].offset, 4))[0]
    assert val == ID_VALUE, f"ID mismatch: {val:#x} != {ID_VALUE:#x}"

    # SCRATCH: write/readback both values
    for v in (0xDEADBEEF, 0x00000001, 0x55AA55AA):
        await axil.write(REGISTERS["SCRATCH"].offset, (v).to_bytes(4, "little"))
        val = words(await axil.read(REGISTERS["SCRATCH"].offset, 4))[0]
        assert val == v, f"SCRATCH mismatch: {val:#x} != {v:#x}"

    # COUNT: read-only, must be 0 before any CTRL write
    val = words(await axil.read(REGISTERS["COUNT"].offset, 4))[0]
    assert val == 0, f"COUNT not zero initially: {val:#x}"

    # CTRL writes must increment COUNT
    for _ in range(3):
        await axil.write(REGISTERS["CTRL"].offset, (0x1).to_bytes(4, "little"))
    val = words(await axil.read(REGISTERS["COUNT"].offset, 4))[0]
    assert val == 3, f"COUNT should be 3 after 3 CTRL writes: {val:#x}"

    # Writes to read-only registers must not corrupt state
    await axil.write(REGISTERS["ID"].offset, (0xFFFFFFFF).to_bytes(4, "little"))
    await axil.write(REGISTERS["COUNT"].offset, (0xFFFFFFFF).to_bytes(4, "little"))
    val = words(await axil.read(REGISTERS["ID"].offset, 4))[0]
    assert val == ID_VALUE, "ID register was writable!"
    val = words(await axil.read(REGISTERS["COUNT"].offset, 4))[0]
    assert val == 3, "COUNT register was writable!"

    dut._log.info("AXI4-Lite register smoke test PASSED")
