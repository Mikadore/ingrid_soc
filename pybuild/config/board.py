"""Board and SoC/HPS configuration schema (typed facts only).

pybuild defines the record shapes; the project's board values are declared
in the root ``build.py``.  Anything not yet settled is represented as an
explicit unresolved value in :mod:`pybuild.config.decisions` -- never as an
invented number.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HpsConfig:
    """Confirmed HPS facts schema (planned interfaces are skeleton names).

    The bridge/interface names below are the ones the QSys skeleton Tcl
    intends to export; they are *planned names from the skeleton*, not a
    settled platform revision.  Address map, IRQ assignment, pin
    assignments and HPS IP parameterization are explicitly undecided
    (decision ``qsys-hps-revision-1`` in docs/06).
    """

    cpu: str
    ddr: str
    # Planned FPGA-facing interfaces listed in the Platform Designer Tcl.
    planned_interfaces: tuple[str, ...]


@dataclass(frozen=True)
class BoardConfig:
    """Board record schema (Terasic DE10-Nano values live in build.py)."""

    name: str
    fpga_family: str
    fpga_device: str
    input_clock_mhz: float
    hps: HpsConfig
