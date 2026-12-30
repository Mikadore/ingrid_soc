"""Typed Ninja manifest model (edges, aliases, pools, rules) and results."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from pybuild.tools.spec import TargetId


@dataclass(frozen=True)
class NinjaPool:
    name: str
    depth: int


@dataclass(frozen=True)
class NinjaRule:
    name: str
    description: str  # may reference $out
    generator: bool = False
    restat: bool = False


@dataclass(frozen=True)
class NinjaEdge:
    rule: str
    outputs: tuple[PurePosixPath, ...]  # repo-relative
    inputs: tuple[PurePosixPath, ...] = ()  # explicit
    implicit: tuple[PurePosixPath, ...] = ()
    order_only: tuple[PurePosixPath, ...] = ()
    command: str = ""  # shell-quoted argv string, run from the repo root
    workdir: PurePosixPath | None = None  # repo-relative cwd prefix (cd && ...)
    description: str = ""
    pool: str | None = None
    restat: bool = False

    @property
    def primary_output(self) -> PurePosixPath:
        return self.outputs[0]


@dataclass(frozen=True)
class NinjaAlias:
    name: str
    deps: tuple[str, ...]  # alias names and/or repo-relative paths


@dataclass(frozen=True)
class NinjaManifest:
    header: tuple[str, ...]
    build_dir: PurePosixPath
    pools: tuple[NinjaPool, ...]
    rules: tuple[NinjaRule, ...]
    edges: tuple[NinjaEdge, ...]
    aliases: tuple[NinjaAlias, ...]
    defaults: tuple[str, ...]


class BlockerKind(enum.StrEnum):
    MISSING_TOOL = "missing-tool"
    UNRESOLVED_DECISION = "unresolved-decision"
    SOURCE_NOT_FETCHED = "source-not-fetched"
    MISSING_INPUT = "missing-input"
    NOT_IMPLEMENTED = "not-implemented"


@dataclass(frozen=True)
class Blocker:
    kind: BlockerKind
    message: str
    remedy: str = ""


@dataclass(frozen=True)
class TargetResult:
    """Readiness of one logical build target (displayed, never faked)."""

    name: str
    group: TargetId | None
    description: str
    ready: bool
    in_group_alias: bool = True  # part of the group's aggregate alias?
    outputs: tuple[str, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    ninja_target: str | None = None  # alias name when ready

    @property
    def state(self) -> str:
        return "ready" if self.ready else "blocked"


@dataclass(frozen=True)
class GenerationResult:
    path: PurePosixPath
    changed: bool
    content: str
    targets: dict[str, TargetResult] = field(default_factory=dict)
    aliases: tuple[str, ...] = ()
    edge_count: int = 0
    notes: tuple[str, ...] = ()
