# 39 — Cyclone V (`5CSEBA6U23I7`) Sv39 Core Fmax Optimization

> [!IMPORTANT]
> This document is an immutable point-in-time synthesis, timing analysis, and
> verification record branched from `master` (`d06b2f5`, 2026-12-31). All Fmax,
> setup/hold slack, and resource numbers come directly from fresh post-fit
> Quartus Prime Lite `25.1std.0 Build 1129` compilations of the full
> `DE10_NANO_SoC_GHRD` (`5CSEBA6U23I7`, default fitter seed `1`, default
> synthesis/fitter settings, 50.0 MHz `core_pll.outclk0` / `divclk`).
>
> **Verification boundary:** Verified via Swim/Spade build, Verilator cocotb
> (`100%` pass, including Sv39, PLIC, `Zicbom`, `Zicboz`, `Zicond`, traps,
> RV64M, L1 cache, boot slice, and new misaligned multi-granule PMP tests),
> host `pytest` (`527` passed, `6` skipped), Verilator ↔ Rust `hps-sim` E2E
> (`10/10` `verilator_e2e` including OpenSBI v1.6 → live Sv39 Zig kernel + `2/2`
> `verilator_cli_e2e`), and full 4-corner 50 MHz Quartus STA (`TNS = 0.000 ns`
> everywhere). **Live DE10-Nano silicon bring-up and onboard CoreMark re-runs
> remain a separate supervised hardware step and are not claimed here.**

---

## Executive Summary

- **True `d06b2f5` baseline (with `Zicboz` + `Zicond`, ASM `0x03E60599`):**
  Closed 50 MHz with tight Slow-corner margin: **`51.79 MHz`** (`+0.692 ns`
  setup slack) at Slow 1100 mV `−40 °C` and **`52.22 MHz`** (`+0.852 ns`) at
  Slow 1100 mV `100 °C`, using `14,310 / 41,910 ALMs (34%)`, `13,758`
  registers, and `54 / 553 M10Ks (10%)`.
