"""Rendering and idempotent writing of the Ninja manifest.

Every path that enters the manifest is validated (no whitespace, ``$``,
``:``, quotes or newlines -- Ninja's lexical limits), and every command is
built from argv lists with ``shlex`` so untrusted paths can never break
out of their argument position.  The file is only rewritten when its
content actually changes, so its mtime (and therefore Ninja's scheduling)
stays stable across no-op regenerations.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path, PurePosixPath

from pybuild.errors import NinjaPathError
from pybuild.ninja.model import (
    NinjaAlias,
    NinjaEdge,
    NinjaManifest,
    NinjaPool,
    NinjaRule,
)

_FORBIDDEN = (" ", "\t", "$", ":", '"', "'", "\n", "\r", "\\")


def esc_path(path: PurePosixPath | str) -> str:
    """Path literal for a Ninja build line (validated, not quoted)."""
    text = str(path)
    for bad in _FORBIDDEN:
        if bad in text:
            raise NinjaPathError(
                f"path '{text}' cannot be represented safely in the Ninja "
                f"manifest (contains {bad!r}); move the checkout or the "
                "offending file so paths have no spaces, '$' or ':'."
            )
    return text


def esc_value(text: str) -> str:
    """Escape a string used as a Ninja variable value (literal '$' -> '$$')."""
    return text.replace("$", "$$")


def shjoin(argv: list[str]) -> str:
    """Build an argument-safe command line from an argv list."""
    return shlex.join([str(a) for a in argv])


def shq(text: str | Path) -> str:
    """Shell-quote one argument."""
    return shlex.quote(str(text))


def shjoin(argv: list[str]) -> str:
    """Build an argument-safe command line from an argv list."""
    return shlex.join([str(a) for a in argv])


def _edge_command(edge: NinjaEdge) -> str:
    cmd = edge.command
    if edge.workdir is not None:
        cmd = f"{shjoin(['cd', str(edge.workdir)])} && {cmd}"
    return cmd


def render(manifest: NinjaManifest) -> str:
    lines: list[str] = []
    for line in manifest.header:
        lines.append(f"# {line}" if line else "#")
    lines.append("")
    lines.append(f"builddir = {esc_path(manifest.build_dir)}")
    lines.append("")

    for pool in manifest.pools:
        lines.append(f"pool {pool.name}")
        lines.append(f"  depth = {pool.depth}")
        lines.append("")
    for rule in manifest.rules:
        lines.append(f"rule {rule.name}")
        lines.append("  command = $cmd")
        # rule descriptions are our own constants and use intentional $out refs
        lines.append(f"  description = {rule.description}")
        if rule.generator:
            lines.append("  generator = 1")
        if rule.restat:
            lines.append("  restat = 1")
        lines.append("")

    for edge in manifest.edges:
        outs = " ".join(esc_path(o) for o in edge.outputs)
        build_line = f"build {outs}: {edge.rule}"
        if edge.inputs:
            build_line += " " + " ".join(esc_path(i) for i in edge.inputs)
        if edge.implicit:
            build_line += " | " + " ".join(esc_path(i) for i in edge.implicit)
        if edge.order_only:
            build_line += " || " + " ".join(esc_path(i) for i in edge.order_only)
        lines.append(build_line)
        lines.append(f"  cmd = {esc_value(_edge_command(edge))}")
        desc = edge.description or edge.rule
        lines.append(f"  description = {esc_value(desc)}")
        if edge.pool:
            lines.append(f"  pool = {edge.pool}")
        if edge.restat:
            lines.append("  restat = 1")
        lines.append("")

    for alias in manifest.aliases:
        deps = " ".join(esc_path(d) for d in alias.deps)
        lines.append(f"build {esc_path(alias.name)}: phony {deps}")
        lines.append("")

    if manifest.defaults:
        lines.append("default " + " ".join(esc_path(d) for d in manifest.defaults))
        lines.append("")
    return "\n".join(lines)


def write_if_changed(path: Path, content: str) -> bool:
    """Write only when content differs; return True when the file changed."""
    data = content.encode()
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return True
