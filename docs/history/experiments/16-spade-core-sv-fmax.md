# ARCHIVED hand-written SystemVerilog twin of the Spade core: post-fit Fmax comparison

> **Archive status.** The SystemVerilog twin is archived under
> `rtl/archive/spade_sv/` and retained only for explicit, opt-in historical
> comparison. It is **not** the active core and is excluded from the default
> build, `ingrid test spade`, default lint, and default `soc`/GHRD paths. It
> is reachable only through the explicit `spade-archive-sv` test suite or the
> `*-archive-sv` Ninja comparison targets. The active mainline is the Spade
> workspace (`src/*.spade` -> generated `build/spade.sv`).

This document records a historical selectable-alternative implementation
experiment: the single-cycle sequential Spade RV64I core (`src/*.spade`,
generated `build/spade.sv`) was translated 1:1 into hand-written
SystemVerilog (`rtl/archive/spade_sv/`, top module `archive_spade_sv_core`),
verified for cycle-equivalent behavior at that revision, and both
implementations were then compiled through the full DE10-Nano GHRD Quartus
flow to compare post-fit Fmax for the 40 MHz core clock. The Spade
implementation remains the baseline; the archived twin is an opt-in
historical comparison artifact, not a replacement.

Nothing here claims timing closure or hardware validation: the numbers below
are single-seed Quartus Timing Analyzer reports for two fresh compilations.
No hardware was programmed and no SD card was written for this experiment.
The cycle-by-cycle equivalence claim applies only to the single-cycle Spade
core revision measured here; a later core with a different cycle model is
compared architecturally, not cycle by cycle.

## 1. The ARCHIVED SystemVerilog twin (rtl/archive/spade_sv/)

The translation is literal: it preserves the Spade implementation's
interfaces, widths, enum encodings, state encodings, reset behavior, decode
tables, ALU and register-file behavior, memory transactions, stalls, halt
behavior, and every documented limitation. It is not a redesign or a
performance pass; no defect was fixed and no feature was added.

| Spade source (src/)                  | ARCHIVED SystemVerilog (rtl/archive/spade_sv/) | Module in archived twin   |
|--------------------------------------|----------------------------------------------|---------------------------|
| `common.spade` (control enums)       | `ingrid_sv_pkg.sv` (localparams, same indices)| —                         |
| `decode.spade` (`decode`)            | `ingrid_sv_pkg.sv` (`sv_decode`)             | —                         |
| `alu.spade` (`ingrid_alu`)           | `ingrid_sv_alu.sv`                           | `ingrid_sv_alu`           |
| `regfile.spade` (`regfile<64>`)      | `ingrid_sv_regfile.sv`                       | `ingrid_sv_regfile`       |
| `memory_unit.spade` (`ingrid_spade_memory`) | `ingrid_sv_memory.sv`                | `ingrid_sv_memory`        |
| `main.spade` (`ingrid_spade_core`)   | `archive_spade_sv_core.sv`                          | `archive_spade_sv_core`   |
| flattened `*_dut` cocotb tops        | `ingrid_sv_dut_tops.sv`                      | `archive_spade_sv_{alu,regfile,decode,memory}_dut` |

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

One structural addition is unavoidable: the archived core top is named
`archive_spade_sv_core` (so it can coexist with the generated
`ingrid_spade_core` in one simulation), while the shared Platform Designer
wrapper (`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`)
instantiates the boundary name `ingrid_spade_core`. The archived twin build
therefore stages one extra file,
`rtl/archive/spade_sv/ingrid_sv_quartus_alias.sv`, which defines a
logic-free `ingrid_spade_core` module that instantiates
`archive_spade_sv_core`. This alias exists **only** in the explicit archived
GHRD comparison build (`build/archive_sv_core/spade.quartus.sv`); it is
never compiled together with the generated Spade HDL, and synthesis keeps it
as a hierarchy level with no logic between the two levels (visible in the
fitter hierarchy and in the critical-path endpoint names).

