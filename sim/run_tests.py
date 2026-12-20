#!/usr/bin/env python3
"""Test runner for the unit / single-DUT cocotb benches (preserved CLI).

Usage:
    uv run sim/run_tests.py                       # all tests, verilator (default)
    uv run sim/run_tests.py --sim questa          # run under Questa-Altera Starter
    uv run sim/run_tests.py smoke_axil            # filter by name substring
    uv run sim/run_tests.py --sim questa smoke_axil

The implementation lives in the pybuild package (pybuild.sim.runner) --
the same code the generated Ninja test edges invoke.  For Questa: source
toolchain/env-quartus.sh first (PATH + SALT_LICENSE_SERVER).  The
recommended entry point is:
    uv run ingrid test [smoke|spade|sw|lint|hps|all] [--sim verilator|questa]
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Ensure the repo root is importable inside the simulator subprocesses.
sys.path.insert(0, str(ROOT))

from pybuild.sim.runner import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
