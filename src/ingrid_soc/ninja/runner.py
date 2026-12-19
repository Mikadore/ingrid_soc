"""Invoking Ninja on the generated manifest (passthrough, no wrapping)."""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_ninja(
    root: Path,
    ninja_file: str,
    targets: list[str],
    ninja_argv: tuple[str, ...],
    dry_run: bool = False,
    jobs: int = 0,
    keep_going: bool = False,
) -> int:
    """Run ninja on the generated graph, streaming output to the terminal.

    ``ninja_argv`` is the resolved invocation (may be wrapped, e.g. via
    distrobox-host-exec); arguments are passed as an argv list, no shell.
    The cwd is translated to the host-visible path when running inside a
    distrobox (host-exec forwarding cannot chdir into /run/host/...).
    """
    argv = [*ninja_argv, "-f", ninja_file]
    if dry_run:
        argv.append("-n")
    if keep_going:
        argv.append("-k")
    if jobs > 0:
        argv += ["-j", str(jobs)]
    argv += targets
    from ingrid_soc.tools.resolve import host_visible_path

    return subprocess.call(argv, cwd=str(host_visible_path(root)))