- **Root-cause profiling (`quartus_sta` 2-corner full-path + subsystem X-ray):**
  1. **#1 Bottleneck (`51.79 MHz`, `+0.692 ns`, `18.845 ns`):** 100% of the top
     20 intra-`divclk` paths and all top 7 distinct path families ran through
     the shared PMP checker (`pmp_access_allowed_precomp_0`, `1,428.8 ALMs` —
     the largest sub-entity in the core):
     - `+3.52 ns`: `state[*] / fetch_translated_r / data_translated_r -> pmp_check_addr` 64-bit mux;
     - `+3.00 ns`: 31-bit granule adders `Add1` (`g0+1`) and `Add2` (`g0+2`);
     - `+7.82 ns`: 3× duplicated 8-entry PMP matchers (`48` × 30-bit `<` comparators, synthesized as 5-level LUT trees) + 3-level priority tree;
     - `+4.50 ns`: `shared_pmp_ok` fanning out to `ingrid_spade_memory_0|pending[101:0]|ena` (fanout `102`) and `trap_tval_r`/`trap_cause_r|ena` (fanout `132`).
  2. **#2 Bottleneck (`56.10 MHz`, `+2.174 ns`, `17.283 ns`):** A dead `else`
     branch in `src/csr.spade`'s `commit_value` (`if direct_commit_allowed {
     direct_write_value } else { write_base_value }`) pulled the 131-CSR read
     mux (`Selector57`, `~9.2 ns`) into `pmp_napot_high_mask30` → `pmp_hm*_r`
     even though `ingrid_spade_core` ties `csr_commit = false`.
  3. **#3 Bottleneck (`59.07 MHz` after Exp 1):** `prepared -> ALU/BitManip ->
     9-level serial writeback if/else chain -> regfile_0|regs[*]` (`1,314.8`
     ALMs, `2,014` FFs, 33-way writeback fanout).
- **Winning Pure-RTL Result (Exp 1 + Exp 2, zero Quartus setting changes, ASM `0x03A1C93A`):**
  - **Slow 1100 mV `−40 °C`:** `51.79` → **`62.13 MHz`** (**`+10.34 MHz`, `+20.0%`**; setup slack `+0.692` → **`+3.904 ns`**)
  - **Slow 1100 mV `100 °C`:** `52.22` → **`60.76 MHz`** (**`+8.54 MHz`, `+16.4%`**; setup slack `+0.852` → **`+3.542 ns`**)
  - **Fast hold slack (`divclk`):** `+0.179 ns` (`100 °C`), `+0.158 ns` (`−40 °C`), **`TNS = 0.000 ns`** across all 4 corners and all clocks.
  - **Resources:** `14,310` → **`12,343 ALMs (29%)`** (**`−1,967 ALMs`, `−13.7%`**; `u_ingrid_spade_core` `9,589.5` → **`7,611.8 ALMs`, `−20.6%`**), `13,758` → **`11,702` registers** (**`−2,056` regs, `−14.9%`**), `54` → **`58 / 553 M10Ks (10%)`** (`+4 M10Ks`, `495` free; exact `+4,096` block memory bits = `2 × 32 × 64`, zero MLAB fallback).
  - **CPI & Throughput Impact:** **`0.00%` CPI regression** on every aligned instruction and workload (verified identical cycle counts on full S-mode kernel boot + IPC), yielding **`+16.4%` to `+20.0%` net Fmax/CPI headroom** with zero architectural trade-offs.

---

## 1. Side-by-Side Experiment Results

All builds use Quartus Prime Lite `25.1std.0 Build 1129`, device `5CSEBA6U23I7`,
identical `platform/ghrd/` constraints (`50.0 MHz` `core_pll.outclk0`), default
seed `1`, and zero synthesis/fitter tuning flags. Each build verified
byte-identical `build/spade.quartus.sv == build/ghrd/soc_system/synthesis/submodules/spade.sv`.

| Metric | Baseline `d06b2f5` | Exp 1: 29b PMP + Pre-Reg + CSR Fix | Exp 2: Exp 1 + M10K `regfile_sync` + 2-Lvl WB | Total Delta (Exp 2 vs. Base) |
| --- | ---: | ---: | ---: | ---: |
| **ASM Checksum** | `0x03E60599` | `0x03C5420E` | **`0x03A1C93A`** | — |
| **Slow `−40 °C` `divclk` Fmax** | `51.79 MHz` | `61.03 MHz` (`+9.24`) | **`62.13 MHz`** | **`+10.34 MHz (+20.0%)`** |
| **Slow `−40 °C` `divclk` Setup Slack** | `+0.692 ns` | `+3.614 ns` | **`+3.904 ns`** | **`+3.212 ns`** |
| **Slow `100 °C` `divclk` Fmax** | `52.22 MHz` | `59.07 MHz` (`+6.85`) | **`60.76 MHz`** | **`+8.54 MHz (+16.4%)`** |
| **Slow `100 °C` `divclk` Setup Slack** | `+0.852 ns` | `+3.070 ns` | **`+3.542 ns`** | **`+2.690 ns`** |
| **Slow `100 °C` / `−40 °C` Hold (`divclk`)** | `+0.328` / `+0.276 ns` | `+0.336` / `+0.288 ns` | **`+0.339` / `+0.251 ns`** | clean |
| **Fast `100 °C` / `−40 °C` Hold (`divclk`)** | `+0.179` / `+0.157 ns` | `+0.178` / `+0.116 ns` | **`+0.179` / `+0.158 ns`** | `+0.000` / `+0.001 ns` |
| **All-Corner TNS (Setup & Hold)** | `0.000 ns` | `0.000 ns` | **`0.000 ns`** | PASS (all 4 corners) |
| **Total Design ALMs (`41,910` avail)** | `14,310 (34%)` | `13,515 (32%)` | **`12,343 (29%)`** | **`−1,967 (−13.7%)`** |
| **`u_ingrid_spade_core` ALMs** | `9,589.5` | `8,755.6` | **`7,611.8`** | **`−1,977.7 (−20.6%)`** |
| **Total Registers** | `13,758` | `13,632` | **`11,702`** | **`−2,056 (−14.9%)`** |
| **`u_ingrid_spade_core` Registers** | `6,902` | `6,813` | **`4,826`** | **`−2,076 (−30.1%)`** |
| **Block Memory Bits (`5,662,720` avail)** | `401,664 (7%)` | `401,664 (7%)` | **`405,760 (7%)`** | **`+4,096` (`2 × 32 × 64`)** |
| **M10K RAM Blocks (`553` avail)** | `54 (10%)` | `54 (10%)` | **`58 (10%)`** | **`+4 M10Ks` (`495` free)** |
| **DSP Blocks (`112` avail)** | `9 (8%)` | `9 (8%)` | `9 (8%)` | `0` |
| **CPI Delta (Aligned / CoreMark)** | `0.00%` | `0.00%` | **`0.00%`** | `0` extra cycles |
| **Net Throughput Potential (`Fmax/CPI`)** | `1.000×` | `1.131×–1.178×` | **`1.164×–1.200×`** | **`+16.4%` to `+20.0%`** |

### Per-Entity Resource Utilization Breakdown (`Fitter Resource Utilization by Entity`)

| Entity | Baseline ALMs / Regs | Exp 1 ALMs / Regs | Exp 2 ALMs / Regs / M10K | Notes |
| --- | ---: | ---: | ---: | --- |
| `DE10_NANO_SoC_GHRD` | `14,310.0` / `13,532` | `13,514.5` / `13,406` | **`12,343.0` / `11,476` / `58`** | `−1,967 ALMs`, `−2,056` total regs |
| `u_ingrid_spade_core` | `9,589.5` / `6,902` | `8,755.6` / `6,813` | **`7,611.8` / `4,826` / `4`** | `−1,977.7 ALMs`, `−2,076` core regs |
| └ `pmp_access_allowed_*` | `1,428.8` / `0` | **`532.0` / `0`** | **`529.9` / `0` / `0`** | **`−898.9 ALMs (−62.9%)`** |
| └ `regfile_0` / `regfile_sync_0` | `1,342.2` / `2,017` | `1,314.8` / `2,014` | **`880.2` / `33` / `4`** | `33` FFs = `31` `written_mask` + `2` valid; `dbg_regs` pruned; absorbs ~`720` ALMs of core WB muxes (`core` self dropped `2,168.9 -> 1,445.8`) |
| └ `ingrid_machine_csr_0` | `1,192.6` / `1,732` | **`986.6` / `1,640`** | **`969.6` / `1,623` / `0`** | **`−223.0 ALMs`** from dead `commit_value` pruning |
| └ `ingrid_alu_0` | `804.7` / `0` | `890.7` / `0` | `789.6` / `0` / `0` | — |
| └ `ingrid_bitmanip_0` | `716.3` / `0` | `746.6` / `0` | `871.9` / `0` / `0` | — |
| └ `ingrid_spade_mmu_0` | `702.7` / `1,119` | `729.4` / `1,114` | `715.4` / `1,101` / `0` | 16-entry FF TLB unchanged |
| └ `decode_0` | `133.7` / `0` | `141.7` / `0` | `144.3` / `0` / `0` | — |
| `u_ingrid_cache_l1_v0` | `837.2` / `680` (`17` M10K) | `829.5` / `684` (`17`) | `863.7` / `683` (`17`) | Unchanged |
| `u_ingrid_plic` | `47.6` / `28` | `49.0` / `32` | `46.7` / `32` / `0` | Unchanged |

*(Provenance SHA-256 of staged `spade.quartus.sv == submodules/spade.sv`:
baseline `a5660b29…e37ecc`, Exp 1 `16deb327…d836f9`, Exp 2 `ecd21933…e1d5b1`.)*

---

## 2. Phase 1 — `d06b2f5` Baseline Critical-Path Breakdown

### Top Distinct Intra-`divclk` Setup Families on `d06b2f5`

| Corner | Family | Slack @ 50 MHz | Data Delay | Launch → Latch | Root Cause |
| --- | --- | ---: | ---: | --- | --- |
| Slow `−40 °C` | #1 | `+0.692 ns` (`51.79 MHz`) | `18.845 ns` | `state[1] -> ingrid_spade_memory_0\|pending[9]` | `pmp_check_addr` mux (`3.52 ns`) + `Add2` (`3.00 ns`) + `LessThan0`/prio (`7.82 ns`) + `pending\|ena` fanout-102 (`4.50 ns`) |
| Slow `−40 °C` | #2 | `+0.828 ns` (`52.16 MHz`) | `18.700 ns` | `fetch_translated_r -> ingrid_spade_memory_0\|pending[9]` | Same shared PMP chain |
| Slow `−40 °C` | #3 | `+0.919 ns` (`52.41 MHz`) | `18.879 ns` | `state[1] -> trap_tval_r[14]` | Same PMP chain → `enter_trap` fanout-132 on `trap_tval_r\|ena` |
| Slow `−40 °C` | #4 | `+1.035 ns` (`52.73 MHz`) | `18.761 ns` | `state[1] -> trap_cause_r[1]` | Same PMP chain → `trap_cause_r\|ena` |
| Slow `−40 °C` | #5 | `+1.055 ns` (`52.78 MHz`) | `18.734 ns` | `fetch_translated_r -> trap_tval_r[14]` | Same PMP chain |
| Slow `100 °C` | #1 | `+0.852 ns` (`52.22 MHz`) | `18.652 ns` | `state[1] -> ingrid_spade_memory_0\|pending[9]` | Identical #1 bottleneck (`18.652 ns`) |
| Slow `100 °C` | #2 | `+0.912 ns` (`52.39 MHz`) | `18.864 ns` | `state[2] -> trap_tval_r[14]` | Same PMP chain via `Add1` (`g0+1`) |

### Subsystem Timing X-Ray on `d06b2f5` (Slow `−40 °C`)

| Subsystem | Baseline Worst Slack | Implied Fmax | Exp 1 Worst Slack | Exp 2 Worst Slack |
| --- | ---: | ---: | ---: | ---: |
| Shared PMP (`pmp_access_allowed_*`) | `+0.692 ns` | `51.79 MHz` | `+4.713 ns` (`65.4 MHz`) | `> +4.5 ns` (`> 64 MHz`) |
| `ingrid_machine_csr` (`pmp_hm*_r`) | `+2.174 ns` | `56.10 MHz` | `+5.060 ns` (`66.9 MHz`) | `> +5.0 ns` (`> 66 MHz`) |
| `ingrid_alu` → `regfile` | `+3.170 ns` | `59.42 MHz` | `+3.614 ns` (`61.0 MHz`) | `+4.418 ns` (`64.2 MHz`) |
| `fetched_r -> decode -> prepared` | `+3.292 ns` | `59.85 MHz` | `+4.188 ns` (`63.2 MHz`) | **`+3.904 ns` (`62.1 MHz`)** |
| `ingrid_bitmanip` → `regfile` | `+3.402 ns` | `60.25 MHz` | `+3.632 ns` (`61.1 MHz`) | `+4.459 ns` (`64.4 MHz`) |
| `regfile` read → `prepared` | `+5.238 ns` | `67.74 MHz` | `+5.333 ns` (`68.2 MHz`) | **`+7.278 ns` (`78.6 MHz`)** |
| `ingrid_cache_l1_v0` boundary | `+4.319 ns` | `63.77 MHz` | `+6.740 ns` (`75.4 MHz`) | `> +6.5 ns` (`> 74 MHz`) |

Other non-`divclk` clocks on `d06b2f5` vs. Exp 2:
- `FPGA_CLK1_50`: `81.63` / `83.02 MHz` (`+7.750` / `+7.955 ns`) → **`84.11` / `84.38 MHz`** (`+8.111` / `+8.149 ns`).
- `hps_sdram:afi_clk_write_clk`: `+1.574` / `+1.573 ns` setup, `+0.083` / `+0.076 ns` hold (unchanged hard HPS PHY timing).

---

## 3. Winning RTL Optimizations (Design Details)

### Optimization 1 — Shared 29-Bit Aligned PMP, Pre-Registered Inputs, `trap_*_r` Decoupling & CSR `commit_value` Fix (`src/pmp.spade`, `src/mmu.spade`, `src/csr.spade`, `src/main.spade`)

1. **Unified 29-bit shared-comparator PMP (`pmp_access_allowed_pa32` in `src/pmp.spade`):**
   - Every naturally aligned 1/2/4-byte access covers a single 4-byte PMP
     granule `g0 = pa[31:2]`. Every naturally aligned 8-byte access has
     `pa[2:0] == 0`, so `g0[0] == 0` and its second granule is strictly
     `g1 = g0 | 1` (sharing upper 29 bits `g_hi = pa[31:3]` with zero adder and
     zero carry).
   - `pmp_access_allowed_pa32` evaluates **one** shared set of `8 × 29-bit`
     `<`/`==`/NAPOT comparators (using explicit 30-bit unsigned subtraction
     borrow `(zext(g_hi) - zext(a_hi))[29]` to map onto dedicated Cyclone V ALM
     carry chains, and sharing `lt[i]` as `!lt[i]` for adjacent TOR entry
     `i + 1`), reducing `48 × 30-bit` comparators across 3 duplicated matchers
     down to `8 × 29-bit` comparators (`1,428.8 -> 532.0 ALMs`, `−63%`) and
     eliminating both `Add1` (`g0+1`) and `Add2` (`g0+2`) from the hot path.
   - Standalone `pmp_access_allowed_precomp` / `pmp_access_allowed` remain
     intact for `ingrid_spade_pmp_dut` and `test_spade_pmp.py`.
2. **Sequential `DataMisalignPmp` for misaligned multi-granule traps (`src/main.spade`):**
   - Naturally misaligned loads, stores, and atomics crossing a 4-byte PMP
     granule boundary (`!data_naturally_aligned && (offset + size > 4)`) enter
     `CoreState::DataMisalignPmp` (index `26`) to check `g0+1` (and `g0+2` when
     `span_end > 8`, including `hi_one` carry wrap past 4 GiB) sequentially
     using the exact same `g0` checker, preserving exact RISC-V `Access Fault >
     Misaligned` precedence with zero bus traffic and zero cycles added to any
     aligned access.
3. **Pre-registered PMP inputs (`src/main.spade`, `src/mmu.spade`):**
   - Added `pmp_core_g_r`, `pmp_hi_one_r`, `pmp_two_g_r`, `pmp_is_m_r`,
     `pmp_access_r`, and 1-bit `in_mmu_translate_r`, updated directly on state
     transitions without depending on `shared_pmp_ok` (loading `pc+2`/`pa+2` on
     cycle 1 of `FetchResponse`, where `ingrid_spade_memory`'s `Idle -> Issue ->
     Respond` guarantees `fetch_done == false`).
   - Exposed un-gated `ptw_addr_raw` from `ingrid_spade_mmu` so the pre-PMP mux
     collapses from 3 LUT levels + 1.5 ns IC (`3.52 ns`) to a single 1-LUT 2:1
     FF mux (`in_mmu_translate_r ? mmu.ptw_addr_raw[31:2] : pmp_core_g_r`).
4. **Decoupled `trap_*_r` capture (`src/main.spade`):**
   - Rewrote `pending_trap_tval` and `pending_trap_cause` as `match state` and
     gated `trap_{cause,tval,epc}_r` enables on `!in_trap_entry` (1-bit FF)
     instead of `enter_trap`, removing the 132-FF enable/data fanout from
     `shared_pmp_ok`.
5. **CSR `commit_value` constant-folding fix (`src/csr.spade`):**
   - Changed `commit_value` from `if direct_commit_allowed { direct_write_value }
     else { write_base_value }` to `if legacy_commit_allowed { write_base_value }
     else { direct_write_value }`. Because `ingrid_spade_core` ties
     `csr_commit = false`, `legacy_commit_allowed` constant-folds to `false`,
     completely severing the 131-CSR read mux (`Selector57`, `~9.2 ns`) from
     `pmp_napot_high_mask30` and `pmp_hm*_r` (`−206 ALMs`, `56.1 -> 66.9 MHz`).

### Optimization 2 — Synchronous M10K Register File & 2-Level Balanced Writeback (`src/regfile.spade`, `src/main.spade`)

1. **M10K-backed `regfile_sync` (`src/regfile.spade`):**
   - Added `regfile_sync<#uint XLEN>` backed by two mirrored portable
     `std::mem::simple_dual_port_ram::<uint<XLEN>, 32>` banks (`rf1`, `rf2`)
     with unconditional `Option::Some(addr)` reads (`+4 M10Ks`, `4,096` block
     memory bits, `0` MLABs).
   - A 32-bit `written_mask` FF (cleared in 1 cycle on synchronous `rst`; bit 0
     never sets for `x0`) plus 2 registered read-valid bits (`rs1_valid_r`,
     `rs2_valid_r`) provide exact 1-cycle synchronous reset clearing and
     hardwired `x0 == 0` using only `33` dedicated FFs instead of `2,017` FFs.
   - In `src/main.spade`, `rf_rs1_addr` and `rf_rs2_addr` are driven directly
     from `beat1_fetched.canonical_instruction` / `assembled_hi_raw` during
     `FetchResponse` / `FetchHiResponse` (zero dependency on `shared_pmp_ok` or
     `fetch_done`, zero read-during-write hazard since `writeback` is always
     `None` during fetch), so operands arrive at the start of `Execute` with
     **zero extra cycles**.
   - An asynchronous shadow array `dbg_regs` serves `dbg_addr -> dbg_value` for
     cocotb testbenches; because `dbg_value` is unconnected in
     `DE10_NANO_SoC_GHRD`, Quartus prunes 100% of `dbg_regs` (`33` FFs total in
     `regfile_sync_0`). Standalone `regfile` and `ingrid_spade_regfile_dut`
     stay untouched for `test_spade_regfile.py`.
