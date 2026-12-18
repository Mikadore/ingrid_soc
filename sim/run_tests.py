#!/usr/bin/env python3
"""Test runner for ingrid_soc_reborn.

Usage:
    ./sim/run_tests.py                 # run all tests under sim/ with verilator
    ./sim/run_tests.py smoke_axil      # filter by name substring

Intended to be executed with the project venv:
    uv run --project env sim/run_tests.py
"""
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
    files = [rtl / f"{dut}.sv"]
    return files


def main() -> int:
    sim = "verilator"
    tests = sorted(
        p.stem for p in (ROOT / "sim").glob("test_*.py")
        if not p.stem.endswith("_noqa")
    )
    filt = sys.argv[1] if len(sys.argv) > 1 else None
    if filt:
        tests = [t for t in tests if filt in t]
    if not tests:
        print("no tests matched", file=sys.stderr)
        return 2

    runner = get_runner(sim)
    build_args = ["-Wno-fatal", "--timing"]
    test_args = []

    for test in tests:
        dut = DUT_FOR_TEST[test]
        # Wipe the build dir: Verilator's generated Makefiles bake absolute
        # paths, so stale dirs break when the tree is used from a different
        # root (e.g. native vs container mount). Builds are cheap.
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