Source ordering is explicit: Bender targets `archive_spade_sv_core`,
`archive_spade_sv_{alu,regfile,decode,memory}_dut` and
`archive_spade_sv_diff` list the package first, then the modules in
dependency order (`Bender.yml`), and the Python/Ninja graph consumes those
flists exactly like the generated Spade ones only when the archive comparison
targets are requested.

## 2. Verification (simulation only)

All claims below are simulator results; none of them establish hardware
behavior or timing.

### 2.1 Reused Spade benches against the archived twin

The existing Spade cocotb benches run unchanged against the archived twin
tops (same port names/widths/encodings), through the explicit opt-in
`test-archive-spade-sv-*` Ninja aliases (`SimConfig.archive_sv_tests`) or
`uv run ingrid test spade-archive-sv --sim verilator|questa`. They are not
part of `uv run ingrid test spade`, which runs the active generated Spade
suites only:

| bench (same module as Spade suite) | DUT (archived twin)     | Verilator | Questa 2025.2 |
|------------------------------------|-------------------------|-----------|---------------|
| `test_spade_alu`                   | `archive_spade_sv_alu_dut`     | 1 pass    | 1 pass        |
| `test_spade_regfile`               | `archive_spade_sv_regfile_dut` | 1 pass    | 1 pass        |
| `test_spade_decode`                | `archive_spade_sv_decode_dut`  | 7 pass    | 7 pass        |
| `test_spade_memory`                | `archive_spade_sv_memory_dut`  | 3 pass    | 3 pass        |
| `test_ingrid_spade_core`           | `archive_spade_sv_core` | 31 pass   | 31 pass       |
| `test_spade_core_reference` (QEMU) | `archive_spade_sv_core` | 1 pass    | 1 pass        |

The active Spade baseline suites run through `uv run ingrid test spade`, not
through the archive alias; the archived twin has its own explicit alias and
never joins the default test path. Questa's license is available on this
host, so the Questa runs are real, not skipped. Verilator is 5.054;
Questa/ModelSim 2025.2 from the pinned Quartus 25.1std install
(`toolchain/env-quartus.sh`).

### 2.2 ARCHIVED differential suite (`sim/test/test_archive_spade_sv_differential.py`)

`sim/diff/archive_spade_sv_diff_top.sv` instantiates `ingrid_spade_core`
(generated Spade) and `archive_spade_sv_core` (archived twin) side by side,
driven with identical inputs; the suite is opt-in only (`test-archive-spade-sv-*`
or `uv run ingrid test spade-archive-sv`). This cycle-by-cycle comparison is
valid for the single-cycle Spade core revision recorded here; if the Spade
core gains or loses execute cycles it must be replaced by an architectural
comparison and the checked scope updated. The bench compares **every**
observable output port — Avalon
`address/read/write/writedata/byteenable`, `halt`, `halt_reason`,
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

* Explicit `verilator --lint-only -Wall` over the archived twin source set:
  no warnings (unused-bit warnings are waived in-file for the literal
  struct/function passthroughs). The archived target is **not** in the
  default `lint_filesets` / `lint` alias; lint is not functional
  verification.
