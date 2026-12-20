"""Ordered RTL filesets (repo-relative, order matters: packages first)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class FileSet:
    name: str
    description: str
    files: tuple[PurePosixPath, ...]  # repo-relative, ordered
    bender_target: str | None = None

    def as_paths(self) -> tuple[str, ...]:
        return tuple(str(p) for p in self.files)


_P = PurePosixPath

#: cocotb smoke-test DUTs -- minimal per-test filesets (sim/run_tests.py).
SMOKE_BLINKY = FileSet(
    "smoke_blinky",
    "counter/LED smoke DUT (Verilator+cocotb)",
    (_P("rtl/smoke_blinky.sv"),),
)
SMOKE_AXIL_PERIPH = FileSet(
    "smoke_axil_periph",
    "AXI4-Lite register block DUT (ID/SCRATCH/COUNT/CTRL)",
    (_P("build/generated/smoke_axil_regs_pkg.sv"), _P("rtl/smoke_axil_periph.sv")),
)
SMOKE_AXI_MEM = FileSet(
    "smoke_axi_mem",
    "AXI4 slave RAM DUT (W-backpressure, variable R latency)",
    (_P("rtl/smoke_axi_mem.sv"),),
)
AVALON_MM_FIXTURE = FileSet(
    "avalon_mm_fixture",
    "handwritten portable Avalon-MM test fixture (not generated vendor IP)",
    (_P("rtl/avalon_mm_fixture.sv"),),
)

#: Quartus smoke design (quartus/scripts/create_project.tcl).
DE10_NANO_BLINKY = FileSet(
    "de10_nano_blinky",
    "board-facing top + counter for the DE10-Nano fabric (Quartus smoke design)",
    (_P("rtl/smoke_blinky.sv"), _P("rtl/de10_nano_blinky.sv")),
)

#: Portable byte-enabled true dual-port RAM (focused cocotb DUT).
INGRID_DPRAM = FileSet(
    "ingrid_dpram",
    "true dual-port byte-enabled RAM, portable inferred (docs/11-dpram.md)",
    (_P("src/rtl/ingrid/ingrid_dpram.sv"),),
    "ingrid_dpram",
)

#: Generated Spade core-shell HDL, built by Swim before Bender emits its flist.
INGRID_SPADE_CORE = FileSet(
    "ingrid_spade_core",
    "generated inactive Spade core shell for the v0 slot contract",
    (_P("src/spade/build/spade.sv"),),
    "ingrid_spade_core",
)

#: Assembled RV32I core (rtl/ingrid/README.md): pkg must come first.
_INGRID = tuple(
    _P(f"rtl/ingrid/{name}")
    for name in (
        "ingrid_pkg.sv",
        "ingrid_alu.sv",
        "ingrid_regfile.sv",
        "ingrid_fetch.sv",
        "ingrid_branch.sv",
        "ingrid_decode.sv",
    )
) + (
    _P("src/rtl/ingrid/ingrid_dpram.sv"),
    _P("rtl/ingrid/ingrid_memory.sv"),
    _P("rtl/ingrid/ingrid_core.sv"),
)
INGRID_CORE = FileSet(
    "ingrid_core",
    "RV64I core -- lint order: package before use",
    _INGRID,
    "rv64_core",
)
INGRID_MEMORY = FileSet(
    "ingrid_memory",
    "XLEN-wide portable RAM subsystem (pkg + dpram + wrapper)",
    (_P("rtl/ingrid/ingrid_pkg.sv"), _P("src/rtl/ingrid/ingrid_dpram.sv"), _P("rtl/ingrid/ingrid_memory.sv")),
    "rv64_memory",
)
INGRID_CORE_SLOT = FileSet(
    "ingrid_core_slot",
    "core-slot v0 RAM-backed reference endpoint (dpram before endpoint)",
    (_P("src/rtl/ingrid/ingrid_dpram.sv"), _P("rtl/ingrid/ingrid_core_slot.sv")),
    "ingrid_core_slot",
)
INGRID_ALU = FileSet(
    "ingrid_alu",
    "RV64I ALU unit verification",
    (_P("rtl/ingrid/ingrid_pkg.sv"), _P("rtl/ingrid/ingrid_alu.sv")),
    "rv64_alu",
)
INGRID_DECODE = FileSet(
    "ingrid_decode",
    "RV64I decoder unit verification",
    (_P("rtl/ingrid/ingrid_pkg.sv"), _P("rtl/ingrid/ingrid_decode.sv")),
    "rv64_decode",
)

ALL_FILESETS: tuple[FileSet, ...] = (
    SMOKE_BLINKY,
    SMOKE_AXIL_PERIPH,
    SMOKE_AXI_MEM,
    AVALON_MM_FIXTURE,
    DE10_NANO_BLINKY,
    INGRID_DPRAM,
    INGRID_SPADE_CORE,
    INGRID_CORE,
    INGRID_MEMORY,
    INGRID_CORE_SLOT,
    INGRID_ALU,
    INGRID_DECODE,
)

FILESETS: dict[str, FileSet] = {fs.name: fs for fs in ALL_FILESETS}


def fileset(name: str) -> FileSet:
    try:
        return FILESETS[name]
    except KeyError:
        known = ", ".join(sorted(FILESETS))
        raise KeyError(f"unknown fileset '{name}' (known: {known})") from None
