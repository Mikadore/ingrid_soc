"""Invoking Ninja on the generated manifest (passthrough, no wrapping)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

# Upper bound for implicit Ninja parallelism.  Verilator C++ builds are
# separately capped by the single-purpose `verilator_build` pool (depth 2),
# so a modest global job count keeps parallel simulations flowing without
# oversubscribing host CPU/RAM with nested compiler jobs.
MAX_DEFAULT_JOBS = 6


def default_jobs(cpu_count: int | None = None) -> int:
    """Bounded default Ninja job count derived from the host CPU count."""
    cpus = os.cpu_count() if cpu_count is None else cpu_count
    cpus = cpus or 4
    return max(1, min(MAX_DEFAULT_JOBS, cpus // 2 or 1))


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
    if jobs <= 0:
        jobs = default_jobs()
    argv += ["-j", str(jobs)]
    argv += targets
    from pybuild.tools.resolve import host_visible_path

    return subprocess.call(argv, cwd=str(host_visible_path(root)))
