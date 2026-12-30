# Physical-Board Performance Baseline (`4fa3e0d`, 50 MHz RV64IMACSU + Zbb + PR #73)

> [!IMPORTANT]
> This document is an immutable point-in-time performance baseline recorded on
> physical **Terasic DE10-Nano** (`5CSEBA6U23I7`) silicon at `master` commit
> `4fa3e0d740c275c9cd784701cd0258371b1f62c1` (post-PR #73 platform ordering for
> `FENCE` and atomics), collected **before** any physical-frame allocator
> implementation, L1 cache implementation, or core microarchitecture
> optimization. Every runtime performance number below is measured on live
> hardware running a freshly built, 4-corner timing-closed bitstream compiled
> from `4fa3e0d`. No simulator numbers or historical pre-PR #73 bitstream runs
> are mixed into the live measurements.

## Executive Summary

- **Fresh post-fit Quartus timing & area (`4fa3e0d`):** Closes all 4 Cyclone V
  PVT corners at **50.0 MHz** (`TNS = 0.000 ns` across Setup, Hold, Recovery,
  Removal, and MPW). Worst-case Slow 1100 mV 100 °C `core_pll.outclk0`
  (`divclk`) Fmax is **52.30 MHz** (`+0.880 ns` setup slack; `53.78 MHz` /
  `+1.405 ns` at −40 °C). The core+SoC uses **12,001 / 41,910 ALMs (29%)**,
  **12,031 registers**, **37 / 553 M10Ks (7%; 516 M10Ks free)**, and
  **9 / 112 DSP blocks (8%)**. The #1 Fmax critical path is **combinational
  PMP granule evaluation** (`state[3] → pmp_access_allowed_precomp →
  writeback → regfile`, `18.599 ns`, `69.7%` routing interconnect).
- **Live PR #73 hardware validation & clock calibration:** The freshly built
  `.rbf` (ASM checksum `0x033FEC3A`, SysID Timestamp `0x6b353a3a`) booted via
  U-Boot `boot.scr` with zero JTAG intervention, passed 11-stage `ddr-proof.bin`
  and S-mode `kernel.bin` + `ipc smoke` validation with zero `cache_ctrl`
  errors, and measured a physical core clock of **`49.998037 MHz`**
  (`-39.3 ppm` vs nominal `50.000 MHz`) across `10 × 0.5 s` intervals against
  ARM `CLOCK_MONOTONIC_RAW`.
- **Uncached DDR3 instruction fetch dominates CPI:** With `ingrid_cache_seam` in
  pass-through (`HAS_CACHE_STORAGE = 0`), aligned RV64I ALU and `Zbb`
  instructions executing from DDR3 average **`16.30 CPI`** (`~3.07 MIPS` peak
  aligned instruction rate), RV64M multiplies **`17.00 CPI`**, RV64M 64-bit/32-bit
  non-zero divides **`35.94–36.04 CPI`** (`+64` cycles per divide), and
  sequential 64 KiB DDR3 memory loops achieve **`6.93 MiB/s` read** (`22.01 CPI`),
  **`7.62 MiB/s` write** (`18.19 CPI`), and **`10.41 MiB/s` R+W copy**
  (`22.56 CPI`). Compared to 1 KiB BRAM accesses (`7.65 MiB/s` read, `7.67 MiB/s`
  write), DDR3 adds **`+7.61` cycles per 64-bit load** (`1.15×`) and only
  **`+1.77` cycles per 64-bit store** (`1.04×`) because `f2h_sdram0` accepts
  writes without waiting for read return.
- **PR #73 ordering cost quantified on silicon:** A clean `fence rw, rw`
  (`dirty_bank_mask == 0`, 5 sequential low-bus readback barriers + `seam.drain`)
  costs **`38.12` isolated cycles** (`0.76 µs`). Each dirty 4 KiB DDR bank adds
  **`~9.85` cycles** (`47.98` cycles for 1 dirty bank, `128.81` cycles for all
  8 dirty banks). Because PR #73 triggers ordering on both sides of every
  atomic regardless of `aq`/`rl` bits, relaxed, `.aq`, `.rl`, and `.aqrl`
  variants measure identically within `0.15%`: **`144.8` cycles/op** for DDR3
  `amoadd.d` (`130.3` in BRAM) and **`224.1` cycles/pair** for DDR3 `lr.d/sc.d`
  (`206.5` in BRAM).
- **System events & privilege modes:** Non-trapping compute and aligned memory
  kernels execute at identical speed in S-mode and M-mode (`1.0000×`). On
  compiled RV64C code, however, 32-bit instructions landing at `addr & 7 == 6`
  incur an extra DDR fetch beat (`FetchHiRequest`, `~16` cycles), swinging
  identical `17,850`-instruction `e2e_frame_pipeline` execution by **`9.9%`**
  (`337,650.5` S-mode vs `370,998.0` M-mode cycles). CLINT timer + `WFI`
  wake-up latency is **`2,306` cycles (`46.12 µs`)** in S-mode (M-monitor proxy
  trap + S-mode `stvec`) versus **`93` cycles (`1.86 µs`)** in M-mode (`24.8×`
  faster). HPS↔S-mode mailbox round-trips measure **`738.3 µs` (64 B)** and
  **`2,522.3 µs` (512 B)** end-to-end on ARM Linux, with fixed **`53.54 µs`**
  (`2,677` cycles) M→S wake latency and **`286.1 µs` / `1,809.2 µs`** core
  service time. Fabric UART 64 B TX streams at **`276,827` cycles** (`0.13%`
  above the exact `276,480`-cycle wire-speed minimum at `115,740.74` baud).
- **Official EEMBC CoreMark `v1.02` baseline (`>= 10 s`, 6/6 validated):**
  - **S-mode:** **`6.7915 CoreMark`** (`0.135835 CoreMark/MHz` @ `49.998 MHz`,
    `6.7917` @ nominal `50.000 MHz`), `110` iterations in `16.197 s`
    (`809,806,953` cycles, `38,510,784` instructions, **`CPI = 21.0281`**,
    `2.378 MIPS`, `crcfinal = 0x0134`).
  - **M-mode:** **`6.8475 CoreMark`** (`0.136955 CoreMark/MHz` @ `49.998 MHz`,
    `6.8478` @ nominal `50.000 MHz`), `110` iterations in `16.064 s`
    (`803,182,136` cycles, identical `38,510,784` instructions,
    **`CPI = 20.8560`**, `2.397 MIPS`, `crcfinal = 0x0134`). The `0.82%` delta
    is explained by a 4-byte linker shift in `notify_hps()` producing `159` vs
    `170` RV64C 2-beat straddling 32-bit instructions (`addr & 7 == 6`).

---

## Provenance, Bitstream Identity & Evidence Boundaries

### Source & Toolchain Provenance

