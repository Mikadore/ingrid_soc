"""Board and SoC/HPS configuration (typed facts only).

Every value here is supported by repository files or documentation
(quartus scripts, platform/hps_minimal.tcl, docs/04, docs/05).  Anything
not yet settled is represented as an explicit unresolved value in
:mod:`ingrid_soc.config.decisions` -- never as an invented number.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class HpsConfig:
    """Confirmed HPS facts (docs/04, docs/05, platform/hps_minimal.tcl).

    The bridge/interface names below are the ones the QSys skeleton Tcl
    intends to export; they are *planned names from the skeleton*, not a
    settled platform revision.  Address map, IRQ assignment, pin
    assignments and HPS IP parameterization are explicitly undecided
    (decision ``qsys-hps-revision-1`` in docs/06).
    """

    cpu: str = "dual-core ARM Cortex-A9"
    ddr: str = "on-package HPS DDR (Cyclone V SoC)"
    # Planned FPGA-facing interfaces listed in platform/hps_minimal.tcl.
    planned_interfaces: tuple[str, ...] = (
        "h2f_lw_axi_master",
        "h2f_axi_master",
        "f2h_axi_slave",
        "f2sdram",
        "h2f_user0_clk",
        "h2f_rst_n",
        "f2h_irq0",
    )


@dataclass(frozen=True)
class BoardConfig:
    """Terasic DE10-Nano (Cyclone V SoC) -- values from repo sources."""

    name: str = "DE10-Nano"
    fpga_family: str = "Cyclone V"
    fpga_device: str = "5CSEBA6U23I7"
    input_clock_mhz: float = 50.0  # quartus/de10_nano.sdc + platform/hps_minimal.tcl
    hps: HpsConfig = field(default_factory=HpsConfig)