2. **2-level balanced `writeback` mux (`src/main.spade`):**
   - Replaced the 9-deep serial `if / else if` `Option` writeback chain
     (`~9.6 ns`, 9 LUT levels in Exp 1) with a 1-bit `wb_valid` OR and a
     2-level `computing ? wb_compute_data : wb_other_data` mux feeding the M10K
     write data ports directly (fanout `2` instead of `33`).

---

## 4. Honest CPI & Throughput Accounting

| Instruction Class | Baseline `d06b2f5` Cycles (L1 Hit, Bare) | Exp 2 Cycles (L1 Hit, Bare) | Cycle Delta | Notes |
| --- | ---: | ---: | ---: | --- |
| Aligned ALU / `Zicond` / `Zba`/`Zbb`/`Zbs` | `7` | **`7`** | `0` | `FetchRequest`(1) + `FetchResponse`(4) + `Execute`(1) + `Compute`(1) |
| Branch (taken or untaken, aligned) | `7` | **`7`** | `0` | Branch resolved in `Execute`, committed in `Compute` |
| Aligned Load (L1 hit) | `12` | **`12`** | `0` | Fetch(5) + `Execute`(1) + `Compute`(1) + `DataRequest`(1) + `DataResponse`(4) |
| Aligned Store (L1 write-through) | `10 + DDR_wr` | **`10 + DDR_wr`** | `0` | Identical FSM path |
| RV64M Multiply (`MUL`/`MULW`) | `7 + MDU_lat` | **`7 + MDU_lat`** | `0` | Identical `Execute -> MduRequest -> MduResponse` |
| Sv39 TLB hit translation overhead | `+4` / access | **`+4` / access** | `0` | Identical `FetchTranslate`/`DataTranslate` handshake |
| `Zicboz` `cbo.zero` (32 B block) | `11 + 4 × SD0` | **`11 + 4 × SD0`** | `0` | Identical 4× `CboCheck` + 4× `CboZeroRequest/Response` |
| `FENCE` (clean DDR banks) | `29` (board ref) | **`29`** | `0` | Identical `order_req`/`order_ack` barrier |
| Misaligned load/store/atomic crossing PMP granule (trap-only) | Traps in `DataRequest`/`DataResponse` | `+1` (2-granule) or `+2` (3-granule) in `DataMisalignPmp` | `+1`..`+2` (trap-only) | `0.00%` of normal execution; every misaligned data access traps unconditionally |

