"""cocotb test runner (build + run per DUT).

This is the port of sim/run_tests.py into the package; cocotb's own
runner (``cocotb_tools.runner``) remains the native build machinery for
the simulator artifacts -- ingrid only orchestrates it.  The Ninja test
edges call this module with explicit build/run phases
(``python -m pybuild.sim.runner ... --build-only`` /
``--run-only``); direct invocations without a phase flag build the shared
Verilator DUT if absent or stale and then reuse it, so
``python -m pybuild.sim.runner --root . --sim verilator --dut ...`` keeps
working.  ``sim/run_tests.py`` keeps the old human CLI as a thin wrapper.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import shlex
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterator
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


def _ccache_executable() -> str | None:
    """Return a usable ccache path when present on PATH (optional tool)."""
    if os.environ.get("INGRID_CCACHE", "1").lower() in ("0", "false", "no", "off"):
        return None
    return shutil.which("ccache")


@contextlib.contextmanager
def _verilator_ccache_env() -> Iterator[None]:
    """Enable Verilator's native OBJCACHE hook when ccache is installed."""
    ccache = _ccache_executable()
    if ccache is None:
        yield
        return
    previous = os.environ.get("OBJCACHE")
    os.environ["OBJCACHE"] = "ccache"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("OBJCACHE", None)
        else:
            os.environ["OBJCACHE"] = previous


