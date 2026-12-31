# EEMBC CoreMark `v1.02` Payload & Scoreboard for Ingrid SoC

Reproducible bare-metal EEMBC CoreMark `v1.02` build, ISA audit, physical
DE10-Nano board runner, and persistent score-tracking ledger for Ingrid SoC.

All official upstream CoreMark files (`core_main.c`, `core_list_join.c`,
`core_matrix.c`, `core_state.c`, `core_util.c`, `coremark.h`) are fetched on
demand into `build/src/coremark/` at pinned tag `v1.02`
(`96a71e474305e2ba177bcc5427a46f5429582bc8`) and compiled **completely
unmodified** per EEMBC rules.

## Current Scoreboard

| Label | Commit | Mode | Clock (Obs) | Iterations | Median Cycles | CPI | **CoreMark** | **CoreMark/MHz** | CRCs (`seed`/`list`/`mat`/`state`/`final`) |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `baseline-4fa3e0d-uncached-ddr3` | `4fa3e0d7` | S-mode | `49.998037 MHz` | 110 | 809,806,953 | 21.0281 | **`6.7915`** | **`0.135835`** | `0xe9f5`/`0xe714`/`0x1fd7`/`0x8e3a`/`0x0134` |
| `baseline-4fa3e0d-uncached-ddr3` | `4fa3e0d7` | M-mode | `49.998037 MHz` | 110 | 803,182,136 | 20.8560 | **`6.8475`** | **`0.136955`** | `0xe9f5`/`0xe714`/`0x1fd7`/`0x8e3a`/`0x0134` |
| `cache-l1-v0-16kib-dm` | `5d2c6895` | S-mode | `49.997224 MHz` | 200 | 620,659,782 | 8.8642 | **`16.1110`** | **`0.322238`** | `0xe9f5`/`0xe714`/`0x1fd7`/`0x8e3a`/`0x382f` |
| `cache-l1-v0-16kib-dm` | `5d2c6895` | M-mode | `49.997224 MHz` | 200 | 614,503,792 | 8.7762 | **`16.2724`** | **`0.325466`** | `0xe9f5`/`0xe714`/`0x1fd7`/`0x8e3a`/`0x382f` |
| **`80mhz-iter3b`** | **`1ddc25e5`** | **S-mode** | **`79.989641 MHz`** | **400** | **1,245,107,348** | **8.8912** | **`25.6973`** | **`0.321257`** | `0xe9f5`/`0xe714`/`0x1fd7`/`0x8e3a`/`0x25b5` |
| **`80mhz-iter3b`** | **`1ddc25e5`** | **M-mode** | **`79.989641 MHz`** | **400** | **1,232,795,359** | **8.8033** | **`25.9539`** | **`0.324466`** | `0xe9f5`/`0xe714`/`0x1fd7`/`0x8e3a`/`0x25b5` |

Machine-readable history is tracked in [`scoreboard.json`](scoreboard.json) and
[`scoreboard.csv`](scoreboard.csv).

## Files

- `port/link.ld` — Links CoreMark strictly into `[0x8000_0000, 0x8010_0000)`,
  places `INGCMRK1` telemetry + `ee_printf` text log at `0x8010_0000..0x8010_FFFF`,
  and reserves a 64 B stack guard + 16 KiB stack at `0x8400_0000`.
- `port/start.S` — Freestanding RV64 `_start` (stack init, `.bss` clear, stack
  guard canaries, `fence rw, rw`, `call main`).
- `port/core_portme.{h,c}` — RV64 LP64 port (`ee_ptr_int = uintptr_t`,
  `CORE_TICKS = uint64_t`, `HAS_FLOAT = 0`, `MEM_STATIC` 2K performance run,
  `.balign 4` `rdcycle`/`rdinstret`/`rdtime` capture, DDR text log `ee_printf`,
  FNV-1a + integrity verification, BRAM `RESULT` + `HPS_NOTIFY`).
- `build_coremark.py` — Fetches/verifies unmodified CoreMark `v1.02`, compiles
  `coremark-smode` and `coremark-mmode` via pinned `zig cc` (`-O3`), and audits
  both with `sw/tools/check_rv64i.py`.
- `board_coremark_driver.py` — Runs official `>= 10 s` CoreMark repetitions on
  the physical DE10-Nano via `ingrid-hps core reboot` and UIO MMIO/IRQ.
- `record_score.py` — Validates all EEMBC CRCs and `>= 10 s` rules, computes
  exact floating-point `CoreMark` and `CoreMark/MHz`, and upserts entries into
  `scoreboard.json` and `scoreboard.csv`.

## Usage

```bash
# 1. Build & ISA-audit CoreMark payloads (outputs under build/coremark/)
uv run python experiments/coremark/build_coremark.py

# 2. Run 3 official >=10s repetitions per mode on DE10-Nano
ssh de10nano 'mkdir -p /tmp/ingrid-coremark'
scp build/coremark/coremark-smode.bin build/coremark/coremark-mmode.bin \
    experiments/coremark/board_coremark_driver.py de10nano:/tmp/ingrid-coremark/
ssh de10nano 'python3 /tmp/ingrid-coremark/board_coremark_driver.py \
    --ingrid-hps /root/ingrid-ddr3-acceptance/ingrid-hps \
    --smode-payload /tmp/ingrid-coremark/coremark-smode.bin \
    --mmode-payload /tmp/ingrid-coremark/coremark-mmode.bin \
    --reps 3 --out-json /tmp/ingrid-coremark/raw_coremark_run.json'

# 3. Record validated scores into scoreboard.json / scoreboard.csv
mkdir -p experiments/coremark/results
scp de10nano:/tmp/ingrid-coremark/raw_coremark_run.json \
    experiments/coremark/results/raw_coremark_<tag>.json
uv run python experiments/coremark/record_score.py \
    --input experiments/coremark/results/raw_coremark_<tag>.json \
    --label <descriptive-label>
```
