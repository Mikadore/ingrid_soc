"""Ordered RTL fileset schema (repo-relative paths, order matters).

This module defines only the typed :class:`FileSet` record.  The project's
actual filesets -- names, descriptions, ordered files, and Bender targets --
are the project description and live in the root ``build.py``; the loaded
``ProjectConfig.filesets`` mapping is the single instance the flow consumes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class FileSet:
    name: str
    description: str
    files: tuple[PurePosixPath, ...]  # repo-relative, ordered
    bender_target: str | None = None

    def as_paths(self) -> tuple[str, ...]:
        return tuple(str(p) for p in self.files)
