# 80 MHz Core Fmax Optimization, Integrated Variable-Mode HDMI + Font RAM, and Live DE10-Nano Benchmarks

> [!IMPORTANT]
> This document is an immutable point-in-time engineering record of the
> 3-iteration Cyclone V Fmax optimization campaign (`50.0 → 65.0 → 75.0 →
> 80.0 MHz` `core_pll.outclk0`), integrated variable-mode HDMI + loadable M10K
> 8×16 Video Font RAM merge, full 4-corner Quartus STA closure, end-to-end
> Verilator/Rust simulation verification, and live **Terasic DE10-Nano**
> (`5CSEBA6U23I7`) silicon benchmarking conducted on branch
> `core_fmax_pll_optimization` (pre-rebase sign-off RTL commit **`1ddc25e`**,
> rebased tree-identically onto `master` `763a51d` as **`b53a1f5`** prior to
> PR #97 review hardening).
> Every timing, resource, simulation, CoreMark `v1.02`, and custom benchmark
> figure below comes directly from generated Quartus reports, simulation logs,
> and live DE10-Nano JSON artifacts.

---

## Executive Summary

- **4-corner Cyclone V `80.0 MHz` timing closure (`1ddc25e`, `TNS = 0.000 ns` everywhere):**
  - Core PLL `core_pll.outclk0` (`divclk`, exact `80.0 MHz` / `12.500 ns`
    Integer-N `N=1, M=16, C=10, VCO=800 MHz`) closes all 4 PVT corners with
    **`81.87 MHz`** Slow `100 °C` (`+0.285 ns` setup slack) and
    **`82.22 MHz`** Slow `−40 °C` (`+0.338 ns` setup slack) — a **`+33.8%`
    (`+20.69 MHz`)** Fmax gain over the `5f10d45` baseline (`61.18 / 61.63 MHz`)
    and a **`+60.0%`** core clock increase over `50.0 MHz`.
  - **Core area shrank while gaining `+20.7 MHz`:** `u_ingrid_spade_core`
    dropped **`−805.8 ALMs` (`−10.5%`, `7,687 → 6,881 ALMs`)**, including
    `ingrid_alu_core_0` (`−61.5%`, `789 → 304 ALMs`), `pmp_access_allowed_pa32_0`
    (`−31.9%`, `541 → 368 ALMs`), and `ingrid_bitmanip_core_0` (`−25.1%`,
    `896 → 671 ALMs`), while adding `+3` DSP blocks (`9 → 12`, 2-stage
    pipelined multiplier).
  - **Integrated variable-mode HDMI + 4 KiB loadable M10K Video Font RAM
    (`CAPS = 0x7D0001`):** Merged `u_font_ram` (`+4` M10Ks, native 8×16
    ASCII/CP437 MIF), programmable `MODE_TIMING_H/V/CONFIG/PRESET`, and
    `altera_pll_reconfig` attached to Fractional-N `hdmi_pll`. Fractional-N
    `hdmi_pll` (`74.27 MHz`) closes all 4 corners at **`92.33 MHz` Slow
    `100 °C` / `90.68 MHz` Slow `−40 °C`** (`+2.633 / +2.436 ns` intra-clock
    setup slack; `hdmi_tx_clk_pin` `+3.38 / +5.39 ns`), easily covering
    480p60, SVGA, XGA, and 720p60 (`>16 MHz` margin).
- **100% end-to-end verification pass (`1ddc25e`, 0 failures):**
  - `uv run pytest`: **`535 passed, 0 failed, 5 skipped`**.
  - Full Spade Verilator cocotb: **`61/61` runs, `290/290` unique cases PASS**
    (including all 5 HDMI suites `17/17`, `test_uart_avmm` `8/8`,
    `test_ingrid_boot_slice` `9/9`, `test_ingrid_kernel_boot` `2/2`).
  - Real QSys interconnect restart torture (`test-restart-torture-verilator`):
    **`10/10 PASS`**.
  - Rust ↔ Verilator C++20 `hps-sim` E2E: **`13/13 PASS`** (`11/11`
    `verilator_e2e` including OpenSBI v1.6 → live Sv39 kernel + HDMI Font RAM
    + 480p60 Mode/PLL Reconfig, plus `2/2` `verilator_cli_e2e`), `lint` +
    `lint cpp` + Sphinx docs (`0` warnings) all PASS.
- **Live DE10-Nano silicon verification & physical clock calibration (`1ddc25e`, ASM `0x04B0F110`):**
  - Zero-JTAG U-Boot `boot.scr` load of `/boot/soc_system.rbf` (`2,807,044 B`,
    SHA-256 `5fac7c3f…`, SysID `0x494e4752`, Timestamp `0x6b36dacb`), `fpga0:
    operating`, bridges enabled, all 4 UIO devices bound, `0` L1 cache errors
    across `8` warm reboots (`RESTART_EPOCH = 8`).
  - Physical core clock measured against ARM `CLOCK_MONOTONIC_RAW` (`10 × 25M`
    ticks): **`79.989641 MHz`** (`−129.5 ppm` vs `80.000 MHz`, `CV = 0.0075%`,
    `c − t = [0, 0]`).
- **Official EEMBC CoreMark `v1.02` on live 80 MHz silicon (`>= 10 s`, 6/6 validated, 1-cycle spread out of 1.245B cycles):**
  - **S-mode:** **`25.6973 CoreMark`** (`0.321257 CM/MHz` @ `79.990 MHz`;
    `25.7006` @ cfg `80.0 MHz`, `400` iters in `15.566 s`, `CPI = 8.8912`,
    `8.996 MIPS`, `crcfinal = 0x25b5`) — **`1.595×` (+59.5%)** vs 50 MHz L1
    cache (`16.1110`) and **`3.784×` (+278.4%)** vs 50 MHz uncached (`6.7915`).
  - **M-mode:** **`25.9539 CoreMark`** (`0.324466 CM/MHz` @ `79.990 MHz`;
    `25.9573` @ cfg `80.0 MHz`, `400` iters in `15.412 s`, `CPI = 8.8033`,
    `9.086 MIPS`, `crcfinal = 0x25b5`) — **`1.595×` (+59.5%)** vs 50 MHz L1
    cache (`16.2724`) and **`3.790×` (+279.0%)** vs 50 MHz uncached (`6.8475`).
  - The 2-stage pipelined multiplier adds only **`−0.30%`** CoreMark/MHz
    (`0.322238 → 0.321257`) while unlocking **`+60%`** clock frequency.
- **Custom 60-case S-mode + 26-case M-mode + Mailbox RTT suite (`0/60` checksum mismatches):**
  - Exact **`1.600×`** wall-clock speedup on all L1-resident ALU, branch,
    `Zbb`, `div_rem_64`, `mem_ddr_write_64KiB`, and delegated U→S `ecall`
    workloads (`7.00 CPI` unchanged).
  - Exact **`+1.0000` cycle/mul** on `mul_low` / `mul_high`, still delivering
    **`1.464×` / `1.473×`** net wall-clock speedup.
  - Peak DDR3 copy bandwidth reaches **`35.98 MiB/s`** (16 KiB R+W, `1.598×`)
    and `e2e_frame_pipeline` climbs from `5.10 → 8.03 MiB/s` (**`1.574×`**).
  - `uart_tx_stream_64B` completes in `5,507.1 µs` (`1.005×` vs `5,533.7 µs`
    at 50 MHz), confirming auto-plumbed `INGRID_UART_BAUD_DIVISOR = 43`
    (`116,279` baud, `+0.94%` error) on silicon.

---

## 1. Commit Provenance & Preserved Bitstream Artifacts

| Milestone | Commit SHA | Target `core_pll` | Summary |
|---|---|---|---|
| Baseline | `5f10d45` (`5f10d459ae6a490d85cee0c6e6f3477788924501`) | `50.0 MHz` | Pre-campaign `master` baseline (`61.18 / 61.63 MHz`, ASM `0x047B6C94`) |
| Iter 1 | `74792e9` (`74792e9df1e3dd5d4a77d1c3b52891a55becbdec`) | `65.0 MHz` | Strict 0-CPI datapath/ALU/bitmanip/decode/memory-unit refactor + `12 ns` CDC SDCs (ASM `0x04632357`) |
| Iter 1 TB fix | `a3fbf1f` (`a3fbf1f2ff4d1a49d8e5ec91abee072cf230b9a1`) | `65.0 MHz` | Integer `ps` clock period in `test_uart_avmm` + `FallingEdge(clk50)` sync in `test_ingrid_boot_slice` |
| Iter 2 | `4e916fe` (`4e916fe64cfdba181e9717cc7777f21f33bdf3d1`) | `75.0 MHz` | 2-stage pipelined multiplier (`+1` cyc `MUL*`), flat 4×4 TLB mux, raw load capture, `regfile_sync_scalar`, pre-reg rot-shamt (ASM `0x04662F67`) |
| HDMI merge | `ff758dc` (`ff758dc2ecfe16b2fe7bb52f534ecb1291a72a45`) | `75.0 MHz` | Cherry-picked integrated loadable M10K 8×16 Font RAM + Variable HDMI Modes + `altera_pll_reconfig` (`22146af` = `c3b5dfd` + `9e8d350`) |
| Iter 2 TB fix | `80dba15` (`80dba15b01b112b8c4dc5d99d6cf38542b1c3985`) | `75.0 MHz` | Polled `sp` read in `test_ingrid_kernel_boot.py` across M-monitor SBI `ecall` trap frames (`0x3EE0`) |
| Iter 3 | `24b4d5c` (`24b4d5c9f57d8a5f1eb563d530aa23b67cc2f66c`) | `80.0 MHz` | `hdmi_ctrl` read-mux decoupling, pre-reg ALU shift ctrl (`ingrid_alu_core`), direct `pmp_core_g_r` PTW shadow (caught 2 integration bugs + `−0.122 ns` decode path; ASM `0x04AAB857`, not deployed) |
| **Iter 3b (Sign-Off)** | **`1ddc25e`** (`1ddc25e50eeccdc85a92107162e7992b776588a7`) | **`80.0 MHz`** | Fixed Fractional-N `hdmi_pll` SDC wildcards (`{*hdmi_pll*divclk}`), added `soc_system_mm_interconnect_0_rsp_demux_001.sv`, parallel `decode` legality predicates + 2-stage `load_result` mux (**ASM `0x04B0F110`**, deployed & benchmarked on live DE10-Nano) |

### Timing-Closed Bitstream & Payload Artifacts

| Artifact | Size | SHA-256 / Identity |
|---|---:|---|
| Iter 1 `65.0 MHz` RBF (archived `/tmp/ingrid-iter1-65mhz.rbf`) | `2.6 MiB` | `ec5dbc7a7820bb1e9e7215f01af2339ef2e5fe41e996be578eed4769f1d478b4` (ASM `0x04632357`) |
| Iter 2 `75.0 MHz` RBF (archived `/tmp/ingrid-iter2-75mhz.rbf`) | `2.7 MiB` | `94e81847f6e1a26c93afd97b5828d58ed9e0418734b87c8c75fdb6d0de003129` (ASM `0x04662F67`) |
| **Iter 3b `80.0 MHz` + HDMI RBF (live `/boot/soc_system.rbf`, archived `/tmp/ingrid-iter3b-80mhz.rbf`)** | **`2,807,044 B`** | **`5fac7c3f763d42d372f880f71e90f1a70e9c0a922162a5917321ee1099baadda`** (ASM `0x04B0F110`, SysID `0x494e4752`, Timestamp `0x6b36dacb`) |
| `build/spade.quartus.sv` (`1ddc25e`, byte-identical to `soc_system/synthesis/submodules/spade.sv`) | — | `69b3f5c63cde7b30e811f14c49baa9ddc84312682ad1d767bbab4a1308eefc33` |
| `bench-smode.bin` / `bench-mmode.bin` (80 MHz build) | `8,792` / `6,152 B` | `35828b0a7233382fa0e9a1d4828f480a03fc2de253d05c9b81407884b8d66a61` / `e2513d7d8a02fae52a5c80e67f35d23e4a8c39646d0911c1908ee9da37ff13a3` |
| `coremark-smode.bin` (`v1.02`, S-mode, `EE_TICKS_PER_SEC=80_000_000`) | `11,344 B` | `6e0822fe2d17c784d1b89a37bbc19ba058ac0c11ed5aed24826218fad957b9aa` |
| `coremark-mmode.bin` (`v1.02`, M-mode, `EE_TICKS_PER_SEC=80_000_000`) | `11,344 B` | `59e9ea4a9ecdc7ae3b6f3b24dcf137145aee8f00237cbea4b4498dbd7d627ff5` |
| Prior `/boot` rollback backup on `de10nano` | `2.6 MiB` | `/boot/soc_system.rbf.pre-fmax.bak` (`48f8ffd1…`) |

---

## 2. Iterative RTL & Clock-Plumbing Optimization Log

### Iteration 1 (`74792e9`, `50 → 65 MHz`, Strict `0.00%` CPI Penalty)
- **Dedicated fast address adder & decoupled `pmp_core_g_r` (`src/main.spade`):**
  Added `addr_sum = trunc(prepared.a + prepared.b)` feeding branch/jump targets,
  `data_addr_r`, and `pmp_core_g_r`, severing `ingrid_alu` and `target_ok`/
  `seq_ok` from next-cycle PMP and PC registers (`+10.2 / +12.3 MHz`).
- **Unified `ingrid_alu` & redesigned `ingrid_bitmanip` (`src/alu.spade`, `src/bitmanip.spade`):**
  Collapsed `ingrid_alu` into 1 shared 65-bit add/sub/compare chain and 2
  radix-4 shifters (`−445.5 ALMs`); replaced `ingrid_bitmanip`'s serial
  `clz`/`ctz` adders and 8 barrel shifters with 4-level nibble trees, 1 unified
  radix-4 cyclic 64-bit rotator + slim `SLLIUW`, and 1 65-bit `MIN/MAX`
  comparator (`−229.2 ALMs`, `+7.5 MHz`).
- **Pre-registered `pc_plus_4_r`, opcode-fast `Execute`, and pre-decoded `ingrid_spade_memory_core` (`src/main.spade`, `src/memory_unit.spade`):**
  Collapsed `seq_ok` to a 1-LUT FF mux, drove `prepare_a`/`prepare_b` and
  `rf_rs1/rs2_addr` directly from raw opcode/register bits bypassing
  `decode_0`/`decompress_halfword_0`, simplified `prepared` enable to 1-FF
  `executing`, and registered `avm_*` commands unconditionally on `idle`
  (removing `shared_pmp_ok` from all `pending` FFs).
- **PLL & CDC plumbing (`build.py`, `soc_system.qsys`, `DE10_NANO_SOC_GHRD.sdc`, tests & bench scripts):**
  Raised `core_clock_hz` to `65_000_000`, tightened `clk_0 ↔ core_pll`
  `set_max_delay` bounds (`20.0 / 18.0 → 12.0 ns`) so multi-bit CDC skew stays
  strictly `< 1 × T_core` up to `83 MHz`, and replaced hardcoded `50 MHz` test
  and analyzer constants with dynamic `PlatformMapConfig` reads.
- **Outcome:** Closed `65.0 MHz` across all 4 corners (`66.81 MHz` Slow `100 °C`,
  `65.08 MHz` Slow `−40 °C`, `−595.5 ALMs`), exposing the 1-cycle 64×64 DSP
  multiplier (`2,000/2,000` Slow `−40 °C` paths at `65.08 MHz`) as the exact
  ceiling for `>= 70 MHz`.

### Iteration 2 (`4e916fe`, `65 → 75 MHz`, `+1` Cycle on `MUL*` Only)
- **2-stage pipelined multiplier (`src/multiplier.spade`):** Split 64×64
  multiply into Stage 1 (4× independent 32×32 → 64-bit unsigned DSP partial
  products + folded signed-high correction, `12` DSPs) and Stage 2 (128-bit sum
  registered into `result_r`), pushing `ingrid_multiplier_0` from `65.08 MHz`
  to **`90.7–93.6 MHz`** at a cost of only `+1` cycle on `MUL*` (`−0.30%`
  CoreMark/MHz).
- **PMP, MMU, memory capture, bitmanip & M10K writeback (`src/main.spade`, `src/mmu.spade`, `src/memory_unit.spade`, `src/bitmanip.spade`, `src/regfile.spade`, `ingrid_spade_core_wrapper.sv`):**
  Unconditionally latched `fetch_lo_half_r` on `awaiting_fetch`; replaced the
  4-level 56-bit `tlb_merge` tree with a flat 4×4 mux over a 27-bit
  `TlbLookupPayload` and decoupled `rsp_paddr_r` from `ptw_pmp_ok`; captured
  raw 64-bit `avm.readdata` directly into `saved_data_raw` (moving byte-lane
  shift/sign-extend to `Respond` output); registered `avm_read_r`/`avm_write_r`
  and dropped redundant `!auto_drain_needed` from `avm_read`; precomputed
  6-bit `bitmanip_rot_sh` in `Execute` (`ingrid_bitmanip_core`); added
  `regfile_sync_scalar` removing `Option` zero-gating on M10K `porta_datain`.
- **Outcome:** Closed `75.0 MHz` across all 4 corners with **`79.11 MHz` Slow
  `100 °C` / `79.83 MHz` Slow `−40 °C`** (`+0.693 / +0.806 ns` slack,
  `−602.5 ALMs` vs baseline).

### Integrated HDMI Merge + Iteration 3 & 3b (`ff758dc → 24b4d5c → 1ddc25e`, `75 → 80 MHz` Sign-Off)
- **HDMI integration (`ff758dc`):** Merged dual-clock 4 KiB M10K Video Font RAM
  (`s_font` `0x24000..0x24FFF`, 4 M10Ks, `ingrid_hdmi_font.mif`) and variable
  HDMI output modes (`0x20500..0x20518` CSRs + `altera_pll_reconfig` at
  `0x20600..0x206FF` attached to Fractional-N `hdmi_pll`, `CAPS = 0x7D0001`).
- **Iteration 3 trims (`24b4d5c`):** Decoupled `ingrid_hdmi_ctrl.s_readdata`
  from `read_valid` and replaced the palette subtractor with `address[6:3]`;
  pre-registered `alu_shamt`/`alu_rshift_is_w`/`alu_rshift_sign` in `Execute`
  (`ingrid_alu_core`) with folded word-shift extension; exposed
  `(ptw_addr_update_en, ptw_addr_next)` from `ingrid_spade_mmu` so `pmp_core_g_r`
  directly shadows `ptw_addr_r` (eliminating `in_mmu_translate_r` `FO=738` from
  the PMP cone).
- **Bugs caught by Iteration 3 STA (`24b4d5c`) and fixed in Iteration 3b (`1ddc25e`):**
  1. **Fractional-N `hdmi_pll` SDC wildcard mismatch:** Switching `hdmi_pll` to
     Fractional-N + `gui_en_reconf=true` renamed Quartus's output clock from
     `*hdmi_pll*PLL_OUTPUT_COUNTER*divclk` to
     `u0|hdmi_pll|altera_pll_i|cyclonev_pll|counter[0].output_counter|divclk`,
     dropping all HDMI cross-clock false paths (`Warning 332174`) and causing
     a bogus `−22 ns` cross-clock violation + `+14.7 ns` hold-fix routing
     detour. Fixed in `DE10_NANO_SOC_GHRD.sdc:153,204` (`{*hdmi_pll*divclk}`).
  2. **QSys interconnect submodule at `core_pll != 50 MHz`:** Added
     `soc_system_mm_interconnect_0_rsp_demux_001.sv` to `build.py` so
     `test-restart-torture-verilator` builds and passes `10/10` at `80 MHz`.
  3. **Sole `< 80 MHz` core path (`decode_0 → state[2]`, `−0.122 ns`):**
     Replaced serial enum matches in `src/decode.spade` with parallel 2–3 LUT
     legality predicates (`decode_0` jumped **`+1.13 / +1.50 ns`** to
     `87.0 / 90.1 MHz`) and converted `load_result` in `src/memory_unit.spade`
     to a 2-stage byte-lane mux (`mem → regfile` rose to `83.7 / 85.7 MHz`).

---

## 3. Quartus 4-Corner STA Progression & Resource Breakdown (`5CSEBA6U23I7`)

All builds used Quartus Prime Lite **`25.1std.0 Build 1129`**, default seed
`1`, device `5CSEBA6U23I7`.

### 3.1 Four-Milestone `core_pll` (`divclk`) Progression

| Milestone | Commit | Target | Slow `100 °C` Fmax (Setup) | Slow `−40 °C` Fmax (Setup) | Total ALMs | Core ALMs | M10Ks | DSPs | ASM Checksum | Verdict |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| Baseline | `5f10d45` | `50.0 MHz` | `61.18 MHz` (`+3.654 ns`) | `61.63 MHz` (`+3.773 ns`) | `13,801 (33%)` | `7,687` | `90` | `9` | `0x047B6C94` | CLOSED |
| Iter 1 | `74792e9` | `65.0 MHz` | `66.81 MHz` (`+0.417 ns`) | `65.08 MHz` (`+0.019 ns`) | `13,206 (32%)` | `7,059` | `90` | `9` | `0x04632357` | CLOSED |
| Iter 2 | `4e916fe` | `75.0 MHz` | `79.11 MHz` (`+0.693 ns`) | `79.83 MHz` (`+0.806 ns`) | `13,199 (31%)` | `7,026` | `90` | `12` | `0x04662F67` | CLOSED |
| Iter 3 *(pre-fix)* | `24b4d5c` | `80.0 MHz` | `79.23 MHz` (`−0.122 ns` intra) | `79.37 MHz` (`−0.100 ns` intra) | `14,585 (35%)` | `6,830` | `94` | `12` | `0x04AAB857` | FAIL (SDC Bug #1 + `decode`) |
| **Iter 3b (Sign-Off)** | **`1ddc25e`** | **`80.0 MHz`** | **`81.87 MHz` (`+0.285 ns`)** | **`82.22 MHz` (`+0.338 ns`)** | **`14,643 (35%)`** | **`6,881` (`−806`)** | **`94` (+4 font)** | **`12`** | **`0x04B0F110`** | **CLOSED (`TNS = 0.000 ns`)** |

### 3.2 Full 4-Corner STA Across All Clocks & CDCs (`1ddc25e`, `TNS = 0.000 ns` Everywhere)

| Clock / Domain | Target | Slow `100 °C` (Fmax / Setup / Hold) | Slow `−40 °C` (Fmax / Setup / Hold) | Fast `100 °C` (Setup / Hold) | Fast `−40 °C` (Setup / Hold) |
|---|---|---|---|---|---|
| **`core_pll` `divclk`** | `80.0 MHz` (`12.500 ns`) | **`81.87 MHz`** / **`+0.285`** / `+0.332 ns` (Rec `+7.938`, Rem `+1.100`) | **`82.22 MHz`** / **`+0.338`** / `+0.270 ns` (Rec `+8.130`, Rem `+1.037`) | `+5.722` / **`+0.179 ns`** | `+6.858` / **`+0.151 ns`** |
| **`hdmi_pll` `divclk`** (Frac-N) | `74.27 MHz` (`13.464 ns`) | **`92.33 MHz`** / intra `+2.633` (dom `+1.037`) / `+0.459 ns` | **`90.68 MHz`** / intra `+2.436` (dom `+1.381`) / `+0.474 ns` | `+3.262` / `+0.185 ns` | `+3.660` / `+0.172 ns` |
| **`hdmi_tx_clk_pin`** | `74.27 MHz` ext | Setup `+3.386` / Hold `+5.393 ns` | Setup `+3.377` / Hold `+5.408 ns` | `+3.941` / `+5.757 ns` | `+3.971` / `+5.720 ns` |
| **`FPGA_CLK1_50`** | `50.0 MHz` | `66.29 MHz` / `+4.914` / `+0.257 ns` | `66.04 MHz` / `+4.857` / `+0.247 ns` | `+11.050` / `+0.140 ns` | `+12.094` / `+0.078 ns` |
| **`hps_sdram:afi_clk_write_clk`** | HPS SDRAM | Setup `+1.574` / Hold `+0.164 ns` | Setup `+1.573` / Hold `+0.216 ns` | `+2.113` / `+0.083 ns` | `+2.113` / `+0.076 ns` |
| **`altera_reserved_tck`** | `25.0 MHz` | `48.02 MHz` / `+9.588 ns` | `48.64 MHz` / `+9.721 ns` | Hold `+0.167 ns` | Hold `+0.136 ns` |

- **All CDC constraints clean (`TNS = 0.000 ns`, zero `Warning 332174`):**
  - `FPGA_CLK1_50 → core_pll` (`set_max_delay 12.0 ns`): `+10.064 ns` Slow `100 °C` / `+10.033 ns` Slow `−40 °C` (`4.74–4.82 ns` data delay).
  - `core_pll → FPGA_CLK1_50` (`set_max_delay 12.0 ns`): `+9.189 ns` Slow `100 °C` / `+9.562 ns` Slow `−40 °C` (`3.43–3.65 ns` data delay).
  - `core_pll → hdmi_pll` (`set_max_delay 6.0 ns`, `snap → latch`): **`+1.037 ns`** Slow `100 °C` / **`+1.381 ns`** Slow `−40 °C` (`2.95–3.09 ns` data delay).
- **HDMI 1080p60 (`148.5 MHz`) readiness note:** After fixing the Fractional-N
  SDC wildcard, `hdmi_pll` reaches **`92.33 MHz` Slow `100 °C` / `90.68 MHz`
  Slow `−40 °C`**, with worst intra-clock path `latched_timing_h_p[7/9] →
  u_pixel_gen|vid_rgb_r[2/4]` (`10.50 / 10.71 ns`, 8 levels). This provides
  `>16 MHz` margin for 480p60, SVGA, XGA, and 720p60; closing `148.5 MHz`
  1080p60 STA in a future iteration will simply require adding 1 pipeline
  register on `u_pixel_gen`'s final palette/border/test-pattern mux.

### 3.3 Final Per-Entity Resource Breakdown & Subsystem Fmax (`1ddc25e`)

Device totals: **`14,643 / 41,910 ALMs (35%)`**, `15,554` total registers
(`15,299` dedicated), **`94 / 553 M10Ks (17%)`** (`700,672` bits, `12%`),
**`12 / 112 DSPs (11%)`**, `2 / 6 PLLs (33%)`.

| Entity / Subsystem | ALMs | Regs | M10Ks | DSPs | Slow `100 °C` / `−40 °C` Implied Fmax |
|---|---:|---:|---:|---:|---:|
| **`u_ingrid_spade_core`** (`−805.8` vs baseline) | **`6,881.2`** | — | `4` | `12` | **`81.87 / 82.22 MHz`** |
| ├ `ingrid_bitmanip_core_0` (`−225.4`) | `671.0` | `0` | `0` | `0` | `81.9 / 82.2 MHz` (`+0.285 / +0.338 ns`, #1 path) |
| ├ `ingrid_machine_csr_0` | `1,033.0` | — | `0` | `0` | `82.5 / 83.9 MHz` (`+0.381 / +0.576 ns`) |
| ├ `ingrid_spade_memory_core_0` | `366.6` | — | `0` | `0` | `82.7 / 83.6 MHz` (`mem→rf`: `83.7 / 85.7 MHz`) |
| ├ `ingrid_spade_mmu_0` | `739.7` | — | `0` | `0` | `85.3 / 88.0 MHz` (`→rsp_paddr_r`: `87.6 / 88.5`) |
| ├ `ingrid_alu_core_0` (`−485.5`) | `303.5` | `0` | `0` | `0` | `85.8 / 87.1 MHz` |
| ├ `ingrid_divider_0` | `455.5` | — | `0` | `0` | `86.0 / 89.1 MHz` (`int`: `91.6 / 93.2 MHz`) |
| ├ `decode_0` | `144.2` | `0` | `0` | `0` | `87.0 / 90.1 MHz` |
| ├ `pmp_access_allowed_pa32_0` (`−172.8`) | `368.3` | `0` | `0` | `0` | `87.7 / 87.9 MHz` |
| ├ `regfile_sync_scalar_0` (`−76.2`) | `815.5` | `34` | `4` | `0` | RD `93.3 / 92.4 MHz` |
| └ `ingrid_multiplier_0` (`+51.2`) | `276.1` | — | `0` | `12` | Stage 1 `93.5 / 91.1 MHz` |
| **`u_ingrid_cache_l1_v0`** | `849.7` | — | `17` | `0` | `87.0 / 89.4 MHz` |
| **`ingrid_hdmi`** (`32` cell + `4` font M10Ks) | `1,567.7` | `2,221` | `36` | `0` | `hdmi_pll`: `92.3 / 90.7 MHz`; `divclk`: `82.7 / 83.6 MHz` |
| **`mm_interconnect_0`** / `onchip_memory2_0` | `544.5` / `0.8` | `1,369` / `0` | `0` / `32` | `0` | — |
| Peripherals (`mailbox`/`cache_ctrl`/`uart`/`clint`/`bringup`/`plic`) | `382`/`187`/`169`/`146`/`122`/`73` | — | `0` | `0` | Clean |

---

## 4. End-to-End Simulation & Scaling Verification (`50 → 65 → 75 → 80 MHz`)

On sign-off commit **`1ddc25e`**, every automated host, RTL, C++20, cocotb,
QSys restart-torture, Rust↔Verilator E2E, and documentation suite passed with
**zero failures**:

| Suite (`1ddc25e` @ `80.0 MHz`) | Result | Details |
|---|---|---|
| `uv run pytest -rs` | **PASS** | `535 passed, 0 failed, 5 skipped` |
| `uv run ingrid test --sim verilator` | **PASS** | `63/63` smoke (`13/13` DUTs), `test-sw`, `83/83` Rust HPS unit, `2/2` RTL lint |
| `ninja -f build/build.ninja test-kernel-host test-xfail-verilator` | **PASS** | Zig `6/6` host tests, `1/1` expected DPRAM xfail |
| `uv run ingrid test spade --sim verilator` | **PASS** | **`61/61` runs, `290/290` unique cases PASS, 0 FAIL** (incl. all 5 HDMI suites `17/17`, `test_uart_avmm` `8/8`, `test_ingrid_boot_slice` `9/9`, `test_ingrid_kernel_boot` `2/2`) |
| `ninja -f build/build.ninja test-restart-torture-verilator` | **PASS** | **`10/10 PASS`** (real QSys `soc_system_mm_interconnect_0` @ `80 MHz`) |
| `uv run ingrid lint cpp` + `uv run ingrid test hps-sim` | **PASS** | `0` `clang-tidy` warnings; **`13/13` E2E PASS** (`11/11` `verilator_e2e` incl. OpenSBI v1.6 → Sv39 kernel + HDMI Font RAM + 480p60 PLL reconfig; `2/2` `verilator_cli_e2e`) |
| `uv run --group docs ingrid build docs` | **PASS** | `0` Sphinx warnings |

### Simulated Wall-Time Scaling (`50 → 65 → 75 → 80 MHz`)

| Verilator Benchmark | `5f10d45` (50 MHz) | `74792e9` (65 MHz) | `4e916fe` (75 MHz) | **`1ddc25e` (80 MHz)** | **80 vs 50 MHz** |
|---|---:|---:|---:|---:|---|
| `ddr_wrapper::test_large_139kib_ddr_proof` | `4,765,511 ns` (`238.3k` cyc) | `3,666,411 ns` (`238.3k` cyc) | `3,176,931 ns` (`238.3k` cyc) | **`2,978,491 ns` (`238.3k` cyc)** | **`0.6250×` (`1.600×` faster, `1.0000×` cyc)** |
| `kernel_boot::kernel_m6_boots_..._ipc` | `16,971,351 ns` | `12,944,545 ns` | `11,234,540 ns` (`80dba15`) | **`10,651,782 ns`** | **`0.6276×` (`−37.2%` wall)** |
| `kernel_boot::kernel_m6_panic_..._guard` | `9,418,390 ns` | `7,753,048 ns` | `7,013,738 ns` | **`6,713,331 ns`** | **`0.7128×` (`−28.7%` wall)** |
| `test_ingrid_boot_slice` (9/9) | `840,859 ns` | — | `574,014 ns` | **`541,762 ns`** | **`0.6443×` (`−35.6%` wall)** |
| `test_ingrid_spade_core` (23/23) | `15,771 ns` | `15,771 ns` | `15,795 ns` (`+24` `MUL*`) | **`15,795 ns`** | Exact `+1` cyc × 24 `MUL*`, `0` on non-`MUL*` |
| `umode_pmp` / `sv39` / `traps` / `cache_l1_v0` | `29,913` / `33,843` / `87,152` / `93,454 ns` | identical | identical | **identical (`+0.00 ns`)** | **`0.00%` CPI delta across all 3 iterations** |

---

## 5. Live DE10-Nano Silicon Benchmarks (`1ddc25e` @ `80.0 MHz`)

### 5.1 Live Hardware Deployment & Physical Clock Calibration

- Deployed `/boot/soc_system.rbf` (`2,807,044 B`, SHA-256 `5fac7c3f…`, ASM
  `0x04B0F110`) to `de10nano` (`Linux ingrid-de10 6.18.68 #16 SMP armv7l`,
  Python `3.13.5`) via zero-JTAG U-Boot `boot.scr` reboot (prior bitstream
  backed up to `/boot/soc_system.rbf.pre-fmax.bak`).
- Confirmed `fpga0: operating`, `br0: lwhps2fpga enabled`, `br1: fpga2sdram
  enabled`, all 4 UIOs bound (`ghrd-bram`, `ingrid-mbox`, `ingrid-cache`,
  `ingrid-ddr`), `System ID = 0x494e4752`, `Timestamp = 0x6b36dacb`,
  `CAPS = 0x1a010010050f0001` (16 KiB DM WT L1), and zero `ingrid_cache_ctrl`
  or `ingrid_bringup` errors across `8` warm reboots (`RESTART_EPOCH = 8`).
- **Physical clock calibration (`10 × 25,000,000` CLINT ticks vs ARM
  `CLOCK_MONOTONIC_RAW`):**
  - Median observed core clock: **`79.989641 MHz`** (`−129.5 ppm` vs
    `80.000 MHz`, `CV = 0.0075%`, `d_cycle − d_time = [0, 0]`).

### 5.2 Official EEMBC CoreMark `v1.02` Progression (`>= 10 s`, 6/6 Validated)

All 6 runs (`3` S-mode + `3` M-mode, `400` iterations, `EE_TICKS_PER_SEC =
80_000_000`, compiled with pinned `zig 0.17.1` / Clang `22.1.8` `-O3`) passed
EEMBC CRC verification (`seedcrc = 0xe9f5`, `crclist = 0xe714`,
`crcmatrix = 0x1fd7`, `crcstate = 0x8e3a`, `crcfinal = 0x25b5`) and FNV-1a
integrity with **`c − t = 0`** and a **`1`-cycle spread out of `1.245` billion
cycles**:

| Mode | Configuration | Obs Clock | Iters | Median Cycles (spread) | CPI | Elapsed (obs) | **CoreMark (obs)** | **CoreMark/MHz** | **vs 50 MHz L1** | **vs 50 MHz Uncached** |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **S-mode** | `4fa3e0d` uncached | `49.998 MHz` | 110 | `809,806,953` (`±4.2k`) | `21.0281` | `16.197 s` | `6.7915` | `0.135835` | `0.422×` | `1.000×` |
| **S-mode** | `cache-l1-v0` (50 MHz) | `49.997 MHz` | 200 | `620,659,782` (`0`) | `8.8642` | `12.414 s` | `16.1110` | `0.322238` | `1.000×` | `2.372×` |
| **S-mode** | **`80mhz-iter3b` (`1ddc25e`)** | **`79.990 MHz`** | **400** | **`1,245,107,348` (`1` cyc)** | **`8.8912`** | **`15.566 s`** | **`25.6973`** (`25.7006` cfg) | **`0.321257`** (`−0.30%`) | **`1.595×` (+59.5%)** | **`3.784×` (+278.4%)** |
| **M-mode** | `4fa3e0d` uncached | `49.998 MHz` | 110 | `803,182,136` (`±6.0k`) | `20.8560` | `16.064 s` | `6.8475` | `0.136955` | `0.421×` | `1.000×` |
| **M-mode** | `cache-l1-v0` (50 MHz) | `49.997 MHz` | 200 | `614,503,792` (`0`) | `8.7762` | `12.291 s` | `16.2724` | `0.325466` | `1.000×` | `2.376×` |
| **M-mode** | **`80mhz-iter3b` (`1ddc25e`)** | **`79.990 MHz`** | **400** | **`1,232,795,359` (`1` cyc)** | **`8.8033`** | **`15.412 s`** | **`25.9539`** (`25.9573` cfg) | **`0.324466`** (`−0.31%`) | **`1.595×` (+59.5%)** | **`3.790×` (+279.0%)** |

*(MIPS at observed `79.990 MHz`: `8.996 MIPS` S-mode / `9.086 MIPS` M-mode;
ledger recorded in `experiments/coremark/scoreboard.{json,csv}` and
`experiments/coremark/results/raw_coremark_80mhz_iter3b.json`.)*

### 5.3 Custom 60-Case S-Mode + 26-Case M-Mode & Mailbox RTT Suite

All 60 S-mode cases (`1,800` timed runs) and 26 M-mode cases (`780` timed runs)
completed with `integrity_flags = 0x7f`, `error_code = 0`, `c − t = [0, 0]`,
and **`0/60` checksum mismatches** against `cache-l1-v0`
(`experiments/board-perf-baseline/results-80mhz-iter3b/`):

| Workload (S-Mode Adjusted Medians) | `cache-l1-v0` (50 MHz) | **`80mhz-iter3b` (`1ddc25e`, 80 MHz)** | **Wall Speedup** | Notes |
|---|---:|---:|---:|---|
| `int_alu_dep` / `branch_taken` / `zbb_count_perm` | `7.00 CPI` (`180.1` / `251.2` / `340.6 µs`) | **`7.00 CPI` (`112.5` / `157.0` / `212.9 µs`)** | **`1.600×`** | Exact `+0` cycle delta, `0.00%` CV |
| `mul_low` / `mul_high` (`512` ops each) | `7.72` / `7.66 CPI` (`109.9` / `118.8 µs`) | **`8.44` / `8.32 CPI` (`75.1` / `80.6 µs`)** | **`1.464×` / `1.473×`** | Exact **`+1.0000` cyc/mul** (2-stage DSP) |
| `div_rem_64` | `26.83 CPI` (`450.3 µs`) | **`26.83 CPI` (`281.5 µs`)** | **`1.600×`** | Exact `+0` cycle delta |
| `mem_bram_read_1KiB` / `write_1KiB` | `14.31` / `16.85 MiB/s` | **`20.93` / `26.96 MiB/s`** | **`1.463×` / `1.600×`** | BRAM on fixed 50 MHz `clk_0` |
| `mem_ddr_read_1KiB` / `16KiB` (L1 fit) | `16.12` / `16.85 MiB/s` | **`25.41` / `26.90 MiB/s`** | **`1.577×` / `1.596×`** | L1-resident reads scale linearly |
| `mem_ddr_read_64KiB` (>L1) | `15.19 MiB/s` (`4,115.2 µs`) | **`23.37 MiB/s` (`2,674.6 µs`)** | **`1.539×`** | Fixed 400 MHz DDR3 miss refill |
| `mem_ddr_write_64KiB` (WT >L1) | `15.10 MiB/s` (`4,138.2 µs`) | **`24.16 MiB/s` (`2,586.6 µs`)** | **`1.600×`** | Exact `+0` cycle delta |
| `mem_ddr_copy_16KiB` / `64KiB` | `22.52` / `20.81 MiB/s` | **`35.98` / `31.35 MiB/s`** | **`1.598×` / `1.507×`** | Peak **`35.98 MiB/s`** R+W |
| `mem_ddr_stride_32B` / `4KiB` / `scatter` | `8.03` / `6.63` / `7.55 MiB/s` | **`12.79` / `9.78` / `11.19 MiB/s`** | **`1.594×` / `1.475×` / `1.482×`** | — |
| `fence_clean` / `ddr_amoadd` / `ddr_lrsc` | `64.3` / `124.6` / `203.0 µs` | **`45.0` / `92.2` / `153.1 µs`** | **`1.428×` / `1.352×` / `1.326×`** | Low-bus barriers cross fixed 50 MHz `clk_0` |
| `umode_ecall_delegated` / `sbi_ping_ecall` | `955.9` / `3,057.7 µs` | **`597.5` / `2,314.5 µs`** | **`1.600×` / `1.321×`** | Resident M-monitor executes from 50 MHz BRAM |
| `clint_timer_wfi` (wake aux) | `218.6 µs` (`2,227` S / `50` M cyc) | **`149.0 µs` (`2,695` S / `50` M cyc)** | **`1.467×`** | S-mode wake `33.69 µs`, M-mode wake `0.63 µs` |
| `uart_tx_stream_64B` | `5,533.7 µs` (`div=27`) | **`5,507.1 µs` (`div=43`)** | **`1.005×`** | Confirms auto-plumbed `116,279` baud on silicon |
| `e2e_frame_pipeline` (32×256 B) | `5.10 MiB/s` (`3,061.8 µs`) | **`8.03 MiB/s` (`1,945.8 µs`)** | **`1.574×`** | `17,850` ins, `8.72 CPI` |
| **Mailbox RTT 64 B** (HPS / core svc / wake) | `565.8` / `129.8` / `52.0 µs` | **`489.3` / `84.7` / `38.8 µs`** | **`1.156×` (`1.532×` core)** | `30` reps, `0` errors |
| **Mailbox RTT 512 B** (HPS / core svc / wake) | `1,504.4` / `810.8` / `52.0 µs` | **`1,194.4` / `532.8` / `38.8 µs`** | **`1.259×` (`1.522×` core)** | `30` reps, `0` errors |

*(M-mode 26-case comparison matched S-mode `1.0000×` on all compute, BRAM, and
DDR3 loops, with direct M-mode timer wake latency at `50.0` cycles = `0.63 µs`
vs `2,695.0` cycles = `33.69 µs` behind the S-mode M-monitor proxy.)*
