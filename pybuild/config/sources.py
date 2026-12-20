"""Pinned source checkout schema.

Source fetching is a separate, explicit command (``ingrid sources fetch``)
and never happens implicitly.  The project's actual pins (U-Boot, Linux)
live in the root ``build.py``; they are pinned by *resolved commit* (not by
a tag that could keep moving) and branch references are refused by design.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import PurePosixPath


class RefKind(enum.StrEnum):
    TAG = "tag"
    COMMIT = "commit"
    # Deliberately no BRANCH: mutable refs are refused by design.


@dataclass(frozen=True)
class PinnedRef:
    kind: RefKind
    value: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.kind.value} {self.value}"


def _commit(value: str) -> PinnedRef:
    return PinnedRef(RefKind.COMMIT, value)


@dataclass(frozen=True)
class SourceCheckout:
    """One pinned source tree.

    ``dest`` is repo-relative under ``build/src/`` (disposable, git-ignored).
    ``tag`` documents the upstream tag the commit was verified against (the
    commit is the actual pin).  ``mirror_env`` names an environment variable
    that may point at an existing local clone used purely for object reuse
    (``ingrid sources fetch`` adds a worktree/clone from it and never touches
    that mirror's checked-out branch).
    """

    name: str
    repo: str
    ref: PinnedRef
    dest: PurePosixPath  # repo-relative
    description: str
    tag: str | None = None
    mirror_env: str | None = None
    shallow: bool = True

    @property
    def is_resolved(self) -> bool:
        return self.repo is not None and self.ref is not None

    @property
    def dest_path(self) -> str:
        return str(self.dest)


def commit_ref(value: str) -> PinnedRef:
    """Typed helper for build.py: a pinned, immutable commit reference."""
    return _commit(value)
