# Unified 16 KiB L1 Cache v0 (`ingrid_cache_l1_v0`) — Quartus Synthesis, DE10-Nano Acceptance & Performance Results

> [!IMPORTANT]
> This document is an immutable point-in-time synthesis, hardware acceptance,
> and performance record measured on live **Terasic DE10-Nano** (`5CSEBA6U23I7`)
> silicon for the **v0 16 KiB direct-mapped write-through unified L1 cache**
> (`512 sets × 32-byte lines`, zero posted write buffer).
>
> **Provenance note:** The physical bitstream compiled and benchmarked on
> silicon was built from commit `5d2c68952acd64550f7ac4b78f6228d7b9702388`
> (plus the `build.py` `CAPS` update to `0x1A01_0010_050F_0001`), where the
> cache entity was still named `ingrid_cache_seam` prior to the behavioral
> no-op identifier rename to `ingrid_cache_l1_v0` (`src/cache_l1_v0.spade`).
> Post-rename verification on the renamed `ingrid_cache_l1_v0` tree — Spade
> build, firmware build, Verilator cocotb suites (`test_spade_cache_l1_v0`
> 10/10, `test_ingrid_cache_ctrl` 3/3, `test_ingrid_ddr_wrapper` 6/6),
> `uv run pytest` (391 passed, 3 skipped), Rust host tests (`80/80`) +
> Verilator `hps-sim` E2E (`9/9` + `2/2`), and Sphinx docs build (0 warnings) —
> all passed with zero logic changes. Every hardware timing, resource,
> acceptance, custom benchmark, and CoreMark `v1.02` number below is taken
> directly from the generated Quartus reports and live board JSON artifacts.

---

## Executive Summary

- **Cyclone V post-fit synthesis & 4-corner 50 MHz timing closure (`0x03A48C63`):**
  - **M10K inference confirmed (`0` MLABs, zero register blowup):** `54 / 553`
    M10K blocks (`10%`, `499` free) — **exact `+17` M10Ks** over the `37` M10K
    uncached `4fa3e0d` baseline (`1×` 512×12 `altsyncram` tag RAM = `1` M10K /
    `6,144` bits + `4×` 512×64 `altsyncram` data lane RAMs = `16` M10Ks /
    `131,072` bits; `137,216` total cache memory bits).
  - **Logic & registers:** `12,742 / 41,910` ALMs (`30%`, `+741` vs `12,001`),
    `12,550` registers (`+519` vs `12,031`, matching the `512`-bit valid mask
    and pipeline/capture registers). Cache entity uses `801.5` ALMs (`+677.5`
    over the `124.0` ALM pass-through bridge) and `681` dedicated registers.
  - **4-corner PVT timing closure (`TNS = 0.000 ns` everywhere):** Slow 1100 mV
    100 °C `core_pll.outclk0` (`divclk`) achieves **`52.16 MHz`**
    (`+0.827 ns` setup slack; `52.42 MHz` / `+0.922 ns` at −40 °C). Worst-case
    setup remains on the core's PMP critical path (`state[4] -> pmp -> regfile`),
    while the L1 cache itself closes with **`+6.744 ns`** (from) /
    **`+6.025 ns`** (to) Slow 100 °C setup margin.
- **Zero-JTAG DE10-Nano deployment & 100% onboard acceptance:** Booted via
  U-Boot `boot.scr` (prior baseline backed up to
  `/boot/soc_system.rbf.pre-cache-v0.bak`), confirmed SysID `0x494e4752`
  (Timestamp `0x6b355be2`), `ingrid-hps cache info` reporting
  **`CAPS = 0x1a010010050f0001`** (`HAS_CACHE_STORAGE: yes`, `SIZE_KIB: 16 KiB`,
  `WAYS: 1`, `HAS_WRITEBACK: no`), passed `cache drain --force`,
  `cache invalidate`, 11-stage `ddr-proof.bin` (`139,304 B`, `INGRIDOK`,
  `ERR_UNMAPPED` verified & W1C-cleared), S-mode `kernel.bin` + `ipc smoke`,
  and repeated staged + `--no-stage` `core reboot` preserving the DDR3 canary
  `0xcafebabe12345678` at `0x83F0_0000`.
