"""ingrid.toml / ingrid.local.toml override files (optional).

Understood sections (everything unknown is rejected loudly, never silently
ignored -- the error lists the valid keys):

``[tools]``
    ``<tool-id> = "/abs/or/rel/path"`` -- typed ``dict[ToolId, Path]``.

``[image.credentials]``
    ``root_password_hash`` (a crypt(3) hash string) and/or
    ``root_authorized_keys`` (repo-local path to an OpenSSH .pub file).
    Both are consumed at build time only; ``ingrid.local.toml`` is
    git-ignored so nothing shared is baked into the repository.  A build
    without either value refuses to produce an image.

``[sources.<name>]``
    ``mirror = "/path"`` -- an existing local git clone used purely for
    object reuse when fetching (e.g. a full torvalds checkout providing
    the base history for a stable point-release worktree).  Never
    modified beyond adding a remote/tag/worktree.

``ingrid.toml`` is meant to be committed; ``ingrid.local.toml`` is
machine-local (git-ignored) and wins.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ingrid_soc.config.image import ImageCredentials
from ingrid_soc.errors import ToolConfigError
from ingrid_soc.tools.spec import ToolId

_OVERRIDE_FILES = ("ingrid.toml", "ingrid.local.toml")


@dataclass
class BuildOverrides:
    tools: dict[ToolId, Path] = field(default_factory=dict)
    credentials: ImageCredentials = field(default_factory=ImageCredentials)
    source_mirrors: dict[str, Path] = field(default_factory=dict)
    sources: tuple[str, ...] = ()  # files the values came from


def _parse_tools(data: dict, path: Path, out: BuildOverrides) -> None:
    section = data.get("tools")
    if section is None:
        return
    if not isinstance(section, dict):
        raise ToolConfigError(f"{path}: [tools] must be a table of <tool-id> = path")
    for key, value in section.items():
        try:
            tool_id = ToolId(key)
        except ValueError:
            valid = ", ".join(sorted(t.value for t in ToolId))
            raise ToolConfigError(f"{path}: unknown tool id '{key}' (valid: {valid})") from None
        if not isinstance(value, str) or not value.strip():
            raise ToolConfigError(f"{path}: tools.{key} must be a path string")
        out.tools[tool_id] = Path(value).expanduser()


def _parse_credentials(data: dict, path: Path, out: BuildOverrides) -> None:
    section = (data.get("image") or {}).get("credentials")
    if section is None:
        return
    if not isinstance(section, dict):
        raise ToolConfigError(f"{path}: [image.credentials] must be a table")
    known = {"root_password_hash", "root_authorized_keys"}
    for key, value in section.items():
        if key not in known:
            raise ToolConfigError(
                f"{path}: unknown image.credentials key '{key}' (valid: {', '.join(sorted(known))})"
            )
        if not isinstance(value, str) or not value.strip():
            raise ToolConfigError(f"{path}: image.credentials.{key} must be a non-empty string")
    pw = section.get("root_password_hash")
    keys = section.get("root_authorized_keys")
    creds = ImageCredentials(
        root_password_hash=pw,
        root_authorized_keys=PurePosixPath(keys) if keys else None,
    )
    out.credentials = creds


def _parse_sources(data: dict, path: Path, out: BuildOverrides) -> None:
    section = data.get("sources")
    if section is None:
        return
    if not isinstance(section, dict):
        raise ToolConfigError(f"{path}: [sources.<name>] must be tables with a 'mirror' key")
    for name, table in section.items():
        if not isinstance(table, dict) or "mirror" not in table:
            raise ToolConfigError(f"{path}: sources.{name} must be a table with a 'mirror' key")
        value = table["mirror"]
        if not isinstance(value, str) or not value.strip():
            raise ToolConfigError(f"{path}: sources.{name}.mirror must be a path string")
        out.source_mirrors[name] = Path(value).expanduser()


def load_build_overrides(root: Path) -> BuildOverrides:
    out = BuildOverrides()
    for name in _OVERRIDE_FILES:
        path = root / name
        if not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ToolConfigError(f"{path}: invalid TOML: {exc}") from None
        _parse_tools(data, path, out)
        _parse_credentials(data, path, out)
        _parse_sources(data, path, out)
        out.sources += (str(path),)
    return out


def load_tool_overrides(root: Path) -> dict[ToolId, Path]:
    return load_build_overrides(root).tools


def tool_override_is_configured(root: Path) -> bool:
    return (root / "ingrid.toml").is_file() or (root / "ingrid.local.toml").is_file()
