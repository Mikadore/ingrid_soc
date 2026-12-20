"""Typed configuration schema: board, filesets, maps, sources, decisions, project.

The values that instantiate these records are the project description and
live in the root ``build.py``; pybuild provides the schema and the loader
(:func:`load_project`, which executes ``build.py``).
"""

from pybuild.config.board import BoardConfig, HpsConfig
from pybuild.config.decisions import ALL_DECISIONS, Decision, DecisionId
from pybuild.config.filesets import FileSet
from pybuild.config.maps import MapsConfig, MemoryRegionSpec, RegisterSpec
from pybuild.config.project import (
    ProjectConfig,
    find_project_root,
    is_project_root,
    load_project,
)
from pybuild.config.sources import PinnedRef, RefKind, SourceCheckout
from pybuild.config.toml import BuildOverrides, load_build_overrides, load_tool_overrides

__all__ = [
    "ALL_DECISIONS",
    "BoardConfig",
    "BuildOverrides",
    "Decision",
    "DecisionId",
    "FileSet",
    "HpsConfig",
    "MapsConfig",
    "MemoryRegionSpec",
    "PinnedRef",
    "ProjectConfig",
    "RefKind",
    "RegisterSpec",
    "SourceCheckout",
    "find_project_root",
    "is_project_root",
    "load_build_overrides",
    "load_project",
    "load_tool_overrides",
]
