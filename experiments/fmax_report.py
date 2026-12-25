#!/usr/bin/env python
"""Extract core-clock Fmax and fit/timing evidence from two GHRD builds.

Usage:  python experiments/fmax_report.py <spade_build_dir> <archived_sv_build_dir>

Prints, for the core clock (40 MHz PLL output driving ingrid_spade_core):
  - reported Fmax and restricted Fmax per timing corner (from the
    Timing Analyzer .sta.rpt Fmax summary section),
  - worst setup/hold slack for the core clock (from the .sta.rpt slack
    histogram / clock summary),
  - critical-path endpoint names, logic levels and data delay (from
    *_setup_paths.rpt and the .sta.rpt worst-case path),
  - fitter resource usage (ALMs, registers, M10K, DSP) and the fitter
    seed/settings echoed in the .fit.rpt.

This is a reporting helper for docs/16; it does not change any build.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def sta_files(build: Path) -> list[Path]:
    out = sorted(build.glob("output_files/*.sta.rpt"))
    return out or sorted(build.glob("*.sta.rpt"))


def fit_files(build: Path) -> list[Path]:
    out = sorted(build.glob("output_files/*.fit.rpt"))
    return out or sorted(build.glob("*.fit.rpt"))


def fmax_sections(text: str) -> str:
    """Return the Fmax summary sections (restricted + reported)."""
    chunks = []
    for marker in (
        "Restricted Fmax",
        "Reported Fmax",
    ):
        idx = 0
        while True:
            i = text.find(marker, idx)
            if i < 0:
                break
            start = text.rfind("\n", 0, max(0, i - 200))
            end = text.find("Clock", i + len(marker))
            chunks.append(text[max(start, i - 400):i + 3000])
            idx = i + len(marker)
            break  # one occurrence per section is enough
    return "\n\n".join(chunks)


def clock_fmax_rows(text: str) -> list[tuple[str, str, str, str, str]]:
    """Parse the Fmax summary table rows: (clock, corner, fmax, restricted, period)."""
    rows = []
    pattern = re.compile(
        r"^\s*(\S+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+(?:[\d.]+\s+){0,4}(\S+)",
        re.M,
    )
    for m in pattern.finditer(text):
        rows.append(m.groups())
    return rows


def worst_slack(text: str, clock_hint: str) -> str:
    lines = []
    for line in text.splitlines():
        if "Slack" in line and clock_hint in line:
            lines.append(line.strip())
    return "\n".join(lines[:8])


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    names = ("SPADE-BASELINE", "ARCHIVED-SV-TWIN")
    for name, arg in zip(names, sys.argv[1:3]):
        build = Path(arg)
        print(f"===== {name}: {build} =====")
        for sta in sta_files(build):
            text = read(sta)
            print(f"--- {sta.name} (Fmax sections) ---")
            sec = fmax_sections(text)
            print(sec if sec else "(no Fmax section found)")
        for fit in fit_files(build):
            text = read(fit)
            print(f"--- {fit.name} (resource usage excerpt) ---")
            i = text.find("Fitter Resource Usage Summary")
            if i >= 0:
                print(text[i:i + 3500])
            for key in ("SEED", "FITTING"):
                for line in text.splitlines():
                    if key in line and "=" in line:
                        print(line.strip())
                        break
        # setup path reports if present
        for rpt in sorted(build.glob("*setup_paths.rpt")):
            text = read(rpt)
            print(f"--- {rpt.name} (first path) ---")
            print(text[:2500])
        for rpt in sorted(build.glob("*clocks.rpt")):
            text = read(rpt)
            print(f"--- {rpt.name} (head) ---")
            print(text[:2000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
