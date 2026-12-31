"""Content-preserving Platform Designer (QSys) staging.

The GHRD baseline stages tracked ``platform/ghrd`` sources into
``build/ghrd`` before ``qsys-generate`` runs.  Git checkout/rebase bumps
source file mtimes even when their content is byte-identical; this module
stages files with content-preserving writes and emits a content-digest
stamp over every declared QSys input so Ninja only reruns the expensive
``qsys-generate`` edge when the actual input content changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from pybuild.ninja.emitter import write_if_changed
from pybuild.qsys_stage import patch_qsys_core_pll_mhz


def _write_bytes_if_changed(path: Path, data: bytes) -> bool:
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return True


def _label(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def stage_qsys_tree(
    *,
    root: Path,
    qsys_src: Path,
    qsys_dest: Path,
    platform_json: Path,
    copies: Sequence[tuple[Path, Path]] = (),
    digest_stamp: Path,
) -> bool:
    """Stage the qsys template + copied inputs, preserving unchanged mtimes.

    Returns True when the content digest changed (or the digest stamp was
    missing), which is the signal downstream QSys generation must rerun.
    """
    data = json.loads(platform_json.read_text(encoding="utf-8"))
    core_pll_mhz = str(data["core_pll_mhz"])

    patched = patch_qsys_core_pll_mhz(
        qsys_src.read_text(encoding="utf-8"), core_pll_mhz
    )
    write_if_changed(qsys_dest, patched)
    for src, dest in copies:
        _write_bytes_if_changed(dest, src.read_bytes())

    digest = hashlib.sha256()
    inputs = [qsys_src, *(src for src, _ in copies), platform_json]
    for src in inputs:
        digest.update(_label(src, root).encode("utf-8"))
        digest.update(b"\0")
        digest.update(src.read_bytes())
        digest.update(b"\0")
    return write_if_changed(digest_stamp, digest.hexdigest() + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pybuild.qsys_ops",
        description="Stage QSys/GHRD inputs with content-preserving writes.",
    )
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--qsys-src", required=True, type=Path)
    ap.add_argument("--qsys-dest", required=True, type=Path)
    ap.add_argument("--platform-json", required=True, type=Path)
    ap.add_argument(
        "--copy",
        action="append",
        nargs=2,
        metavar=("SRC", "DEST"),
        default=[],
        type=Path,
    )
    ap.add_argument("--digest-stamp", required=True, type=Path)
    args = ap.parse_args(argv)

    copies = [(src, dest) for src, dest in args.copy]
    try:
        stage_qsys_tree(
            root=args.root,
            qsys_src=args.qsys_src,
            qsys_dest=args.qsys_dest,
            platform_json=args.platform_json,
            copies=copies,
            digest_stamp=args.digest_stamp,
        )
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"qsys staging failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
