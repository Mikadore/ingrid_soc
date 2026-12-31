#!/usr/bin/env python3
"""Validate physical-board CoreMark runs and update the Ingrid CoreMark scoreboard.

Computes exact floating-point CoreMark, CoreMark/MHz (both at configured 50 MHz
and observed calibrated core clock), CPI, MIPS, and instructions/iteration,
then upserts the summary into `experiments/coremark/scoreboard.{json,csv}`.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXP_DIR = Path(__file__).resolve().parent

EXPECTED_2K_PERF = {
    "coremark_size": 666,
    "seedcrc": "0xe9f5",
    "crclist": "0xe714",
    "crcmatrix": "0x1fd7",
    "crcstate": "0x8e3a",
}

CSV_FIELDS = [
    "recorded_utc",
    "git_commit",
    "label",
    "mode",
    "bitstream_rbf_sha256",
    "asm_checksum",
    "payload_sha256",
    "payload_size_bytes",
    "coremark_tag",
    "coremark_commit",
    "compiler_version",
    "compiler_flags",
    "memory_location",
    "configured_clock_mhz",
    "observed_clock_mhz",
    "reps",
    "iterations",
    "median_cycles",
    "min_cycles",
    "max_cycles",
    "median_instret",
    "instret_per_iter",
    "median_cpi",
    "cycle_minus_time_min",
    "cycle_minus_time_max",
    "median_elapsed_s_obs",
    "coremark_score_cfg",
    "coremark_per_mhz_cfg",
    "coremark_score_obs",
    "coremark_per_mhz_obs",
    "mips_obs",
    "seedcrc",
    "crclist",
    "crcmatrix",
    "crcstate",
    "crcfinal",
    "raw_json_path",
]


def git_head() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def summarize_mode_runs(
    runs: list[dict],
    board: dict,
    git_commit: str,
    label: str,
    asm_checksum: str,
    observed_clock_hz: float,
    coremark_tag: str,
    coremark_commit: str,
    raw_json_rel: str,
) -> dict:
    mode = runs[0]["mode"]
    for r in runs:
        p = r["parsed"]
        if not p["validated"] or p["errors_detected"]:
            raise RuntimeError(f"Unvalidated CoreMark run in {mode}-mode rep {r['rep_idx']}")
        for k, exp in EXPECTED_2K_PERF.items():
            if p[k] != exp:
                raise RuntimeError(f"CoreMark {k} mismatch: got {p[k]!r}, expected {exp!r}")
        if r["d_cycle"] / float(r["telemetry"]["ticks_per_sec_cfg"]) < 10.0:
            raise RuntimeError("CoreMark run duration < 10.0 s (invalid per EEMBC rules)")

    cfg_hz = float(runs[0]["telemetry"]["ticks_per_sec_cfg"])
    iters = runs[0]["parsed"]["iterations"]
    if any(r["parsed"]["iterations"] != iters for r in runs):
        raise RuntimeError("Mismatched iteration counts across repetitions")

    cycles = [r["d_cycle"] for r in runs]
    instrets = [r["d_instret"] for r in runs]
    ct_diffs = [r["cycle_minus_time"] for r in runs]
    crcfinals = sorted({r["parsed"]["crcfinal"] for r in runs})
    if len(crcfinals) != 1:
        raise RuntimeError(f"Inconsistent crcfinal across runs: {crcfinals}")

    med_cyc = float(statistics.median(cycles))
    med_ins = float(statistics.median(instrets))
    med_sec_cfg = med_cyc / cfg_hz
    med_sec_obs = med_cyc / observed_clock_hz
    cm_cfg = iters / med_sec_cfg
    cm_obs = iters / med_sec_obs

    return {
        "recorded_utc": board["timestamp_utc"],
        "git_commit": git_commit,
        "label": label,
        "mode": mode,
        "bitstream_rbf_sha256": board["boot_rbf_sha256"],
        "asm_checksum": asm_checksum,
        "payload_sha256": runs[0]["payload_sha256"],
        "payload_size_bytes": runs[0]["payload_size_bytes"],
        "coremark_tag": coremark_tag,
        "coremark_commit": coremark_commit,
        "compiler_version": runs[0]["parsed"]["compiler_version"],
        "compiler_flags": runs[0]["parsed"]["compiler_flags"],
        "memory_location": runs[0]["parsed"]["memory_location"],
        "configured_clock_mhz": round(cfg_hz / 1e6, 6),
        "observed_clock_mhz": round(observed_clock_hz / 1e6, 6),
        "reps": len(runs),
        "iterations": iters,
        "median_cycles": int(round(med_cyc)),
        "min_cycles": min(cycles),
        "max_cycles": max(cycles),
        "median_instret": int(round(med_ins)),
        "instret_per_iter": round(med_ins / iters, 2),
        "median_cpi": round(med_cyc / med_ins, 4),
        "cycle_minus_time_min": min(ct_diffs),
        "cycle_minus_time_max": max(ct_diffs),
        "median_elapsed_s_obs": round(med_sec_obs, 4),
        "coremark_score_cfg": round(cm_cfg, 4),
        "coremark_per_mhz_cfg": round(cm_cfg / (cfg_hz / 1e6), 6),
        "coremark_score_obs": round(cm_obs, 4),
        "coremark_per_mhz_obs": round(cm_obs / (observed_clock_hz / 1e6), 6),
        "mips_obs": round((med_ins / med_sec_obs) / 1e6, 4),
        "seedcrc": runs[0]["parsed"]["seedcrc"],
        "crclist": runs[0]["parsed"]["crclist"],
        "crcmatrix": runs[0]["parsed"]["crcmatrix"],
        "crcstate": runs[0]["parsed"]["crcstate"],
        "crcfinal": crcfinals[0],
        "raw_json_path": raw_json_rel,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Validate CoreMark board results and update scoreboard.")
    ap.add_argument("--input", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, default=ROOT / "build" / "coremark" / "manifest.json")
    ap.add_argument("--analysis", type=Path, default=ROOT / "experiments/board-perf-baseline/results/analysis.json")
    ap.add_argument("--timing", type=Path, default=ROOT / "experiments/board-perf-baseline/results/quartus_4fa3e0d_timing.json")
    ap.add_argument("--label", default="baseline-4fa3e0d-uncached-ddr3")
    ap.add_argument("--scoreboard-dir", type=Path, default=EXP_DIR)
    args = ap.parse_args()

    bundle = json.loads(args.input.read_text(encoding="utf-8"))
    manifest = json.loads(args.manifest.read_text(encoding="utf-8")) if args.manifest.is_file() else {}
    analysis = json.loads(args.analysis.read_text(encoding="utf-8")) if args.analysis.is_file() else {}
    timing = json.loads(args.timing.read_text(encoding="utf-8")) if args.timing.is_file() else {}

    default_cfg_hz = float(bundle["runs"][0]["telemetry"]["ticks_per_sec_cfg"]) if bundle.get("runs") else 50_000_000.0
    observed_hz = analysis.get("derived", {}).get("observed_clock_hz_median", default_cfg_hz)
    asm_checksum = timing.get("asm_checksum", "unknown")
    cm_tag = manifest.get("upstream", {}).get("tag", "v1.02")
    cm_commit = manifest.get("upstream", {}).get("commit", "96a71e474305e2ba177bcc5427a46f5429582bc8")
    commit = git_head()

    try:
        raw_rel = str(args.input.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        raw_rel = str(args.input)

    by_mode: dict[str, list[dict]] = {}
    for r in bundle["runs"]:
        by_mode.setdefault(r["mode"], []).append(r)

    new_entries = [
        summarize_mode_runs(
            runs,
            bundle["board"],
            commit,
            args.label,
            asm_checksum,
            observed_hz,
            cm_tag,
            cm_commit,
            raw_rel,
        )
        for _, runs in sorted(by_mode.items())
    ]

    sb_json = args.scoreboard_dir / "scoreboard.json"
    sb_csv = args.scoreboard_dir / "scoreboard.csv"
    existing: list[dict] = json.loads(sb_json.read_text(encoding="utf-8")) if sb_json.is_file() else []

    def entry_key(e: dict) -> tuple[str, str, str, str]:
        return (e["git_commit"], e["bitstream_rbf_sha256"], e["mode"], e["payload_sha256"])

    merged = {entry_key(e): e for e in existing}
    for e in new_entries:
        merged[entry_key(e)] = e
    ordered = list(merged.values())

    sb_json.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")
    with sb_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(ordered)

    print("=== COREMARK SCOREBOARD UPDATE ===")
    for e in new_entries:
        print(
            f"  [{e['mode']}-mode] {e['label']}: "
            f"CoreMark={e['coremark_score_obs']:.4f} ({e['coremark_per_mhz_obs']:.6f} CM/MHz @ {e['observed_clock_mhz']:.6f} MHz) | "
            f"cfg{e['configured_clock_mhz']:.1f}MHz={e['coremark_score_cfg']:.4f} ({e['coremark_per_mhz_cfg']:.6f} CM/MHz) | "
            f"iters={e['iterations']} in {e['median_elapsed_s_obs']:.3f}s | "
            f"CPI={e['median_cpi']:.4f} ({e['mips_obs']:.3f} MIPS) | "
            f"ins/iter={e['instret_per_iter']:.1f} | "
            f"crcfinal={e['crcfinal']} | c-t=[{e['cycle_minus_time_min']},{e['cycle_minus_time_max']}]"
        )
    print(f"Scoreboard saved ({len(ordered)} entries): {sb_json}, {sb_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
