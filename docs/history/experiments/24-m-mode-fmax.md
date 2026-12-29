# M-mode trap/interrupt MVP: post-fit Fmax and critical-path analysis

This document measures what the M-mode trap/interrupt MVP (commit `3ea3e55`,
contract in [docs/18](../../subsystems/spade-core/m-mode-traps.md)) did to the sequential Spade
RV64I core's timing, using fresh post-fit Quartus compilations of the full
DE10-Nano GHRD, and maps the resulting critical path back to the Spade
source. **Result in one line: M-mode is essentially timing-neutral at the
40 MHz constraint — reported core-clock Fmax moves 54.59 → 53.97 MHz
(−0.62 MHz, within the single-seed noise band), the critical path keeps the
same architectural shape but gains one mux level and now ends at the CSR
entity's `mtval` capture (13 levels, 17.964 ns vs 12 levels, 17.743 ns),
at a cost of +398 ALMs / +293 registers on the core wrapper; and a real
50 MHz-constrained build of the M-mode core closes 20 ns with +3.753 ns
slack (61.55 MHz reported Fmax), showing that the 40 MHz-constraint Fmax
numbers are lazy-placement artifacts, not the design's capability.**

These are single-seed post-fit Timing Analyzer estimates, not hardware
measurements and not timing-closure claims. The benchmark builds recorded
here did not program hardware or write an SD card.

## 1. Revisions under test and why they are comparable

| | Baseline (pre-M-mode) | M-mode |
|---|---|---|
| Commit | `c1c2fe7` ("Map the baseline/experiment critical paths…") | `3ea3e55` ("Add M-mode trap and interrupt MVP to Spade core") |
| Relationship | direct parent of `3ea3e55`; the head measured in [docs/17](17-registered-alu-inputs.md) | master head at the time of this experiment |
| `platform/ghrd/` | identical between the two commits (empty diff): same `soc_system.qsys` (except the clock experiment in §5), `.qsf`, `.sdc`, wrapper | identical |
| Registered ALU inputs (docs/17) | present | present |

Comparability rests on three facts, each verified before the builds:

* `platform/ghrd/` is byte-identical between the two commits, so the only
  intended RTL difference is the M-mode change itself (`src/csr.spade` new;
  `src/main.spade`, `build.py`, `sim/`, `sw/` updated).
* The docs/17 **registered-ALU-inputs structure is present in both
  revisions** — `PreparedExec`/`Compute` in `src/main.spade` and the same
  209-bit `prepared` packing in the generated RTL (`alu_op[208:205]`,
  `a[204:141]`, `b[140:77]`). The M-mode delta is therefore not confused
  with the docs/17 experiment.
* The fresh baseline build of `c1c2fe7` reproduced docs/17's measurement of
  the same source (54.59 vs 54.10 MHz reported Fmax, +6.681 vs +6.516 ns
  slack), confirming both the earlier evidence and the ~0.5 MHz
  compile-to-compile placement variance used as the noise reference below.

## 2. Build method and provenance

Three fresh full GHRD builds, each in a dedicated Git worktree, driven by
the existing Python/Ninja graph (no flow changes):

```bash
git worktree add /tmp/opencode/mmode-baseline  c1c2fe7
git worktree add /tmp/opencode/mmode-master    3ea3e55
git worktree add /tmp/opencode/mmode-50mhz     3ea3e55
# 50 MHz variant only: platform/ghrd/soc_system.qsys
#   gui_output_clock_frequency0  40.0 -> 50.0
ln -s <main-checkout>/build/tools <worktree>/build/tools   # pinned tools only

uv run ingrid graph soc
ninja -f build/build.ninja platform-generate ghrd-bitstream
(cd build/ghrd && quartus_sta -t ../../experiments/core_paths.tcl \
     DE10_NANO_SoC_GHRD)
```

Identical configuration across all three builds: Quartus Prime Lite
**25.1std.0 Build 1129**, device **5CSEBA6U23I7**, fitter initial placement
**seed 1** (project default), Timing Models **Final**, the same
`DE10_NANO_SOC_GHRD.sdc` (byte-identical), the same generated
`ingrid_spade_core_wrapper`/bring-up shell. The core clock is the
`core_pll` output
`u0|core_pll|altera_pll_i|general[0].gpll~PLL_OUTPUT_COUNTER|divclk`
— PLL-derived, so its period follows the qsys parameter: **25.000 ns
(40.0 MHz)** for the baseline and master builds, **20.000 ns (50.0 MHz)**
for the constraint experiment in §5. Nothing else in the SDC changed; the
bring-up CDC false paths and the 20 ns `set_max_delay` status capture
bound apply unchanged.

