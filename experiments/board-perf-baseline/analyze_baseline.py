#!/usr/bin/env python3
"""Analyze raw physical-board benchmark JSON and emit CSVs + summary tables.

Computes exact median, p5, p95, min, max, stdev, raw & overhead-adjusted CPI,
cycle-vs-time cross-check, ops/s, bytes/s, PR #73 ordering decompositions,
BRAM-vs-DDR3 ratios, and S-mode-vs-M-mode comparisons.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_JSON = REPO_ROOT / "build" / "generated" / "ingrid_platform.json"


def _load_configured_clock_hz(bundle: dict) -> float:
    for key in ("configured_clock_hz", "core_clock_hz"):
        val = bundle.get("board", {}).get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    if PLATFORM_JSON.is_file():
        meta = json.loads(PLATFORM_JSON.read_text(encoding="utf-8"))
        val = meta.get("core_clock_hz")
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    return 50_000_000.0

CASE_META: dict[int, tuple[str, str, str]] = {
    0: ("empty_direct", "0_envelope", "Back-to-back csrr cycle/instret/time"),
    1: ("empty_call", "0_envelope", "Harness envelope: readCounters + call/ret + readCounters"),

    10: ("int_alu_dep", "1_integer", "Dependent 8-op RV64I ALU chain x128 (1024 ops)"),
    11: ("int_alu_indep", "1_integer", "Independent 8-way RV64I ALU lanes x128 (1024 ops)"),
    12: ("int_shift_logic", "1_integer", "Dependent shift/logic/slt chain x128 (1280 ops)"),
    13: ("branch_taken", "1_integer", "Always-taken conditional branches x256 (1024 body branches)"),
    14: ("branch_not_taken", "1_integer", "Never-taken conditional branches x256 (1024 body branches)"),

    20: ("mul_low", "2_mul_div_zbb", "RV64M mul + mulw x64 (512 ops)"),
    21: ("mul_high", "2_mul_div_zbb", "RV64M mulh/mulhu/mulhsu x64 (512 ops)"),
    22: ("div_rem_64", "2_mul_div_zbb", "RV64M non-zero 64-bit div/divu/rem/remu x64 (256 ops)"),
    23: ("div_rem_32", "2_mul_div_zbb", "RV64M non-zero 32-bit divw/divuw/remw/remuw x64 (256 ops)"),
    24: ("div_by_zero", "2_mul_div_zbb", "RV64M div/divu/rem/remu zero-divisor fast path x64 (256 ops)"),
    25: ("zbb_count_perm", "2_mul_div_zbb", "Zbb clz/ctz/cpop/rev8/orc.b/clzw/ctzw/cpopw x128 (1024 ops)"),
    26: ("zbb_rot_logic_minmax", "2_mul_div_zbb", "Zbb rol/ror/rori/andn/orn/xnor/min/maxu/sext.b/zext.h x100 (1000 ops)"),

    30: ("mem_bram_read_256B", "3_memory_bram", "BRAM seq 64b read 256 B (4x unrolled)"),
    31: ("mem_bram_read_1KiB", "3_memory_bram", "BRAM seq 64b read 1 KiB (4x unrolled)"),
    32: ("mem_bram_write_256B", "3_memory_bram", "BRAM seq 64b write 256 B (4x unrolled)"),
    33: ("mem_bram_write_1KiB", "3_memory_bram", "BRAM seq 64b write 1 KiB (4x unrolled)"),
    34: ("mem_bram_copy_512B", "3_memory_bram", "BRAM seq 64b copy 512 B (1024 B R+W)"),
    35: ("mem_bram_checksum_1KiB", "3_memory_bram", "BRAM seq 64b read + rotate-XOR checksum 1 KiB"),
    36: ("mem_bram_stride_64B", "3_memory_bram", "BRAM strided 64b read (64 B stride x16 = 128 B)"),

    40: ("mem_ddr_read_1KiB", "3_memory_ddr", "DDR3 seq 64b read 1 KiB (4x unrolled)"),
    41: ("mem_ddr_write_1KiB", "3_memory_ddr", "DDR3 seq 64b write 1 KiB (4x unrolled)"),
    42: ("mem_ddr_copy_512B", "3_memory_ddr", "DDR3 seq 64b copy 512 B (1024 B R+W)"),
    43: ("mem_ddr_checksum_1KiB", "3_memory_ddr", "DDR3 seq 64b read + rotate-XOR checksum 1 KiB"),
    44: ("mem_ddr_read_16KiB", "3_memory_ddr", "DDR3 seq 64b read 16 KiB (4x unrolled)"),
    45: ("mem_ddr_read_64KiB", "3_memory_ddr", "DDR3 seq 64b read 64 KiB (4x unrolled)"),
    46: ("mem_ddr_write_16KiB", "3_memory_ddr", "DDR3 seq 64b write 16 KiB (4x unrolled)"),
    47: ("mem_ddr_write_64KiB", "3_memory_ddr", "DDR3 seq 64b write 64 KiB (4x unrolled)"),
    48: ("mem_ddr_copy_16KiB", "3_memory_ddr", "DDR3 seq 64b copy 16 KiB (32 KiB R+W)"),
    49: ("mem_ddr_copy_64KiB", "3_memory_ddr", "DDR3 seq 64b copy 64 KiB (128 KiB R+W)"),
    50: ("mem_ddr_checksum_64KiB", "3_memory_ddr", "DDR3 seq 64b read + rotate-XOR checksum 64 KiB"),
    51: ("mem_ddr_stride_32B", "3_memory_ddr", "DDR3 strided 64b read (32 B line stride x256 = 2 KiB)"),
    52: ("mem_ddr_stride_4KiB", "3_memory_ddr", "DDR3 strided 64b read (4 KiB bank stride x256 across 1 MiB = 2 KiB)"),
    53: ("mem_ddr_scatter_read", "3_memory_ddr", "DDR3 scattered pointer-chase 64b read x256 across 1 MiB (2 KiB)"),

    59: ("fence_noop", "4_atomics_ordering", "Control: empty loop x64 without fence (isolates fence_clean)"),
    60: ("fence_clean", "4_atomics_ordering", "fence rw, rw x64 with clean DDR (dirty_bank_mask == 0)"),
    61: ("store1_nofence", "4_atomics_ordering", "Control: 1 DDR store x64 WITHOUT fence"),
    62: ("store1_fence", "4_atomics_ordering", "1 DDR store (1 dirty bank) + fence rw, rw x64"),
    63: ("store8_nofence", "4_atomics_ordering", "Control: 8-bank DDR stores x16 WITHOUT fence"),
    64: ("store8_fence", "4_atomics_ordering", "8-bank DDR stores (dirty_bank_mask=0xFF) + fence rw, rw x16"),
    65: ("ddr_lrsc_relaxed", "4_atomics_ordering", "DDR3 lr.d + sc.d (relaxed) x64"),
    66: ("ddr_lrsc_aq", "4_atomics_ordering", "DDR3 lr.d.aq + sc.d x64"),
    67: ("ddr_lrsc_rl", "4_atomics_ordering", "DDR3 lr.d + sc.d.rl x64"),
    68: ("ddr_lrsc_aqrl", "4_atomics_ordering", "DDR3 lr.d.aqrl + sc.d.aqrl x64"),
    69: ("ddr_sc_fail", "4_atomics_ordering", "DDR3 unreserved sc.d (always fails) x64"),
    70: ("ddr_amoadd_relaxed", "4_atomics_ordering", "DDR3 amoadd.d (relaxed) x64"),
    71: ("ddr_amoadd_aq", "4_atomics_ordering", "DDR3 amoadd.d.aq x64"),
    72: ("ddr_amoadd_rl", "4_atomics_ordering", "DDR3 amoadd.d.rl x64"),
    73: ("ddr_amoadd_aqrl", "4_atomics_ordering", "DDR3 amoadd.d.aqrl x64"),
    74: ("ddr_amo_mixed", "4_atomics_ordering", "DDR3 mixed amoswap.d/amoxor.d/amoor.d/amominu.w x32 (128 ops)"),
    75: ("bram_lrsc_relaxed", "4_atomics_ordering", "BRAM lr.d + sc.d (relaxed) x64"),
    76: ("bram_amoadd_relaxed", "4_atomics_ordering", "BRAM amoadd.d (relaxed) x64"),
    77: ("bram_amoadd_aqrl", "4_atomics_ordering", "BRAM amoadd.d.aqrl x64"),

    80: ("clint_timer_wfi", "5_system_events", "CLINT timer (5000 ticks = 100 us) + WFI wake-up & trap"),
    82: ("sbi_ping_ecall", "5_system_events", "S->M SBI_FID_PING ecall round-trip x64"),
    83: ("umode_ecall_delegated", "5_system_events", "Delegated U->S ecall round-trip x32"),
    84: ("uart_tx_fifo_8B", "5_system_events", "Fabric UART TX FIFO burst 8 B (no serial stall)"),
    85: ("uart_tx_stream_64B", "5_system_events", "Fabric UART TX stream 64 B + wait TX_IDLE (115.2k baud)"),

    90: ("e2e_frame_pipeline", "6_end_to_end", "End-to-end 32x256B DDR3 frame pipeline (RV64IMAC+Zbb+A)"),
}


def percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (p / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def stats_of(vals: list[float]) -> dict[str, float]:
    s = sorted(float(v) for v in vals)
    mean = statistics.fmean(s)
    sd = statistics.stdev(s) if len(s) > 1 else 0.0
    return {
        "n": len(s),
        "min": s[0],
        "p5": percentile(s, 5.0),
        "median": percentile(s, 50.0),
        "p95": percentile(s, 95.0),
        "max": s[-1],
        "mean": mean,
        "stdev": sd,
        "cv_pct": (100.0 * sd / mean) if mean != 0 else 0.0,
    }


def summarize_mode(mode_data: dict, clock_hz: float) -> list[dict]:
    mode = mode_data["mode"]
    by_case: dict[int, list[dict]] = {}
    for rec in mode_data["records"]:
        by_case.setdefault(rec["case_id"], []).append(rec)

    # Overhead envelope from empty_call (case 1) and empty_direct (case 0).
    empty_call_cyc = stats_of([r["cycles"] for r in by_case[1]])["median"] if 1 in by_case else 0.0
    empty_call_ins = stats_of([r["instret"] for r in by_case[1]])["median"] if 1 in by_case else 0.0
    empty_call_tim = stats_of([r["time_ticks"] for r in by_case[1]])["median"] if 1 in by_case else 0.0

    rows = []
    for cid in sorted(by_case):
        recs = by_case[cid]
        name, cat, desc = CASE_META.get(cid, (f"case_{cid}", "unknown", ""))
        cyc_raw = [r["cycles"] for r in recs]
        ins_raw = [r["instret"] for r in recs]
        tim_raw = [r["time_ticks"] for r in recs]
        aux_raw = [r["aux"] for r in recs]
        diff_ct = [r["cycles"] - r["time_ticks"] for r in recs]
        csums = sorted({r["checksum"] for r in recs})
        ops = recs[0]["ops"]
        nbytes = recs[0]["bytes"]

        # Envelope adjustment: subtract `empty_call` median for all regular cases
        # invoked via call-wrapped harness (exclude envelopes 0/1 and timer 80,
        # which uses direct inline start/end counters around WFI).
        if cid in (0, 1, 80):
            adj_cyc = cyc_raw
            adj_ins = ins_raw
            adj_note = "none (envelope or direct-inline timer)"
        else:
            adj_cyc = [max(0.0, c - empty_call_cyc) for c in cyc_raw]
            adj_ins = [max(1.0, i - empty_call_ins) for i in ins_raw]
            adj_note = f"minus empty_call median ({empty_call_cyc:.0f} cyc, {empty_call_ins:.0f} ins)"

        sc_raw = stats_of(cyc_raw)
        si_raw = stats_of(ins_raw)
        st_raw = stats_of(tim_raw)
        sc_adj = stats_of(adj_cyc)
        si_adj = stats_of(adj_ins)
        sd_ct = stats_of(diff_ct)
        sa = stats_of(aux_raw)

        cpi_raw = sc_raw["median"] / si_raw["median"] if si_raw["median"] > 0 else float("nan")
        cpi_adj = sc_adj["median"] / si_adj["median"] if si_adj["median"] > 0 else float("nan")
        sec_adj = sc_adj["median"] / clock_hz
        sec_raw = sc_raw["median"] / clock_hz
        ops_per_s = (ops / sec_adj) if (ops > 0 and sec_adj > 0) else 0.0
        bytes_per_s = (nbytes / sec_adj) if (nbytes > 0 and sec_adj > 0) else 0.0

        rows.append({
            "mode": mode,
            "case_id": cid,
            "name": name,
            "category": cat,
            "description": desc,
            "reps": len(recs),
            "discarded": 0,
            "ops": ops,
            "bytes": nbytes,
            "checksum_count": len(csums),
            "checksum_hex": f"0x{csums[0]:016x}" if csums else "",
            "raw_cycles_min": sc_raw["min"],
            "raw_cycles_p5": sc_raw["p5"],
            "raw_cycles_median": sc_raw["median"],
            "raw_cycles_p95": sc_raw["p95"],
            "raw_cycles_max": sc_raw["max"],
            "raw_cycles_stdev": sc_raw["stdev"],
            "raw_cycles_cv_pct": sc_raw["cv_pct"],
            "raw_instret_median": si_raw["median"],
            "raw_instret_min": si_raw["min"],
            "raw_instret_max": si_raw["max"],
            "raw_time_median": st_raw["median"],
            "cycle_minus_time_min": sd_ct["min"],
            "cycle_minus_time_median": sd_ct["median"],
            "cycle_minus_time_max": sd_ct["max"],
            "adj_cycles_min": sc_adj["min"],
            "adj_cycles_p5": sc_adj["p5"],
            "adj_cycles_median": sc_adj["median"],
            "adj_cycles_p95": sc_adj["p95"],
            "adj_cycles_max": sc_adj["max"],
            "adj_instret_median": si_adj["median"],
            "cpi_raw": cpi_raw,
            "cpi_adj": cpi_adj,
            "elapsed_us_raw": sec_raw * 1e6,
            "elapsed_us_adj": sec_adj * 1e6,
            "ops_per_sec": ops_per_s,
            "bytes_per_sec": bytes_per_s,
            "aux_median": sa["median"],
            "aux_p5": sa["p5"],
            "aux_p95": sa["p95"],
            "aux_min": sa["min"],
            "aux_max": sa["max"],
            "adj_note": adj_note,
        })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="Analyze Ingrid SoC physical-board benchmark JSON.")
    ap.add_argument("--input", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()

    bundle = json.loads(args.input.read_text(encoding="utf-8"))
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Clock calibration summary
    cal = bundle["clock_calibration"]
    cal_hz_time = stats_of([c["observed_hz_time"] for c in cal])
    cal_hz_cyc = stats_of([c["observed_hz_cycle"] for c in cal])
    observed_clock_hz = cal_hz_time["median"]

    with (out_dir / "clock_calibration.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(cal[0].keys()))
        w.writeheader()
        w.writerows(cal)

    # 2. Core raw runs CSV (S-mode + M-mode)
    core_csv_rows = []
    for key in ("smode", "mmode"):
        m = bundle[key]
        for r in m["records"]:
            name, cat, _ = CASE_META.get(r["case_id"], (f"case_{r['case_id']}", "unknown", ""))
            core_csv_rows.append({
                "mode": m["mode"],
                "case_id": r["case_id"],
                "case_name": name,
                "category": cat,
                **r,
            })
    with (out_dir / "core_runs.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(core_csv_rows[0].keys()))
        w.writeheader()
        w.writerows(core_csv_rows)

    # 3. Mailbox RTT CSV & summary
    mbox_rows = bundle["mailbox_rtt"]
    with (out_dir / "mailbox_rtt_runs.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(mbox_rows[0].keys()))
        w.writeheader()
        w.writerows(mbox_rows)

    mbox_summary = {}
    for sz in sorted({r["payload_bytes"] for r in mbox_rows}):
        sub = [r for r in mbox_rows if r["payload_bytes"] == sz]
        mbox_summary[str(sz)] = {
            "reps": len(sub),
            "checksum_hex": f"0x{sub[0]['checksum']:016x}",
            "hps_total_us": stats_of([r["hps_total_ns"] / 1e3 for r in sub]),
            "hps_to_irq_us": stats_of([r["hps_to_irq_ns"] / 1e3 for r in sub]),
            "m_to_s_wake_ticks": stats_of([r["m_to_s_wake_ticks"] for r in sub]),
            "m_to_s_wake_us": stats_of([r["m_to_s_wake_ticks"] * 1e6 / observed_clock_hz for r in sub]),
            "core_service_cycles": stats_of([r["core_service_cycles"] for r in sub]),
            "core_service_instret": stats_of([r["core_service_instret"] for r in sub]),
            "core_service_us": stats_of([r["core_service_cycles"] * 1e6 / observed_clock_hz for r in sub]),
        }

    # 4. Per-case summary for S-mode and M-mode using observed verified clock
    smode_summary = summarize_mode(bundle["smode"], observed_clock_hz)
    mmode_summary = summarize_mode(bundle["mmode"], observed_clock_hz)
    all_summary = smode_summary + mmode_summary

    with (out_dir / "summary.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(all_summary[0].keys()))
        w.writeheader()
        w.writerows(all_summary)

    # 5. Derived comparisons (PR #73 ordering breakdown, BRAM vs DDR3, S vs M)
    s_by_name = {r["name"]: r for r in smode_summary}
    m_by_name = {r["name"]: r for r in mmode_summary}

    configured_clock_hz = _load_configured_clock_hz(bundle)
    derived = {
        "configured_clock_hz": configured_clock_hz,
        "observed_clock_hz_median": observed_clock_hz,
        "observed_clock_hz_stats_time": cal_hz_time,
        "observed_clock_hz_stats_cycle": cal_hz_cyc,
        "clock_error_ppm": ((observed_clock_hz - configured_clock_hz) / configured_clock_hz) * 1e6,
        "ordering_decomposition_smode": {
            "fence_noop_cyc_per_op": s_by_name["fence_noop"]["adj_cycles_median"] / 64.0,
            "fence_clean_cyc_per_op": s_by_name["fence_clean"]["adj_cycles_median"] / 64.0,
            "fence_clean_isolated_cyc_per_op": (
                s_by_name["fence_clean"]["adj_cycles_median"]
                - s_by_name["fence_noop"]["adj_cycles_median"]
            ) / 64.0,
            "fence_1bank_delta_cyc_per_op": (
                s_by_name["store1_fence"]["adj_cycles_median"]
                - s_by_name["store1_nofence"]["adj_cycles_median"]
            ) / 64.0,
            "single_dirty_ddr_bank_readback_est_cyc": (
                (s_by_name["store1_fence"]["adj_cycles_median"] - s_by_name["store1_nofence"]["adj_cycles_median"])
                - (s_by_name["fence_clean"]["adj_cycles_median"] - s_by_name["fence_noop"]["adj_cycles_median"])
            ) / 64.0,
            "fence_8banks_delta_cyc_per_op": (
                s_by_name["store8_fence"]["adj_cycles_median"]
                - s_by_name["store8_nofence"]["adj_cycles_median"]
            ) / 16.0,
            "ddr_lrsc_relaxed_cyc_per_pair": s_by_name["ddr_lrsc_relaxed"]["adj_cycles_median"] / 64.0,
            "ddr_lrsc_aq_cyc_per_pair": s_by_name["ddr_lrsc_aq"]["adj_cycles_median"] / 64.0,
            "ddr_lrsc_rl_cyc_per_pair": s_by_name["ddr_lrsc_rl"]["adj_cycles_median"] / 64.0,
            "ddr_lrsc_aqrl_cyc_per_pair": s_by_name["ddr_lrsc_aqrl"]["adj_cycles_median"] / 64.0,
            "ddr_sc_fail_cyc_per_op": s_by_name["ddr_sc_fail"]["adj_cycles_median"] / 64.0,
            "ddr_amoadd_relaxed_cyc_per_op": s_by_name["ddr_amoadd_relaxed"]["adj_cycles_median"] / 64.0,
            "ddr_amoadd_aq_cyc_per_op": s_by_name["ddr_amoadd_aq"]["adj_cycles_median"] / 64.0,
            "ddr_amoadd_rl_cyc_per_op": s_by_name["ddr_amoadd_rl"]["adj_cycles_median"] / 64.0,
            "ddr_amoadd_aqrl_cyc_per_op": s_by_name["ddr_amoadd_aqrl"]["adj_cycles_median"] / 64.0,
            "bram_lrsc_relaxed_cyc_per_pair": s_by_name["bram_lrsc_relaxed"]["adj_cycles_median"] / 64.0,
            "bram_amoadd_relaxed_cyc_per_op": s_by_name["bram_amoadd_relaxed"]["adj_cycles_median"] / 64.0,
            "bram_amoadd_aqrl_cyc_per_op": s_by_name["bram_amoadd_aqrl"]["adj_cycles_median"] / 64.0,
        },
        "bram_vs_ddr_1KiB": {
            "read_ratio_ddr_over_bram": s_by_name["mem_ddr_read_1KiB"]["adj_cycles_median"] / s_by_name["mem_bram_read_1KiB"]["adj_cycles_median"],
            "write_ratio_ddr_over_bram": s_by_name["mem_ddr_write_1KiB"]["adj_cycles_median"] / s_by_name["mem_bram_write_1KiB"]["adj_cycles_median"],
            "extra_ddr_over_bram_cyc_per_64b_read": (
                s_by_name["mem_ddr_read_1KiB"]["adj_cycles_median"]
                - s_by_name["mem_bram_read_1KiB"]["adj_cycles_median"]
            ) / 128.0,
            "extra_ddr_over_bram_cyc_per_64b_write": (
                s_by_name["mem_ddr_write_1KiB"]["adj_cycles_median"]
                - s_by_name["mem_bram_write_1KiB"]["adj_cycles_median"]
            ) / 128.0,
            "copy_512B_ratio_ddr_over_bram": s_by_name["mem_ddr_copy_512B"]["adj_cycles_median"] / s_by_name["mem_bram_copy_512B"]["adj_cycles_median"],
            "checksum_ratio_ddr_over_bram": s_by_name["mem_ddr_checksum_1KiB"]["adj_cycles_median"] / s_by_name["mem_bram_checksum_1KiB"]["adj_cycles_median"],
        },
        "smode_vs_mmode": {
            name: {
                "smode_adj_cycles": s_by_name[name]["adj_cycles_median"],
                "mmode_adj_cycles": m_by_name[name]["adj_cycles_median"],
                "delta_cycles": s_by_name[name]["adj_cycles_median"] - m_by_name[name]["adj_cycles_median"],
                "ratio_s_over_m": s_by_name[name]["adj_cycles_median"] / m_by_name[name]["adj_cycles_median"],
                "smode_aux_median": s_by_name[name]["aux_median"],
                "mmode_aux_median": m_by_name[name]["aux_median"],
            }
            for name in m_by_name
            if name in s_by_name
        },
        "mailbox_rtt": mbox_summary,
    }

    analysis_json = {
        "board": bundle["board"],
        "smode_header": bundle["smode"]["header"],
        "mmode_header": bundle["mmode"]["header"],
        "derived": derived,
        "smode_summary": smode_summary,
        "mmode_summary": mmode_summary,
    }
    (out_dir / "analysis.json").write_text(json.dumps(analysis_json, indent=2) + "\n", encoding="utf-8")

    # Print concise stdout digest
    print(f"Observed core clock (median of {len(cal)}x 0.5s): {observed_clock_hz / 1e6:.6f} MHz ({derived['clock_error_ppm']:+.1f} ppm vs {configured_clock_hz / 1e6:.3f} MHz)")
    print(f"S-mode cases: {len(smode_summary)}, M-mode cases: {len(mmode_summary)}")
    print("\n=== S-MODE SUMMARY (median adj cycles / instret / CPI / elapsed us / throughput) ===")
    for r in smode_summary:
        extra = ""
        if r["bytes_per_sec"] > 0:
            extra = f" | {r['bytes_per_sec'] / (1024 * 1024):.2f} MiB/s"
        elif r["ops_per_sec"] > 0 and r["case_id"] != 80:
            extra = f" | {r['ops_per_sec'] / 1e3:.1f} kops/s"
        if r["case_id"] == 80:
            extra += f" | wake_lat={r['aux_median']:.1f} cyc ({r['aux_median'] * 1e6 / observed_clock_hz:.2f} us)"
        print(
            f"  [{r['case_id']:02d}] {r['name']:<22s} "
            f"cyc={r['adj_cycles_median']:10.1f} (p5={r['adj_cycles_p5']:.0f}, p95={r['adj_cycles_p95']:.0f}, cv={r['raw_cycles_cv_pct']:.2f}%) "
            f"ins={r['adj_instret_median']:8.0f} cpi={r['cpi_adj']:6.2f} "
            f"c-t=[{r['cycle_minus_time_min']:.0f},{r['cycle_minus_time_max']:.0f}]{extra}"
        )
    print("\n=== PR #73 ORDERING DECOMPOSITION (S-mode, cycles/op) ===")
    for k, v in derived["ordering_decomposition_smode"].items():
        print(f"  {k:<34s}: {v:8.2f} cyc")
    print("\n=== S-MODE VS M-MODE COMPARISON ===")
    for name, d in derived["smode_vs_mmode"].items():
        aux_str = ""
        if name == "clint_timer_wfi":
            aux_str = f" | wake_lat S={d['smode_aux_median']:.1f} vs M={d['mmode_aux_median']:.1f} cyc"
        print(
            f"  {name:<22s} S={d['smode_adj_cycles']:10.1f} M={d['mmode_adj_cycles']:10.1f} "
            f"delta={d['delta_cycles']:+9.1f} ({d['ratio_s_over_m']:.4f}x){aux_str}"
        )
    print("\n=== HPS/MAILBOX ROUND-TRIP (S-mode, local ARM CLOCK_MONOTONIC_RAW) ===")
    for sz, d in mbox_summary.items():
        print(
            f"  {sz:>3s} B: hps_total={d['hps_total_us']['median']:.1f} us "
            f"(p5={d['hps_total_us']['p5']:.1f}, p95={d['hps_total_us']['p95']:.1f}) | "
            f"m->s_wake={d['m_to_s_wake_ticks']['median']:.1f} cyc ({d['m_to_s_wake_us']['median']:.2f} us) | "
            f"core_svc={d['core_service_cycles']['median']:.1f} cyc ({d['core_service_us']['median']:.2f} us, "
            f"{d['core_service_instret']['median']:.0f} ins)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