- **Full-system simulation cycle check:** `test_ingrid_kernel_boot` (complete
  bootloader → S-mode Zig kernel → CLINT timer → WFI → UART IRQ → IPC v2) ran
  in exact identical simulation time (`16,970,791.00 ns`) before and after
  Exp 2; the stack-guard panic test likewise ran in exact `9,417,830.00 ns`.
- **Net throughput ratio (`(Fmax_new / Fmax_base) / (CPI_new / CPI_base)`):**
  - Slow `100 °C`: `(60.76 / 52.22) / 1.000` = **`1.164×` (`+16.4%`)**
  - Slow `−40 °C`: `(62.13 / 51.79) / 1.000` = **`1.200×` (`+20.0%`)**
  - At the currently configured `50.0 MHz` `core_pll.outclk0`, core IPC and
    CoreMark remain `1.000×` identical (`7.00 CPI` aligned ALU, `8.86 CPI`
    S-mode CoreMark) while gaining **`+2.69 ns` to `+3.21 ns` of additional
    setup margin** (`+3.542 ns` Slow `100 °C`, `+3.904 ns` Slow `−40 °C`),
    leaving clean headroom to evaluate a `55–60 MHz` `core_clock_hz` step in a
    future hardware experiment.

---

## 5. Remaining Critical Path & Next Headroom (Post-Exp 2)

