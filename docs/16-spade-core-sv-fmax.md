# Hand-written SystemVerilog twin of the Spade core: post-fit Fmax comparison

This document records a selectable-alternative implementation experiment:
the sequential Spade RV64I core (`src/*.spade`, generated `build/spade.sv`)
was translated 1:1 into hand-written SystemVerilog
(`rtl/spade_sv/`, top module `ingrid_sv_core`), verified for
cycle-equivalent behavior, and both implementations were then compiled
through the full DE10-Nano GHRD Quartus flow to compare post-fit Fmax for
the 40 MHz core clock. The Spade implementation remains the baseline; the
twin is an alternative build of the same design, not a replacement.

Nothing here claims timing closure or hardware validation: the numbers below
are Quartus Timing Analyzer reports for two fresh compilations. No hardware
was programmed and no SD card was written for this experiment.

## 1. The SystemVerilog twin (rtl/spade_sv/)

The translation is literal: it preserves the Spade implementation's
interfaces, widths, enum encodings, state encodings, reset behavior, decode
tables, ALU and register-file behavior, memory transactions, stalls, halt
behavior, and every documented limitation. It is not a redesign or a
performance pass; no defect was fixed and no feature was added.

| Spade source (src/)                  | Hand-written SystemVerilog (rtl/spade_sv/)   | Module in twin            |
|--------------------------------------|----------------------------------------------|---------------------------|
| `common.spade` (control enums)       | `ingrid_sv_pkg.sv` (localparams, same indices)| —                         |
| `decode.spade` (`decode`)            | `ingrid_sv_pkg.sv` (`sv_decode`)             | —                         |
| `alu.spade` (`ingrid_alu`)           | `ingrid_sv_alu.sv`                           | `ingrid_sv_alu`           |
| `regfile.spade` (`regfile<64>`)      | `ingrid_sv_regfile.sv`                       | `ingrid_sv_regfile`       |
| `memory_unit.spade` (`ingrid_spade_memory`) | `ingrid_sv_memory.sv`                | `ingrid_sv_memory`        |
| `main.spade` (`ingrid_spade_core`)   | `ingrid_sv_core.sv`                          | `ingrid_sv_core`          |
| flattened `*_dut` cocotb tops        | `ingrid_sv_dut_tops.sv`                      | `ingrid_sv_{alu,regfile,decode,memory}_dut` |

Behavioral details that were carried over verbatim:

- Enum ports carry the declaration-order variant indices the Spade compiler
  emits (the ones `sim/ref/reference.py` documents, including the dead
  `InstructionKind` variant 0 and the dead `HaltReason::None` semantics).
- State encodings are the declaration-order indices (`CoreState`,
  `MemoryState`); register reset values match (`pc=0`, `instruction=0`,
  `latched_reason=None`, regfile zero, memory adapter `pending=None`,
  buffered responses zeroed).
- The completion contract, the fault reasons, the `pc + 4` servability
  check, JALR bit-0 clearing, the 65-bit `pc_sum` range check, the
  data-request priority over fetch, local (mis)alignment faults without bus
  traffic, same-edge read responses, response buffering until consumption,
  and the "reset discards in-flight responses" contract are all unchanged.
- Known quirks of the Spade core are preserved, not fixed: unsupported
  encodings halt with `IllegalInstruction`, FENCE completes as a plain
  instruction whose (unused) ALU result is `rs1 + rs2`, the three IRQ
  inputs are ignored, `dbg_value` is the asynchronous architectural read,
  and halt status carries the PC *register* (held at the faulting
  instruction).

One structural addition is unavoidable: the hand-written top is named
`ingrid_sv_core` (so it can coexist with the generated `ingrid_spade_core`
in one simulation), while the shared Platform Designer wrapper
(`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`)
instantiates the boundary name `ingrid_spade_core`. The twin build therefore
stages one extra file, `rtl/spade_sv/ingrid_sv_quartus_alias.sv`, which
defines a logic-free `ingrid_spade_core` module that instantiates
`ingrid_sv_core`. This alias exists **only** in the twin GHRD build
(`build/sv_core/spade.quartus.sv`); it is never compiled together with the
generated Spade HDL, and synthesis keeps it as a hierarchy level with no
logic between the two levels (visible in the fitter hierarchy and in the
critical-path endpoint names).

Source ordering is explicit: Bender targets `ingrid_sv_core`,
`ingrid_sv_{alu,regfile,decode,memory}_dut` and `ingrid_spade_sv_diff`
list the package first, then the modules in dependency order
(`Bender.yml`), and the Python/Ninja graph consumes those flists exactly
like the generated Spade ones.

