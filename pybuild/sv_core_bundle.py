"""Deterministic bundle producer for the opt-in SystemVerilog core variant.

The GHRD's generated Spade HDL supplies not only the ``ingrid_spade_core``
shell but also the ``ingrid_uart``/``ingrid_clint`` peripheral modules needed
by the saved Platform Designer components.  The SystemVerilog reimplementation
therefore cannot replace that whole file.  Instead this producer:

1. renames the single ``ingrid_spade_core`` module definition in the generated
   HDL (failing loudly unless exactly one definition is found), leaving every
   peripheral module intact;
2. appends the ordered SV-core sources and the ``ingrid_spade_core`` alias.

Two outputs are written from two generated inputs: a Quartus-compatible bundle
(flattened identifiers) and a simulation bundle (unflattened identifiers).
Writes preserve mtime when content is unchanged, like the other pybuild
generator steps.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Sequence

from pybuild.ninja.emitter import write_if_changed

#: Boundary module name defined by the generated Spade HDL.
CORE_MODULE = "ingrid_spade_core"

#: Name used for the generated module inside SV-core bundles.  It must not
#: collide with the alias module that defines ``ingrid_spade_core``.
RENAMED_CORE_MODULE = "ingrid_spade_core_generated"

# Match only an actual module definition at the start of a declaration line.
# ``\b`` prevents matching suffix names such as ``ingrid_spade_core_dut``.
_MODULE_DEFINITION_RE = re.compile(
    r"(?m)^([ \t]*module[ \t]+)ingrid_spade_core\b"
)


class BundleError(ValueError):
    """Raised when the generated input does not have exactly one core module."""


def rename_generated_core(
    systemverilog: str, new_name: str = RENAMED_CORE_MODULE
) -> str:
    """Rename the one generated ``ingrid_spade_core`` module definition.

    Raises :class:`BundleError` if zero or more than one definition is found.
    Only the definition is renamed; references/peripheral modules are untouched
    and the generated module is not instantiated by the alias.
    """
    matches = list(_MODULE_DEFINITION_RE.finditer(systemverilog))
    if len(matches) != 1:
        locations = [systemverilog.count("\n", 0, m.start()) + 1 for m in matches]
        raise BundleError(
            f"expected exactly one {CORE_MODULE} module definition, found "
            f"{len(matches)} (lines: {locations})"
        )
    return _MODULE_DEFINITION_RE.sub(
        lambda match: match.group(1) + new_name, systemverilog, count=1
    )


def compose_bundle(
    generated_source: str,
    appended_sources: Sequence[str],
    *,
    new_name: str = RENAMED_CORE_MODULE,
) -> str:
    """Rename the generated core module and append ordered SV sources."""
    text = rename_generated_core(generated_source, new_name)
    if not text.endswith("\n"):
        text += "\n"
    for source in appended_sources:
        chunk = source if source.endswith("\n") else source + "\n"
        text += chunk
    return text


def build_bundle(
    quartus_source: Path,
    sim_source: Path,
    append_sources: Sequence[Path],
    quartus_output: Path,
    sim_output: Path,
    *,
    new_name: str = RENAMED_CORE_MODULE,
    check_peripherals: bool = True,
) -> tuple[bool, bool]:
    """Write Quartus and simulation bundles from their generated inputs.

    Returns the ``write_if_changed`` booleans (True when the output changed).
    """
    appended = [path.read_text(encoding="utf-8") for path in append_sources]
    quartus_text = compose_bundle(
        quartus_source.read_text(encoding="utf-8"), appended, new_name=new_name
    )
    sim_text = compose_bundle(
        sim_source.read_text(encoding="utf-8"), appended, new_name=new_name
    )
    if check_peripherals:
        for text in (quartus_text, sim_text):
            for module in ("ingrid_uart", "ingrid_clint"):
                if not re.search(rf"(?m)^[ \t]*module[ \t]+{module}\b", text):
                    raise BundleError(
                        f"bundle lost required peripheral module {module}"
                    )
    quartus_changed = write_if_changed(quartus_output, quartus_text)
    sim_changed = write_if_changed(sim_output, sim_text)
    return quartus_changed, sim_changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pybuild.sv_core_bundle",
        description=(
            "Rename the generated ingrid_spade_core module and append the "
            "SystemVerilog core sources for the opt-in SV-core variant."
        ),
    )
    parser.add_argument("--quartus-source", type=Path, required=True)
    parser.add_argument("--sim-source", type=Path, required=True)
    parser.add_argument("--output-quartus", type=Path, required=True)
    parser.add_argument("--output-sim", type=Path, required=True)
    parser.add_argument(
        "--rename-to",
        default=RENAMED_CORE_MODULE,
        help="new name for the generated core module (default: %(default)s)",
    )
    parser.add_argument(
        "sv_sources",
        nargs="+",
        type=Path,
        help="ordered SV-core sources appended after the renamed generated HDL",
    )
    args = parser.parse_args(argv)
    try:
        build_bundle(
            args.quartus_source,
            args.sim_source,
            args.sv_sources,
            args.output_quartus,
            args.output_sim,
            new_name=args.rename_to,
        )
    except BundleError as exc:
        print(f"sv-core bundle: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