With PMP (`> 64 MHz`), CSR (`> 66 MHz`), MMU (`> 65 MHz`), L1 cache (`> 74
MHz`), and regfile read (`78.6 MHz`) all cleared well past 60 MHz, the top
remaining intra-`divclk` setup paths in Exp 2 are balanced across four core
datapaths:

1. **#1 (`60.76 MHz` Slow `100 °C` / `62.13 MHz` Slow `−40 °C`, `+3.542` / `+3.904 ns`):**
   `fetched_r[35] -> decode_0 -> prepared[195]` (11 levels, `16.120 ns` —
   decoded instruction driving the DSP-packed `prepared` operand register into
   `ingrid_multiplier_0|Mult0`).
2. **#2 (`62.05 MHz` Slow `100 °C`, `+3.885 ns`):**
   `prepared[64] -> ingrid_bitmanip_0 -> wb_data -> regfile_sync_0 M10K porta_datain`.
3. **#3 (`62.25 MHz` Slow `100 °C`, `+3.935 ns`):**
   `prepared[149] -> ingrid_alu_0 -> pmp_core_g_r[9]` (and `pc[22]` at `+4.020 ns`).
4. **#4 (`63.24 MHz` Slow `−40 °C`, `+4.186 ns`):**
   `ingrid_spade_memory_0|pending[100] -> build_fetched_instruction -> regfile_sync_0|rs2_valid_r`.

