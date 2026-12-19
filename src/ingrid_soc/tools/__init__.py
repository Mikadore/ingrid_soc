"""Tool discovery: specifications, resolution, version probing."""

from ingrid_soc.tools.resolve import (
    ResolvedTool,
    ToolInventory,
    ToolOrigin,
    ToolVersion,
)
from ingrid_soc.tools.spec import (
    RequirementKind,
    SPECS,
    TargetId,
    ToolId,
    ToolSpec,
)

__all__ = [
    "RequirementKind",
    "ResolvedTool",
    "SPECS",
    "TargetId",
    "ToolId",
    "ToolInventory",
    "ToolOrigin",
    "ToolSpec",
    "ToolVersion",
]
