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
        return FetchResult(False, f"{source.name}: unresolved (no pinned repo/ref in the configuration)")
    if dest.exists() and (dest / ".git").exists():
        ok, detail = _head_matches_ref(git_path, dest, source.ref)
        if ok:
            return FetchResult(True, f"{source.name}: pinned at {source.ref.value} (already fetched)")
        return FetchResult(False, f"{source.name}: fetched tree at {source.dest} is {detail}")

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
    commit = head.stdout.strip()
    ok, detail = _head_matches_ref(git_path, dest, ref)
    if not ok:
        return FetchResult(False, f"{source.name}: {detail}")
    return FetchResult(True, f"{source.name}: pinned at {commit} ({ref})", commit)


def _head_matches_ref(git_path: str, repo: Path, ref) -> tuple[bool, str]:
    """Verify a checkout's HEAD against a pinned tag or commit."""
    head = _git(git_path, ["rev-parse", "HEAD"], cwd=repo)
    if head.returncode != 0:
        return False, "HEAD unreadable"
    commit = head.stdout.strip()
    if ref.kind is RefKind.TAG:
        described = _git(git_path, ["describe", "--tags", "--exact-match", "HEAD"], cwd=repo)
        if described.returncode != 0 or described.stdout.strip() != ref.value:
            return False, f"not at tag {ref.value}"
        return True, ""
    if commit != ref.value:
        return False, f"at {commit[:12]} instead of the pinned {ref.value[:12]}"
    return True, ""


#: remote name added to a local mirror when fetching the pinned stable tag
MIRROR_REMOTE = "ingrid-stable"


def fetch_from_mirror(
    git_path: str,
    source: SourceCheckout,
    mirror: Path,
    dest: Path,
    dry_run: bool = False,
) -> FetchResult:
    """Fetch via a local mirror checkout (object reuse; worktree at ``dest``).

    The mirror (e.g. a full torvalds/linux checkout) gains one remote
    (``ingrid-stable``), the pinned tag fetched as a ref, and a detached
    worktree at ``dest``.  The mirror's checked-out branch is never touched.
    """
    if not source.is_resolved or source.repo is None or source.ref is None:
        return FetchResult(False, f"{source.name}: unresolved (no pinned repo/ref in the configuration)")
    if not (mirror / ".git").exists() and not (mirror / ".git").is_file():
        return FetchResult(False, f"{source.name}: mirror {mirror} is not a git checkout")

    if dest.exists():
        ok, detail = _head_matches_ref(git_path, dest, source.ref)
        if ok:
            return FetchResult(True, f"{source.name}: pinned at {source.ref.value} (worktree current)")
        return FetchResult(False, f"{source.name}: {dest} exists but {detail}")

    plan: list[str] = []
    remotes = _git(git_path, ["remote"], cwd=mirror)
    have_remote = MIRROR_REMOTE in (remotes.stdout or "").split()
    if not have_remote:
        plan.append(f"git -C {mirror} remote add {MIRROR_REMOTE} {source.repo}")
    if dry_run:
        return FetchResult(True, f"{source.name}: planned mirror fetch: " + "; ".join(plan))
    if not have_remote:
        proc = subprocess.run(
            [git_path, "-C", str(mirror), "remote", "add", MIRROR_REMOTE, source.repo])
        if proc.returncode != 0:
            return FetchResult(False, f"{source.name}: could not add remote to the mirror")

    tag = source.tag or source.ref.value
    fetch = _git(git_path, ["fetch", "--no-tags", MIRROR_REMOTE,
                            f"refs/tags/{tag}:refs/tags/{tag}"], cwd=mirror)
    if fetch.returncode != 0:
        return FetchResult(False, f"{source.name}: fetching {tag} into the mirror failed: {fetch.stderr.strip()[:200]}")

    worktree = subprocess.run(
        [git_path, "-C", str(mirror), "worktree", "prune"])
    wt = _git(git_path, ["worktree", "add", "--detach", str(dest), source.ref.value], cwd=mirror)
    if wt.returncode != 0:
        return FetchResult(False, f"{source.name}: worktree add failed: {wt.stderr.strip()[:200]}")

    head = _git(git_path, ["rev-parse", "HEAD"], cwd=dest)
    if head.stdout.strip() != source.ref.value:
        return FetchResult(False, f"{source.name}: worktree HEAD does not match the pin")
    return FetchResult(True, f"{source.name}: worktree pinned at {source.ref.value} (from mirror {mirror})",
                       head.stdout.strip())
