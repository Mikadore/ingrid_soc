"""Centralized, deterministic tool resolution.

Resolution order for every tool (first hit wins):

1. ``--tool NAME=PATH`` CLI overrides,
2. ``INGRID_TOOL_<NAME>`` environment variables,
3. documented install-root variables (``QUARTUS_ROOTDIR``, ``QUESTA_HOME``),
4. the ``ingrid.toml`` / ``ingrid.local.toml`` override files,
5. repository-local toolchain locations (``toolchain/...``) and build
   outputs (U-Boot host tools),
6. the vendors' default install locations under ``$HOME``
   (``~/altera_lite/<ver>/...``, ``~/intelFPGA/<ver>/...``),
7. ``PATH`` lookup.

Every candidate is filtered through the tool's policy
(``forbid_substrings``) so e.g. ``mkimage`` can never be picked from the
SoC EDS install tree even if it existed there.
"""

from __future__ import annotations

import enum
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ingrid_soc.errors import NinjaPathError
from ingrid_soc.tools.spec import (
    RequirementKind,
    SPECS,
    TargetId,
    ToolId,
    ToolSpec,
    version_sort_key,
)


class ToolOrigin(enum.StrEnum):
    CLI = "cli"  # --tool NAME=PATH override
    ENV = "env"  # INGRID_TOOL_<NAME>
    ROOT_ENV = "root-env"  # QUARTUS_ROOTDIR / QUESTA_HOME
    CONFIG = "config"  # ingrid.toml / ingrid.local.toml
    REPO = "repo"  # repository-local toolchain location
    HOME = "home"  # vendor-default install location under $HOME
    PATH = "path"  # PATH lookup
    BUILTIN = "builtin"  # the running interpreter


@dataclass(frozen=True)
class ResolvedTool:
    spec: ToolSpec
    path: Path | None
    origin: ToolOrigin | None
    detail: str = ""

    @property
    def found(self) -> bool:
        return self.path is not None


@dataclass(frozen=True)
class ToolVersion:
    version: str | None
    raw: str
    error: str | None = None


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _which_on(exe: str, env: Mapping[str, str]) -> Path | None:
    """PATH lookup driven by the given env (not os.environ) for determinism."""
    search = env.get("PATH", "")
    for dir_ in search.split(os.pathsep):
        if not dir_:
            continue
        candidate = Path(dir_) / exe
        if _is_executable(candidate):
            return candidate
    return None


def _glob_candidates(base: Path, pattern: str) -> list[Path]:
    """Glob matches sorted newest-version-first (deterministic)."""
    import glob as _glob

    parts = pattern.split("/")
    try:
        star_idx = next(i for i, p in enumerate(parts) if "*" in p)
    except StopIteration:
        star_idx = -1
    matches = [Path(m) for m in _glob.glob(str(base / pattern))]
    keyed = []
    for m in matches:
        key = version_sort_key(m.parts[star_idx]) if star_idx >= 0 else (0,)
        keyed.append((key, str(m)))
    keyed.sort(key=lambda kv: kv[0], reverse=True)
    # tie-break on the full path for full determinism
    return [Path(m) for _, m in sorted(keyed, key=lambda kv: (kv[0], kv[1]), reverse=True)]


def _policy_violation(path: Path, spec: ToolSpec) -> str | None:
    text = str(path)
    for needle in spec.forbid_substrings:
        if needle in text:
            return needle
    return None


