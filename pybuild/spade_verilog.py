"""Prepare Swim-generated SystemVerilog for the Quartus parser.

Spade emits escaped module identifiers such as ``\\std::conv::...``. These
are valid Verilog identifiers, but Quartus 25.1 parses ``::`` as a scope
operator even inside an escaped identifier. For the Quartus input only, this
module maps each scoped escaped identifier to a deterministic flat identifier.
The original Swim output remains the source for Bender and simulation.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from pybuild.ninja.emitter import write_if_changed

_ESCAPED_IDENTIFIER = re.compile(r"\\([^\s]+)")


def flatten_scoped_identifier(identifier: str) -> str:
    """Return a legal, collision-free flat name for a scoped identifier."""
    if "::" not in identifier:
        return identifier
    encoded = "_".join(f"{byte:02x}" for byte in identifier.encode("utf-8"))
    return f"spade_scoped_{encoded}"


def flatten_scoped_identifiers(systemverilog: str) -> str:
    """Flatten escaped identifiers containing ``::`` in generated RTL."""

    def replace(match: re.Match[str]) -> str:
        identifier = match.group(1)
        flat = flatten_scoped_identifier(identifier)
        return flat if flat != identifier else match.group(0)

    return _ESCAPED_IDENTIFIER.sub(replace, systemverilog)


def write_quartus_verilog(source: Path, output: Path) -> bool:
    """Render a Quartus-compatible copy, preserving its mtime on no-op runs."""
    text = source.read_text(encoding="utf-8")
    return write_if_changed(output, flatten_scoped_identifiers(text))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pybuild.spade_verilog",
        description="Flatten scoped identifiers in the Quartus copy of Spade RTL.",
    )
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    write_quartus_verilog(args.source, args.output)
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
