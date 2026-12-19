#!/usr/bin/env python3
"""Test runner for ingrid_soc_reborn.

Usage:
    ./sim/run_tests.py                       # all tests, verilator (default)
    ./sim/run_tests.py --sim questa          # run under Questa-Altera Starter
    ./sim/run_tests.py smoke_axil            # filter by name substring
    ./sim/run_tests.py --sim questa smoke_axil

Intended to be executed with the project venv:
    uv run --project env sim/run_tests.py

For Questa: source toolchain/env-quartus.sh first (PATH + SALT_LICENSE_SERVER).
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Ensure the repo root is importable inside the simulator subprocesses.
sys.path.insert(0, str(ROOT))

from cocotb_tools.runner import get_runner


DUT_FOR_TEST = {
    "test_smoke_blinky": "smoke_blinky",
    "test_smoke_axil": "smoke_axil_periph",
    "test_smoke_axi_mem": "smoke_axi_mem",
}


def sources_for(test_name: str) -> list[Path]:
    """Minimal filesets: keep smoke tests independent of each other."""
    rtl = ROOT / "rtl"
    dut = DUT_FOR_TEST[test_name]
    return [rtl / f"{dut}.sv"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", default="verilator", choices=["verilator", "questa"])
    ap.add_argument("filter", nargs="?", default=None,
                    help="substring filter on test names")
    args = ap.parse_args()
    sim = args.sim

    tests = sorted(
        p.stem for p in (ROOT / "sim").glob("test_*.py")
        if not p.stem.endswith("_noqa")
    )
    if args.filter:
        tests = [t for t in tests if args.filter in t]
    if not tests:
        print("no tests matched", file=sys.stderr)
        return 2

    runner = get_runner(sim)
    if sim == "verilator":
        build_args = ["-Wno-fatal", "--timing"]
        test_args = []
    else:  # questa
        build_args = []
        test_args = ["-voptargs=+acc"]  # keep visibility for cocotb VPI access

    for test in tests:
        dut = DUT_FOR_TEST[test]
        # Wipe the build dir: simulator-generated files bake absolute paths,
        # so stale dirs break when the tree is used from a different root
        # (e.g. native vs container mount). Builds are cheap.
        shutil.rmtree(str(ROOT / "sim_build" / dut), ignore_errors=True)
        runner.build(
            sources=sources_for(test),
            hdl_toplevel=dut,
            build_dir=str(ROOT / "sim_build" / dut),
            build_args=build_args,
            always=True,
        )
        runner.test(
            hdl_toplevel=dut,
            test_module=f"sim.{test}",
            build_dir=str(ROOT / "sim_build" / dut),
            results_xml=str(ROOT / "sim_build" / dut / "results.xml"),
            test_args=test_args,
            extra_env={"PYTHONPATH": str(ROOT)},
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