@dataclass
class ToolInventory:
    """All tools resolved once against one environment + override set."""

    root: Path
    env: Mapping[str, str] = field(default_factory=dict)
    cli_overrides: Mapping[ToolId, Path] = field(default_factory=dict)
    file_overrides: Mapping[ToolId, Path] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.env:
            self.env = dict(os.environ)
        self._resolved: dict[ToolId, ResolvedTool] = {}
        self._versions: dict[ToolId, ToolVersion] = {}
        self._policy_notes: dict[ToolId, str] = {}

    # -- resolution ---------------------------------------------------------

    def resolve(self, tool_id: ToolId) -> ResolvedTool:
        cached = self._resolved.get(tool_id)
        if cached is not None:
            return cached
        spec = SPECS[tool_id]
        resolved = self._resolve_spec(spec)
        self._resolved[tool_id] = resolved
        return resolved

    def _resolve_spec(self, spec: ToolSpec) -> ResolvedTool:
        if spec.id is ToolId.PYTHON:
            return ResolvedTool(spec, Path(sys.executable), ToolOrigin.BUILTIN, "running interpreter")

        def usable(p: Path | None) -> Path | None:
            if p is None:
                return None
            ok = p.is_dir() if spec.is_dir else _is_executable(p)
            return p if ok else None

        # 1. CLI override
        p = usable(self.cli_overrides.get(spec.id))
        if p:
            return ResolvedTool(spec, p, ToolOrigin.CLI, "--tool override")

        # 2. INGRID_TOOL_<NAME>
        env_path = self.env.get(spec.env_override)
        if env_path:
            p = usable(Path(env_path))
            if p:
                return ResolvedTool(spec, p, ToolOrigin.ENV, spec.env_override)
            self._policy_note(spec, f"{spec.env_override}={env_path} does not point at a usable {spec.exe or spec.id.value}")

        # 3. install-root env var (QUARTUS_ROOTDIR / QUESTA_HOME)
        if spec.root_env and spec.exe:
            root_val = self.env.get(spec.root_env)
            if root_val:
                rel = "/".join(filter(None, (spec.root_subdir, spec.exe)))
                p = usable(Path(root_val) / rel)
                if p:
                    return ResolvedTool(spec, p, ToolOrigin.ROOT_ENV, f"{spec.root_env}: {root_val}")

        # 4. ingrid.toml / ingrid.local.toml
        p = usable(self.file_overrides.get(spec.id))
        if p:
            return ResolvedTool(spec, p, ToolOrigin.CONFIG, "ingrid.toml override")

        # 5. repository-local locations
        for pattern in spec.repo_globs:
            for cand in _glob_candidates(self.root, pattern):
                violation = _policy_violation(cand, spec)
                if violation:
                    self._policy_note(spec, f"ignored {cand} (policy: must not come from '{violation}')")
                    continue
                p = usable(cand)
                if p:
                    return ResolvedTool(spec, p, ToolOrigin.REPO, pattern)

        # 6. vendor-default $HOME locations
        home = self.env.get("HOME")
        if home:
            for pattern in spec.home_globs:
                for cand in _glob_candidates(Path(home), pattern):
                    violation = _policy_violation(cand, spec)
                    if violation:
                        self._policy_note(spec, f"ignored {cand} (policy: must not come from '{violation}')")
                        continue
                    p = usable(cand)
                    if p:
                        rel = str(cand.relative_to(Path(home)))
                        return ResolvedTool(spec, p, ToolOrigin.HOME, f"~/{rel}")

        # 7. PATH lookup
        if spec.path_lookup and spec.exe:
            p = _which_on(spec.exe, self.env)
            if p is not None:
                violation = _policy_violation(p, spec)
                if violation:
                    self._policy_note(spec, f"ignored {p} from PATH (policy: must not come from '{violation}')")
                else:
                    return ResolvedTool(spec, p, ToolOrigin.PATH, "PATH")

        return ResolvedTool(spec, None, None)

    def _policy_note(self, spec: ToolSpec, note: str) -> None:
        self._policy_notes.setdefault(spec.id, note)

    def policy_note(self, tool_id: ToolId) -> str | None:
        self.resolve(tool_id)
        return self._policy_notes.get(tool_id)

    def resolve_argv(self, tool_id: ToolId) -> str:
        """Resolved command path as a string usable in a generated command."""
        resolved = self.resolve(tool_id)
        if resolved.path is None:
            raise NinjaPathError(f"tool {tool_id.value} is not resolved; cannot build a command")
        return str(resolved.path)

    # -- version probing ------------------------------------------------------

    def version(self, tool_id: ToolId) -> ToolVersion:
        cached = self._versions.get(tool_id)
        if cached is not None:
            return cached
        spec = SPECS[tool_id]
        resolved = self.resolve(tool_id)
        if resolved.path is None:
            ver = ToolVersion(None, "", "not found")
        elif tool_id is ToolId.PYTHON:
            ver = ToolVersion(sys.version.split()[0], sys.version)
        elif spec.version_file is not None and spec.is_dir:
            ver = self._version_from_file(resolved.path / spec.version_file)
        elif spec.version_via is not None:
            ver = self.version(spec.version_via)
        else:
            ver = self._probe(resolved)
        self._versions[tool_id] = ver
        return ver

    def _version_from_file(self, path: Path) -> ToolVersion:
        try:
            text = path.read_text().strip()
        except OSError as exc:
            return ToolVersion(None, "", f"cannot read {path}: {exc}")
        first = text.splitlines()[0] if text else ""
        return ToolVersion(first or None, text[:400])

    def _probe(self, resolved: ResolvedTool) -> ToolVersion:
        spec = resolved.spec
        if spec.version_args is None or resolved.path is None:
            return ToolVersion(None, "", "no probe configured")
        argv = [str(resolved.path), *spec.version_args]
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=30,
                env=dict(self.env),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ToolVersion(None, "", f"probe failed: {exc}")
        out = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0 and not out:
            return ToolVersion(None, out[:400], f"probe exited {proc.returncode}")
        first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        return ToolVersion(first or None, out[:400], None if proc.returncode == 0 else f"probe exited {proc.returncode}")

    # -- requirement queries --------------------------------------------------

    def requirement(self, tool_id: ToolId, target: TargetId) -> RequirementKind | None:
        return SPECS[tool_id].requirement(target)

    def tools_for_target(self, target: TargetId) -> list[tuple[ToolSpec, ResolvedTool, RequirementKind]]:
        rows = []
        for tool_id, spec in SPECS.items():
            kind = spec.requirement(target)
            if kind is None:
                continue
            rows.append((spec, self.resolve(tool_id), kind))
        return rows

    def missing_required(self, target: TargetId) -> list[tuple[ToolSpec, str]]:
        out = []
        for spec, resolved, kind in self.tools_for_target(target):
            if kind is RequirementKind.REQUIRED and not resolved.found:
                out.append((spec, resolved.detail))
        return out