## 2. Verification (simulation only)

All claims below are simulator results; none of them establish hardware
behavior or timing.

### 2.1 Reused Spade benches against the twin

The existing Spade cocotb benches run unchanged against the twin tops
(same port names/widths/encodings), through the new `test-spade-sv-*`
Ninja aliases (`SimConfig.sv_tests`); `uv run ingrid test spade` now runs
both suites:

| bench (same module as Spade suite) | DUT (twin)              | Verilator | Questa 2025.2 |
|------------------------------------|-------------------------|-----------|---------------|
| `test_spade_alu`                   | `ingrid_sv_alu_dut`     | 1 pass    | 1 pass        |
| `test_spade_regfile`               | `ingrid_sv_regfile_dut` | 1 pass    | 1 pass        |
| `test_spade_decode`                | `ingrid_sv_decode_dut`  | 7 pass    | 7 pass        |
| `test_spade_memory`                | `ingrid_sv_memory_dut`  | 3 pass    | 3 pass        |
| `test_ingrid_spade_core`           | `ingrid_sv_core`        | 31 pass   | 31 pass       |
| `test_spade_core_reference` (QEMU) | `ingrid_sv_core`        | 1 pass    | 1 pass        |

The Spade baseline suites were re-run against `build/spade.sv` in the same
session with the same outcome (both simulators), so the baseline is green
too; Questa's license is available on this host, so the Questa runs are
real, not skipped. Verilator is 5.054; Questa/ModelSim 2025.2 from the
pinned Quartus 25.1std install (`toolchain/env-quartus.sh`).

### 2.2 Differential suite (`sim/test/test_spade_sv_differential.py`)

`sim/diff/ingrid_spade_sv_diff_top.sv` instantiates `ingrid_spade_core`
(generated Spade) and `ingrid_sv_core` (twin) side by side, driven with
identical inputs. The bench compares **every** observable output port —
Avalon `address/read/write/writedata/byteenable`, `halt`, `halt_reason`,
`halt_pc`, `dbg_value` — after every input change and after every clock
edge, for the whole run. Scenarios:

* reset pulses of 1/2/5/10 edges, reset asserted mid-run (in fetch-wait and
  while a read response was pending, which the slave model discards per the
  documented reset contract), and observation across the release edge;
* Avalon waitrequest patterns (period 3/5/7/9 with varying duty) and read
  latencies 0, 1, 2 and seeded-random per-access 0..3, including
  same-edge responses on the command-acceptance edge, with the
  command-stability-under-waitrequest and one-outstanding-command rules
  asserted;
* a directed program corpus (ALU, RV64 word ops, all load/store widths and
  lanes, taken/untaken branches, JAL/JALR, FENCE, ECALL/EBREAK, illegal
  encodings, x0 suppression) plus every fault class (misaligned/out-of-range
  fetch and data targets, unaligned/out-of-range branch/jump targets,
  sequential-PC overflow at `0xFFFFFFFC`, JAL out-of-range link fault)
  with expected halt reason and PC;
* 24 seeded random programs (bounded, forward-jump so every run halts)
  under randomized stall/latency configurations.

**Result: 4/4 differential tests pass under Verilator and Questa.**

What the suite establishes: for the exercised stimulus, the twin behaves
identically to the generated Spade core at its boundary, cycle by cycle,
including reset, stalls, read-response timing, memory transactions and
halting.

What it does **not** establish: formal/exhaustive equivalence (the stimulus
is bounded: directed corpus + seeded random programs, single outstanding
bus command); timing (values are sampled, not delayed); X-propagation
differences in don't-care positions (Verilator is 2-state; in the Questa
runs both implementations start from matching unknown power-up state, and
comparisons begin after the first clock edge where the reset contract
takes effect); and a modeling error shared by both implementations (the
Spade benches plus the QEMU reference run independently pin the baseline
behavior, so this suite pins the twin *to that baseline*).

### 2.3 Other checks

* `verilator --lint-only -Wall` over the twin source set (`lint` alias now
  includes `ingrid_sv_core`): no warnings (unused-bit warnings are waived
  in-file for the literal struct/function passthroughs).
* `uv run pytest`: 122 passed, 1 skipped (pre-existing host-environment
  skip: `test_serial_patch.py` "patch is not installed"; unrelated to this
  work).
* `uv run ingrid test` smoke/xfail suites: pass (unchanged).