* `uv run pytest`: 122 passed, 3 skipped. Two skips are the pre-existing
  host-environment SD-image tests (`tests/test_ninja.py`, "image not built
  on this host"); one is `tests/test_serial_patch.py` ("patch is not
  installed"). The new archive-path/opt-in assertions pass.
* `uv run ingrid test spade --sim verilator` / `--sim questa`: 47 passed
  (active generated Spade suites only; includes the 3 bring-up tests).
* `uv run ingrid test spade-archive-sv --sim verilator` / `--sim questa`:
  48 passed each (31 core + 1 QEMU reference + 1 ALU + 1 regfile + 7 decode
  + 3 memory + 4 differential). Both suites report 0 failures and 0 skips;
  Questa ran under the installed license rather than being skipped.
* `uv run ingrid test` smoke/xfail suites: pass (unchanged; the archive is
  excluded).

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
* **ARCHIVED SystemVerilog twin**:
  `ninja -f build/build.ninja ghrd-bitstream-archive-sv`
  → `build/ghrd-archive-sv/` (same staged sources; the Platform Designer
  component picks up the archived twin bundle
  `build/archive_sv_core/spade.quartus.sv`,
  SHA-256 `de85b50c…ed5501`, which the component hw.tcl resolves through
  its existing directory-search order — `build/spade.quartus.sv` is not
  used in this build).

Both variants compile the **same staged** `soc_system.qsys`, `.qsf`,
`.sdc`, `.qpf`, top-level `.v` and component metadata
(`ingrid_spade_core_hw.tcl`, `ingrid_spade_core_wrapper.sv`): verified
byte-identical between `build/ghrd` and `build/ghrd-archive-sv` (`cmp`).
(The historical experiment originally wrote the archive directory as
`build/ghrd-sv/`; after the archival reshape the flow uses
`build/ghrd-archive-sv/`. The numbers below are the preserved single-seed
results from that experiment.) The only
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

Report sources (same paths under `build/ghrd/` and
`build/ghrd-archive-sv/`):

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

| Metric (core clock, Slow 1100mV 100C)      | Spade baseline (`build/ghrd`) | ARCHIVED SV twin (`build/ghrd-archive-sv`) | Difference   |
|--------------------------------------------|-------------------------------|---------------------------|--------------|
| Reported Fmax                              | 44.38 MHz                     | 42.13 MHz                 | 2.25 MHz (5.1%) |
| Restricted Fmax                            | 44.38 MHz                     | 42.13 MHz                 | same gap     |
| Worst setup slack (this clock)             | +2.466 ns                     | +1.263 ns                 | −1.203 ns    |
| Worst hold slack (this clock)              | +0.451 ns                     | +0.349 ns                 | −0.102 ns    |
| Design-wide worst setup slack              | +1.574 ns (HPS DDR write clock) | +1.263 ns (core clock)  | the core clock becomes the critical clock in the twin build |
| Fmax, Slow 1100mV −40C model (core clock)  | 45.24 MHz                     | 42.67 MHz                 | 2.57 MHz     |
| Critical setup path                        | `instruction[13]` → Spade regfile `regs[*]` write-data bits: 19 logic levels, 22.007 ns data delay | `instruction[25]` → `ingrid_sv_regfile` `regs[*][*]` write data: 18 logic levels, 23.132 ns data delay | same structure, ~1.1 ns more data delay in the archived twin despite one fewer level |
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

1. The archived twin build adds the logic-free `ingrid_spade_core` →
   `archive_spade_sv_core` alias hierarchy level (see §1). It adds no logic and
   no registers; both critical paths start/end inside the core either way.
2. Generation IDs/sysid timestamps in the generated system differ between
   the two stage directories (build-time stamps only; the same churn
   appears between any two baseline builds).
3. Both builds ran sequentially, not concurrently, to avoid resource
   interference; Ninja's quartus pool serializes the project-level compile
   anyway.

## 5. Limitations and non-claims

* Fmax numbers are Quartus Timing Analyzer estimates for one seed and one
  compile of the single-cycle Spade core revision in §6; they are not
  hardware measurements and are historical evidence, not a claim about later
  Spade core revisions. Equivalent behavior (and a similar critical-path
  structure) demonstrably does **not** imply identical fitted timing.
* The archived twin is opt-in only and excluded from the default build,
  test, lint and `soc`/GHRD paths.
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
# simulation (active Spade suite; archive excluded)
uv run ingrid graph soc
uv run ingrid test spade --sim verilator             # active generated Spade only
uv run ingrid test spade --sim questa                # also: --sim questa (licensed)
uv run pytest

# explicit opt-in archived SV comparison only
uv run ingrid test spade-archive-sv --sim verilator
uv run ingrid test spade-archive-sv --sim questa
# equivalent Ninja alias: test-archive-spade-sv-verilator / -questa

# post-fit timing comparison (no hardware programming)
source toolchain/env-quartus.sh
ninja -f build/build.ninja platform-generate platform-generate-archive-sv
ninja -f build/build.ninja ghrd-bitstream                    # build/ghrd
ninja -f build/build.ninja ghrd-bitstream-archive-sv         # build/ghrd-archive-sv
cd build/ghrd             && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
cd ../ghrd-archive-sv     && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
```

Source revision of this work: branch `codex/spade-core-sv-translation`
from `master` `01bf2cd` ("Constrain bring-up status payload timing").
Simulation environment: Verilator 5.054, Questa 2025.2 (node-locked
license present), cocotb 2.0.1, Python 3.12 (`uv` venv).

## 7. Structural comparison: generated Spade HDL vs the ARCHIVED twin

This section compares *how the two HDL sources are written* (the behavioral
equivalence was already established in §2; nothing here is a substitute
for those simulator results). Reference sources: the generated output
`build/spade.sv` (and its Quartus name-flattened copy
`build/spade.quartus.sv`) versus `rtl/archive/spade_sv/`.

### 7.1 What the Spade compiler emits

`build/spade.sv` is compiler output, not hand-written HDL: a
straight-line encoding of the Spade syntax tree. Its characteristic
properties:

* **One module per entity *and* per function/lambda/stdlib helper** — 67
  modules in total (a handful of stdlib helpers, e.g. the CDC/edge
  detectors, are emitted but not instantiated). Every named Spade
  expression becomes its own wire, and every std-library operation
  (ready-handshake plumbing, array `enumerate`/`concat`/`split_at`, enum
  conversions, CDC helpers) instantiates its own module with real gates:
  10× `array::concat` + 10× `array::split_at`, 7× `conv::as_int`,
  3× `rv::with_readiness`, 2× `rv::map`, `rv::append_lower_priority`,
  `option::map`, …
* **Traceability**: each wire carries `(* src = "src/<file>:line,col" *)`;
  module names are escaped scoped identifiers
  (`\ingrid_spade::alu::ingrid_alu`), flattened to `spade_scoped_<hex>`
  names in the Quartus copy (285 occurrences).
* **Everything is `assign`s plus a few register blocks**: 2,672 `assign`
  statements, 13 `always @(posedge clk)` blocks and 57 `priority casez`
  selection blocks and 537 `localparam`s. Of the 13 register blocks, 9
  are in the live hierarchy (memory adapter: state, pending,
  saved_fetch, saved_data; core: state, pc, instruction, latched_reason;
  regfile: the packed vector) and 4 belong to uninstantiated stdlib
  helper modules the compiler still emits (`std::cdc::sync2[_bool]`,
  `std::io::rising_edge`, `std::io::falling_edge`). Match/enum selection
  is compiled to one-hot comparator vectors feeding `priority casez`
  with an explicit X-default arm (≈47 explicit X don't-care defaults,
  e.g. `{1'd0, 33'bX}` for invalid `Option` payloads).
* The file ends with an active `default_nettype none` (reset by the
  component wrapper, docs/14) and carries `COCOTB_CODE` VCD macros that
  are only defined under `COCOTB_SIM`.
* Per-unit sizes: core module 1,846 lines, decode function 3,241 lines,
  memory adapter 1,073 lines, regfile 1,038 lines, ALU 317 lines —
  10,691 lines total including the five flattened cocotb tops.

### 7.2 How the archived twin is written

`rtl/archive/spade_sv/` is author-level SystemVerilog: a package plus five
modules (1,237 lines for the implementation proper; the flattened unit
tops and the Quartus alias live in separate files). It is archived and
opt-in only; the §4 numbers remain historical evidence from the single-cycle
baseline. The same behaviors
are expressed with language constructs instead of generated scaffolding:

| Aspect | Generated Spade HDL | ARCHIVED twin (`ingrid_sv_*`) |
|---|---|---|
| Module count | 67 (entities + functions + stdlib helpers) | 9 modules + 1 package |
| Decoder | separate module `impl#51::decode`, 3,241 lines, per-match-arm comparator/mux module trees, immediates assembled through `array::concat` and `conv::sext` modules | `sv_decode` function in the package (~200 lines): one `case`/`if` structure over `opcode`/`funct3`/`funct6`/`funct7` with localparam enum values, native part-selects and replication sign-extends |
| ALU | literal intermediates — e.g. `SRA` materializes the 128-bit sign-extended operand (`logic[127:0] wide_s`); comparisons via generated comparator expression trees with `0/1` localparam muxes | native operators (`$signed(a) >>> shamt`, `$signed(a) < $signed(b)`); explicit 32-bit word paths for the `*W` ops |
| Register file | one packed `reg[63:0]`-vector (2048-bit) whose next value is computed by a balanced `enumerate`/`concat`/`split_at` module tree (the write is a 32-way mux over the whole vector); reads are part-selects — the reason the Spade critical-path endpoint is `regs[1434]` | `logic [63:0] regs [0:31]` unpacked array, single indexed synchronous write, asynchronous reads — endpoint `regs[*][*]` |
| Memory adapter | `Option<BusRequest>` packed into a 102-bit vector with X-invalid payloads; the Rv handshake (data wins, fetch must hold) realized through `rv::map`/`append_lower_priority`/`with_readiness` module instances | five separate pending registers (`valid/is_fetch/address/write_data/op`); the same ready semantics as two `assign`s (`data_ready = idle && !rst`, `fetch_ready = idle && !rst && !data_valid`); same state encoding, completion/`read_arrived`/fault equations, byte-enable and write-data shifts |
| Core FSM | state match compiled to comparator + `priority casez` one-hot chains; `next_pc`/writeback/`next_halt_reason` as nested ternary trees across named wires | `case` on the 3-bit state register and `always_comb` if/else chains in the same priority order |
| Handshake boundary | consumer-ready flows through Spade `port()` pairs (wire loops between parent/child Rv fields) | ready as ordinary output ports, response-ready as ordinary inputs |
| Naming/attributes | escaped scoped identifiers, `spade_scoped_<hex>` after flattening, per-wire `src` attributes, `default_nettype none`, `COCOTB_CODE` macros | plain identifiers, package localparams, no directives, Verilator lint pragmas only |

### 7.3 Semantics that differ on paper but not observably

* **X handling.** The generated code puts X into invalid `Option` payload
  bits and X-default arms of `priority casez`; the twin drives zeros for
  the `None` arms and has no X-defaults. All *defined* results are
  identical (each side only consumes a payload when its validity bit is
  proven). The one place this is visible in a 4-state simulator is the
  pre-first-clock-edge power-up state (the Questa differential run starts
  comparing after the first reset edge for that reason, §2.2).
* **Elaboration shape.** Spade's per-expression module hierarchy
  (`map_1`, `append_lower_priority_0`, …) exists only pre-synthesis;
  Quartus flattens both sources to the same register + combinational
  cloud shape. The measured post-fit differences (§4: same critical-path
  structure, twin ≈ +12% core ALUTs, 42.13 vs 44.38 MHz) come from how
  the 64-bit datapath and the decode tables decompose into ALUT groups —
  neither source is "the smaller encoding" across the board: the twin
  drops the packed-vector mux trees and 128-bit intermediates, but its
  explicit `case`/`if` decoders and per-bit 64-bit muxes synthesize into
  wide ALUT groups as well.

### 7.4 How the correspondence is pinned

Nothing above rests on inspection alone: each row of the §7.2 table is
exercised by the shared unit benches (§2.1), the whole-boundary
cycle-by-cycle archived differential suite (§2.2) and the QEMU reference
run; the
decode field layout ([114:0], same field boundaries) is additionally
pinned by `test_spade_decode`, which drives every field and fails loudly
on packing changes. The generated file remains the behavioral
specification; the twin is checked against it, never the other way
around.
