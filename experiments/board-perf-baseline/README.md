# Ingrid SoC Physical-Board Performance Baseline Suite

Reproducible bare-metal RV64IMAC + `Zbb` + `Zicntr` performance benchmark suite
for the live Terasic DE10-Nano (`5CSEBA6U23I7`), built with the repository's
pinned Zig `0.17.1` toolchain and audited with `sw/tools/check_rv64i.py`.

See the full baseline report in
[`docs/history/experiments/33-board-performance-baseline.md`](../../docs/history/experiments/33-board-performance-baseline.md).

## Layout

- `link.ld` — Shared S-mode / M-mode linker script placing code/data strictly
  inside `[0x8000_0000, 0x8010_0000)` (< 1 MiB) with a 64 B stack guard and
  8 KiB top-of-DDR stack (`0x8400_0000`).
- `src/layout.zig` — Compile-time bounds-verified DDR3 and safe BRAM
  (`[0x4100, 0x4700)` inside the unallocated `[0x4080, 0x4800)` gap) scratch
  regions, canary guards, and binary `INGPERF1` telemetry structs.
- `src/kernels.zig` — 4-byte-aligned `.option norvc` assembly microbenchmarks
  (Categories 0–4), UART TX benchmarks, and the representative Zig
  `-O ReleaseSmall` end-to-end 32×256 B DDR3 frame pipeline (Category 6).
- `src/suite.zig` — Unified repetition driver (5 warm-up + 30 timed reps,
  pre-rep `fence rw, rw`, `.balign 4` `rdcycle`/`rdinstret`/`rdtime`, checksum
  invariance, FNV-1a digest, stack/BRAM/handoff/`m2s_events`/`cache_ctrl`
  integrity checks).
- `src/main_smode.zig` — S-mode payload (`--privilege s`): runs all 60 cases
  (incl. SBI/U-mode `ecall` and CLINT timer + `WFI`), then serves interactive
  `m2s_events` clock-calibration pulses and HPS/mailbox RTT echoes.
- `src/main_mmode.zig` — M-mode payload (`--privilege m`): runs the 26-case
  representative comparison subset with direct `mtvec` CLINT timer handling.
- `build_payloads.py` — Builds, audits (`elf_views.py`, `check_rv64i.py`), and
  verifies all required mnemonics and all 10 RV64A `aq`/`rl` encodings.
- `board_driver.py` — Serial DE10-Nano HPS runner (32-bit aligned UIO MMIO,
  pre-armed GIC SPI 43 UIO IRQ waits, FNV-1a verification).
- `analyze_baseline.py` — Host analyzer emitting `summary.csv`,
  `core_runs.csv`, `clock_calibration.csv`, `mailbox_rtt_runs.csv`, and
  `analysis.json`.
- `results/` — Collected raw JSON, CSVs, and Quartus timing/area JSONs for the
  `4fa3e0d` baseline.

## Usage

```bash
# 1. Build and ISA-audit both payloads (outputs under build/bench/)
uv run python experiments/board-perf-baseline/build_payloads.py

# 2. Copy to DE10-Nano and execute serially (one owner of the board at a time)
ssh de10nano 'mkdir -p /tmp/ingrid-perf'
scp build/bench/bench-smode.bin build/bench/bench-mmode.bin \
    experiments/board-perf-baseline/board_driver.py de10nano:/tmp/ingrid-perf/
ssh de10nano 'python3 /tmp/ingrid-perf/board_driver.py \
    --ingrid-hps /root/ingrid-ddr3-acceptance/ingrid-hps \
    --smode-payload /tmp/ingrid-perf/bench-smode.bin \
    --mmode-payload /tmp/ingrid-perf/bench-mmode.bin \
    --out-json /tmp/ingrid-perf/raw_board_run.json'

# 3. Pull raw JSON and generate CSVs + summary analysis
scp de10nano:/tmp/ingrid-perf/raw_board_run.json experiments/board-perf-baseline/results/
uv run python experiments/board-perf-baseline/analyze_baseline.py \
    --input experiments/board-perf-baseline/results/raw_board_run.json \
    --out-dir experiments/board-perf-baseline/results/
```
