"""User-facing error types.

Errors that reach the CLI are rendered as Rich panels instead of
tracebacks; the CLI commands catch :class:`IngridError` for that.
"""

from __future__ import annotations


class IngridError(Exception):
    """Base class for user-facing ingrid errors."""


class ProjectRootError(IngridError):
    """The working directory is not an ingrid_soc_reborn checkout."""


class ToolOverrideError(IngridError):
    """A ``--tool NAME=PATH`` override could not be parsed."""


class ToolConfigError(IngridError):
    """An ingrid.toml tool override file is invalid."""


class NinjaPathError(IngridError):
    """A path cannot be represented safely in the Ninja manifest."""


class SourceError(IngridError):
    """A pinned source checkout is invalid or missing."""
