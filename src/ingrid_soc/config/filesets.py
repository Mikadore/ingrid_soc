"""Ordered RTL filesets (repo-relative, order matters: packages first)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class FileSet:
    name: str
    description: str
    files: tuple[PurePosixPath, ...]  # repo-relative, ordered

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
    (_P("rtl/smoke_axil_periph.sv"),),
)
SMOKE_AXI_MEM = FileSet(
    "smoke_axi_mem",
    "AXI4 slave RAM DUT (W-backpressure, variable R latency)",
    (_P("rtl/smoke_axi_mem.sv"),),
)

#: Quartus smoke design (quartus/scripts/create_project.tcl).
DE10_NANO_BLINKY = FileSet(
    "de10_nano_blinky",
    "board-facing top + counter for the DE10-Nano fabric (Quartus smoke design)",
    (_P("rtl/smoke_blinky.sv"), _P("rtl/de10_nano_blinky.sv")),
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
        "ingrid_dpram.sv",
        "ingrid_memory.sv",
        "ingrid_core.sv",
    )
)
INGRID_CORE = FileSet(
    "ingrid_core",
    "assembled RV32I core -- lint order: package before use",
    _INGRID,
)
INGRID_MEMORY = FileSet(
    "ingrid_memory",
    "core memory subsystem (pkg + dpram + wrapper)",
    (_P("rtl/ingrid/ingrid_pkg.sv"), _P("rtl/ingrid/ingrid_dpram.sv"), _P("rtl/ingrid/ingrid_memory.sv")),
)

ALL_FILESETS: tuple[FileSet, ...] = (
    SMOKE_BLINKY,
    SMOKE_AXIL_PERIPH,
    SMOKE_AXI_MEM,
    DE10_NANO_BLINKY,
    INGRID_CORE,
    INGRID_MEMORY,
)

FILESETS: dict[str, FileSet] = {fs.name: fs for fs in ALL_FILESETS}


def fileset(name: str) -> FileSet:
    try:
        return FILESETS[name]
    except KeyError:
        known = ", ".join(sorted(FILESETS))
        raise KeyError(f"unknown fileset '{name}' (known: {known})") from None