def _build_fingerprint(
    project_root: Path,
    dut: str,
    sim: str,
    sources: list[Path],
    build_args: list[str],
    parameters: dict[str, int | str],
) -> str:
    """Hash HDL sources (path + size + mtime_ns), root path, and build flags."""
    h = hashlib.sha256()
    meta = {
        "root": str(project_root),
        "dut": dut,
        "sim": sim,
        "build_args": build_args,
        "parameters": sorted((k, str(v)) for k, v in parameters.items()),
        "sources": [],
    }
    for src in sources:
        st = src.stat()
        meta["sources"].append([str(src), st.st_size, st.st_mtime_ns])
    h.update(json.dumps(meta, sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def _parse_param(raw: str) -> tuple[str, int | str]:
    if "=" not in raw:
        raise argparse.ArgumentTypeError(f"expected NAME=VALUE, got {raw!r}")
    key, val = raw.split("=", 1)
    key = key.strip()
    if not key:
        raise argparse.ArgumentTypeError(f"empty parameter name in {raw!r}")
    try:
        return key, int(val, 0)
    except ValueError:
        return key, val


def _case_actually_ran(results_xml: Path, test_case: str) -> bool:
    """Return True only when the selected testcase exists and was not skipped."""
    try:
        tree = ET.parse(results_xml)
    except (OSError, ET.ParseError):
        return False
    for tc in tree.iter("testcase"):
        if tc.attrib.get("name") != test_case:
            continue
        if tc.find("skipped") is not None:
            return False
        return True
    return False


def run_dut(
    project: ProjectConfig,
    inv: ToolInventory,
    dut: str,
    sim: str,
    sources_file: Path | None = None,
    test_module_override: str | None = None,
    vsim_libs: tuple[str, ...] = (),
    param_overrides: dict[str, int | str] | None = None,
    *,
    test_case: str | None = None,
    phase: str = "both",
) -> int:
    """Build and/or run one cocotb test; returns the runner's exit code.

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

    parameters: dict[str, int | str] = project.sim.test_param_map(test_module)
    if param_overrides:
        parameters.update(param_overrides)

    sources = _sources_for(project, dut, sources_file)
    runner = get_runner(sim)

    if sim == "verilator":
        build_args = list(project.sim.verilator_build_args(dut))
        build_dir = project.root / project.sim.verilator_build_path(
            dut, parameters, sources, build_args
        )
        work_dir = project.root / project.sim.test_work_path(
            dut, test_module, sim, test_case
        )
        test_args: list[str] = []
    else:
        build_args = []
        test_args = ["-voptargs=+acc"]  # keep visibility for cocotb VPI access
        test_args += [arg for lib in vsim_libs for arg in ("-L", lib)]
        # Questa keeps one build directory per test edge (the simulator
        # libraries live next to the run); a split test case gets its own
        # isolated run/build directory so parallel edges never race.
        build_dir = project.root / project.sim.test_work_path(
            dut, test_module, sim, test_case
        )
        work_dir = build_dir

    fp_path = build_dir / ".ingrid-sim-fingerprint"
    fp_now = _build_fingerprint(project.root, dut, sim, sources, build_args, parameters)
    artifact = build_dir / dut
    artifact_ready = (
        artifact.is_file()
        if sim == "verilator"
        else (build_dir / "work").is_dir()
    )
    cache_hit = (
        artifact_ready
        and fp_path.is_file()
        and fp_path.read_text().strip() == fp_now
    )

    build_performed = False
    if phase != "run":
        if sim == "verilator":
            if not cache_hit:
                # Simulator-generated files bake absolute paths; wipe on any
                # source, parameter, flag, or checkout-path change so stale
                # state never leaks.
                shutil.rmtree(build_dir, ignore_errors=True)
                with _verilator_ccache_env():
                    runner.build(
                        sources=sources,
                        hdl_toplevel=dut,
                        build_dir=str(build_dir),
                        build_args=build_args,
                        parameters=parameters,
                        always=True,
                    )
                fp_path.write_text(fp_now + "\n")
                build_performed = True
        else:
            if not cache_hit:
                shutil.rmtree(build_dir, ignore_errors=True)
                runner.build(
                    sources=sources,
                    hdl_toplevel=dut,
                    build_dir=str(build_dir),
                    build_args=build_args,
                    parameters=parameters,
                    always=True,
                )
                fp_path.write_text(fp_now + "\n")
                build_performed = True
    else:
        if not artifact_ready:
            print(
                f"DUT binary for {dut!r} is not built in {build_dir}; "
                "build the VERILATOR_BUILD edge first",
                file=sys.stderr,
            )
            return 2

    if phase == "build":
        return 0

    if not build_performed:
        # cocotb's Runner.test() expects the source lists/hdl_toplevel metadata
        # normally initialised by Runner.build(); hydrate them when the shared
        # build was reused (--run-only edge or cache-hit direct invocation).
        runner._set_vhdl_sources([])
        runner._set_verilog_sources([])
        runner._set_sources(sources)

    extra_env = {
        "PYTHONPATH": str(project.root),
        # cocotb test modules that read the project description (build.py)
        # must find the checkout regardless of the simulator's cwd.
        "INGRID_ROOT": str(project.root),
    }
    for key, val in parameters.items():
        extra_env[f"INGRID_PARAM_{key}"] = str(val)

    if sim == "verilator":
        # Parallel COCOTB_RUN edges must never share results.xml or trace
        # outputs; the compiled model stays in the shared build_dir while
        # every edge runs in its own isolated work_dir.
        shutil.rmtree(work_dir, ignore_errors=True)
        results_xml_path = work_dir / project.sim.results_name
    else:
        work_dir.mkdir(parents=True, exist_ok=True)
        results_xml_path = work_dir / project.sim.results_name
    # cocotb matches filters against the fully-qualified test fullname
    # (package.module.test_name), so anchor on the trailing name component.
    test_filter = (
        rf"(?:^|\.){re.escape(test_case)}$" if test_case else None
    )

    runner.test(
        hdl_toplevel=dut,
        test_module=f"{project.sim.test_package}.{test_module}",
        build_dir=str(build_dir),
        test_dir=str(work_dir),
        results_xml=str(results_xml_path),
        test_args=test_args,
        extra_env=extra_env,
        parameters=parameters,
        test_filter=test_filter,
    )
    # runner.test() returns normally even when tests fail or the module
    # crashes: the outcome is only in the results XML.  The Ninja edge (and
    # its stamp) must reflect the real result, so parse it and fail loudly.
    try:
        num_tests, num_failed = get_results(results_xml_path)
    except RuntimeError as exc:
        print(f"cocotb produced no usable results for DUT {dut!r}: {exc}",
              file=sys.stderr)
        return 2
    if num_failed or num_tests == 0:
        print(
            f"{num_failed}/{num_tests} cocotb test(s) failed for DUT "
            f"{dut!r} (results: {results_xml_path})",
            file=sys.stderr,
        )
        return 1
    if test_case is not None and not _case_actually_ran(results_xml_path, test_case):
        print(
            f"cocotb test case {test_case!r} for DUT {dut!r} did not run "
            f"(filtered out or skipped; results: {results_xml_path})",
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
    ap.add_argument(
        "--test-case",
        default=None,
        help=(
            "run only this named cocotb test case (sets COCOTB_TEST_FILTER; "
            "used by parallel split-test Ninja edges)"
        ),
    )
    ap.add_argument(
        "--stamp", default=None, help="write this stamp file after all runs pass"
    )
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
    ap.add_argument(
        "--param",
        action="append",
        default=[],
        type=_parse_param,
        metavar="NAME=VALUE",
        help="HDL top-level parameter override (repeatable)",
    )
    ap.add_argument(
        "--build-only",
        action="store_true",
        help="build the simulator artifact only (VERILATOR_BUILD edge)",
    )
    ap.add_argument(
        "--run-only",
        action="store_true",
        help="run cocotb against an already-built artifact (COCOTB_RUN edge)",
    )
    ap.add_argument("filter", nargs="?", default=None, help="substring filter on DUT names")
    args = ap.parse_args(argv)
    if args.build_only and args.run_only:
        print("--build-only and --run-only are mutually exclusive", file=sys.stderr)
        return 2
    phase = "build" if args.build_only else ("run" if args.run_only else "both")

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
    param_overrides = dict(args.param)
    for dut in duts:
        rc = run_dut(
            project, inv, dut, args.sim, sources_file, args.test_module,
            tuple(args.vsim_lib), param_overrides,
            test_case=args.test_case,
            phase=phase,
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
