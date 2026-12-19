"""Explicit source fetch operations (git clone of pinned, immutable refs).

Kept separate from the CLI so the fetch machinery can be unit-tested
against local ``file://`` origins.  Only pinned refs (tags/commits) are
supported -- mutable branches are refused by the configuration types
already.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from ingrid_soc.config.sources import RefKind, SourceCheckout


@dataclass(frozen=True)
class FetchResult:
    ok: bool
    message: str
    pinned_commit: str | None = None


def _git(git_path: str, args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    argv = [git_path, *(["-C", str(cwd)] if cwd else []), *args]
    return subprocess.run(argv, capture_output=True, text=True)


def fetch_checkout(
    git_path: str,
    source: SourceCheckout,
    dest: Path,
    dry_run: bool = False,
) -> FetchResult:
    """Clone/checkout one pinned source. Never fetches when dry_run."""
    if not source.is_resolved or source.repo is None or source.ref is None:
        return FetchResult(False, f"{source.name}: unresolved — {source.unresolved_reason}")
    if dest.is_dir():
        return FetchResult(True, f"{source.name}: already fetched at {source.dest} (nothing to do)")

    ref = source.ref
    if ref.kind is RefKind.TAG:
        argv = ["clone", "--depth", "1", "--branch", ref.value, source.repo, str(dest)]
    else:  # COMMIT: full clone, then pinned checkout
        argv = ["clone", source.repo, str(dest)]
    planned = " ".join([git_path, *argv])
    if dry_run:
        return FetchResult(True, f"{source.name}: planned: {planned}")

    proc = subprocess.run([git_path, *argv])
    if proc.returncode != 0:
        return FetchResult(False, f"{source.name}: clone failed (rc={proc.returncode})")

    if ref.kind is RefKind.COMMIT:
        co = _git(git_path, ["checkout", ref.value], cwd=dest)
        if co.returncode != 0:
            return FetchResult(False, f"{source.name}: checkout {ref.value} failed")

    head = _git(git_path, ["rev-parse", "HEAD"], cwd=dest)
    if head.returncode != 0:
        return FetchResult(False, f"{source.name}: could not read HEAD after clone")
    return FetchResult(True, f"{source.name}: pinned at {head.stdout.strip()} ({ref})", head.stdout.strip())