Per-build provenance (each preserved with the reports, see §7):

| | baseline | M-mode snapshot @40 MHz | M-mode snapshot @50 MHz |
|---|---|---|---|
| Worktree HEAD | `c1c2fe7bc55…` | `3ea3e55895c…` | `3ea3e55895c…` |
| `build/spade.sv` SHA-256 | `5d6e6b0a4101…ac3c232` | `a505a13ed850…2fef283` | `d1c4f9aa5a61…556a2adb` |
| staged `spade.sv` SHA-256 (consumed by Quartus) | `6a3dceb34ded…918733b` | `d6d802225eb9…609f3` | `f78a64b34fda…f9fa7` |
| staged == `spade.quartus.sv` | yes | yes | yes |
| `ingrid_machine_csr` occurrences in staged RTL | **0** | **3** | **3** |
| `prepared[*]` register names in fit report | present | present (61) | present (81) |

Consumption evidence: the staged copy consumed by Platform Designer
(`build/ghrd/soc_system/synthesis/submodules/spade.sv`) is byte-identical
to the worktree's `spade.quartus.sv` in every build; the baseline staged
RTL contains no CSR entity and both master builds do, so each compile
consumed the intended generated RTL. One provenance nuance: the two master
builds (same commit) produced regenerated RTL that is *semantically
identical but not byte-identical* — the Spade compiler assigns internal
expression IDs nondeterministically (`_e_7874` vs `_e_7748` for the same
logic) and the generated SV embeds worktree-local `src=` path attributes.
A path-normalized diff of the two `build/spade.sv` files shows only such
renames; no logic difference.

## 3. Results

Slow 1100mV 100C model unless stated; core clock `divclk`; slack is quoted
at each build's requested period (25 ns, 25 ns, 20 ns).

| Metric | Baseline `c1c2fe7` @40 MHz | M-mode `3ea3e55` @40 MHz | M-mode @50 MHz |
|---|---|---|---|
| Reported Fmax | 54.59 MHz | **53.97 MHz** | 61.55 MHz |
| Restricted Fmax | 54.59 MHz | 53.97 MHz | 61.55 MHz |
| Reported Fmax, Slow 1100mV −40C | 56.05 MHz | 55.18 MHz | 61.87 MHz |
| Worst setup slack | +6.681 ns | +6.471 ns | **+3.753 ns (met at 50 MHz)** |
| Setup slack (−40C model) | +7.160 ns | +6.876 ns | +3.836 ns |
| Worst hold slack | +0.428 ns | +0.414 ns | +0.346 ns |
| Design-wide worst setup slack | +1.574 ns (HPS DDR write clock) | +1.574 ns (HPS DDR write clock) | +1.574 ns (HPS DDR write clock) |
| Critical core setup path | `prepared[77]` → regfile `regs[1340]` | `prepared[80]` → CSR `mtval_r[26]` | `instruction[28]` → CSR `mepc_r` |
| Logic levels / data delay | 12 / 17.743 ns | 13 / 17.964 ns | 8 / 15.999 ns |
| Core wrapper ALMs / ALUTs / registers | 2728.2 / 3533 / 2667 | 3126.5 / 3694.5 / 2960 | 3156.9 / 3655.5 / 2985 |
| Whole-design logic utilization / registers | 5,820 ALMs / 7,607 | 6,202 ALMs / 7,809 | 6,213 ALMs / 7,830 |
| Unconstrained clocks / input / output ports | 3 / 33 / 38 | 3 / 33 / 38 | 3 / 33 / 38 |

Reading the numbers:

* **M-mode cost at the same constraint is small and mostly architectural,
  not timing-critical.** Fmax drops 0.62 MHz (−1.1%), which is *within* the
  observed compile-to-compile placement band (the same baseline source
  measured 54.10 MHz in docs/17 and 54.59 MHz here). The worst path grows by
  one mux level (12→13) and 0.221 ns of data delay. Resources grow by
  +398 wrapper ALMs (+15%) and +293 registers (+11%) — the eight CSRs,
  the trap/MRET update logic, the interrupt priority selection and the
  trap-cause/tval mux trees.
* **The core clock is not the design-wide critical clock in any build.**
  The HPS DDR write clock (+1.574 ns) is, unchanged from docs/16/17.
* **No new unconstrained paths or constraint changes.** The SDC was
  byte-identical in all builds; the pre-existing incomplete constraints
  (3 unconstrained clocks, 33 input and 38 output ports) are identical.
