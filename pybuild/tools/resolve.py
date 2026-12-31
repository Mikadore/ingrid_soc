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
import shlex
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pybuild.errors import NinjaPathError
from pybuild.tools.spec import (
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
    CONTAINER = "container"  # provided by the ingrid-image container
    BINFMT = "binfmt"  # kernel binfmt_misc handler
    DISTROBOX = "distrobox"  # reached through distrobox-host-exec


@dataclass(frozen=True)
class ResolvedTool:
    spec: ToolSpec
    path: Path | None
    origin: ToolOrigin | None
    detail: str = ""
    #: command prefix for wrapped invocations (e.g. distrobox-host-exec)
    argv_prefix: tuple[str, ...] = ()
    #: for tools provided by the ingrid-image container: the exe name inside it
    container_exe: str | None = None

    @property
    def found(self) -> bool:
        return self.path is not None or self.container_exe is not None

    def argv(self) -> tuple[str, ...]:
        """Full argv prefix to invoke this tool (argument-safe)."""
        if self.container_exe is not None:
            base: tuple[str, ...] = (self.container_exe,)
        elif self.path is not None:
            base = (str(self.path),)
        else:
            base = ()
        return (*self.argv_prefix, *base)


@dataclass(frozen=True)
class ToolVersion:
    version: str | None
    raw: str
    error: str | None = None


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def host_visible_path(path: Path) -> Path:
    """Translate a distrobox-mounted path to the host-visible one.

    Inside a distrobox the host filesystem appears under /run/host; commands
    forwarded to the host (distrobox-host-exec) must use the real host path.
    """
    text = str(path)
    marker = "/run/host/"
    if text.startswith(marker):
        return Path("/" + text[len(marker):])
    return path


#: batched probe of the container-provided tools; "id:exe|version" lines
_CONTAINER_PROBE_SCRIPT = (
    'PATH="$PATH:/usr/sbin:/sbin"\n'
    'for t in "mkimage|mkimage|-V" "dtc|dtc|--version" "sfdisk|sfdisk|--version" '
    '"sgdisk|sgdisk|--version" "parted|parted|--version" "dd|dd|--version" '
    '"mkfs.vfat|mkfs.vfat|" "mkfs.ext4|mkfs.ext4|-V" "mtools|mcopy|--version" '
    '"fakeroot|fakeroot|--version" "mmdebstrap|mmdebstrap|--version" '
    '"arm-linux-gnueabihf-gcc|arm-linux-gnueabihf-gcc|--version"; do\n'
    '  id="${t%%|*}"; rest="${t#*|}"; exe="${rest%%|*}"; vargs="${rest#*|}"\n'
    '  if command -v "$exe" >/dev/null 2>&1; then\n'
    '    v="$($exe $vargs 2>&1 | head -1)"\n'
    '    echo "$id:$exe|$v"\n'
    '  fi\n'
    'done'
)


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
    container_name: str = "localhost/ingrid-image"

    def __post_init__(self) -> None:
        if not self.env:
            self.env = dict(os.environ)
        self._resolved: dict[ToolId, ResolvedTool] = {}
        self._versions: dict[ToolId, ToolVersion] = {}
        self._policy_notes: dict[ToolId, str] = {}
        self._wrapped_versions: dict[ToolId, str] = {}
        self._container_probe: dict[ToolId, tuple[str, str | None]] | None = None

    # -- container batched probe ----------------------------------------------

    def _probe_container(self) -> dict[ToolId, tuple[str, str | None]]:
        """One batched probe of all container-provided tools (cached)."""
        if self._container_probe is not None:
            return self._container_probe
        self._container_probe = {}
        container = self.resolve(ToolId.CONTAINER_IMAGE)
        if container.path is None:
            return self._container_probe
        podman = self.resolve(ToolId.PODMAN)
        argv = [*podman.argv(), "run", "--rm", self.container_name,
                "sh", "-c", _CONTAINER_PROBE_SCRIPT]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=120,
                                  env=dict(self.env))
        except (OSError, subprocess.TimeoutExpired):
            return self._container_probe
        for line in (proc.stdout or "").splitlines():
            if ":" not in line:
                continue
            key, _, rest = line.partition(":")
            try:
                tool_id = ToolId(key)
            except ValueError:
                continue
            exe, _, version = rest.partition("|")
            self._container_probe[tool_id] = (exe.strip(), version.strip() or None)
        return self._container_probe

    def _resolve_container_image(self, spec: ToolSpec) -> ResolvedTool:
        podman = self.resolve(ToolId.PODMAN)
        if podman.path is None:
            self._policy_note(spec, "podman is missing; cannot check the toolchain container")
            return ResolvedTool(spec, None, None)
        argv = [*podman.argv(), "image", "inspect", self.container_name]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                                  env=dict(self.env))
        except (OSError, subprocess.TimeoutExpired):
            return ResolvedTool(spec, None, None)
        if proc.returncode != 0:
            return ResolvedTool(spec, None, None)
        return ResolvedTool(spec, Path(self.container_name), ToolOrigin.CONTAINER,
                            detail=f"podman image present ({self.container_name})")

    # -- resolution ---------------------------------------------------------

    def resolve(self, tool_id: ToolId) -> ResolvedTool:
        cached = self._resolved.get(tool_id)
        if cached is not None:
            return cached
        spec = SPECS[tool_id]
        resolved = self._resolve_spec(spec)
        self._resolved[tool_id] = resolved
        return resolved

    def resolve_host(self, tool_id: ToolId) -> ResolvedTool:
        """Resolve a tool strictly on the host (bypassing container_tool)."""
        spec = SPECS[tool_id]
        return self._resolve_spec_on_host(spec)

    def _resolve_spec(self, spec: ToolSpec) -> ResolvedTool:
        if spec.id is ToolId.PYTHON:
            return ResolvedTool(spec, Path(sys.executable), ToolOrigin.BUILTIN, "running interpreter")
        if spec.container_tool:
            container = self.resolve(ToolId.CONTAINER_IMAGE)
            if container.path is not None:
                return self._resolve_in_container(spec)
            # container missing: fall through to the full host resolution
            # order (env/root-env/config/repo/home/PATH), policy-checked
            return self._resolve_spec_on_host(spec)
        if spec.id is ToolId.CONTAINER_IMAGE:
            return self._resolve_container_image(spec)
        if spec.binfmt_handler:
            return self._resolve_binfmt(spec)
        return self._resolve_spec_on_host(spec)

    def _resolve_in_container(self, spec: ToolSpec) -> ResolvedTool:
        found = self._probe_container().get(spec.id)
        if found is None:
            return ResolvedTool(spec, None, None)
        exe, _version = found
        return ResolvedTool(spec, None, ToolOrigin.CONTAINER, container_exe=exe,
                            detail=f"{self.container_name}: {exe}")

    def _resolve_spec_on_host(self, spec: ToolSpec) -> ResolvedTool:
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
            for exe in (spec.exe, *spec.fallback_exes):
                p = _which_on(exe, self.env)
                if p is not None:
                    violation = _policy_violation(p, spec)
                    if violation:
                        self._policy_note(
                            spec,
                            f"ignored {p} from PATH (policy: must not come from '{violation}')",
                        )
                    else:
                        return ResolvedTool(spec, p, ToolOrigin.PATH, "PATH")
            # distrobox boundary: the tool may only exist on the host
            resolved = self._resolve_via_distrobox(spec)
            if resolved.found:
                return resolved

        return ResolvedTool(spec, None, None)

    def _resolve_via_distrobox(self, spec: ToolSpec) -> ResolvedTool:
        """Last resort: the binary may exist on the host but not in this
        namespace (running inside a distrobox)."""
        if not spec.path_lookup or not spec.exe or spec.version_args is None:
            return ResolvedTool(spec, None, None)
        wrapper = _which_on("distrobox-host-exec", self.env)
        if wrapper is None:
            return ResolvedTool(spec, None, None)
        for exe in (spec.exe, *spec.fallback_exes):
            try:
                probe = subprocess.run(
                    [str(wrapper), exe, *spec.version_args],
                    capture_output=True, text=True, timeout=60, env=dict(self.env),
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if probe.returncode == 0 and probe.stdout.strip():
                version = probe.stdout.strip().splitlines()[0]
                self._wrapped_versions[spec.id] = version
                return ResolvedTool(
                    spec, Path(exe), ToolOrigin.DISTROBOX,
                    detail=f"via distrobox-host-exec ({version})",
                    argv_prefix=(str(wrapper),),
                )
        return ResolvedTool(spec, None, None)

    def _resolve_container_tool(self, spec: ToolSpec) -> ResolvedTool:
        container = self.resolve(ToolId.CONTAINER_IMAGE)
        if container.path is None:
            # the container is missing: fall back to the host, policy-checked
            if spec.path_lookup and spec.exe:
                p = _which_on(spec.exe, self.env)
                if p is not None and not _policy_violation(p, spec):
                    return ResolvedTool(spec, p, ToolOrigin.PATH, "host fallback (container missing)")
            for pattern in spec.repo_globs:
                for cand in _glob_candidates(self.root, pattern):
                    if _policy_violation(cand, spec):
                        continue
                    if cand.is_file() and os.access(cand, os.X_OK):
                        return ResolvedTool(spec, cand, ToolOrigin.REPO, pattern)
            return ResolvedTool(spec, None, None)
        found = self._probe_container().get(spec.id)
        if found is None:
            return ResolvedTool(spec, None, None)
        exe, _version = found
        return ResolvedTool(spec, None, ToolOrigin.CONTAINER, container_exe=exe,
                            detail=f"{self.container_name}: {exe}")

    def _resolve_binfmt(self, spec: ToolSpec) -> ResolvedTool:
        handler = spec.binfmt_handler
        entry = Path("/proc/sys/fs/binfmt_misc") / handler
        if not entry.is_file():
            self._policy_note(spec, f"no binfmt_misc handler '{handler}' registered on this kernel")
            return ResolvedTool(spec, None, None)
        try:
            text = entry.read_text()
        except OSError as exc:
            self._policy_note(spec, f"cannot read binfmt entry: {exc}")
            return ResolvedTool(spec, None, None)
        interpreter = next((ln for ln in text.splitlines() if ln.startswith("interpreter ")), "")
        ipath = interpreter.partition(" ")[2].strip()
        detail = f"/proc/sys/fs/binfmt_misc/{handler} -> {ipath}"
        if ipath and Path(ipath).is_file():
            return ResolvedTool(spec, Path(ipath), ToolOrigin.BINFMT, detail=detail)
        if ipath and not Path(ipath).is_file() and Path(ipath).parent.exists():
            # the interpreter path is visible in this namespace but missing
            self._policy_note(spec, f"binfmt handler '{handler}' points at missing interpreter '{ipath}'")
            return ResolvedTool(spec, None, None)
        # The interpreter lives on the host filesystem, which this namespace
        # may not mount (e.g. inside a distrobox).  The kernel resolves it at
        # exec time on the host; the enabled handler is the check.
        return ResolvedTool(spec, Path(ipath), ToolOrigin.BINFMT, detail=detail)


    def _policy_note(self, spec: ToolSpec, note: str) -> None:
        self._policy_notes.setdefault(spec.id, note)

    def policy_note(self, tool_id: ToolId) -> str | None:
        self.resolve(tool_id)
        return self._policy_notes.get(tool_id)

    def resolve_argv(self, tool_id: ToolId) -> str:
        """Resolved command line prefix usable in a generated command."""
        resolved = self.resolve(tool_id)
        if not resolved.found:
            raise NinjaPathError(f"tool {tool_id.value} is not resolved; cannot build a command")
        return shjoin(resolved.argv())

    # -- version probing ------------------------------------------------------

    def version(self, tool_id: ToolId) -> ToolVersion:
        cached = self._versions.get(tool_id)
        if cached is not None:
            return cached
        spec = SPECS[tool_id]
        resolved = self.resolve(tool_id)
        if resolved.path is None and not resolved.container_exe:
            ver = ToolVersion(None, "", "not found")
        elif tool_id is ToolId.PYTHON:
            ver = ToolVersion(sys.version.split()[0], sys.version)
        elif spec.container_tool:
            entry = self._probe_container().get(tool_id)
            ver = ToolVersion(entry[1] if entry else None, "", None if entry else "not present in container")
        elif tool_id is ToolId.CONTAINER_IMAGE:
            ver = self._container_image_version()
        elif tool_id in self._wrapped_versions:
            ver = ToolVersion(self._wrapped_versions[tool_id], "", None)
        elif spec.version_file is not None and spec.is_dir:
            ver = self._version_from_file(resolved.path / spec.version_file)
        elif spec.version_via is not None:
            ver = self.version(spec.version_via)
        else:
            ver = self._probe(resolved)
        self._versions[tool_id] = ver
        return ver

    def _container_image_version(self) -> ToolVersion:
        podman = self.resolve(ToolId.PODMAN)
        argv = [*podman.argv(), "image", "inspect", "--format", "{{.Digest}} {{.Id}}", self.container_name]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=dict(self.env))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ToolVersion(None, "", f"probe failed: {exc}")
        first = next((ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()), "")
        return ToolVersion(first or None, first[:200])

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
