"""Typed configuration: board, filesets, sources, decisions, project."""

from ingrid_soc.config.board import BoardConfig, HpsConfig
from ingrid_soc.config.decisions import ALL_DECISIONS, Decision, DecisionId
from ingrid_soc.config.filesets import ALL_FILESETS, FileSet, fileset
from ingrid_soc.config.project import (
    ProjectConfig,
    find_project_root,
    is_project_root,
    load_project,
)
from ingrid_soc.config.sources import ALL_SOURCES, PinnedRef, RefKind, SourceCheckout
from ingrid_soc.config.toml import ToolOverrides, load_tool_overrides

__all__ = [
    "ALL_DECISIONS",
    "ALL_FILESETS",
    "ALL_SOURCES",
    "BoardConfig",
    "Decision",
    "DecisionId",
    "FileSet",
    "HpsConfig",
    "PinnedRef",
    "ProjectConfig",
    "RefKind",
    "SourceCheckout",
    "ToolOverrides",
    "fileset",
    "find_project_root",
    "is_project_root",
    "load_project",
    "load_tool_overrides",
]