No mismatch ever required changing the Spade baseline; the two defects
found while writing the differential bench were errors in the bench's own
expected values (a taken/untaken branch operand mix-up and an out-of-range
data address that was actually within the 32-bit bus), not in either
implementation.

## 3. Comparison method (Quartus)

Two freshly staged, otherwise identical GHRD builds:

* **Spade baseline**: `ninja -f build/build.ninja ghrd-bitstream`
  → `build/ghrd/` (staged from `platform/ghrd/`, core HDL =
  `build/spade.quartus.sv`, the name-flattened generated Spade file,
  SHA-256 `28fcd55a…81fee6`).
* **SystemVerilog twin**: `ninja -f build/build.ninja ghrd-bitstream-sv`
  → `build/ghrd-sv/` (same staged sources; the Platform Designer component
  picks up the twin bundle `build/sv_core/spade.quartus.sv`,
  SHA-256 `de85b50c…ed5501`, which the component hw.tcl resolves through
  its existing directory-search order — `build/spade.quartus.sv` is not
  used in this build).

Both variants compile the **same staged** `soc_system.qsys`, `.qsf`,
`.sdc`, `.qpf`, top-level `.v` and component metadata
(`ingrid_spade_core_hw.tcl`, `ingrid_spade_core_wrapper.sv`): verified
byte-identical between `build/ghrd` and `build/ghrd-sv` (`cmp`). The only
content difference in the whole build tree is the `spade.sv` submodule
(the core HDL) and the unavoidable generation IDs/sysid timestamp in
`.sopcinfo`, the generated `.qip` SLD_INFO and the HPS `p0_parameters.tcl`
checksum — all build-time stamps, no configuration difference (the same
behavior `docs/14` already documents for repeated baseline builds).
The submodules directory otherwise contains the same file list in both
builds. The device (5CSEBA6U23I7), Quartus version, top level, wrapper,
clock definitions, compilation settings, and fitter seed (1, the project
default) are therefore identical. The stage, generate and compile edges
are reproducible through the repository flow (`uv run ingrid graph soc`,
then the named Ninja targets; `experiments/core_paths.tcl` regenerates the
per-clock path reports read-only).

Tool version: Quartus Prime Lite 25.1std Build 1129
(`quartus_sh --flow compile DE10_NANO_SoC_GHRD`, run in each build
directory). Timing models: Final. The core clock is the generated 40.0 MHz
`core_pll` output (25.000 ns period, from the 50 MHz reference) in both
builds; the following Timing Analyzer metrics are for
`Slow 1100mV 100C Model` unless noted.

Report sources (same paths under `build/ghrd/` and `build/ghrd-sv/`):

* `output_files/DE10_NANO_SoC_GHRD.sta.rpt` (Fmax summaries, slack
  summaries, unconstrained-path summary),
* `core_setup_paths.rpt` / `core_hold_paths.rpt` / `core_clocks.rpt`
  (per-core-clock paths, generated with `experiments/core_paths.tcl`),
* `output_files/DE10_NANO_SoC_GHRD.fit.rpt` (resource usage, fitter
  settings),
* `output_files/DE10_NANO_SoC_GHRD.flow.rpt` (flow summary),
* `.map.rpt`, `.asm.rpt`, and the compile logs (`quartus_sh --flow
  compile`, 0 errors in both builds).

## 4. Results

Core clock `u0|core_pll|altera_pll_i|general[0].gpll~PLL_OUTPUT_COUNTER|divclk`
(40.0 MHz requested period 25.000 ns, same in both builds):

| Metric (core clock, Slow 1100mV 100C)      | Spade baseline (`build/ghrd`) | SV twin (`build/ghrd-sv`) | Difference   |
|--------------------------------------------|-------------------------------|---------------------------|--------------|
| Reported Fmax                              | 44.38 MHz                     | 42.13 MHz                 | 2.25 MHz (5.1%) |
| Restricted Fmax                            | 44.38 MHz                     | 42.13 MHz                 | same gap     |
| Worst setup slack (this clock)             | +2.466 ns                     | +1.263 ns                 | −1.203 ns    |
| Worst hold slack (this clock)              | +0.451 ns                     | +0.349 ns                 | −0.102 ns    |
| Design-wide worst setup slack              | +1.574 ns (HPS DDR write clock) | +1.263 ns (core clock)  | the core clock becomes the critical clock in the twin build |
| Fmax, Slow 1100mV −40C model (core clock)  | 45.24 MHz                     | 42.67 MHz                 | 2.57 MHz     |
| Critical setup path                        | `instruction[13]` → Spade regfile `regs[*]` write-data bits: 19 logic levels, 22.007 ns data delay | `instruction[25]` → `ingrid_sv_regfile` `regs[*][*]` write data: 18 logic levels, 23.132 ns data delay | same structure, ~1.1 ns more data delay in the twin despite one fewer level |
| Core hierarchy ALMs (by-entity)            | 2815.9                        | 3151.6                    | +335.7       |
| Core hierarchy combinational ALUTs         | 3643                          | 4106                      | +463         |
| Core hierarchy registers                   | 2828                          | 2880                      | +52          |
| Whole-design logic utilization             | 5,919 / 41,910 ALMs           | 6,257 / 41,910 ALMs       | +338         |
| Fitter initial placement seed              | 1                             | 1                         | identical    |
| Unconstrained clocks / input ports         | 3 / 33                        | 3 / 33                    | identical    |
| Critical fitter warnings                   | 72/172 pins without exact location; `HPS_DDR3_RZQ` without exact location | identical two warnings | identical    |