* Hold slack stays positive and healthy in all builds (worst +0.346 ns).

## 4. The new critical path, stage by stage

The M-mode build's top-8 core-clock setup paths are one family:
`prepared[79..80]` → `mtval_r[*]`, +6.471 ns, 13 logic levels, 17.964 ns
data delay (paths #9–10 are the old regfile-write-data path at +6.557 ns).
`prepared[79]/[80]` are bits 2/3 of the registered operand `b`
(`PreparedExec` packing unchanged from docs/17: `b[140:77]`). The chain,
verified against the generated HDL and the Timing Analyzer full-path
report (`core_setup_paths.rpt`, path #1):

1. `prepared[80]|q` — the operand register captured in Execute
   (`src/main.spade`, `next_prepared`).
2. `ingrid_alu_0|ShiftRight0~6 → ShiftLeft1~59 → Selector29~0/4` — the ALU
   shift network and the 15-way result select on the registered operands
   (`src/alu.spade`: `shamt = trunc(b)`, result `match op`), producing
   `alu.result`, i.e. the taken-branch/JAL/JALR target.
3. `Equal33~16..19/~3/~4` — the shared wide zero-compare cone on the ALU
   result: `target_aligned = (target & 3) == 0` and
   `target_in_range = (target >> 32) == 0` (`target_ok`, `src/main.spade`),
   with comparator sharing against `data_in_range` exactly as in docs/17.
4. `_e_15292` — verified in the generated RTL as `compute_target_trap`:
   `computing && !rst && compute_taken_target && !target_ok`. This drives
   the trap-selection tree and selects `trap_tval_value = target` (the ALU
   result itself) for the taken-target trap class.
5. `ingrid_machine_csr_0|mtval_r[53]~7` → `mtval_r[26]|ena` — the trap-entry
   write-data mux and the register enable. On the `trap_valid` edge the
   CSR entity applies `next_mtval = trap_tval` with the deterministic
   priority `rst > trap_valid > mret_valid > csr_commit`
   (`src/csr.spade`, `next_mtval`).
6. Endpoint: `mtval_r[26]` — the machine trap-value register.

**Why this path is now critical.** It is the *same architectural
commitment* docs/17 identified — "an instruction's own commit must wait for
its ALU result to prove the target is servable; nothing commits on a
fault." Pre-M-mode, that cone ended at the regfile write enable and the
memory adapter's request capture (fresh baseline: `prepared[77]` →
`regs[1340]`, 12 levels, +6.681 ns). The M-mode change replaces
halt-on-fault with precise trap entry, so the same ALU-result cone now
additionally fans out into the CSR entity's trap-capture registers, and
the worst instance carries the full 64-bit ALU result *as data* through
the trap-selection mux into `mtval` — one extra mux level and a longer
route, but the same architectural tail. The interrupt redirection cone
(`irq_*` → `mip` → `mie&mip` priority → `interrupt_pending`/`trap_taken` →
`csr.trap_target` 64-bit vector arithmetic → `next_pc`) exists in both
master builds but does **not** appear in the top-10 paths; interrupt
sampling at the `FetchRequest` boundary is not a timing problem at these
frequencies.

Paths #9–10 (`prepared[*]` → regfile write data) confirm the docs/17 path
still exists just below the new worst path.

## 5. The 40 MHz target vs a real 50 MHz target

These are different claims and must not be conflated:

* **The existing 40 MHz fit:** all three 40 MHz-period builds close the
  25 ns period with ≥ +6.4 ns core-clock slack. The reported-Fmax values
  (54.59 / 53.97 MHz) are *estimates from a lazy placement*: with a 25 ns
  constraint the fitter stops optimizing early, so they understate what the
  design can do.
* **An actual 50 MHz build (run for this analysis):** the same `3ea3e55`
  tree with only `gui_output_clock_frequency0` 40.0 → 50.0 closes the
  20 ns period with **+3.753 ns core-clock setup slack** (both corners:
  +3.753 ns 100C, +3.836 ns −40C), i.e. roughly 11 % period margin — a
  61.55 MHz equivalent. The fitter, pushed by the tighter constraint,
  shortens the Compute trap path to where a different path becomes worst:
  `instruction[28]` → `mepc_r`, 8 levels, 15.999 ns. That path is the
  Execute-resolved CSR commit (`instruction[28]` is `csr_address` bit 8,
  distinguishing `mepc` 0x341 in the address decode → `commit_mepc` gating
  → `mepc_r` write, `src/csr.spade`), i.e. the same *decode* class docs/17
  measured as the "prepare half", now the Execute-side CSR resolution
  rather than operand capture.

Practical reading: a 50 MHz core clock is comfortably achievable for the
M-mode core — but it should be *built and signed off at 50 MHz*, not
inferred from the 40 MHz build's reported Fmax. Constraint-driven
placement effort (+7.58 MHz reported between the two master builds)
dominates the small M-mode logic delta (−0.62 MHz).

## 6. Optimization options, ordered by expected benefit over complexity

1. **Constrain the PLL at the intended frequency** (build/config change
   only, zero RTL risk, no cycle change): if 50 MHz is the target, build
   with the 50 MHz parameter and keep the core-clock slack as the signoff
   metric. Demonstrated effect here: +7.58 MHz reported Fmax for identical
   RTL.
2. **Register the trap-capture inputs to the CSR entity** (moderate): latch
   `trap_taken`/`trap_cause`/`trap_tval` into a one-deep pending register
   in Compute and apply the `mepc`/`mcause`/`mtval`/`mstatus` writes on the
   following edge. The PC redirect does not lengthen: `csr.trap_target`
   depends only on `mtvec` and the (registered) cause, not on the ALU
   result, so `next_pc` can redirect on the trap edge while the CSR data
   lands one cycle later — no instruction can observe `mtval`/`mcause`
   before the handler's first fetch, so precise-trap semantics are
   preserved. This removes the ALU → compare → trap-select → `mtval` data
   path (the measured worst path) at the cost of a documented docs/18
   contract note and careful interrupt/trap priority handling of the
   pending register. **No cycle-count change** for non-trapping
   instructions.
3. **Multi-seed sweeps for future comparisons** (measurement hygiene):
   the observed ~0.5 MHz compile-to-compile variance is the same order as
   the deltas being measured in this class of experiment; seeds 1–5 per
   variant would bound the noise properly.
4. **Roadmap only — an Execute/Compute-style split for CSR ops** (if
   CSR-heavy programs at >60 MHz ever matter): the 50 MHz build's critical
   path is the Execute-resolved CSR commit; giving CSR/MRET ops a second
   cycle would mirror the docs/17 trick at the cost of +1 cycle for
   CSR/MRET instructions only. Not justified by any current requirement.

Cycle-count and correctness impact of the options: #1 and #3 change
nothing architectural; #2 keeps trap entry single-edge observable (PC) and
adds no cycles for non-trapping instructions; #4 costs one core clock per
CSR/MRET op. None of these was implemented for this document; the core was
not modified and the experiments were run in isolated worktrees.

## 7. Preserved reports, evidence, and limitations

* **Preserved reports** (copies in the main checkout, per the docs/16/17
  convention): `build/mmode-fmax/{baseline,master,50mhz}/` — each holds
  the full `output_files/` report set (`.sta/.fit/.map/.asm/.flow.rpt`),
  the Timing Analyzer extracts (`core_setup_paths.rpt`,
  `core_hold_paths.rpt`, `core_clocks.rpt`, `core_exceptions.rpt`), and a
  `provenance/` directory (worktree HEAD, SHA-256 of `build/spade.sv`,
  the staged `spade.sv` and `soc_system.qsys`, the CSR-entity and
  `prepared[*]` presence counts). The complete build directories remain in
  the isolated worktrees `/tmp/opencode/mmode-{baseline,master,50mhz}`.
* **Limitations.** Single seed, single compile per variant; the placement
  noise band is ~0.5 MHz (observed same-source reproduction) to ~0.9 MHz
  (docs/16), so the M-mode Fmax delta (−0.62 MHz) is at the noise edge —
  the structural evidence (path endpoint, +1 mux level, +0.22 ns data
  delay) is the reliable part of the comparison. The two master builds'
  regenerated RTL differs only in nondeterministic expression IDs and
  embedded `src=` paths (§2). Fmax panels cover same-clock paths only;
  the design's constraints remain incomplete overall (3 unconstrained
  clocks, 33 input and 38 output ports — pre-existing, identical in all
  builds), so "met timing" refers to the constrained paths only. These
  are Timing Analyzer estimates on the Slow 1100mV 100C/−40C models, not
  board measurements. These benchmark runs did not program the FPGA or write
  the SD card, and this report makes no claim about board timing or boot.
* **What was not measured:** program-level IPC impact of M-mode is zero by
  construction for non-trapping instruction sequences (the FSM cycle
  structure is unchanged); trap-entry frequency effects are workload-
  dependent and out of scope. The interrupt redirection cone's timing
  margin was observed only through the top-10 reported paths.
