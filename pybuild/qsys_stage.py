"""Stage a Platform Designer ``.qsys`` file with the configured core PLL frequency.

Invoked by the Ninja ``QSYS_BASELINE`` staging step so ``core_clock_hz`` in
``build.py`` (rendered into ``build/generated/ingrid_platform.json``) drives
``core_pll.gui_output_clock_frequency0`` in the staged ``build/ghrd/*.qsys``
copy without modifying the tracked template under ``platform/ghrd/``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

_CORE_PLL_MODULE_RE = re.compile(
    r'(<module\b[^>]*\bname="core_pll"[^>]*>)(.*?)(</module>)',
    re.DOTALL,
)
_OUTCLK0_PARAM_RE = re.compile(
    r'(<parameter\s+name="gui_output_clock_frequency0"\s+value=")([^"]*)("\s*/>)'
)


def patch_qsys_core_pll_mhz(qsys_text: str, core_pll_mhz: str, *, module_name: str = "core_pll") -> str:
    """Return ``qsys_text`` with ``core_pll.gui_output_clock_frequency0`` set to ``core_pll_mhz``."""
    try:
        mhz_val = float(core_pll_mhz)
    except ValueError as exc:
        raise ValueError(f"invalid core PLL MHz value: {core_pll_mhz!r}") from exc
    if mhz_val <= 0:
        raise ValueError(f"core PLL MHz must be positive, got {core_pll_mhz!r}")

    mod_re = (
        _CORE_PLL_MODULE_RE
        if module_name == "core_pll"
        else re.compile(
            rf'(<module\b[^>]*\bname="{re.escape(module_name)}"[^>]*>)(.*?)(</module>)',
            re.DOTALL,
        )
    )
    matches = list(mod_re.finditer(qsys_text))
    if len(matches) != 1:
        raise ValueError(
            f"expected exactly one <module name=\"{module_name}\"> in QSys file, found {len(matches)}"
        )

    match = matches[0]
    header, body, footer = match.group(1), match.group(2), match.group(3)
    if 'kind="altera_pll"' not in header:
        raise ValueError(f"module {module_name!r} is not an altera_pll instance")

    param_matches = list(_OUTCLK0_PARAM_RE.finditer(body))
    if len(param_matches) != 1:
        raise ValueError(
            f"expected exactly one gui_output_clock_frequency0 parameter inside {module_name!r}, "
            f"found {len(param_matches)}"
        )

    patched_body = _OUTCLK0_PARAM_RE.sub(
        lambda m: f"{m.group(1)}{core_pll_mhz}{m.group(3)}",
        body,
        count=1,
    )
    patched = qsys_text[: match.start()] + header + patched_body + footer + qsys_text[match.end() :]

    # Verify the resulting QSys document is well-formed XML with the exact target value.
    root = ET.fromstring(patched)
    found = [
        param.attrib.get("value")
        for mod in root.findall("module")
        if mod.attrib.get("name") == module_name
        for param in mod.findall("parameter")
        if param.attrib.get("name") == "gui_output_clock_frequency0"
    ]
    if found != [core_pll_mhz]:
        raise ValueError(
            f"verification failed after patching {module_name}.gui_output_clock_frequency0: "
            f"expected [{core_pll_mhz!r}], got {found!r}"
        )
    return patched


def stage_qsys(src: Path, dest: Path, *, core_pll_mhz: str) -> Path:
    """Read ``src``, patch ``core_pll`` output frequency, and write ``dest``.

    The destination is only rewritten when the patched content actually
    changes, preserving mtime for unchanged git checkout/rebase inputs.
    """
    patched = patch_qsys_core_pll_mhz(src.read_text(), core_pll_mhz)
    from pybuild.ninja.emitter import write_if_changed

    write_if_changed(dest, patched)
    return dest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pybuild.qsys_stage",
        description="Stage a QSys file with core_pll frequency patched from build.py.",
    )
    ap.add_argument("--src", required=True, help="source .qsys template path")
    ap.add_argument("--dest", required=True, help="staged destination .qsys path")
    freq_group = ap.add_mutually_exclusive_group(required=True)
    freq_group.add_argument(
        "--platform-json",
        help="path to build/generated/ingrid_platform.json (reads core_pll_mhz)",
    )
    freq_group.add_argument(
        "--core-clock-mhz",
        help="explicit MHz string for core_pll.gui_output_clock_frequency0",
    )
    args = ap.parse_args(argv)

    if args.platform_json is not None:
        data = json.loads(Path(args.platform_json).read_text())
        core_pll_mhz = str(data["core_pll_mhz"])
    else:
        core_pll_mhz = args.core_clock_mhz

    stage_qsys(Path(args.src), Path(args.dest), core_pll_mhz=core_pll_mhz)
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    sys.exit(main())
