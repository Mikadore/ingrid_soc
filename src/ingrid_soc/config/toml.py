"""ingrid.toml / ingrid.local.toml override files (optional).

Only ``[tools]`` is understood in version one: an explicit ``<tool-id> =
"/abs/or/rel/path"`` mapping into a strongly typed ``dict[ToolId, Path]``.
Unknown keys are rejected loudly (never silently ignored) and the valid
tool ids are listed in the error.  ``ingrid.toml`` is meant to be
committed; ``ingrid.local.toml`` is machine-local (git-ignored) and wins.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from ingrid_soc.errors import ToolConfigError
from ingrid_soc.tools.spec import SPECS, ToolId


@dataclass(frozen=True)
class ToolOverrides:
    tools: dict[ToolId, Path]
    sources: tuple[str, ...] = ()  # file paths the values came from


def _parse_one(data: dict, path: Path, tools: dict[ToolId, Path]) -> None:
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
        tools[tool_id] = Path(value).expanduser()


def load_tool_overrides(root: Path) -> ToolOverrides:
    tools: dict[ToolId, Path] = {}
    sources: list[str] = []
    for name in ("ingrid.toml", "ingrid.local.toml"):
        path = root / name
        if not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ToolConfigError(f"{path}: invalid TOML: {exc}") from None
        _parse_one(data, path, tools)
        sources.append(str(path))
    if not tools and not sources:
        # Also accept an ingrid.toml with no [tools] section: nothing to do.
        pass
    return ToolOverrides(tools=tools, sources=tuple(sources))


def tool_override_is_configured(root: Path) -> bool:
    return (root / "ingrid.toml").is_file() or (root / "ingrid.local.toml").is_file()


_ = SPECS  # (registry import keeps spec/registry in one dependency chain)
