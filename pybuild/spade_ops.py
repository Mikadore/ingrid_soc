"""Swim runner with a hermetic, content-addressed Spade compiler cache.

``swim build`` compiles the pinned Rust ``spadec`` compiler from source on
first use in every fresh worktree (~100s).  The compiler commit is pinned
in ``swim.lock``; this wrapper caches the resulting ``spadec`` binary in a
repo-portable cache (``$INGRID_SPADE_CACHE_DIR`` when set, otherwise
``$XDG_CACHE_HOME/ingrid/spade-compiler`` / ``~/.cache/ingrid/spade-compiler``)
keyed by the swim.toml/swim.lock content, compiler commit and host platform.
Cache read/write failures are ignored: swim simply builds normally (the
build stays hermetic because a restored binary is only accepted when the
pinned commit matches).  Set ``INGRID_SPADE_NO_CACHE=1`` or
``INGRID_SPADE_CACHE_DIR=off`` to disable entirely.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

_COMMIT_RE = re.compile(r'^\s*commit\s*=\s*"([0-9a-fA-F]+)"\s*$', re.MULTILINE)


def resolve_cache_root(env: dict[str, str] | None = None) -> Path | None:
    environ = os.environ if env is None else env
    override = environ.get("INGRID_SPADE_CACHE_DIR")
    if override is not None:
        if override.strip().lower() in ("", "0", "off", "false", "no"):
            return None
        return Path(override).expanduser()
    if environ.get("INGRID_SPADE_NO_CACHE", "").strip().lower() in (
        "1", "true", "yes", "on",
    ):
        return None
    xdg = environ.get("XDG_CACHE_HOME")
    try:
        base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    except RuntimeError:
        return None
    return base / "ingrid" / "spade-compiler"


def _compiler_commit(lock_text: str) -> str | None:
    try:
        data = tomllib.loads(lock_text)
        spade = data.get("spade")
        if isinstance(spade, dict):
            commit = spade.get("commit")
            if isinstance(commit, str) and commit:
                return commit
    except (tomllib.TOMLDecodeError, ValueError):
        pass
    match = _COMMIT_RE.search(lock_text)
    return match.group(1) if match else None


def cache_key(root: Path) -> str | None:
    swim_toml = root / "swim.toml"
    swim_lock = root / "swim.lock"
    try:
        toml_data = swim_toml.read_bytes()
        lock_text = swim_lock.read_text(encoding="utf-8")
        lock_bytes = lock_text.encode("utf-8")
    except OSError:
        return None
    commit = _compiler_commit(lock_text)
    if not commit:
        return None
    h = hashlib.sha256()
    h.update(commit.encode("ascii"))
    h.update(b"\0")
    h.update(swim_toml.name.encode("utf-8"))
    h.update(b"\0")
    h.update(toml_data)
    h.update(b"\0")
    h.update(swim_lock.name.encode("utf-8"))
    h.update(b"\0")
    h.update(lock_bytes)
    h.update(b"\0")
    h.update(platform.system().encode("utf-8"))
    h.update(b"\0")
    h.update(platform.machine().encode("utf-8"))
    return h.hexdigest()[:24]


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        if mode is not None:
            tmp.chmod(mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _copy_executable(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".tmp.{os.getpid()}")
    try:
        shutil.copyfile(src, tmp)
        tmp.chmod(0o755)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def restore_cached_compiler(
    root: Path, cache_dir: Path, commit: str
) -> bool:
    cached_binary = cache_dir / "spadec"
    cached_commit = cache_dir / "commit"
    try:
        if not cached_binary.is_file() or not cached_commit.is_file():
            return False
        if cached_commit.read_text(encoding="utf-8").strip() != commit:
            return False
    except OSError:
        return False
    build_dir = root / "build"
    target = build_dir / "spadec"
    hash_file = build_dir / "compiler_hash"
    try:
        # Reuse an existing matching compiler in this worktree; otherwise copy
        # the cached binary + swim's compiler_hash marker so swim skips cargo.
        if target.is_file() and hash_file.is_file():
            if hash_file.read_text(encoding="utf-8").strip() == commit:
                return True
        build_dir.mkdir(parents=True, exist_ok=True)
        _copy_executable(cached_binary, target)
        hash_file.write_text(commit, encoding="utf-8")
        return True
    except OSError:
        return False


def populate_cache(
    root: Path, cache_dir: Path, commit: str
) -> None:
    built_binary = root / "build" / "spadec"
    hash_file = root / "build" / "compiler_hash"
    try:
        if not built_binary.is_file():
            return
        if hash_file.is_file():
            actual = hash_file.read_text(encoding="utf-8").strip()
            if actual and actual != commit:
                return
        cache_dir.mkdir(parents=True, exist_ok=True)
        _copy_executable(built_binary, cache_dir / "spadec")
        _atomic_write_bytes(cache_dir / "commit", (commit + "\n").encode("utf-8"))
    except OSError:
        pass


_SKIP_SURFER_SUPPORT: dict[str, bool] = {}


def _supports_skip_surfer_plugin(swim: Path) -> bool:
    """Probe whether this swim build exposes --skip-surfer-plugin."""
    key = str(swim)
    if key not in _SKIP_SURFER_SUPPORT:
        try:
            proc = subprocess.run(
                [key, "--help"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            _SKIP_SURFER_SUPPORT[key] = "--skip-surfer-plugin" in proc.stdout
        except (OSError, subprocess.TimeoutExpired):
            _SKIP_SURFER_SUPPORT[key] = False
    return _SKIP_SURFER_SUPPORT[key]


def _run_swim(swim: Path, args: list[str], root: Path) -> int:
    # Surfer integration is not used by the build flow; skip its
    # download/build when this swim version exposes the flag (older swim
    # builds simply omit it). Compiler-only invocations stay self-contained.
    extra = ["--skip-surfer-plugin"] if _supports_skip_surfer_plugin(swim) else []
    cmd = [str(swim), *extra, *args]
    try:
        return subprocess.call(cmd, cwd=str(root))
    except OSError as exc:
        print(f"failed to invoke swim ({swim}): {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pybuild.spade_ops",
        description="Run swim build with an optional shared spadec compiler cache.",
    )
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--swim", required=True, type=Path)
    ap.add_argument("swim_args", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    root = args.root.resolve()
    swim_args = list(args.swim_args)
    if not swim_args:
        swim_args = ["build"]

    cache_root = resolve_cache_root()
    key = cache_key(root)
    cache_dir = cache_root / key if (cache_root is not None and key) else None
    commit = None
    if cache_dir is not None:
        try:
            commit = _compiler_commit((root / "swim.lock").read_text(encoding="utf-8"))
        except OSError:
            commit = None
    restored = False
    if cache_dir is not None and commit is not None:
        restored = restore_cached_compiler(root, cache_dir, commit)

    rc = _run_swim(args.swim, swim_args, root)
    if rc != 0 and restored and cache_dir is not None:
        # A corrupt/stale cache entry must not wedge the build: drop it and
        # retry once from source.
        try:
            (cache_dir / "spadec").unlink(missing_ok=True)
            (cache_dir / "commit").unlink(missing_ok=True)
            (root / "build" / "spadec").unlink(missing_ok=True)
            (root / "build" / "compiler_hash").unlink(missing_ok=True)
        except OSError:
            pass
        rc = _run_swim(args.swim, swim_args, root)

    if rc == 0 and cache_dir is not None and commit is not None:
        populate_cache(root, cache_dir, commit)
    return rc


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