- **Official EEMBC CoreMark `v1.02` (`>= 10 s`, 6/6 validated, 0-cycle spread):**
  - **S-mode (`cache-l1-v0-16kib-dm`):** **`16.1110 CoreMark`**
    (`0.322238 CM/MHz` @ `49.997224 MHz`; `16.1119` @ cfg 50 MHz) vs `6.7915`
    baseline = **`2.372×` (+137.2%)** | `200` iters in `12.4139 s`
    (`620,659,782` cycles, `70,019,063` instret, **`CPI = 8.8642`**,
    `5.6404 MIPS`, `crcfinal = 0x382f`).
  - **M-mode (`cache-l1-v0-16kib-dm`):** **`16.2724 CoreMark`**
    (`0.325466 CM/MHz` @ `49.997224 MHz`; `16.2733` @ cfg 50 MHz) vs `6.8475`
    baseline = **`2.376×` (+137.6%)** | `200` iters in `12.2908 s`
    (`614,503,792` cycles, `70,019,063` instret, **`CPI = 8.7762`**,
    `5.6969 MIPS`, `crcfinal = 0x382f`).
- **Custom physical-board perf suite (`0/60` checksum mismatches):**
  - Aligned RV64I ALU / Branch / `Zbb` loops drop from **`16.30 CPI` → `7.00 CPI`**
    (**`2.33×`**, `0.00% CV`, `cycle - time = [0, 0]`).
  - L1-resident DDR3 reads reach **`16.12 MiB/s` (1 KiB, `2.43×`)** and
    **`16.85 MiB/s` (16 KiB, `2.44×`)** — making cached DDR3 1 KiB reads
    **faster than uncached shared BRAM** (`14.31 MiB/s`, `-3.00 cycles/load`
    advantage over BRAM's `core_pll`↔`clk_0` clock crossing).
  - End-to-end 32×256 B DDR3 frame pipeline (`e2e_frame_pipeline`) improves
    from `337,650.5` → **`153,081.0` cycles (`2.21×`)**, `18.92` → **`8.58 CPI`**,
    `2.31` → **`5.10 MiB/s`**.

---

## 1. Provenance & Deployed Artifacts

| Artifact / Field | Verified Value |
| --- | --- |
| Synthesized RTL Commit | `5d2c68952acd64550f7ac4b78f6228d7b9702388` (+ `build.py` `CAPS = 0x1A01_0010_050F_0001`) |
| Target Silicon | Terasic DE10-Nano, Cyclone V SoC `5CSEBA6U23I7` |
| Quartus Prime | `25.1std.0 Build 1129 10/21/2025 SC Lite Edition` (`08:56` full compile, 0 errors) |
| Live `/boot/soc_system.rbf` | `2,594,160 B`, SHA-256 `bedda900f27b97de93a40f09714441d77e7093077e234767618cab4f9c20166c` (ASM checksum `0x03A48C63`, SysID `0x494e4752`, Timestamp `0x6b355be2`) |
| Host `.sof` | `7,463,176 B`, SHA-256 `d06be35e72e5035ebb8defa7993b785659ee3d6e874615ed6d3fa2b417eb86f2` |
| Prior Baseline Backup on Board | `/boot/soc_system.rbf.pre-cache-v0.bak` (`2,503,700 B`, `e07b594e84d87bd8e832092a33865c263ae86effa8a1b868b0a63e0aef6a8ec9`, `4fa3e0d`) |
| Calibrated Core Clock | **`49.997224 MHz`** (`-55.5 ppm`, `cv = 0.0035%`, median of `10 × 0.5 s` vs `CLOCK_MONOTONIC_RAW`) |
| HPS Linux | `Linux ingrid-de10 6.18.68 #16 SMP Fri Dec 25 08:31:46 UTC 2026 armv7l` |
| Benchmark Artifacts | `experiments/board-perf-baseline/results-cache-l1-v0/`, `experiments/coremark/results/raw_coremark_cache_l1_v0.json`, `experiments/coremark/scoreboard.{json,csv}` |

---

## 2. Cyclone V Synthesis, M10K Inference & 4-Corner Timing

### Resource Comparison vs. `4fa3e0d` Uncached Baseline

| Resource | `4fa3e0d` Baseline (Pass-Through) | `cache-l1-v0` (16 KiB DM WT) | Delta | Notes |
| --- | ---: | ---: | ---: | --- |
| **Total ALMs** | `12,001 / 41,910` (29%) | **`12,742 / 41,910` (30%)** | `+741` | `ingrid_spade_core` `8,085.8`, wrapper self `465.6`, L1 cache `801.5` (`731.0` self + `70.0` `select_lane_0` + `0.5` `read_accepted_0`) |
| **Total Registers** | `12,031` | **`12,550`** | `+519` | Cache uses `681` dedicated regs (`512`-bit `valid` bitmask + request/output FFs; zero register blowup) |
| **Block Memory Bits** | `264,448 / 5,662,720` (5%) | **`401,664 / 5,662,720` (7%)** | `+137,216` | Exact match: `512 × 12` (`6,144`) + `4 × 512 × 64` (`131,072`) |
| **M10K RAM Blocks** | `37 / 553` (7%, `516` free) | **`54 / 553` (10%, `499` free)** | **`+17`** | `1` M10K tag RAM + `4 × 4` M10K data lane RAMs (all `ALTSYNCRAM` Simple Dual Port; `0` MLABs) |
| **DSP Blocks** | `9 / 112` (8%) | `9 / 112` (8%) | `0` | RV64M multiplier |
| **PLLs / DLLs** | `1 / 6` · `1 / 4` | `1 / 6` · `1 / 4` | `0` | Single `core_pll` (`50.0 MHz`) |

### 4-Corner PVT Timing Closure (`TNS = 0.000 ns` Everywhere)

| PVT Corner | `core_pll.outclk0` (`divclk`, 50.0 MHz / 20.0 ns) | `FPGA_CLK1_50` (50.0 MHz) | `hps_sdram` (`afi_clk_write_clk`) | Status |
| --- | --- | --- | --- | --- |
| **Slow 1100mV 100C** | **Fmax `52.16 MHz`**, Setup **`+0.827 ns`**, Hold `+0.313 ns`, Rec `+16.145 ns`, Rem `+1.131 ns` | Fmax `87.60 MHz`, Setup `+8.584 ns`, Hold `+0.269 ns` | Setup `+1.574 ns`, Hold `+0.164 ns` | **PASS** |
| **Slow 1100mV -40C** | **Fmax `52.42 MHz`**, Setup **`+0.922 ns`**, Hold `+0.265 ns`, Rec `+16.403 ns`, Rem `+1.071 ns` | Fmax `87.56 MHz`, Setup `+8.579 ns`, Hold `+0.250 ns` | Setup `+1.573 ns`, Hold `+0.216 ns` | **PASS** |
| **Fast 1100mV 100C** | Setup `+9.454 ns`, Hold `+0.178 ns`, Rec `+17.730 ns`, Rem `+0.563 ns` | Setup `+13.925 ns`, Hold `+0.136 ns` | Setup `+2.113 ns`, Hold `+0.083 ns` | **PASS** |
| **Fast 1100mV -40C** | Setup `+11.184 ns`, Hold **`+0.155 ns`**, Rec `+18.130 ns`, Rem `+0.456 ns` | Setup `+14.788 ns`, Hold `+0.074 ns` | Setup `+2.113 ns`, Hold `+0.076 ns` | **PASS** |

- **Critical setup path (Slow 100 °C, `+0.827 ns`, `18.607 ns` delay):**
  `u_ingrid_spade_core|state[4]~DUPLICATE -> pmp_access_allowed_precomp -> regfile_0|regs[1976]`
  (unchanged core PMP bottleneck — L1 cache does not appear in top Slow 100 °C
  critical paths; cache internal/boundary setup slacks are **`+6.744 ns`** from
  `req_index[1]~DUPLICATE -> saved_rdata[44]` and **`+6.025 ns`** to
  `ingrid_spade_memory_0|pending[101] -> req_wdata[26]`).
- **Worst `divclk` hold path (Fast −40 °C, `+0.155 ns`, `0.623 ns` delay):**
  `hps_0|f2sdram~FF_1785 -> simple_dual_port_ram_1|ram_block1a5~porta_datain_reg2`.

---

## 3. Onboard Acceptance Verification (`de10nano`)

All hardware acceptance checks passed with zero `cache_ctrl` or `ingrid_bringup`
errors (`RESTART_EPOCH` reached `13` by the end of all runs):

1. **Zero-JTAG U-Boot boot & bridges:** `fpga0: operating`, `lwhps2fpga` and
   `fpga2sdram` enabled, all 4 UIO devices (`ghrd-bram`, `ingrid-mbox`,
   `ingrid-cache`, `ingrid-ddr`) bound.
2. **Capability & maintenance checks:** `ingrid-hps cache info` confirmed
   `ID = 0x494e475243414348`, `CAPS = 0x1a010010050f0001`
   (`HAS_CACHE_STORAGE = yes`, `SIZE_KIB = 16 KiB`, `WAYS = 1`,
   `HAS_WRITEBACK = no`); `cache drain --force` (`epoch 0 -> 1`) and
   `cache invalidate` (`epoch 1 -> 2`) succeeded cleanly.
3. **11-stage `ddr-proof.bin` (`139,304 B`, M-mode):** `INGRIDOK`, advancing
   counter, `cache_caps = 0x1a010010050f0001`, HPS readback of
   `0x00040000 = 0x5eed0000b007cafe` and top 32 B line `0x03ffffe0..f8` exact
   match, `ERR_UNMAPPED` latched and W1C-cleared cleanly.
4. **S-mode `kernel.bin` (`23,704 B`) & IPC v2 smoke:** `INGRIDOK` +
   `ipc smoke` passed (`PING 3715921`, `ECHO`, `STATS heap_remaining=67076672`,
   `HOST_CALL_DONE`, `USB_TX_DATA checksum 0x740bcc724b914a92`,
   `OVERFLOW/MALFORMED 0/0`).
5. **Repeated `core reboot` & DDR canary retention:** Verified `--no-stage`
   S-mode reboot + `ipc smoke`, `S -> M` (`ddr-proof.bin`), and `M -> S`
   (`kernel.bin`) + `ipc smoke`; DDR3 canary `0xcafebabe12345678` at
   `0x83F0_0000` remained intact across every warm reset.

---

## 4. Official EEMBC CoreMark `v1.02` Results

All 6 official runs (`3` S-mode + `3` M-mode, `200` iterations, `>= 10 s`,
identical `coremark-{smode,mmode}.bin` payloads built with pinned Zig `0.17.1` /
Clang `22.1.8` `-O3`) passed CRC validation (`seedcrc = 0xe9f5`,
`crclist = 0xe714`, `crcmatrix = 0x1fd7`, `crcstate = 0x8e3a`,
`crcfinal = 0x382f`) with `cycle - time == 0` and **`0`-cycle spread across all
3 repetitions** (CoreMark's ~13.5 KiB code + data working set fits inside the
16 KiB L1 cache):

| Mode | Configuration | Iters | Median Cycles (min–max) | Median Instret | CPI | Elapsed (obs) | **CoreMark (obs)** | **CoreMark/MHz** | **Speedup vs. `4fa3e0d`** |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **S-mode** | `4fa3e0d` uncached | 110 | `809,806,953` (`±4.2k`) | `38,510,784` | `21.0281` | `16.1968 s` | `6.7915` | `0.135835` | `1.000×` |
| **S-mode** | **`cache-l1-v0` (16 KiB DM)** | 200 | **`620,659,782`** (`0` spread) | `70,019,063` | **`8.8642`** | `12.4139 s` | **`16.1110`** | **`0.322238`** | **`2.372×` (+137.2%)** |
| **M-mode** | `4fa3e0d` uncached | 110 | `803,182,136` (`±6.0k`) | `38,510,784` | `20.8560` | `16.0643 s` | `6.8475` | `0.136955` | `1.000×` |
| **M-mode** | **`cache-l1-v0` (16 KiB DM)** | 200 | **`614,503,792`** (`0` spread) | `70,019,063` | **`8.7762`** | `12.2908 s` | **`16.2724`** | **`0.325466`** | **`2.376×` (+137.6%)** |

*(Configured-clock 50.000 MHz scores: `16.1119` S-mode / `16.2733` M-mode;
MIPS at observed clock: `5.6404` S-mode / `5.6969` M-mode.)*

---

## 5. Custom Physical-Board Performance Comparison (S-Mode vs. `4fa3e0d`)

All 60 S-mode cases (`1,800` timed runs) and 26 M-mode cases (`780` timed runs)
completed with `integrity_flags = 0x7f`, `error_code = 0`, and **`0/60` checksum
mismatches** against `4fa3e0d`:

### Compute, Memory & End-to-End Highlights (S-Mode Adjusted Medians)

| Case | Category | `4fa3e0d` Uncached | **`cache-l1-v0` (16 KiB DM)** | **Speedup** | Notes |
| --- | --- | ---: | ---: | ---: | --- |
| `int_alu_dep` | Integer ALU | `20,960 cyc` (`16.30 CPI`) | **`9,002 cyc` (`7.00 CPI`)** | **`2.33×`** | `0.00% CV`, 100% I-fetch L1 hit |
| `branch_taken` / `not_taken` | Control flow | `29,234 cyc` (`16.30 CPI`) | **`12,558 cyc` (`7.00 CPI`)** | **`2.33×`** | Identical taken/not-taken |
| `zbb_count_perm` | `Zbb` | `39,644 cyc` (`16.29 CPI`) | **`17,031 cyc` (`7.00 CPI`)** | **`2.33×`** | `0.00% CV` |
| `mul_low` | RV64M Mul | `12,104.5 cyc` (`17.00 CPI`) | **`5,496 cyc` (`7.72 CPI`)** | **`2.20×`** | `0.00% CV` |
| `div_rem_64` | RV64M Div | `30,154 cyc` (`35.94 CPI`) | **`22,513 cyc` (`26.83 CPI`)** | **`1.34×`** | 64-step restoring divider dominates |
| `mem_bram_read_1KiB` | Uncached BRAM | `6,380.5 cyc` (`7.65 MiB/s`) | **`3,413 cyc` (`14.31 MiB/s`)** | **`1.87×`** | I-fetches cached; data still uncached BRAM |
| `mem_ddr_read_1KiB` | DDR3 (L1 fit) | `7,354 cyc` (`6.64 MiB/s`) | **`3,029.5 cyc` (`16.12 MiB/s`)** | **`2.43×`** | **Faster than BRAM** (`-3.00 cyc/load`) |
| `mem_ddr_read_16KiB` | DDR3 (L1 fit) | `113,319 cyc` (`6.89 MiB/s`) | **`46,363.5 cyc` (`16.85 MiB/s`)** | **`2.44×`** | `9.05 CPI` across full 16 KiB read |
| `mem_ddr_read_64KiB` | DDR3 (>L1) | `450,749 cyc` (`6.93 MiB/s`) | **`205,748 cyc` (`15.19 MiB/s`)** | **`2.19×`** | 32-byte line refill amortizes 4× 64b loads |
| `mem_ddr_write_64KiB` | DDR3 WT (>L1) | `410,008 cyc` (`7.62 MiB/s`) | **`206,897 cyc` (`15.10 MiB/s`)** | **`1.98×`** | Write-through to DDR + cached I-fetch |
| `mem_ddr_copy_16KiB` | DDR3 R+W | `150,114 cyc` (`10.41 MiB/s`) | **`69,377.5 cyc` (`22.52 MiB/s`)** | **`2.16×`** | 32 KiB R+W |
| `mem_ddr_copy_64KiB` | DDR3 R+W | `600,582 cyc` (`10.41 MiB/s`) | **`300,375 cyc` (`20.81 MiB/s`)** | **`2.00×`** | 128 KiB R+W |
| `mem_ddr_stride_32B` | 8 KiB stride | `29,223 cyc` (`19.00 CPI`) | **`12,168 cyc` (`7.91 CPI`)** | **`2.40×`** | Fits in 512 sets (256 lines = 8 KiB) |
| `mem_ddr_stride_4KiB` | 1 MiB stride | `29,226 cyc` (`19.00 CPI`) | **`14,734 cyc` (`9.58 CPI`)** | **`1.98×`** | Capacity misses on data; cached I-fetch |
| `mem_ddr_scatter_read` | 1 MiB chase | `25,088 cyc` (`19.55 CPI`) | **`12,931 cyc` (`10.08 CPI`)** | **`1.94×`** | Pointer chase across 1 MiB |
| `fence_clean` (isolated) | Ordering | `38.12 cyc/op` | **`29.00 cyc/op`** | **`1.31×`** | Clean barrier (`dirty_bank_mask == 0`) |
| `ddr_amoadd_relaxed` | RV64A AMO | `144.85 cyc/op` | **`97.33 cyc/op`** | **`1.49×`** | Both-side barrier + WT store |
| `ddr_lrsc_relaxed` | RV64A LR/SC | `224.08 cyc/pair` | **`158.56 cyc/pair`** | **`1.41×`** | Both-side barrier + WT store |
| `umode_ecall_delegated` | U→S trap | `102,419 cyc` | **`47,790 cyc`** | **`2.14×`** | S-mode trap handler in cached DDR3 |
| `sbi_ping_ecall` | S→M SBI | `156,489 cyc` | **`152,874 cyc`** | **`1.02×`** | Resident M-monitor lives in uncached BRAM |
| `clint_timer_wfi` (wake aux) | Timer + WFI | `2,306 cyc` S / `93 cyc` M | **`2,227 cyc` S / `50 cyc` M** | **`1.04×` / `1.86×`** | M-mode wakes directly into cached DDR3 |
| `e2e_frame_pipeline` | 32×256 B E2E | `337,650.5 cyc` (`18.92 CPI`, `2.31 MiB/s`) | **`153,081.0 cyc` (`8.58 CPI`, `5.10 MiB/s`)** | **`2.21×`** | Identical `17,850` instructions |

### HPS ↔ S-Mode Mailbox RTT (`30` reps each, `0` errors)

| Payload | Metric | `4fa3e0d` Uncached | **`cache-l1-v0`** | Speedup |
| --- | --- | ---: | ---: | ---: |
| **64 B** | HPS end-to-end RTT (median) | `738.30 µs` | **`565.79 µs`** | **`1.30×`** |
| **64 B** | Core service time (`651` ins) | `286.07 µs` (`14,303 cyc`) | **`129.81 µs` (`6,490 cyc`)** | **`2.20×`** |
| **64 B** | M→S wake latency | `53.54 µs` (`2,677 ticks`) | **`51.96 µs` (`2,598 ticks`)** | `1.03×` |
| **512 B** | HPS end-to-end RTT (median) | `2,522.30 µs` | **`1,504.36 µs`** | **`1.68×`** |
| **512 B** | Core service time | `1,809.17 µs` (`90,455 cyc`) | **`810.81 µs` (`40,538 cyc`)** | **`2.23×`** |

---

## 6. Architectural Takeaways & Next Bottlenecks

1. **Sequential FSM overhead is now the #1 performance limit:** With L1 I-fetch
   hits taking 2 cycles behind `ingrid_spade_memory`, aligned ALU/Zbb
   instructions now run at exactly **`7.00 CPI`** (`FetchRequest` →
   `FetchResponse` [2 L1 cycles] → `Execute` → `Compute`), down from `16.30 CPI`.
   Further CPI reduction requires pipelining (fetch/decode/execute overlap) or
   reducing `ingrid_spade_memory` + L1 lookup handshake overhead.
2. **Write-through + direct-mapped trade-offs:** Write-through keeps
   `dirty_bank_mask[7:0]` accurate with zero wrapper complexity and already
   doubles 64 KiB DDR3 write/copy throughput via cached instruction fetches and
   32-byte read refills. A future write-back or 2-way cache (`v1`) will improve
   write-heavy and conflict-heavy workloads once core CPI is lower.
3. **M-monitor BRAM latency:** S→M SBI calls (`sbi_ping_ecall`) barely sped up
   (`1.02×`) because the resident M-mode monitor executes from uncached BRAM
   behind the `core_pll`↔`clk_0` QSys clock crosser, whereas delegated U→S traps
   and S-mode kernel code in cached DDR3 gained `2.14×–2.37×`.
