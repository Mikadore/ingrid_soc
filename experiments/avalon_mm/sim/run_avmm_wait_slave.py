#!/usr/bin/env python3
"""Run the complementary hand-written Avalon-MM wait-state slave test under Questa.

This is NOT the real Altera IP test (see run_avmm_ocm.py). It exists only to
exercise waitrequest/readdatavalid/variable-latency paths in cocotbext-avalon.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from cocotb_tools.runner import get_runner

ROOT = Path(__file__).resolve().parents[3]
RTL = ROOT / "experiments" / "avalon_mm" / "rtl" / "avmm_wait_slave.sv"


def main() -> int:
    qh = os.environ.get("QUESTA_HOME") or str(Path.home() / "altera_lite/25.1std/questa_fse")
    bin_dir = Path(qh) / "bin"
    if not (bin_dir / "vsim").is_file():
        raise SystemExit("Questa (vsim) not found; set QUESTA_HOME")
    lic = os.environ.get("SALT_LICENSE_SERVER") or str(Path.home() / ".license" / "LR-221231_License.dat")
    os.environ.setdefault("SALT_LICENSE_SERVER", lic)
    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")

    build_dir = ROOT / "build" / "avalon_mm" / "avmm_wait_slave"
    shutil.rmtree(build_dir, ignore_errors=True)
    build_dir.mkdir(parents=True, exist_ok=True)

    runner = get_runner("questa")
    runner.build(
        verilog_sources=[str(RTL)],
        hdl_toplevel="avmm_wait_slave",
        build_dir=str(build_dir),
        always=True,
        build_args=["-sv"],
    )
    runner.test(
        hdl_toplevel="avmm_wait_slave",
        test_module="test_avmm_wait_slave",
        build_dir=str(build_dir),
        test_dir=str(build_dir),
        results_xml=str(build_dir / "results.xml"),
        test_args=["-voptargs=+acc"],
        extra_env={"PYTHONPATH": str(ROOT / "experiments" / "avalon_mm" / "sim")},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
