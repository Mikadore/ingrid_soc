"""cocotb test runner (build + run per DUT).

This is the port of sim/run_tests.py into the package; cocotb's own
runner (``cocotb_tools.runner``) remains the native build machinery for
the simulator artifacts -- ingrid only orchestrates it.  The Ninja test
edges call this module per DUT (``python -m pybuild.sim.runner --dut
... --stamp ...``); ``sim/run_tests.py`` keeps the old human CLI as a
thin wrapper around it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import shlex
import sys
from pathlib import Path

from pybuild.config.project import ProjectConfig, find_project_root, load_project
from pybuild.tools.resolve import ToolInventory
from pybuild.tools.spec import ToolId

# Keep the DUT <-> test-module mapping with the sim config (config/project.py).
_QUESTA_ENV_HINT = (
    "Questa licensing: set SALT_LICENSE_SERVER to the node-locked license "
    "file path (toolchain/setup-license.sh + toolchain/env-quartus.sh; "
    "docs/03 section 1b). Questa 2025.x ignores LM_LICENSE_FILE."
)


def _sources_for(
    project: ProjectConfig, dut: str, sources_file: Path | None = None
) -> list[Path]:
    if sources_file is not None:
        raw_sources = shlex.split(sources_file.read_text())
        return [
            Path(source) if Path(source).is_absolute() else project.root / source
            for source in raw_sources
        ]
    fs = project.filesets[dut]
    return [project.root / str(p) for p in fs.files]


def check_questa_prereqs(inv: ToolInventory) -> list[str]:
    """Return a list of human-readable blockers (empty = go)."""
    problems: list[str] = []
    vsim = inv.resolve(ToolId.VSIM)
    if not vsim.found:
        problems.append(
            "BLOCKED: Questa (vsim) not found. The bundled Questa-Altera Starter "
            "ships with Quartus Lite (see docs/03-manual-actions.md)."
        )
        return problems
    if not inv.env.get("SALT_LICENSE_SERVER"):
        problems.append(
            "BLOCKED: SALT_LICENSE_SERVER not set (Questa 2025.x ignores "
            "LM_LICENSE_FILE). Run toolchain/setup-license.sh and source "
            "toolchain/env-quartus.sh."
        )
    return problems


def _ensure_questa_path(inv: ToolInventory) -> None:
    """cocotb's runner locates vsim/vlib/vlog through os.environ["PATH"],
    for both build and test, so the resolved Questa bin dir must be on the
    process PATH for the whole invocation."""
    vsim = inv.resolve(ToolId.VSIM)
    if vsim.path is None:
        return
    bin_dir = str(vsim.path.parent)
    path = os.environ.get("PATH", "")
    parts = path.split(os.pathsep)
    if bin_dir not in parts:
        os.environ["PATH"] = bin_dir + os.pathsep + path


def _ensure_verilator_path(inv: ToolInventory) -> None:
    """Put Verilator's bin directory first so Cocotb uses its matching Perl.

    Cocotb invokes the Verilator Perl wrapper by running ``perl`` explicitly.
    When Verilator and Perl come from a prefix such as Linuxbrew, a system Perl
    earlier on PATH may not have the wrapper's core modules (for example
    ``FindBin``). Prefer the selected Verilator prefix for this simulator run.
    """
    verilator = inv.resolve(ToolId.VERILATOR)
    if verilator.path is None:
        return
    bin_dir = str(verilator.path.parent)
    parts = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    parts = [part for part in parts if part != bin_dir]
    os.environ["PATH"] = os.pathsep.join((bin_dir, *parts))


def run_dut(
    project: ProjectConfig,
    inv: ToolInventory,
    dut: str,
    sim: str,
    sources_file: Path | None = None,
    test_module_override: str | None = None,
    vsim_libs: tuple[str, ...] = (),
) -> int:
    """Build + run one cocotb test; returns the runner's exit code.

    ``vsim_libs`` names extra precompiled Questa libraries to add as
    ``-L <lib>`` search paths for the run; vendor simulation models that
    live outside the compiled sources (for example altera_mf_ver for
    altera_mf IP) need them at elaboration.
    """
    from cocotb_tools.runner import get_runner  # imported lazily: sim-only dep
    from cocotb_tools.check_results import get_results  # sim-only dep

    if sim == "questa":
        _ensure_questa_path(inv)
    elif sim == "verilator":
        _ensure_verilator_path(inv)

    test_module = test_module_override
    if test_module is None:
        for name, d in project.sim.tests:
            if d == dut:
                test_module = name
                break
    if test_module is None:
        print(f"no test module mapped for DUT {dut!r}", file=sys.stderr)
        return 2

    # Several test modules can share one DUT (the Spade core runs the
    # directed and the QEMU-reference suites). Key the simulator build
    # directory on the module too, or concurrent Ninja edges would wipe and
    # rebuild the same directory under each other.
    dir_name = dut if test_module is None else f"{dut}__{test_module}"
    build_dir = project.root / str(project.sim.build_dir) / dir_name
    # Simulator-generated files bake absolute paths; stale dirs break when
    # the tree moves (native vs container). Builds are cheap: wipe.
    shutil.rmtree(build_dir, ignore_errors=True)

    runner = get_runner(sim)
    if sim == "verilator":
        build_args = ["-Wno-fatal", "--timing"]
        test_args: list[str] = []
    else:
        build_args = []
        test_args = ["-voptargs=+acc"]  # keep visibility for cocotb VPI access
        test_args += [arg for lib in vsim_libs for arg in ("-L", lib)]

    runner.build(
        sources=_sources_for(project, dut, sources_file),
        hdl_toplevel=dut,
        build_dir=str(build_dir),
        build_args=build_args,
        always=True,
    )
    extra_env = {
        "PYTHONPATH": str(project.root),
        # cocotb test modules that read the project description (build.py)
        # must find the checkout regardless of the simulator's cwd.
        "INGRID_ROOT": str(project.root),
    }
    runner.test(
        hdl_toplevel=dut,
        test_module=f"{project.sim.test_package}.{test_module}",
        build_dir=str(build_dir),
        results_xml=str(build_dir / project.sim.results_name),
        test_args=test_args,
        extra_env=extra_env,
    )
    # runner.test() returns normally even when tests fail or the module
    # crashes: the outcome is only in the results XML.  The Ninja edge (and
    # its stamp) must reflect the real result, so parse it and fail loudly.
    results_xml = build_dir / project.sim.results_name
    try:
        num_tests, num_failed = get_results(results_xml)
    except RuntimeError as exc:
        print(f"cocotb produced no usable results for DUT {dut!r}: {exc}",
              file=sys.stderr)
        return 2
    if num_failed or num_tests == 0:
        print(
            f"{num_failed}/{num_tests} cocotb test(s) failed for DUT "
            f"{dut!r} (results: {results_xml})",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pybuild.sim.runner",
        description="Build + run cocotb tests (used by the ingrid Ninja test edges)",
    )
    ap.add_argument("--root", default=None, help="repo root (default: INGRID_ROOT or CWD)")
    ap.add_argument("--dut", default=None, help="single DUT (default: all mapped DUTs)")
    ap.add_argument("--sources-file", default=None, help="Bender-generated flist (default: typed fallback fileset)")
    ap.add_argument("--sim", default="verilator", choices=["verilator", "questa"])
    ap.add_argument(
        "--test-module",
        default=None,
        help=(
            "override the DUT's default cocotb test module (used by the "
            "expected-failure edges for the RAM collision boundary check)"
        ),
    )
    ap.add_argument("--stamp", default=None, help="write this stamp file after all runs pass")
    ap.add_argument(
        "--vsim-lib",
        action="append",
        default=[],
        metavar="LIB",
        help=(
            "extra precompiled Questa library search path (-L LIB) for the "
            "run; repeatable (vendor sim models such as altera_mf_ver)"
        ),
    )
    ap.add_argument("filter", nargs="?", default=None, help="substring filter on DUT names")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve() if args.root else find_project_root()
    project = load_project(root)
    inv = ToolInventory(root=root)

    duts = [dut for _, dut in project.sim.tests]
    if args.dut:
        # Dedicated suites can use a module that is intentionally excluded
        # from the default `test smoke` set (for example the Spade shell).
        # The explicit --dut/--test-module pair is the complete selection.
        duts = (
            [args.dut]
            if args.test_module
            else [d for d in duts if d == args.dut]
        )
    if args.filter:
        duts = [d for d in duts if args.filter in d]
    if not duts:
        print("no tests matched", file=sys.stderr)
        return 2

    if args.sim == "questa":
        problems = check_questa_prereqs(inv)
        if problems:
            for p in problems:
                print(p, file=sys.stderr)
            print(_QUESTA_ENV_HINT, file=sys.stderr)
            return 1

    sources_file = Path(args.sources_file) if args.sources_file else None
    if sources_file is not None and not sources_file.is_absolute():
        sources_file = root / sources_file
    for dut in duts:
        rc = run_dut(
            project, inv, dut, args.sim, sources_file, args.test_module,
            tuple(args.vsim_lib),
        )
        if rc != 0:
            return rc

    if args.stamp:
        stamp = Path(args.stamp)
        if not stamp.is_absolute():
            stamp = root / stamp
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(
            "sim=%s\nduts=%s\nok=1\n" % (args.sim, ",".join(duts))
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