**The reported Fmax values are not identical.** On the same device,
version, wrapper, constraints and seed, the hand-written twin fits ~2.25
MHz (~5%) slower on the core clock, and its setup-slack margin at the
requested 40 MHz shrinks from +2.466 ns to +1.263 ns. Both variants still
meet the requested 40 MHz with positive setup and hold slack (zero
violations in both timing reports), and both timing reports carry the same
overall "not fully constrained" finding (same unconstrained clock/port
counts), which predates this work.

Observed causes (from the fitter/STA evidence, not speculation-free):

* Both critical paths are the same architectural path — the fetched
  instruction register through decode/ALU/branch logic into the
  register-file write-data mux — so the twin's slowdown is *not* a
  different bottleneck.
* The twin's netlist is larger (≈ +12% core ALUTs): the literal
  translation expresses Spade's dense packed-struct decode as a case/if
  structure that synthesizes into wider, wordier ALUT groups, and the
  datapath (64-bit compare/shift/writeback muxes) decomposes differently.
  With one fewer logic level but ~1.1 ns more data delay, the extra delay
  is spread across wider LUT stages rather than more stages.
* The twin build routes/uses more LABs (980 vs 888 whole-design LABs),
  consistent with the larger core netlist and slightly different
  placement; a routing/placement contribution to the extra delay cannot
  be excluded (the STA reports give endpoints, levels and total data
  delay, but not a per-stage delay breakdown in the text report).

Unavoidable differences recorded for the comparison:

1. The twin build adds the logic-free `ingrid_spade_core` →
   `ingrid_sv_core` alias hierarchy level (see §1). It adds no logic and
   no registers; both critical paths start/end inside the core either way.
2. Generation IDs/sysid timestamps in the generated system differ between
   the two stage directories (build-time stamps only; the same churn
   appears between any two baseline builds).
3. Both builds ran sequentially, not concurrently, to avoid resource
   interference; Ninja's quartus pool serializes the project-level compile
   anyway.

## 5. Limitations and non-claims

* Fmax numbers are Quartus Timing Analyzer estimates for one seed and one
  compile; they are not hardware measurements. Equivalent behavior (and a
  similar critical-path structure) demonstrably does **not** imply
  identical fitted timing.
* Nothing was programmed, no board was touched, and no SD image was
  written for this experiment. The board results in `docs/14`/`docs/15`
  refer to the *Spade* baseline builds only.
* "Both close 40 MHz with zero violations" is a timing-report statement
  for these two compiles in a design that remains not fully constrained
  (same findings as the baseline); it is not a claim of timing closure or
  of hardware operation.
* The differential suite's boundaries are §2.2's "does not establish"
  list.

## 6. Reproduction summary

```bash
# simulation (both implementations + differential)
uv run ingrid graph soc
uv run ingrid test spade --sim verilator    # also: --sim questa (licensed)
uv run ingrid test spade --sim questa
uv run pytest

# post-fit timing comparison (no hardware programming)
source toolchain/env-quartus.sh
ninja -f build/build.ninja platform-generate platform-generate-sv
ninja -f build/build.ninja ghrd-bitstream            # build/ghrd
ninja -f build/build.ninja ghrd-bitstream-sv         # build/ghrd-sv
cd build/ghrd   && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
cd ../ghrd-sv   && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
```

Source revision of this work: branch `codex/spade-core-sv-translation`
from `master` `01bf2cd` ("Constrain bring-up status payload timing").
Simulation environment: Verilator 5.054, Questa 2025.2 (node-locked
license present), cocotb 2.0.1, Python 3.12 (`uv` venv).
