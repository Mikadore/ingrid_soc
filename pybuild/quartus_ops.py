"""Quartus developer-iteration helpers (fast compile and MIF/HEX update).

Invoked by Ninja edges under ``build/ghrd/`` so:

- ``compile-fast`` stages an isolated fast-compile Quartus project/revision
  (``<project>_fast.qpf`` + ``<project>_fast.qsf``) sharing the generated
  ``soc_system/`` tree, runs ``map`` -> ``fit`` -> ``asm`` (skipping
  ``quartus_sta``), and writes ``output_files/<project>_fast.sof`` without
  touching the sign-off ``<project>.qpf``/``.qsf``/``.sof`` outputs.
- ``update-mif`` runs ``quartus_cdb --update_mif`` + ``quartus_asm`` against
  an already-fitted database to refresh on-chip RAM initialization (bootloader
  HEX) in seconds without re-running QSys, synthesis, or place-and-route, and
  fails loudly if Quartus skips or omits the expected HEX file.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from pybuild.ninja.emitter import write_if_changed

FAST_QSF_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("FITTER_EFFORT", '"FAST FIT"'),
    ("PLACEMENT_EFFORT_MULTIPLIER", "0.5"),
    ("ROUTER_EFFORT_MULTIPLIER", "0.5"),
    ("OPTIMIZE_MULTI_CORNER_TIMING", "OFF"),
)

_SKIPPED_MIF_RE = re.compile(r"Warning\s*\(39023\).*Can't find Memory Initialization File\s+(\S+)")
_PROCESSED_MIF_RE = re.compile(r"Info\s*\(39025\):\s*Processed Memory Initialization File\s+(\S+)")


def render_fast_qsf(base_qsf_text: str) -> str:
    """Append fast-iteration overrides onto a staged base QSF."""
    lines = [base_qsf_text.rstrip("\n"), "", "# Fast developer-iteration overrides (not for timing sign-off)"]
    for name, value in FAST_QSF_OVERRIDES:
        lines.append(f"set_global_assignment -name {name} {value}")
    return "\n".join(lines) + "\n"


def render_fast_qpf(revision: str, quartus_version: str = "25.1") -> str:
    """Render an isolated QPF pointing solely at the fast revision."""
    return f'QUARTUS_VERSION = "{quartus_version}"\nPROJECT_REVISION = "{revision}"\n'


def stage_fast_project(
    project_dir: Path,
    base_qsf: Path,
    fast_project: str,
) -> tuple[Path, Path]:
    """Write ``<fast_project>.qpf`` and ``<fast_project>.qsf`` cleanly."""
    qpf_path = project_dir / f"{fast_project}.qpf"
    qsf_path = project_dir / f"{fast_project}.qsf"
    write_if_changed(qpf_path, render_fast_qpf(fast_project))
    write_if_changed(qsf_path, render_fast_qsf(base_qsf.read_text(encoding="utf-8")))
    return qpf_path, qsf_path


def verify_mif_update_log(log_text: str, expected_hex_name: str) -> None:
    """Ensure ``quartus_cdb --update_mif`` actually processed ``expected_hex_name``."""
    skipped = [m.group(1) for m in _SKIPPED_MIF_RE.finditer(log_text)]
    if any(Path(name).name == expected_hex_name for name in skipped):
        raise RuntimeError(
            f"quartus_cdb --update_mif skipped '{expected_hex_name}' (Warning 39023); "
            "ensure the HEX file is staged in the Quartus project directory."
        )
    processed = [m.group(1) for m in _PROCESSED_MIF_RE.finditer(log_text)]
    if not any(Path(path).name == expected_hex_name for path in processed):
        raise RuntimeError(
            f"quartus_cdb --update_mif did not report processing '{expected_hex_name}' "
            f"(processed: {processed or 'none'})."
        )


def _run_quartus_tcl(quartus_sh: Path, project_dir: Path, tcl_body: str) -> str:
    """Execute a short Quartus Tcl flow script while streaming and capturing output."""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".tcl", prefix="ingrid_quartus_", dir=project_dir, delete=False
    ) as tf:
        tf.write(tcl_body)
        tcl_path = Path(tf.name)
    try:
        proc = subprocess.Popen(
            [str(quartus_sh), "-t", tcl_path.name],
            cwd=project_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        assert proc.stdout is not None
        chunks: list[str] = []
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            chunks.append(line)
        rc = proc.wait()
        output = "".join(chunks)
        if rc != 0:
            raise RuntimeError(f"quartus_sh exited with status {rc}")
        return output
    finally:
        tcl_path.unlink(missing_ok=True)


def cmd_compile_fast(args: argparse.Namespace) -> int:
    project_dir: Path = args.project_dir
    base_qsf: Path = args.base_qsf
    fast_project: str = args.fast_project
    sof_path: Path = args.sof

    stage_fast_project(project_dir, base_qsf, fast_project)
    sof_path.unlink(missing_ok=True)

    tcl = (
        "package require ::quartus::flow\n"
        f"project_open {fast_project} -revision {fast_project}\n"
        "execute_module -tool map\n"
        "execute_module -tool fit\n"
        "execute_module -tool asm\n"
        "project_close\n"
    )
    _run_quartus_tcl(args.quartus_sh, project_dir, tcl)
    if not sof_path.is_file() or sof_path.stat().st_size == 0:
        raise RuntimeError(f"expected non-empty SOF at {sof_path} after fast compile")
    return 0


def cmd_update_mif(args: argparse.Namespace) -> int:
    project_dir: Path = args.project_dir
    project: str = args.project
    revision: str = args.revision
    expected_hex: str = args.expected_hex
    sof_path: Path = args.sof
    stamp_path: Path = args.stamp

    fit_summary = project_dir / "output_files" / f"{revision}.fit.summary"
    db_dir = project_dir / "db"
    if not fit_summary.is_file() or not db_dir.is_dir():
        raise RuntimeError(
            f"cannot update MIF/HEX for revision '{revision}': fitted database not found "
            f"(missing {fit_summary} or {db_dir}). Run a full compile first "
            f"(e.g. 'ninja -f build/build.ninja ghrd-bitstream' or 'ghrd-bitstream-fast')."
        )

    spade_submod = args.spade_submod
    if spade_submod is not None and spade_submod.is_file():
        if spade_submod.stat().st_mtime > fit_summary.stat().st_mtime:
            print(
                f"WARNING: {spade_submod} is newer than {fit_summary}; "
                "update-mif refreshes ONLY on-chip RAM HEX content and will NOT include RTL changes "
                "(run ghrd-bitstream or ghrd-bitstream-fast for RTL edits).",
                file=sys.stderr,
            )

    tcl = (
        "package require ::quartus::flow\n"
        f"project_open {project} -revision {revision}\n"
        'execute_module -tool cdb -args "--update_mif"\n'
        "execute_module -tool asm\n"
        "project_close\n"
    )
    log_text = _run_quartus_tcl(args.quartus_sh, project_dir, tcl)
    verify_mif_update_log(log_text, expected_hex)
    if not sof_path.is_file() or sof_path.stat().st_size == 0:
        raise RuntimeError(f"expected non-empty SOF at {sof_path} after update-mif + asm")
    stamp_path.parent.mkdir(parents=True, exist_ok=True)
    stamp_path.write_text(f"updated {expected_hex} into {sof_path.name}\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pybuild.quartus_ops",
        description="Quartus fast developer-iteration and MIF/HEX update flows.",
    )
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_fast = sub.add_parser("compile-fast", help="Run fast dev compile (map + fit + asm, no STA).")
    p_fast.add_argument("--quartus-sh", type=Path, required=True)
    p_fast.add_argument("--project-dir", type=Path, required=True)
    p_fast.add_argument("--base-qsf", type=Path, required=True)
    p_fast.add_argument("--fast-project", required=True)
    p_fast.add_argument("--sof", type=Path, required=True)
    p_fast.set_defaults(func=cmd_compile_fast)

    p_mif = sub.add_parser("update-mif", help="Refresh on-chip RAM HEX + regenerate SOF without refit.")
    p_mif.add_argument("--quartus-sh", type=Path, required=True)
    p_mif.add_argument("--project-dir", type=Path, required=True)
    p_mif.add_argument("--project", required=True)
    p_mif.add_argument("--revision", required=True)
    p_mif.add_argument("--expected-hex", required=True)
    p_mif.add_argument("--sof", type=Path, required=True)
    p_mif.add_argument("--stamp", type=Path, required=True)
    p_mif.add_argument("--spade-submod", type=Path, default=None)
    p_mif.set_defaults(func=cmd_update_mif)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
