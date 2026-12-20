#!/usr/bin/env python3
"""Avalon-MM verification spike: Altera on-chip RAM behind an Avalon-MM bridge.

Runs a cocotb testbench (test_avmm_ocm.py) against the real Platform Designer-
generated `avmm_bridge_ocm` system (altera_avalon_mm_bridge + generated
mm_interconnect + altera_avalon_onchip_memory2/altsyncram) under Questa.

This is intentionally isolated from the production ingrid_soc config/graph.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from cocotb_tools.runner import get_runner


ROOT = Path(__file__).resolve().parents[3]
GEN = ROOT / "build" / "avalon_mm" / "gen" / "avmm_bridge_ocm"
SIM = GEN / "simulation"
SUB = SIM / "submodules"

# Sources in dependency-safe order (modelsim.ini already maps altera_mf_ver etc.)
SOURCES = [
    SUB / "altera_avalon_mm_bridge.v",
    SUB / "altera_merlin_master_translator.sv",
    SUB / "altera_merlin_slave_translator.sv",
    SUB / "altera_reset_controller.v",
    SUB / "altera_reset_synchronizer.v",
    SUB / "avmm_bridge_ocm_mm_interconnect_0.v",
    SUB / "avmm_bridge_ocm_ocm.v",
    SIM / "avmm_bridge_ocm.v",
]

QUESTA_ENV_HINT = (
    "Set QUARTUS_ROOTDIR/QUESTA_HOME (or source toolchain/env-quartus.sh) and "
    "SALT_LICENSE_SERVER to the node-locked license (.dat). Questa 2025.x "
    "ignores LM_LICENSE_FILE."
)


def ensure_questa() -> Path:
    qh = os.environ.get("QUESTA_HOME")
    if qh:
        vsim = Path(qh) / "bin" / "vsim"
        if vsim.is_file():
            return vsim.parent
    # repo default
    default = Path.home() / "altera_lite" / "25.1std" / "questa_fse" / "bin"
    if (default / "vsim").is_file():
        return default
    raise SystemExit("BLOCKED: Questa (vsim) not found. " + QUESTA_ENV_HINT)


def ensure_license() -> None:
    if os.environ.get("SALT_LICENSE_SERVER"):
        return
    default = Path.home() / ".license" / "LR-221231_License.dat"
    if default.is_file():
        os.environ["SALT_LICENSE_SERVER"] = str(default)
        return
    raise SystemExit("BLOCKED: SALT_LICENSE_SERVER not set. " + QUESTA_ENV_HINT)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gui", action="store_true")
    ap.add_argument("--waves", action="store_true")
    args = ap.parse_args(argv)

    if not SIM.is_dir():
        raise SystemExit(
            f"Generated system missing at {SIM}. Generate it from the checked-in "
            "declaration with the qsys-script/qsys-generate steps documented in "
            "experiments/avalon_mm/README.md first."
        )
    for src in SOURCES:
        if not src.is_file():
            raise SystemExit(f"missing generated source: {src}")

    bin_dir = ensure_questa()
    ensure_license()
    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")

    build_dir = ROOT / "build" / "avalon_mm" / "avmm_bridge_ocm"
    shutil.rmtree(build_dir, ignore_errors=True)
    build_dir.mkdir(parents=True, exist_ok=True)

    # The on-chip memory $readmemh's INIT_FILE ("avmm_bridge_ocm_ocm.hex") from the
    # simulation working directory. Copy the generated hex next to the sim.
    hex_src = SUB / "avmm_bridge_ocm_ocm.hex"
    shutil.copy2(hex_src, build_dir / hex_src.name)

    runner = get_runner("questa")
    runner.build(
        verilog_sources=[str(p) for p in SOURCES if p.suffix in {".v", ".sv"}],
        hdl_toplevel="avmm_bridge_ocm",
        build_dir=str(build_dir),
        always=True,
        build_args=["-sv"],  # merlin translators are .sv
        waves=args.waves,
    )

    # Precompiled Intel/Altera simulation libraries (altsyncram lives in altera_mf_ver).
    # Use the Starter-edition precompiled libs shipped with Questa, not Quartus sim_lib
    # sources, so we avoid recompiling encrypted/device models.
    questa_home = bin_dir.parent
    modelsim_ini = questa_home / "modelsim.ini"

    test_args = [
        "-voptargs=+acc",
        "-L", "altera_mf_ver",
        "-L", "altera_lnsim_ver",
    ]

    # Make sure vsim sees the install modelsim.ini mappings (vmap copies it, but
    # being explicit is robust when the runner cd's into build_dir).
    extra_env = {
        "PYTHONPATH": str(ROOT / "experiments" / "avalon_mm" / "sim"),
        "MODELSIM": str(modelsim_ini),
    }

    runner.test(
        hdl_toplevel="avmm_bridge_ocm",
        test_module="test_avmm_ocm",
        build_dir=str(build_dir),
        test_dir=str(build_dir),
        results_xml=str(build_dir / "results.xml"),
        test_args=test_args,
        extra_env=extra_env,
        waves=args.waves,
        gui=args.gui,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