---

## 6. Verification Evidence Summary

| Gate | Command / Suite | Result |
| --- | --- | --- |
| **Spade & Verilator cocotb** | `uv run ingrid build spade && uv run ingrid test spade --sim verilator` + `test_ingrid_spade_umode_pmp` (`12/12`, incl. new `pmp_misaligned_multi_granule_access_fault_precedence`) | **100% PASS** (`80/80` Ninja edges + `12/12` U-mode/PMP tests) |
| **Host Python tests** | `uv run pytest` | **PASS** (`527 passed, 6 skipped`) |
| **Verilator ↔ Rust HPS E2E** | `uv run ingrid build hps-sim && uv run ingrid test hps-sim` | **100% PASS** (`10/10` `verilator_e2e` incl. OpenSBI v1.6 → live Sv39 Zig kernel + `2/2` `verilator_cli_e2e`) |
| **4-Corner 50 MHz Quartus STA** | `ninja -f build/build.ninja platform-generate ghrd-bitstream` + `quartus_sta` 2-corner full-path/X-ray | **PASS** (`TNS = 0.000 ns` all 4 corners; `60.76 MHz` Slow `100 °C`, `62.13 MHz` Slow `−40 °C`, ASM `0x03A1C93A`) |
| **Docs site build** | `uv run --group docs ingrid build docs` | **PASS** (`0` warnings) |
| **Live DE10-Nano silicon** | *Not run in this experiment* | Supervised board flash, OpenSBI Sv39 boot, and CoreMark run deferred to dedicated hardware step |
