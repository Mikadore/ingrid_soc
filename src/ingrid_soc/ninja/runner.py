"""Invoking Ninja on the generated manifest (passthrough, no wrapping)."""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_ninja(
    root: Path,
    ninja_file: str,
    targets: list[str],
    ninja_path: str,
    dry_run: bool = False,
    jobs: int = 0,
    keep_going: bool = False,
) -> int:
    """Run ninja on the generated graph, streaming output to the terminal.

    Arguments are passed as an argv list; no shell is involved.
    """
    argv = [ninja_path, "-f", ninja_file]
    if dry_run:
        argv.append("-n")
    if keep_going:
        argv.append("-k")
    if jobs > 0:
        argv += ["-j", str(jobs)]
    argv += targets
    return subprocess.call(argv, cwd=str(root))