| Item | Verified Value |
| --- | --- |
| Repository / Baseline Commit | `Mikadore/ingrid_soc` `master` @ `4fa3e0d740c275c9cd784701cd0258371b1f62c1` (PR #73) |
| Feature Branch / Worktree | `codex/board-perf-baseline` (isolated worktree; main checkout & `.vscode/` preserved untouched) |
| Target Silicon | Terasic DE10-Nano, Cyclone V SoC `5CSEBA6U23I7` |
| Core ISA & Mode | Single-hart Spade `RV64IMAC` + `Zbb` + `Zicsr` + `Zicntr`, M/S/U modes, `satp = Bare`, pass-through `ingrid_cache_seam` (no L1 cache) |
| Configured / Calibrated Core Clock | `50.000000 MHz` configured (`core_pll.outclk0`) / **`49.998037 MHz`** observed (`-39.3 ppm`, median of `10 × 0.5 s`) |
| Quartus Prime | `25.1std.0 Build 1129 10/21/2025 SC Lite Edition` |
| Swim / Spade | `swim v0.21.0-r379-278293c` (`build/spade.sv` SHA-256 `82772c446257cbfb88f44bc949f34d6284dc610bc7480694b012b7396202192a`) |
| Soft-Core Compiler | Pinned `zig 0.17.1` (`clang version 22.1.8`), `-mcpu=baseline_rv64+a+c+m+zaamo+zalrsc+zbb+zca+zicntr+zicsr-f-d` |
| HPS Linux & Toolchain | `Linux ingrid-de10 6.18.68 #16 SMP Fri Dec 25 08:31:46 UTC 2026 armv7l`, `rustc 1.101.0`, `ingrid-hps` |
| CoreMark Upstream | Official EEMBC CoreMark `v1.02` (`96a71e474305e2ba177bcc5427a46f5429582bc8`, unmodified) |

### Bitstream & Payload Artifacts

| Artifact | Size | SHA-256 / Identity |
| --- | ---: | --- |
| `DE10_NANO_SoC_GHRD.rbf` (live `/boot/soc_system.rbf`) | 2,503,700 B | `e07b594e84d87bd8e832092a33865c263ae86effa8a1b868b0a63e0aef6a8ec9` (ASM checksum `0x033FEC3A`, SysID `0x494e4752`, Timestamp `0x6b353a3a`) |
| `DE10_NANO_SoC_GHRD.sof` | 7,463,180 B | `78d485b863c0952b46440520d05f63b313c34b33e372c6355729c2bf19527759` |
| `bootloader.bin` (embedded in BRAM MIF) | 2,820 B | `cdbc879e952d9a5a24ecc547e74e9197d8208b9713341357a1fa6ebea55e125b` |
| `bench-smode.bin` (60 cases, S-mode) | 8,792 B | `35828b0a7233382fa0e9a1d4828f480a03fc2de253d05c9b81407884b8d66a61` |
| `bench-mmode.bin` (26 cases, M-mode) | 6,152 B | `e2513d7d8a02fae52a5c80e67f35d23e4a8c39646d0911c1908ee9da37ff13a3` |
| `coremark-smode.bin` (EEMBC v1.02, S-mode, `-O3`) | 11,344 B | `802b36d6774a5424616630ac999aa2af0d940e6e2ce310d0ce11dec72b9811f5` |
| `coremark-mmode.bin` (EEMBC v1.02, M-mode, `-O3`) | 11,344 B | `83315aba00276b895334ed1f1311d2837096612c8d9bd39e186771b39631bb52` |
| Prior `/boot` backup on `de10nano` | — | `/boot/backup-pre-4fa3e0d-20261230/soc_system.rbf` (`faed6db4466aed441f5ef558a1f19198437fe124997982815872950b78f8e6f0`, SysID `0x6b352024`, pre-PR #73) |

> [!NOTE]
> **Board restoration:** To restore the board's prior pre-PR #73 bitstream at
> any time without rewriting the SD card image, run on `de10nano`:
> `cp /boot/backup-pre-4fa3e0d-20261230/soc_system.rbf /boot/soc_system.rbf && sync && reboot`.

### Evidence-Tier Separation

| Evidence Tier | Scope in This Report | Source |
| --- | --- | --- |
| **Live DE10-Nano silicon (`4fa3e0d`)** | All custom microbenchmarks (`2,580` timed runs), clock calibration (`10 × 0.5 s`), HPS/mailbox RTT (`60` runs), `ddr-proof` + S-mode `kernel` smoke, and EEMBC CoreMark `v1.02` (`6` official runs) | `experiments/board-perf-baseline/results/raw_board_run.json`, `experiments/coremark/results/raw_coremark_4fa3e0d.json` |
| **Post-fit Quartus STA & Fitter (`4fa3e0d`)** | 4-corner PVT timing closure, Slow 100 °C critical path, Fast −40 °C hold path, PLL & per-entity ALM/Reg/M10K/DSP breakdown | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.{sta,fit,asm}.rpt`, `experiments/board-perf-baseline/results/quartus_4fa3e0d_{timing,detailed}.json` |
| **Verilator / Cocotb simulation** | Not used for any runtime performance figure here; only referenced as prior functional validation of PR #73 | `master` history (PR #73) |
| **Historical board records (pre-PR #73)** | Cited only for Fmax evolution context (`58.20 MHz` in [30-50mhz-single-source-clock-bringup](../bringup-log/30-50mhz-single-source-clock-bringup.md); `53.50 MHz` in [32-ddr3-smode-rv64imacsu-bringup](../bringup-log/32-ddr3-smode-rv64imacsu-bringup.md)) | `docs/history/` |

---

## 1. FPGA / Quartus Timing & Resource Analysis (`4fa3e0d`)

### 1.1 Four-Corner PVT Timing Closure

All internal FPGA clock domains close timing across all four Cyclone V
`5CSEBA6U23I7` PVT corners with **`0.000 ns` Total Negative Slack (TNS)** for
Setup, Hold, Recovery, Removal, and Minimum Pulse Width. `core_pll`
(`FRACTIONALPLL_X0_Y15_N0`, Integer PLL) multiplies `FPGA_CLK1_50` (`50.0 MHz`)
to a `300.0 MHz` VCO and divides down to `50.0 MHz` (`20.000 ns` period) on
`core_pll.outclk0` (`divclk`).

| PVT Corner | `divclk` Fmax | `divclk` Setup | `divclk` Hold | `divclk` Rec / Rem | `FPGA_CLK1_50` Fmax / Setup / Hold | `hps_sdram` (`afi_clk_write_clk`) Setup / Hold | Design TNS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Slow 1100 mV 100 °C** | **52.30 MHz** | **+0.880 ns** | +0.299 ns | +15.353 / +1.200 ns | 87.38 MHz / +8.556 / +0.286 ns | +1.574 / +0.164 ns | **0.000 ns** |
| **Slow 1100 mV −40 °C** | **53.78 MHz** | **+1.405 ns** | +0.234 ns | +15.643 / +1.111 ns | 89.98 MHz / +8.887 / +0.244 ns | +1.573 / +0.216 ns | **0.000 ns** |
| **Fast 1100 mV 100 °C** | — | +8.775 ns | +0.178 ns | +17.155 / +0.579 ns | — / +13.374 / +0.150 ns | +2.113 / +0.083 ns | **0.000 ns** |
| **Fast 1100 mV −40 °C** | — | +10.799 ns | **+0.151 ns** | +17.716 / +0.457 ns | — / +14.541 / **+0.072 ns** | +2.113 / **+0.076 ns** | **0.000 ns** |

Compared to the pre-PR #73 Phase 10 fit (`53.50 MHz`, `+1.308 ns` Slow 100 °C
setup slack, `12,104` ALMs in [32-ddr3-smode-rv64imacsu-bringup](../bringup-log/32-ddr3-smode-rv64imacsu-bringup.md)),
PR #73 reduced ALM count slightly (`12,001` vs `12,104`) and shifted Slow 100 °C
Fmax by `−1.20 MHz` (`−0.428 ns` setup slack) while staying `+2.30 MHz` above
the 50 MHz target.

### 1.2 Critical Path Anatomy (`divclk`, Slow 1100 mV 100 °C)

All 10 worst setup paths on `divclk` (`+0.880 ns` to `+0.980 ns` slack) share
the exact same architectural chain — **not** PR #73's bus-ordering wrapper and
**not** the RV64M multiplier/divider:

| Property | Worst Setup Path (#1, Slow 100 °C) | Worst Hold Path (#1, Fast −40 °C) |
| --- | --- | --- |
| Launch Node | `ingrid_spade_core\|state[3]` | `ingrid_cache_ctrl\|maint_epoch[22]` |
| Latch Node | `ingrid_spade_core\|regfile_0\|regs[2026]` | `ingrid_cache_ctrl\|st_snapshot_c[54]` |
| Slack / Relationship | **`+0.880 ns`** / `20.000 ns` | **`+0.151 ns`** / `0.000 ns` |
| Data Delay / Clock Skew | `18.599 ns` / `−0.441 ns` | `0.349 ns` / `+0.198 ns` |
| Combinational Breakdown | `17` cells (`5.816 ns` CELL vs **`13.361 ns` IC = `69.7%` routing**) | Single register-to-register hop |
| Logical Chain | `state[3]` → `pmp_check_addr[35]` → `pmp_access_allowed_precomp` (`entry_matches_granule_7`, `g2_ok`) → `writeback[42]` mux → `regfile_0\|regs[2026]` | Snapshot capture inside `ingrid_cache_ctrl` |

### 1.3 Post-Fit Resource Utilization by Entity (`5CSEBA6U23I7`)

Total chip utilization is **29% ALMs**, **7% M10K BRAMs**, and **8% DSPs**,
leaving **`29,909` free ALMs (71.4%)** and **`516` free M10Ks (93.3%)** for
future L1 instruction/data caches and TLB/MMU structures.

| Entity / Subsystem | ALMs | % of SoC | Dedicated Regs | M10K Blocks | DSP Blocks | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| **Total `DE10_NANO_SoC_GHRD`** | **12,001** | **100.0%** | **12,031** | **37 / 553** | **9 / 112** | `264,448 / 5,662,720` block mem bits (`5%`) |
| `ingrid_spade_core` (RV64IMACSU+Zbb core) | **8,027.2** | 66.9% | 5,759 | 0 | 9 | All core logic + FF regfile |
| ↳ Core top / FSM / writeback (self) | 1,653.9 | 13.8% | 1,125 | 0 | 0 | 18-state FSM + trap/writeback muxing |
| ↳ `pmp_access_allowed_precomp` | **1,421.4** | 11.8% | 0 | 0 | 0 | Combinational 8-entry PMP check (#1 Fmax limiter) |
| ↳ `regfile` (32×64-bit FF bank) | **1,381.4** | 11.5% | 2,041 | 0 | 0 | Flip-flop array (no M10K) |
| ↳ `ingrid_machine_csr` | 1,068.3 | 8.9% | 1,760 | 0 | 0 | M/S CSRs, counters, PMP config regs |
| ↳ `ingrid_alu` | 732.8 | 6.1% | 0 | 0 | 0 | Registered inputs + 64-bit ALU |
| ↳ `ingrid_divider` | 458.8 | 3.8% | 358 | 0 | 0 | 64-step restoring divider |
| ↳ `ingrid_bitmanip` (`Zbb`) | 452.7 | 3.8% | 0 | 0 | 0 | Combinational Zbb (same 2-cycle Compute as ALU) |
| ↳ `ingrid_spade_memory` | 355.8 | 3.0% | 212 | 0 | 0 | Avalon-MM + RV64C 2-beat fetch state |
| ↳ `ingrid_multiplier` | 238.2 | 2.0% | 263 | 0 | **9** | `8× 27×27` + `1× two-18×18` unsigned DSP blocks |
| ↳ `decode` + `decompress` + `amo_compute` | 261.5 | 2.2% | 0 | 0 | 0 | RV64I/M/A/C/Zbb decode + AMO ALU |
| `ingrid_spade_core_wrapper` (ordering/restart shim) | 466.0 | 3.9% | 59 | 0 | 0 | PR #73 5-slave barrier + DDR dirty-bank drain FSM |
| `ingrid_cache_seam` (pass-through) | 124.0 | 1.0% | 163 | 0 | 0 | `HAS_CACHE_STORAGE = 0`, 64→256-bit DDR bridge |
| `ingrid_mailbox` | 381.1 | 3.2% | 820 | 0 | 0 | Dual-clock HPS↔Core doorbell + `HPS_NOTIFY` |
| `ingrid_cache_ctrl` | 180.3 | 1.5% | 285 | 0 | 0 | Drain/invalidate/error control block |
| `ingrid_uart_wrapper` | 175.5 | 1.5% | 281 | 0 | 0 | 8-byte TX/RX FIFOs, divisor `27` |
| `ingrid_clint_wrapper` | 129.3 | 1.1% | 172 | 0 | 0 | `MSIP`, `MTIME`, `MTIMECMP` |
| `ingrid_bringup` | 123.1 | 1.0% | 197 | 0 | 0 | Warm core restart controller |
| `onchip_memory2_0` (32 KiB BRAM) | 0.7 | <0.1% | 0 | **32** | 0 | True dual-port `4096×64` M10Ks |
| `mm_interconnect_{0,2,3,4}` | 1,266.1 | 10.5% | 2,182 | 1 | 0 | Platform Designer Avalon-MM fabrics |
| GHRD debug / JTAG masters / ILC / PIO / bridges | 965.3 | 8.0% | 1,646 | 4 | 0 | `fpga_only_master`, `hps_only_master`, `jtag_uart`, `ilc` |

---

## 2. Measurement Methodology, Memory Safety & Clock Calibration

### 2.1 Memory Map Partitioning & Runtime Integrity Verification

Every benchmark payload is linked against `build/generated/ingrid_platform.ld`
into strictly non-overlapping DDR3 and BRAM regions, audited by
`sw/tools/check_rv64i.py --kind payload --isa rv64imac_zbb`, and verified at
runtime with canary guards and FNV-1a telemetry digests:

| Region | Core Address Range | Size | Purpose & Isolation Guarantee |
| --- | --- | ---: | --- |
| Reserved BRAM (untouched) | `0x0000_0000..0x0000_407F`, `0x0000_4800..0x0000_7FFF` | 30 KiB | Bootloader/M-monitor, `HANDOFF`, `RESULT`, `m2s_events`, `IPC` — never overwritten by scratch |
| Safe BRAM Scratch (custom suite) | `0x0000_4100..0x0000_46FF` | 1,536 B | Strictly inside unallocated `[0x4080, 0x4800)` gap, bracketed by 4× 64 B canary guard bands (`1 KiB` buf A, `64 B` atomic scratch) |
| Payload Image | `0x8000_0000..0x800F_FFFF` | <1 MiB | Code + rodata + data + bss (`bench-smode` 8.8 KiB, `coremark-smode` 11.3 KiB; link-time `ASSERT`) |
| Structured Telemetry / Log | `0x8010_0000..0x801F_FFFF` | 1 MiB | Custom suite `INGPERF1` header + `RunRecord` array, or CoreMark `INGCMRK1` header + text log (FNV-1a verified on HPS) |
| DDR3 Buffers A & B (custom suite) | `0x8020_0000..0x805F_FFFF` | 4 MiB | 4 KiB-aligned buffers across all 8 dirty-tracking banks (`addr[14:12]`) + 1 MiB scatter chase table |
| DDR3 Atomic & E2E Scratch | `0x8060_0000..0x807F_FFFF` | 2 MiB | Single-hart atomic scratch (`0x8060_0000`) & E2E pipeline scratch (`0x8070_0000`); HPS idle during all core tests |
| Stack Guard & Stack | `0x83FF_DFC0..0x8400_0000` (custom) / `0x83FF_BFC0..0x8400_0000` (CoreMark) | 8 KiB / 16 KiB | 64 B canary guard band verified post-run; `0` guard violations across all runs |

Every run verified **all integrity bits** (`0x7f` for custom suite, `0x1f` for
CoreMark: `HANDOFF` magic intact, stack guard intact, BRAM guards intact,
`m2s_events` untouched, `cache_ctrl` error bits clear, 100% deterministic
checksums across all 30 reps, and exact FNV-1a readback match on HPS). **Zero
runs were discarded.**

### 2.2 Overhead Envelope, `cycle` vs `time` Cross-Check & Physical Clock Calibration

- **Counter capture & envelope adjustment:** Each timed repetition executes
  `fence rw, rw` (so no stale DDR dirty-bank drain leaks into the next rep),
  reads `.balign 4` `rdcycle`/`rdinstret`/`rdtime`, executes the workload, and
  reads the triad again using 64-bit wrap-safe subtraction. All microbenchmarks
  run **5 warm-up + 30 timed repetitions**. The call-wrapped harness envelope
  `empty_call` (`[01]`) measures **`131.0` cycles** (p5 `131`, p95 `143`, min
  `131`, max `145`, `8` instructions) versus back-to-back `empty_direct`
  (`[00]`) at **`51.0` cycles** (`3` instructions). Overhead-adjusted numbers
  subtract the `empty_call` median (`131` cycles, `8` instructions) for all
  call-wrapped cases; `empty_direct`, `empty_call`, and inline `clint_timer_wfi`
  are reported raw.
- **`cycle` vs `time` cross-check:** Over the entire S-mode suite
  (`153,236,679` cycles = `3.065 s`) and entire M-mode suite (`71,176,562`
  cycles = `1.424 s`), **`suite_d_cycle - suite_d_time == 0` exactly**. Across
  the 16-second CoreMark runs (`803.2M–809.8M` cycles), `d_cycle - d_time` is
  `0` (M-mode) and `-1` (S-mode, `0.0012 ppm`). Individual microbenchmarks show
  bounded non-cumulative `c - t` jitter in `[-21, +16]` cycles because the
  sequential `rdcycle → rdinstret → rdtime` triad executes two uncached DDR3
  instruction fetches (`~32` cycles) between reading `cycle` and reading `time`,
  so small DDR3 fetch-latency differences between the start and end triads shift
  `d_cycle - d_time` by at most one fetch delta without any frequency drift.
- **Physical core clock calibration (`10 × 0.5 s` symmetric GIC IRQ pulses):**
  The S-mode interactive server emits two identical `HPS_NOTIFY` GIC SPI 43
  pulses separated by `target = 25,000,000` CLINT ticks (`0.5 s` nominal) with
  pre-armed UIO IRQs and zero BRAM writes between pulses:
  - Median observed clock: **`49.998037 MHz`** (`-39.3 ppm` vs `50.000 MHz`)
  - Min / p5 / p95 / Max: `49.996770` / `49.996862` / `50.000939` / `50.001330 MHz` (`CV = 0.003%`)
  - `d_cycle` vs `d_time` across all 10 intervals (`25,000,159..25,000,219` ticks):
    max difference `[-10, +5]` ticks (`< 0.4 ppm`).
  - All elapsed times, ops/s, and bandwidths below convert cycles using the
    observed calibrated clock **`49.998037 MHz`**.
- **Variance note:** 57 of 60 S-mode cases exhibit **`CV <= 0.69%`** (51 cases
  **`CV <= 0.16%`**). The only non-envelope case with `CV > 1%` is the first
  workload `int_alu_dep` (`CV = 1.30%` S-mode, `1.39%` M-mode), where reps
  22–29 show `+150..+1,500`-cycle (`3–30 µs`) spikes right as `ingrid-hps core
  reboot` finishes process teardown on the shared HPS DDR3 controller; all runs
  are retained and included in min/p5/median/p95/max.

---

## 3. Custom Physical-Board Microbenchmarks (`4fa3e0d`, S-Mode & M-Mode)

All S-mode tables below report **30 timed repetitions** after 5 warm-ups (`0`
discarded, 100% unique checksums across reps). Required instruction mnemonics
and all 10 RV64A `aq`/`rl` encodings were verified present in the linked
disassembly (`build/bench/manifest.json`).

### 3.1 Category 0 & 1 — Measurement Envelopes, Integer Execution & Branches (S-Mode)

| ID | Workload | Ops | Raw Med Cyc | Adj Med Cyc | Adj p5 / p95 | Adj Min / Max | CV% | Adj Ins | Adj CPI | Elapsed (µs) | Throughput | Checksum |
| -: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 00 | `empty_direct` | 0 | 51.0 | 51.0 | 51 / 55 | 51 / 58 | 3.45% | 3 | 17.00 | 1.02 | — | `0x0000000000000000` |
| 01 | `empty_call` | 0 | 131.0 | 131.0 | 131 / 143 | 131 / 145 | 3.40% | 8 | 16.38 | 2.62 | — | `0x517cc1b727220a95` |
| 10 | `int_alu_dep` | 1,024 | 21,091.0 | 20,960.0 | 20,955 / 21,276 | 20,949 / 22,418 | 1.30% | 1,286 | **16.30** | 419.22 | 2,442.7 kops/s | `0xfffffffff152937b` |
| 11 | `int_alu_indep` | 1,024 | 21,333.0 | 21,202.0 | 21,194 / 21,255 | 21,191 / 21,426 | 0.21% | 1,301 | **16.30** | 424.06 | 2,414.8 kops/s | `0xae833e2cd5a1317c` |
| 12 | `int_shift_logic` | 1,280 | 25,259.5 | 25,128.5 | 25,119 / 25,163 | 25,117 / 25,194 | 0.06% | 1,542 | **16.30** | 502.59 | 2,546.8 kops/s | `0x00000000552a234d` |
| 13 | `branch_taken` | 1,024 | 29,365.0 | 29,234.0 | 29,229 / 29,244 | 29,228 / 29,252 | 0.02% | 1,794 | **16.30** | 584.70 | 1,751.3 kops/s | `0x517cc1b727220b95` |
| 14 | `branch_not_taken` | 1,024 | 29,365.0 | 29,234.0 | 29,227 / 29,247 | 29,224 / 29,288 | 0.04% | 1,794 | **16.30** | 584.70 | 1,751.3 kops/s | `0x517cc1b727220b95` |

**Key observations:**
- Dependent (`int_alu_dep`) and 8-way independent (`int_alu_indep`) ALU chains
  measure the exact same **`16.30 CPI`** (non-pipelined sequential core: zero
  ILP, zero RAW hazard penalty).
- Always-taken and never-taken branches execute in the **exact same median
  cycle count (`29,234.0` cycles, `16.30 CPI`)** because there is no speculative
  fetch or branch predictor to flush.

### 3.2 Category 2 — RV64M Multiply, Divide & RV64 `Zbb` Bit Manipulation (S-Mode)

| ID | Workload | Ops | Raw Med Cyc | Adj Med Cyc | Adj p5 / p95 | Adj Min / Max | CV% | Adj Ins | Adj CPI | Elapsed (µs) | Throughput | Checksum |
| -: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 20 | `mul_low` (`mul`, `mulw`) | 512 | 12,235.5 | 12,104.5 | 12,098 / 12,120 | 12,098 / 12,120 | 0.07% | 712 | **17.00** | 242.10 | 2,114.8 kops/s | `0x000000004f9e82d5` |
| 21 | `mul_high` (`mulh`/`hu`/`hsu`) | 512 | 13,308.5 | 13,177.5 | 13,169 / 13,184 | 13,169 / 13,184 | 0.03% | 775 | **17.00** | 263.56 | 1,942.6 kops/s | `0x517cc1b72721648a` |
| 22 | `div_rem_64` (non-zero) | 256 | 30,285.0 | 30,154.0 | 30,153 / 30,168 | 30,141 / 30,185 | 0.03% | 839 | **35.94** | 603.10 | 424.5 kops/s | `0xae833ef4d8bfd32b` |
| 23 | `div_rem_32` (non-zero) | 256 | 30,221.0 | 30,090.0 | 30,081 / 30,099 | 30,081 / 30,099 | 0.02% | 835 | **36.04** | 601.82 | 425.4 kops/s | `0x517cc1b7b41f6155` |
| 24 | `div_by_zero` (fast path) | 256 | 12,097.0 | 11,966.0 | 11,959 / 11,972 | 11,959 / 11,974 | 0.03% | 704 | **17.00** | 239.33 | 1,069.7 kops/s | `0x517cc1b727220c55` |
| 25 | `zbb_count_perm` (`clz`/`ctz`/`cpop`/`rev8`/`orc.b`...) | 1,024 | 39,775.0 | 39,644.0 | 39,634 / 39,650 | 39,632 / 39,650 | 0.01% | 2,433 | **16.29** | 792.91 | 1,291.4 kops/s | `0xd147c1b727222a8e` |
| 26 | `zbb_rot_logic_minmax` (`rol`/`ror`/`andn`/`min`/`sext.b`...) | 1,000 | 26,267.0 | 26,136.0 | 26,136 / 26,140 | 26,136 / 26,140 | 0.01% | 1,604 | **16.29** | 522.74 | 1,913.0 kops/s | `0xf494bb05de62f3d7` |

**Key observations:**
- **RV64M multiply:** Both low (`mul`/`mulw`) and high (`mulh`/`mulhu`/`mulhsu`)
  measure `17.00 CPI`, matching the 1-cycle registered DSP multiplier (`+1`
  cycle over ALU for the `71%` multiply fraction in the loop).
- **RV64M divide:** Non-zero 64-bit (`30,154` cyc, `839` ins) and 32-bit
  (`30,090` cyc, `835` ins) divides add **`(30,154 - 839×16.30) / 256 ≈ 64.4`
  cycles per divide**, matching the 65-cycle restoring divider FSM. Dividing by
  zero hits the 1-cycle fast path (`17.00 CPI`, identical to multiply).
- **RV64 `Zbb`:** Both Zbb suites measure **`16.29 CPI`** — completely
  indistinguishable from base RV64I ALU (`16.30 CPI`), confirming zero cycle
  penalty for single-cycle combinational Zbb instructions.

### 3.3 Category 3 — Memory: Safe BRAM vs 64 MiB DDR3 (`f2h_sdram0`, S-Mode)

| ID | Workload | Bytes Moved | Raw Med Cyc | Adj Med Cyc | Adj p5 / p95 | CV% | Adj Ins | Adj CPI | Elapsed (µs) | Effective BW | Checksum |
| -: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 30 | `mem_bram_read_256B` | 256 B | 1,799.5 | 1,668.5 | 1,654 / 1,684 | 0.69% | 83 | 20.10 | 33.37 | 7.32 MiB/s | `0x882e903ca192ff80` |
| 31 | `mem_bram_read_1KiB` | 1,024 B | 6,511.5 | 6,380.5 | 6,378 / 6,383 | 0.12% | 323 | 19.75 | 127.62 | **7.65 MiB/s** | `0x9f4d8ccd9a480700` |
| 32 | `mem_bram_write_256B` | 256 B | 1,804.0 | 1,673.0 | 1,661 / 1,692 | 0.49% | 95 | 17.61 | 33.46 | 7.30 MiB/s | `0x0000000000000000` |
| 33 | `mem_bram_write_1KiB` | 1,024 B | 6,496.0 | 6,365.0 | 6,359 / 6,380 | 0.11% | 359 | 17.73 | 127.30 | **7.67 MiB/s** | `0x0000000000000000` |
| 34 | `mem_bram_copy_512B` | 1,024 B (R+W) | 4,358.0 | 4,227.0 | 4,215 / 4,227 | 0.13% | 211 | 20.03 | 84.54 | **11.55 MiB/s** | `0x07e49745d861e700` |
| 35 | `mem_bram_checksum_1KiB` | 1,024 B | 13,880.0 | 13,749.0 | 13,739 / 13,774 | 0.08% | 774 | 17.76 | 274.99 | 3.55 MiB/s | `0x2d749b68642bc5a9` |
| 36 | `mem_bram_stride_64B` | 128 B | 1,872.0 | 1,741.0 | 1,726 / 1,752 | 0.41% | 98 | 17.77 | 34.82 | 3.51 MiB/s | `0x9591b2c0213921e9` |
| 40 | `mem_ddr_read_1KiB` | 1,024 B | 7,485.0 | 7,354.0 | 7,351 / 7,355 | 0.02% | 323 | 22.77 | 147.09 | **6.64 MiB/s** | `0x508476dc138cd4c6` |
| 41 | `mem_ddr_write_1KiB` | 1,024 B | 6,723.0 | 6,592.0 | 6,577 / 6,598 | 0.10% | 359 | 18.36 | 131.85 | **7.41 MiB/s** | `0x0000000000000000` |
| 42 | `mem_ddr_copy_512B` | 1,024 B (R+W) | 4,868.0 | 4,737.0 | 4,737 / 4,742 | 0.10% | 211 | 22.45 | 94.74 | **10.31 MiB/s** | `0x1ae6c725ef6a9046` |
| 43 | `mem_ddr_checksum_1KiB` | 1,024 B | 14,829.0 | 14,698.0 | 14,694 / 14,700 | 0.02% | 774 | 18.99 | 293.97 | 3.32 MiB/s | `0x91351c42bf7358e3` |
| 44 | `mem_ddr_read_16KiB` | 16,384 B | 113,450.0 | 113,319.0 | 113,316 / 113,324 | 0.01% | 5,123 | 22.12 | 2,266.47 | 6.89 MiB/s | `0xec7c450cb28ce000` |
| 45 | `mem_ddr_read_64KiB` | 65,536 B | 450,880.0 | 450,749.0 | 450,731 / 450,822 | 0.01% | 20,483 | **22.01** | 9,015.33 | **6.93 MiB/s** | `0x9c8ff8be39d68100` |
| 46 | `mem_ddr_write_16KiB` | 16,384 B | 102,880.0 | 102,749.0 | 102,705 / 102,768 | 0.02% | 5,639 | 18.22 | 2,055.06 | 7.60 MiB/s | `0x0000000000000000` |
| 47 | `mem_ddr_write_64KiB` | 65,536 B | 410,139.0 | 410,008.0 | 409,990 / 410,213 | 0.02% | 22,535 | **18.19** | 8,200.48 | **7.62 MiB/s** | `0x0000000000000000` |
| 48 | `mem_ddr_copy_16KiB` | 32,768 B (R+W) | 150,245.0 | 150,114.0 | 150,114 / 150,187 | 0.02% | 6,659 | 22.54 | 3,002.40 | 10.41 MiB/s | `0x9fe454408cd03000` |
| 49 | `mem_ddr_copy_64KiB` | 131,072 B (R+W) | 600,713.0 | 600,582.0 | 600,531 / 600,635 | 0.01% | 26,627 | **22.56** | 12,012.11 | **10.41 MiB/s** | `0xfb66ae6151a40100` |
| 50 | `mem_ddr_checksum_64KiB` | 65,536 B | 934,429.0 | 934,298.0 | 934,288 / 934,331 | 0.01% | 49,158 | 19.01 | 18,686.69 | 3.34 MiB/s | `0x61c0a97fd4867eb3` |
| 51 | `mem_ddr_stride_32B` | 2,048 B | 29,354.0 | 29,223.0 | 29,217 / 29,232 | 0.02% | 1,538 | 19.00 | 584.48 | 3.34 MiB/s | `0xa7677cfdb2f9b6cb` |
| 52 | `mem_ddr_stride_4KiB` | 2,048 B | 29,357.0 | 29,226.0 | 29,221 / 29,234 | 0.01% | 1,538 | 19.00 | 584.54 | 3.34 MiB/s | `0x48370150fd1dc513` |
| 53 | `mem_ddr_scatter_read` | 2,048 B (1 MiB) | 25,219.0 | 25,088.0 | 25,084 / 25,088 | 0.01% | 1,283 | 19.55 | 501.78 | 3.89 MiB/s | `0x0000000000000000` |

**Key observations:**
- **BRAM vs DDR3 (1 KiB identical code):** Both execute instructions from
  uncached DDR3, so only the data access differs. Moving 1 KiB data from BRAM
  to DDR3 increases cycles by **`1.153×` (`+7.61` cycles per 64-bit load)** on
  reads and only **`1.036×` (`+1.77` cycles per 64-bit store)** on writes!
- **Flat scaling & stride/scatter invariance:** Bandwidth is nearly flat from
  1 KiB to 64 KiB (`6.64 → 6.93 MiB/s` read, `7.41 → 7.62 MiB/s` write,
  `10.31 → 10.41 MiB/s` copy). Remarkably, **`mem_ddr_stride_32B` (`29,223` cyc)
  and `mem_ddr_stride_4KiB` (`29,226` cyc, spanning 1 MiB)** are identical
  within `0.01%`, and `mem_ddr_scatter_read` (`19.55 CPI`, fewer loop ops per
  load) suffers no cache-thrashing cliff because **there is no L1 cache and
  every instruction fetch already pays a full `f2h_sdram0` round-trip**
  (and `f2h_sdram0` row-buffer conflicts between code fetch at `0x8000_0xxx`
  and data at `0x8020_xxxx` already occur on every access).

### 3.4 Category 4 — Single-Hart Atomics & PR #73 Ordering Decomposition (S-Mode)

| ID | Workload | Ops | Raw Med Cyc | Adj Med Cyc | Adj p5 / p95 | CV% | Adj Ins | Adj CPI | Cyc / Op | Throughput | Checksum |
| -: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 59 | `fence_noop` (control loop ×64) | 64 | 3,298.0 | 3,167.0 | 3,157 / 3,175 | 0.15% | 194 | 16.32 | 49.48 | 1,010.4 kops/s | `0x0000000000000040` |
| 60 | `fence_clean` (`fence rw,rw` ×64, clean) | 64 | 5,738.0 | 5,607.0 | 5,600 / 5,646 | 0.26% | 258 | 21.73 | 87.61 | 570.7 kops/s | `0x0000000000000040` |
| 61 | `store1_nofence` (1 DDR bank ×64) | 64 | 4,723.5 | 4,592.5 | 4,584 / 4,599 | 0.12% | 258 | 17.80 | 71.76 | 5.32 MiB/s | `0x0000000000000041` |
| 62 | `store1_fence` (1 dirty bank + `fence` ×64) | 64 | 7,794.0 | 7,663.0 | 7,644 / 7,663 | 0.10% | 322 | 23.80 | 119.73 | 3.19 MiB/s | `0x0000000000000041` |
| 63 | `store8_nofence` (8 DDR banks ×16) | 128 | 3,800.0 | 3,669.0 | 3,642 / 3,686 | 0.37% | 186 | 19.73 | 229.31/iter | 13.31 MiB/s | `0x0000000000000011` |
| 64 | `store8_fence` (8 dirty banks + `fence` ×16) | 128 | 5,861.0 | 5,730.0 | 5,711 / 5,730 | 0.16% | 202 | 28.37 | 358.13/iter | 8.52 MiB/s | `0x0000000000000011` |
| 65 | `ddr_lrsc_relaxed` (`lr.d` + `sc.d` ×64) | 64 | 14,472.0 | 14,341.0 | 14,332 / 14,369 | 0.10% | 387 | 37.06 | **224.08** | 223.1 kops/s | `0x0000000000000040` |
| 66 | `ddr_lrsc_aq` (`lr.d.aq` + `sc.d` ×64) | 64 | 14,477.5 | 14,346.5 | 14,332 / 14,369 | 0.10% | 387 | 37.07 | **224.16** | 223.0 kops/s | `0x0000000000000040` |
| 67 | `ddr_lrsc_rl` (`lr.d` + `sc.d.rl` ×64) | 64 | 14,477.5 | 14,346.5 | 14,332 / 14,369 | 0.10% | 387 | 37.07 | **224.16** | 223.0 kops/s | `0x0000000000000040` |
| 68 | `ddr_lrsc_aqrl` (`lr.d.aqrl` + `sc.d.aqrl` ×64) | 64 | 14,483.0 | 14,352.0 | 14,332 / 14,369 | 0.09% | 387 | 37.09 | **224.25** | 223.0 kops/s | `0x0000000000000040` |
| 69 | `ddr_sc_fail` (unreserved `sc.d` ×64) | 64 | 7,482.0 | 7,351.0 | 7,349 / 7,369 | 0.11% | 260 | 28.27 | **114.86** | 435.3 kops/s | `0x0000000000000040` |
| 70 | `ddr_amoadd_relaxed` (`amoadd.d` ×64) | 64 | 9,401.5 | 9,270.5 | 9,258 / 9,294 | 0.10% | 259 | 35.79 | **144.85** | 345.2 kops/s | `0x0000000000000000` |
| 71 | `ddr_amoadd_aq` (`amoadd.d.aq` ×64) | 64 | 9,404.5 | 9,273.5 | 9,260 / 9,287 | 0.09% | 259 | 35.81 | **144.90** | 345.1 kops/s | `0x0000000000000000` |
| 72 | `ddr_amoadd_rl` (`amoadd.d.rl` ×64) | 64 | 9,401.5 | 9,270.5 | 9,258 / 9,294 | 0.10% | 259 | 35.79 | **144.85** | 345.2 kops/s | `0x0000000000000000` |
| 73 | `ddr_amoadd_aqrl` (`amoadd.d.aqrl` ×64) | 64 | 9,390.0 | 9,259.0 | 9,259 / 9,265 | 0.04% | 259 | 35.75 | **144.67** | 345.6 kops/s | `0x0000000000000000` |
| 74 | `ddr_amo_mixed` (`swap`/`xor`/`or`/`minu.w` ×32) | 128 | 16,359.0 | 16,228.0 | 16,197 / 16,232 | 0.08% | 362 | 44.83 | 126.78 | 394.4 kops/s | `0x0000000000001234` |
| 75 | `bram_lrsc_relaxed` (`lr.d` + `sc.d` ×64) | 64 | 13,347.0 | 13,216.0 | 13,206 / 13,231 | 0.06% | 387 | 34.15 | **206.50** | 242.1 kops/s | `0x0000000000000040` |
| 76 | `bram_amoadd_relaxed` (`amoadd.d` ×64) | 64 | 8,468.0 | 8,337.0 | 8,330 / 8,347 | 0.08% | 259 | 32.19 | **130.27** | 383.8 kops/s | `0x0000000000000000` |
| 77 | `bram_amoadd_aqrl` (`amoadd.d.aqrl` ×64) | 64 | 8,467.0 | 8,336.0 | 8,314 / 8,347 | 0.15% | 259 | 32.19 | **130.25** | 383.9 kops/s | `0x0000000000000000` |

**PR #73 ordering cost decomposition (derived directly from controlled pairs):**

| Ordering Component | Formula | Measured Cost |
| --- | --- | ---: |
| Isolated clean `fence rw, rw` (5 low-bus barriers + empty `seam.drain` + fetch) | `(fence_clean − fence_noop) / 64` | **`38.12` cyc/op** (`0.76 µs`) |
| `fence rw, rw` with 1 dirty DDR bank | `(store1_fence − store1_nofence) / 64` | **`47.98` cyc/op** (`0.96 µs`) |
| Marginal cost of 1 dirty DDR bank readback | `47.98 − 38.12` | **`~9.85` cyc/bank** |
| `fence rw, rw` with 8 dirty DDR banks (`0xFF`) | `(store8_fence − store8_nofence) / 16` | **`128.81` cyc/op** (`2.58 µs`; `38.1 + 8 × 11.3` cyc) |
| Extra cost of `aq`, `rl`, or `aqrl` vs relaxed (`lr.d/sc.d`, `amoadd.d`) | `aqrl − relaxed` | **`0.0` cyc** (within `±0.18` cyc noise — PR #73 orders both sides unconditionally) |
| DDR3 vs BRAM `amoadd.d` delta | `144.85 − 130.27` | **`+14.58` cyc/op** (DDR read+write+1-bank post-drain vs BRAM) |

### 3.5 Category 5 & 6 — System Events, UART, Mailbox RTT & End-to-End S-Mode Workload

#### Core-Measured System Events & Representative End-to-End Pipeline (S-Mode)

| ID | Workload | Ops / Bytes | Raw Med Cyc | Adj Med Cyc | Adj p5 / p95 | CV% | Adj Ins | Adj CPI | Elapsed (µs) | Metric / Note | Checksum |
| -: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| 80 | `clint_timer_wfi` (5,000-tick / 100 µs timer) | 1 event | 12,425.0 | 12,425.0 | 12,425 / 12,425 | 0.01% | 565 | 21.99 | 248.51 | **Wake lat = `2,306` cyc (`46.12 µs`)** | `0x0000000000000001` |
| 82 | `sbi_ping_ecall` (S→M `SBI_FID_PING` ×64) | 64 | 156,620.0 | 156,489.0 | 156,485 / 156,506 | 0.00% | 9,606 | 16.29 | 3,129.90 | **`2,445.1` cyc/call (`48.90 µs`)**, 20.4 kops/s | `0x517cc1b7272212b5` |
| 83 | `umode_ecall_delegated` (U→S `ecall` ×32) | 32 | 102,550.0 | 102,419.0 | 102,401 / 102,425 | 0.01% | 4,491 | 22.81 | 2,048.46 | **`3,200.6` cyc/call (`64.01 µs`)**, 15.6 kops/s | `0x517cc1b727220ce5` |
| 84 | `uart_tx_fifo_8B` (8 B FIFO burst, no stall) | 8 B | 1,778.0 | 1,647.0 | 1,641 / 1,653 | 0.27% | 85 | 19.38 | 32.94 | `205.9` cyc/B (`0.23 MiB/s` FIFO fill) | `0x05156f53cfcfd599` |
| 85 | `uart_tx_stream_64B` (64 B + `TX_IDLE`) | 64 B | 276,958.0 | 276,827.0 | 276,817 / 276,847 | 0.00% | 15,923 | 17.39 | 5,536.76 | `11,559 B/s` (`0.13%` over `276,480` wire min) | `0xd7562da5c9148d35` |
| 90 | `e2e_frame_pipeline` (32×256 B DDR3, Zig `-O ReleaseSmall`) | 32 frames / 16 KiB R+W | 337,781.5 | 337,650.5 | 337,624 / 337,804 | 0.02% | 17,850 | **18.92** | 6,753.28 | `4,738.4 frames/s`, **`2.31 MiB/s`** | `0x695b738a13e60719` |

#### HPS ↔ S-Mode Mailbox Round-Trip (Separated Host End-to-End vs Core Counter Time, 30 Reps Each)

| Payload Size | HPS Total (`CLOCK_MONOTONIC_RAW`) Med (p5 / p95 / min / max) | HPS → GIC SPI 43 UIO IRQ Med (p5 / p95) | Core M→S Wake (`m_timestamp → t_wake`) | Core S-Mode Service (`c_wake → c_done`) | Core Ins | Non-Core / Transport Overhead | Checksum (FNV-1a) |
| ---: | --- | --- | --- | --- | ---: | ---: | --- |
| **64 B** | **`738.3 µs`** (733.1 / 747.4 / 732.1 / 763.2) | `592.6 µs` (588.8 / 598.7) | `2,677.0 cyc` (**`53.54 µs`**) | `14,303.0 cyc` (**`286.07 µs`**) | 651 | `~398.7 µs` | `0x2277002b77d246c1` |
| **512 B** | **`2,522.3 µs`** (2,516.8 / 2,547.9 / 2,515.7 / 2,550.3) | `2,372.8 µs` (2,369.2 / 2,396.3) | `2,677.0 cyc` (**`53.54 µs`**) | `90,455.0 cyc` (**`1,809.17 µs`**) | 4,235 | `~659.6 µs` | `0x4679300de76f1c94` |

Notice how cleanly the host/transport and core times separate: M-monitor→S-mode
event wake latency is strictly constant at **`53.54 µs`** (`2,677` cycles) for
both sizes, while S-mode FNV-1a hashing scales linearly at `170.0` cycles/byte
(`~8` uncached-DDR instructions/byte × `21.2` CPI) and Python LW-bridge writes
add `~0.58 µs/byte` on the ARM host side.

### 3.6 S-Mode vs M-Mode Representative Comparison (26 Cases)

| Workload | S-Mode Adj Cyc | M-Mode Adj Cyc | Delta (S − M) | S / M Ratio | Cause |
| --- | ---: | ---: | ---: | ---: | --- |
| `empty_direct` / `empty_call` | 51.0 / 131.0 | 51.0 / 131.0 | +0.0 / +0.0 | `1.0000×` | Identical |
| `int_alu_dep` / `int_alu_indep` | 20,960.0 / 21,202.0 | 20,959.0 / 21,200.0 | +1.0 / +2.0 | `1.0000×` | Identical (zero privilege penalty) |
| `branch_taken` / `branch_not_taken` | 29,234.0 / 29,234.0 | 29,232.5 / 29,231.0 | +1.5 / +3.0 | `1.0001×` | Identical |
| `mul_low` / `div_rem_64` / `zbb_count_perm` | 12,104.5 / 30,154.0 / 39,644.0 | 12,104.0 / 30,153.0 / 39,642.5 | +0.5 / +1.0 / +1.5 | `1.0000×` | Identical |
| `mem_bram_read_1KiB` / `write_1KiB` | 6,380.5 / 6,365.0 | 6,359.0 / 6,369.0 | +21.5 / −4.0 | `1.0034×` / `0.9994×` | Within SDRAM refresh jitter |
| `mem_ddr_read_64KiB` / `copy_64KiB` | 450,749.0 / 600,582.0 | 450,806.5 / 600,607.0 | −57.5 / −25.0 | `0.9999×` / `1.0000×` | Identical |
| `mem_ddr_stride_4KiB` | 29,226.0 | 29,226.0 | +0.0 | `1.0000×` | Identical |
| `fence_clean` / `store1_fence` | 5,607.0 / 7,663.0 | 5,600.0 / 7,663.0 | +7.0 / +0.0 | `1.0012×` / `1.0000×` | Identical |
| `ddr_lrsc_relaxed` / `ddr_amoadd_relaxed` / `aqrl` | 14,341.0 / 9,270.5 / 9,259.0 | 14,353.0 / 9,262.0 / 9,254.0 | −12.0 / +8.5 / +5.0 | `0.9992×`–`1.0009×` | Identical |
| `uart_tx_stream_64B` | 276,827.0 | 276,835.0 | −8.0 | `1.0000×` | Identical (wire-bound) |
| **`clint_timer_wfi`** | **12,425.0** (wake **2,306**) | **6,608.0** (wake **93**) | **+5,817.0** | **`1.8803×`** (`24.8×` wake) | S-mode pays 2× SBI `ecall` + M-monitor 31-GPR proxy trap + S-mode `stvec` (`565` vs `77` ins) |
| **`e2e_frame_pipeline`** | **337,650.5** (`17,850` ins) | **370,998.0** (`17,850` ins) | **−33,347.5** | **`0.9101×`** | **RV64C 2-beat straddling:** `bench-mmode` placed `benchE2eFramePipeline` at `0x80000f70` (`0 mod 8`), putting 5 inner-loop 32-bit insns at `addr & 7 == 6` (`FetchHiRequest`); `bench-smode` placed it at `0x800016aa` (`2 mod 8`) with 0 inner-loop straddles (`~2,048 × 16.3` cyc saved!) |

---

## 4. Official EEMBC CoreMark `v1.02` Physical-Board Results & Scoreboard

Official unmodified EEMBC CoreMark `v1.02` (`96a71e474305e2ba177bcc5427a46f5429582bc8`,
2K performance parameters: `TOTAL_DATA_SIZE=2000`, `CoreMark Size=666`,
`MEM_STATIC` in DDR3, `ITERATIONS=0` official `>= 10 s` auto-tune) was compiled
with pinned `zig 0.17.1` (`clang version 22.1.8`, `-O3 -mcmodel=medany -fno-builtin
-ffunction-sections -fdata-sections -mcpu=baseline_rv64+a+c+m+zaamo+zalrsc+zbb+zca+zicntr+zicsr-f-d`),
ISA-audited with `sw/tools/check_rv64i.py`, and executed for **3 consecutive
validated `>= 10 s` runs in S-mode and 3 in M-mode** on `de10nano`.

LLVM 22 automatically emitted both RV64M (`15× mul`, `6× mulhu`, `1× mulw`,
`3× divuw`) and RV64 `Zbb` (`15× zext.h`, `10× sext.h`, `2× maxu`, `1× max`)
instructions in the compiled CoreMark binary.

| Mode | Reps | Iterations | Median Cycles (Min .. Max) | Instret (`ins/iter`) | Median CPI | `c − t` | Elapsed (s @ 49.998 MHz) | **CoreMark (obs clock)** | **CoreMark/MHz** | CoreMark (cfg 50 MHz) | MIPS (obs) | CRCs (`seed`/`list`/`mat`/`state`/`final`) |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **S-mode** | 3 | 110 | **809,806,953** (`809,801,133..809,809,623`) | 38,510,784 (`350,098.0`) | **21.0281** | −1 | 16.1968 s | **`6.7915`** | **`0.135835`** | `6.7917` | 2.378 | `0xe9f5` / `0xe714` / `0x1fd7` / `0x8e3a` / `0x0134` |
| **M-mode** | 3 | 110 | **803,182,136** (`803,177,328..803,189,237`) | 38,510,784 (`350,098.0`) | **20.8560** | 0 | 16.0643 s | **`6.8475`** | **`0.136955`** | `6.8478` | 2.397 | `0xe9f5` / `0xe714` / `0x1fd7` / `0x8e3a` / `0x0134` |

**Consistency checks & S-mode vs M-mode explanation:**
1. **Repeatability:** Cycle spread across 3 full 16-second reboots is `8,490`
   cycles out of `809,806,953` (**`0.0010%`**) in S-mode and `11,909` out of
   `803,182,136` (**`0.0015%`**) in M-mode.
2. **Microbenchmark-to-CoreMark analytical cross-check:** Combining our
   measured single-instruction costs (`~16.3` cyc ALU/Zbb/branch, `~32.6` cyc
   DDR3 load, `~22.1` cyc DDR3 store, `+16` cyc RV64C straddle) with CoreMark's
   typical integer/memory mix (`~70%` ALU/branch/mul, `~22%` loads, `~8%`
   stores, `~4%` straddles) predicts **`CPI ≈ 21.0`**, matching silicon
   (**`21.03` S-mode / `20.86` M-mode**)!
3. **Why M-mode scored `0.82%` higher (`6.8475` vs `6.7915`):** Both binaries
   retired the exact same `38,510,784` instructions (`350,098.04/iter`). In
   `core_portme.c`, M-mode `notify_hps()` (`sd`) was 4 bytes shorter than S-mode
   (`ecall` setup), shifting all downstream CoreMark functions by `−4` bytes
   modulo 8 and reducing binary-wide 32-bit instructions straddling
   `addr & 7 == 6` (`FetchHiRequest`) from **`170`** (S-mode) to **`159`**
   (M-mode, including fewer straddles in `matrix_test`, `core_bench_list`,
   `core_bench_state`, `calc_func`, and `core_state_transition`).

The persistent score-tracking ledger is maintained at
`experiments/coremark/scoreboard.json` and `experiments/coremark/scoreboard.csv`.

---

## 5. Bottleneck Attribution & Architectural Optimization Priorities

> [!NOTE]
> **Measurement boundary:** The core exposes only architectural `cycle`,
> `instret`, and `time` counters — there are **no hardware pipeline-stall or
> bus-wait event counters**. Cycle totals, CPI, Quartus STA paths, and
> disassembly alignments below are **measured facts**; specific per-cause stall
> fractions are **explicitly labeled inferences** grounded in those
> measurements and RTL inspection.

1. **#1 Throughput Limiter — Uncached DDR3 Instruction Fetch & Data Reads *(inference strongly supported by measured CPI & BRAM/DDR deltas)*:**
   - Even pure ALU/Zbb instructions with zero data accesses cost **`16.30 CPI`**
     (`~14–15` cycles of `f2h_sdram0` read latency + `2–3` core FSM cycles).
     DDR3 data loads add another `~16.3` cycles (`~32.6` cycles total per DDR3
     `ld`). Thus roughly **80–85% of CoreMark and microbenchmark wall time** is
     spent waiting on uncached `f2h_sdram0` reads.
   - **Architectural leverage:** Implementing an L1 I$/D$ behind the existing
     `ingrid_cache_seam` interface has **`516 / 553` free M10K blocks (93.3%)**
     and **`29,909` free ALMs (71.4%)** available. Reducing effective instruction
     fetch + hit-load cost from `~16.3`/`~32.6` cycles toward `~3–5` cycles on
     the existing sequential FSM projects a **~3.5×–5× CoreMark uplift**
     (`~24–34 CoreMark` / `0.48–0.68 CM/MHz` at 50 MHz) *before* any core
     pipelining.
2. **#2 Code-Layout Sensitivity — RV64C 2-Beat Fetch Straddling (`addr & 7 == 6`) *(measured on silicon + confirmed in disassembly)*:**
   - Because `ingrid_spade_memory` fetches 64-bit aligned words and issues a
     second full uncached DDR3 beat (`FetchHiRequest`) whenever a 32-bit
     instruction starts at `addr & 7 == 6`, identical compiled binaries saw
     **`9.9%`** (`e2e_frame_pipeline`) and **`0.82%`** (`CoreMark`) swings from
     linker placement modulo 8 alone.
   - An L1 I-cache or an 8-byte/32-byte fetch buffer inside `ingrid_spade_memory`
     eliminates this `~16`-cycle second-beat penalty.
3. **#3 PR #73 Atomic & Fence Ordering Cost *(measured directly)*:**
   - Clean `fence rw, rw` costs `38.12` cycles (`5` sequential low-bus readback
     barriers + `seam.drain`), plus `~9.85` cycles per dirty DDR bank (`128.81`
     cycles for 8 dirty banks).
   - Every RAM atomic executes ordering on **both sides** unconditionally
     (`144.8` cyc/op DDR3 `amoadd.d`, `224.1` cyc/pair DDR3 `lr.d/sc.d`, with
     zero difference between relaxed, `.aq`, `.rl`, and `.aqrl`). Future
     allocator/kernel lock hot paths should note that uncontended DDR3 atomics
     cost `~2.9–4.5 µs` each; future RTL optimization could respect `aq`/`rl`
     bits selectively and parallelize or skip unnecessary peripheral readbacks.
4. **#4 S-Mode Trap & M-Monitor Proxy Latency *(measured directly)*:**
   - S-mode `SBI_FID_PING` takes `2,445` cycles (`48.9 µs`), S-mode CLINT timer
     wake takes `2,306` cycles (`46.1 µs`, `24.8×` M-mode's `93` cycles), and
     delegated U→S `ecall` takes `3,201` cycles (`64.0 µs`). Because the
     resident M-monitor executes from fast 32 KiB BRAM (`0x0000..0x3FFF`)
     while S-mode handlers execute from uncached DDR3, `sbi_ping_ecall` runs at
     a lower CPI (`16.29`) than DDR3-hosted `umode_ecall_delegated` (`22.81`).
5. **#5 Quartus Fmax Limiter — Combinational PMP → Writeback → FF Regfile *(measured directly by Quartus STA)*:**
   - At `52.30 MHz` Slow 100 °C (`+0.880 ns` slack), the worst path is
     `state[3] → pmp_access_allowed_precomp (1,421 ALMs) → writeback → regfile
     (1,381 ALMs, 2,041 FFs)`, `69.7%` routing delay. Pipelining or registering
     the PMP check / writeback boundary and moving `regfile` to M10K/MLAB
     storage are the primary levers if targeting `>60–75 MHz` later — though
     **L1 caching yields far higher application speedup per unit effort than
     pushing Fmax from 50 to 65 MHz**.

---

## 6. Explicit Limitations

- **No L1 cache:** All measurements reflect `HAS_CACHE_STORAGE = 0`
  pass-through execution from 64 MiB DDR3.
- **No hardware PMU / stall-reason counters:** Only `cycle`, `instret`, and
  `time` are available; stall breakdowns are inferences, not hardware counter
  reads.
- **Single-hart atomics only:** HPS/DMA did not write benchmarked atomic
  addresses during tests; cross-agent coherence/atomicity is not implemented.
- **No Sv39 virtual memory:** All S-mode workloads ran with `satp = Bare`.
- **No RTL or allocator modifications:** Core RTL, QSys, bootloader, and kernel
  were left completely unchanged at `4fa3e0d`.

---

## 7. Exact Reproduction Commands & Artifact Index

### Artifacts Produced in This Baseline

| Artifact | Path |
| --- | --- |
| Custom benchmark suite sources & linker script | `experiments/board-perf-baseline/{link.ld,src/*.zig,build_payloads.py,board_driver.py,analyze_baseline.py}` |
| Custom benchmark raw JSON & derived CSVs/JSON | `experiments/board-perf-baseline/results/{raw_board_run.json,analysis.json,summary.csv,core_runs.csv,clock_calibration.csv,mailbox_rtt_runs.csv}` |
| Quartus 4-corner timing & critical-path/area JSONs | `experiments/board-perf-baseline/results/{quartus_4fa3e0d_timing.json,quartus_4fa3e0d_detailed.json}` |
| Quartus post-fit reports (in build dir) | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.{sta.rpt,fit.rpt,fit.summary,asm.rpt}` |
| EEMBC CoreMark `v1.02` port, build & runner | `experiments/coremark/{port/*,build_coremark.py,board_coremark_driver.py,record_score.py}` |
| CoreMark raw JSON & persistent scoreboard | `experiments/coremark/{results/raw_coremark_4fa3e0d.json,scoreboard.json,scoreboard.csv}` |

### Exact Reproduction Steps

```bash
# 1. Build fresh bitstream from commit 4fa3e0d and confirm 4-corner 50 MHz timing closure
uv run ingrid graph
ninja -f build/build.ninja ghrd-rbf

# 2. Build & ISA-audit custom benchmark payloads (S-mode + M-mode)
uv run python experiments/board-perf-baseline/build_payloads.py

# 3. Run custom suite serially on DE10-Nano and analyze results
ssh de10nano 'mkdir -p /tmp/ingrid-perf'
scp build/bench/bench-smode.bin build/bench/bench-mmode.bin \
    experiments/board-perf-baseline/board_driver.py de10nano:/tmp/ingrid-perf/
ssh de10nano 'python3 /tmp/ingrid-perf/board_driver.py \
    --ingrid-hps /root/ingrid-ddr3-acceptance/ingrid-hps \
    --smode-payload /tmp/ingrid-perf/bench-smode.bin \
    --mmode-payload /tmp/ingrid-perf/bench-mmode.bin \
    --out-json /tmp/ingrid-perf/raw_board_run.json'
scp de10nano:/tmp/ingrid-perf/raw_board_run.json experiments/board-perf-baseline/results/
uv run python experiments/board-perf-baseline/analyze_baseline.py \
    --input experiments/board-perf-baseline/results/raw_board_run.json \
    --out-dir experiments/board-perf-baseline/results/

# 4. Build, ISA-audit, run official EEMBC CoreMark v1.02 on DE10-Nano, and update scoreboard
uv run python experiments/coremark/build_coremark.py
ssh de10nano 'mkdir -p /tmp/ingrid-coremark'
scp build/coremark/coremark-smode.bin build/coremark/coremark-mmode.bin \
    experiments/coremark/board_coremark_driver.py de10nano:/tmp/ingrid-coremark/
ssh de10nano 'python3 /tmp/ingrid-coremark/board_coremark_driver.py \
    --ingrid-hps /root/ingrid-ddr3-acceptance/ingrid-hps \
    --smode-payload /tmp/ingrid-coremark/coremark-smode.bin \
    --mmode-payload /tmp/ingrid-coremark/coremark-mmode.bin \
    --reps 3 --out-json /tmp/ingrid-coremark/raw_coremark_run.json'
scp de10nano:/tmp/ingrid-coremark/raw_coremark_run.json \
    experiments/coremark/results/raw_coremark_4fa3e0d.json
uv run python experiments/coremark/record_score.py \
    --input experiments/coremark/results/raw_coremark_4fa3e0d.json \
    --label baseline-4fa3e0d-uncached-ddr3
```
