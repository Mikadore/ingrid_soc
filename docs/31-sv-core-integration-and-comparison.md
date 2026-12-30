# SV-core integration and Spade/SystemVerilog comparison

This document records how the opt-in from-scratch SystemVerilog reimplementation
of the Ingrid core (`ingrid_svc_core`, `rtl/sv_core/`) is integrated into the
build system, run in system-level and differential simulation, and compiled in
the DE10-Nano GHRD for comparison with the Spade-generated core. §1 is the
integration outline and build mechanism; §§2–6 record the measured final-tree
provenance, post-fit comparison, differential CPI results, validation, line
counts/build times, and caveats. All numbers below come from actual tool runs
recorded in this worktree; no board was programmed and no SD card was written.

## 1. Integration outline

### 1.1 How the current Spade core reaches Quartus

The default GHRD path is:

1. **Swim compiles the root project.** The repository root is the Swim project
   (`swim.toml`/`swim.lock`); the `SPADE_BUILD` Ninja edge runs `swim build`,
   producing `build/spade.sv` containing all generated entities, including the
   `ingrid_spade_core` shell and the `ingrid_uart`/`ingrid_clint` peripherals.
   `SPADE_COMMIT` copies that file into the content-committed snapshot
   `build/spade.sv.committed`, so downstream GHRD edges do not re-run when Swim
   merely re-stamps its output.
2. **Quartus-style flattening.** `pybuild.spade_verilog` (`SPADE_QUARTUS`)
   maps Spade's escaped `::` scoped identifiers to flat names and writes
   `build/spade.quartus.sv` (content-stable, `restat`).
3. **Platform Designer component lookup.** The `ingrid_spade_core` component
   metadata (`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_hw.tcl`)
   resolves its HDL files from the staged component directory (or fallback
   paths) and adds `spade.quartus.sv` + `ingrid_spade_core_wrapper.sv` to the
   `QUARTUS_SYNTH` and `SIM_VERILOG` filesets. The wrapper is the top-level
   `ingrid_spade_core_wrapper`: it holds the core in reset until `core_release`,
   synchronises it, reduces the external IRQ vector, and exposes the status and
   debug conduits. It ends with `` `default_nettype wire `` to undo the directive
   leaked by the generated file.
4. **QSys generation and staging.** `emit_ghrd_variant` stages the declared
   `platform/ghrd/` sources (`qsys`, `.qsf`, `.sdc`, component metadata,
   wrapper, map packages, etc.) into `build/ghrd/`, then runs `qsys-generate`
   (`QSYS_BASELINE`) to generate the system synthesis files, places the linked
   bootloader HEX into the RAM init file, and writes `soc_system.qsys` /
   `soc_system.sopcinfo` / `output_files` under the build directory.
5. **Quartus compile.** `QUARTUS_COMPILE` runs `quartus_sh --flow compile` in
   `build/ghrd/` (40 MHz `core_pll.outclk0` constraint from the staged SDC),
   producing the `.sof` (and optionally `QUARTUS_RBF` converts it for runtime
   loading). The opt-in variant is invoked via the Ninja aliases
   `platform-generate` / `ghrd-bitstream` (and `ghrd-rbf`), never via the
   default `soc` alias.

The SV-core reimplementation keeps the exact same public boundary: the alias
module `ingrid_spade_core` has the port list of the generated module and
instantiates `ingrid_svc_core`. The wrapper, constraints, and QSys system stay
unchanged; only the HDL fileset that supplies the core boundary module differs.

### 1.2 The archived variant and why it breaks with UART/CLINT

The pre-existing archived variant (`platform_archive_sv`) is the historical
selectable alternative from docs/16. `emit_ghrd_variant(..., "-archive-sv",
baseline=False)` stages a separate GHRD copy into `build/ghrd-archive-sv/` and,
for the component core HDL, substitutes the concatenation of the archived
hand-written twin sources (`rtl/archive/spade_sv/*.sv`) plus
`rtl/archive/spade_sv/ingrid_sv_quartus_alias.sv`, produced by
`ARCHIVE_SV_CORE_BUNDLE` at `build/archive_sv_core/spade.quartus.sv`.

That substitution predates the UART/CLINT work: it replaces the *whole*
generated Spade HDL file, and the archived concatenation contains only the
archived core modules. The checked-in GHRD system (`platform/ghrd/soc_system.qsys`)
now instantiates `ingrid_uart` and `ingrid_clint` components whose wrappers
(`ingrid_uart_wrapper`, `ingrid_clint_wrapper`) reference the generated
`ingrid_uart` and `ingrid_clint` SystemVerilog modules that live only in the
generated Spade file (docs/14, docs/23, docs/29). The archived bundle leaves
those modules out.

Confirmed by actual tool runs, not only inspection:

- `ninja -f build/build.ninja platform-generate-archive-sv` succeeded
  (`qsys-generate succeeded`, 174 files in `build/ghrd-archive-sv/`), because
  Platform Designer does not elaborate the missing submodules itself.
- A cheap `quartus_map --analysis_and_elaboration DE10_NANO_SoC_GHRD.qpf` in
  `build/ghrd-archive-sv/` then failed with **2 errors / 42 warnings**: two
  `Error (12006)` undefined-entity errors, `u_ingrid_uart` -> `ingrid_uart`
  (`ingrid_uart_wrapper.sv` line 46) and `u_ingrid_clint` -> `ingrid_clint`
  (`ingrid_clint_wrapper.sv` line 42). The staged archive `spade.sv` defines
  only `ingrid_sv_alu`, `ingrid_sv_regfile`, `ingrid_sv_memory`,
  `archive_spade_sv_core` and the `ingrid_spade_core` alias; the generated
  baseline's `ingrid_uart` and `ingrid_clint` entities are absent.
- Consequently the archived variant cannot elaborate/build the current GHRD
  as configured. This is a historical break caused by the UART/CLINT extension
  of the GHRD; the archive itself is off-limits to fix and remains the
  historical comparison only.

### 1.3 The SV-core bundle design and variant generalization

The SV-core variant does not replace the whole generated file because the same
file supplies the UART and CLINT modules. Instead, a deterministic bundle
step (`pybuild.sv_core_bundle`, invoked by a Ninja edge) takes the generated
Spade HDL and:

1. finds the single `module ingrid_spade_core` definition and renames it
   (failing loudly if zero or more than one definition is found);
2. leaves all peripheral modules (`ingrid_uart`, `ingrid_clint`, etc.) intact;
3. appends the from-scratch SV core files in Bender order (package first) and
   the alias module `ingrid_svc_spade_alias.sv`, which defines the boundary
   module `ingrid_spade_core` instantiating `ingrid_svc_core`.

Two deterministic outputs are produced:

- `build/sv_core/spade.quartus.sv` from `build/spade.quartus.sv` (flattened
   identifiers, consumed by Platform Designer in the SV-core GHRD variant's
   staged `ip/ingrid_spade_core/spade.quartus.sv`);
- `build/sv_core/spade.sim.sv` from `build/spade.sv` (simulation filesets for
   the SV-core system-level benches).

The existing hard-wired archive variant machinery is generalized into a tuple
of alternative core variants (suffix, description, bundle producer), preserving
the archive variant's target names (`platform-generate-archive-sv`,
`ghrd-bitstream-archive-sv`, `ghrd-rbf-archive-sv`) and behavior while adding
the `-sv-core` variant (`build/ghrd-sv-core`, targets `platform-generate-sv-core`,
`ghrd-bitstream-sv-core`, `ghrd-rbf-sv-core`). Only the staged
`ip/ingrid_spade_core/spade.quartus.sv` differs from baseline; every other staged
file is byte-identical.

The SV-core variant is opt-in everywhere: it does not appear in `ingrid test
smoke|spade|all`, the default lint, `soc`, or `ghrd-bitstream` baseline. Its
own simulation suites are `test-sv-core-{verilator,questa}` (`ingrid test sv-core`),
and its differential bench (`sim/diff/sv_core_diff_top.sv`,
`sim/test/test_sv_core_differential.py`) runs the generated Spade core and
`ingrid_svc_core` side by side, each with its own memory model/timing, and
compares architectural outcomes (ordered Avalon command sequence, registers via
debug ports, final memory, mailbox completion) while recording cycles-to-mailbox
for the CPI comparison.

An early canary confirmed the bundle choice: after
`platform-generate-sv-core`, the staged
`build/ghrd-sv-core/ip/ingrid_spade_core/spade.quartus.sv` is byte-identical
to `build/sv_core/spade.quartus.sv` and contains exactly one
`ingrid_spade_core` definition (the appended alias), one renamed
`ingrid_spade_core_generated` definition, and both `ingrid_uart` and
`ingrid_clint` modules. `quartus_map --analysis_and_elaboration` on that SV-core
variant succeeded with 0 errors (elaborating `ingrid_svc_core` through the
alias hierarchy and the UART/CLINT entities), while the archived variant
failed as described in §1.2.

## 2. Provenance, consumption, and comparison method

### 2.1 Revisions and build configuration

Both fresh full GHRD compilations ran sequentially from clean `build/ghrd` and
`build/ghrd-sv-core` directories in this integration worktree on branch
`codex/sv-core-integration` at `7092ae4` (rebased onto A's final tip `7adbee2`
with RTL tip `d6daa4d`, "fix: use bit-vector enum ports for Quartus parser
compatibility"). The default Spade GHRD is built in `build/ghrd`; the opt-in
SV-core variant (`-sv-core` suffix) is built in `build/ghrd-sv-core` through
`ghrd-bitstream-sv-core`. Both used the existing Python/Ninja flow without
changing the baseline `platform/ghrd/` sources, constraints, wrapper, or QSys
system.

| Setting | Baseline Spade GHRD (`build/ghrd`) | SV-core variant (`build/ghrd-sv-core`) |
|---|---|---|
| Quartus | Prime 25.1std.0 Build 1129 10/21/2025 SC Lite Edition | identical |
| Device / package / top | Cyclone V 5CSEBA6U23I7 / `DE10_NANO_SoC_GHRD` | identical |
| Timing models / fitter seed | Final / 1 | identical |
| Core clock constraint | `u0|core_pll|altera_pll_i|general[0].gpll~PLL_OUTPUT_COUNTER|divclk`, 25.000 ns (40.0 MHz) | identical |
| Component HDL delivered to Platform Designer | `build/spade.quartus.sv` | bundled `build/sv_core/spade.quartus.sv` |
| Staged copy consumed by QSys/Quartus (`build/<dir>/soc_system/synthesis/submodules/spade.sv`) | `09fa2d546c0d2b371724700590bd81337e861e6152095052286b4b1423413ed4` | `89864fc05ce974e5d3c0af3a95f3ceb39b7cf0d66a61fc6f9380e06cfb2ee692` |
| Staged copy == component source/bundle | yes (`cmp` equal) | yes (`cmp` equal) |
| Staged module definition markers | generated `ingrid_spade_core` ×1, `ingrid_uart` ×1, `ingrid_clint` ×1 | alias `ingrid_spade_core` ×1, renamed `ingrid_spade_core_generated` ×1, `ingrid_svc_core` ×1, `ingrid_uart` ×1, `ingrid_clint` ×1 |
| SOF | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof`, `0f8ab39e964b2f2926a8699192d7cb4961c3e76069c44a07fc31685573d956c1` | `build/ghrd-sv-core/output_files/DE10_NANO_SoC_GHRD.sof`, `f433477e6efa0e2f97c91b1f0c617bf1e9007ce8801e61e977987422b78d3647` |

Consumption evidence: the staged copy consumed by Platform Designer and copied
into the Quartus source list is byte-identical to the component HDL in both
builds (`cmp` equal, same SHA-256 above). In the SV-core variant the staged
`spade.sv` is byte-identical to `build/sv_core/spade.quartus.sv` and
`build/ghrd-sv-core/ip/ingrid_spade_core/spade.quartus.sv`
(`89864fc05ce974e5d3c0af3a95f3ceb39b7cf0d66a61fc6f9380e06cfb2ee692`) and
contains exactly the expected renamed generated core, kept UART/CLINT modules,
and appended SV-core alias/sources. All 16 staged non-core platform files
(`soc_system.qsys`, `.qpf`, `.qsf`, `.v`, `.sdc`, `ingrid_spade_core_hw.tcl`,
`ingrid_spade_core_wrapper.sv`, `ingrid_bringup`, `ingrid_mailbox`,
`ingrid_uart`, `ingrid_clint`, and bootloader `.hex`) were checked byte-for-byte
between `build/ghrd` and `build/ghrd-sv-core` with zero differences; the only
component HDL substitution is `ip/ingrid_spade_core/spade.quartus.sv`.

Build and extraction commands (no hardware programming or SD write side
effects):

```bash
source toolchain/env-quartus.sh
uv run ingrid graph soc
ninja -f build/build.ninja ghrd-bitstream          # baseline -> build/ghrd
ninja -f build/build.ninja ghrd-bitstream-sv-core  # opt-in -> build/ghrd-sv-core
cd build/ghrd && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
cd ../ghrd-sv-core && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
uv run python experiments/fmax_report.py build/ghrd build/ghrd-sv-core
```

`experiments/core_paths.tcl` is read-only Timing Analyzer extraction; it writes
the `core_setup_paths.rpt`, `core_hold_paths.rpt`, `core_clocks.rpt` and
`core_exceptions.rpt` evidence next to each build. `experiments/fmax_report.py`
is a reporting helper whose generic argument labels call the first positional
build "SPADE-BASELINE" and the second "ARCHIVED-SV-TWIN"; here the second is the
full SV-core GHRD build, not the archived twin. Preserved evidence lives under
`build/ghrd/`, `build/ghrd-sv-core/`, `build/sv-core/` and the logs named in §5.

## 3. Post-fit timing and resource comparison

Slow 1100mV 100C model unless stated; core clock `divclk` (25.000 ns requested
period, 40 MHz). Slack is at the requested 40 MHz constraint; `−40C` rows use
the Slow 1100mV −40C model (Fast 1100mV 100C / −40C hold slacks are also
reported below).

| Metric | Baseline `build/ghrd` | SV-core `build/ghrd-sv-core` | Difference (SV vs baseline) |
|---|---|---|---|
| Reported / restricted Fmax (Slow 100C) | 53.25 MHz / 53.25 MHz | 50.60 MHz / 50.60 MHz | −2.65 MHz (−5.0%) |
| Reported / restricted Fmax (Slow −40C) | 54.51 MHz / 54.51 MHz | 51.30 MHz / 51.30 MHz | −3.21 MHz (−5.9%) |
| Worst setup slack (core clock, Slow 100C) | +6.220 ns | +5.239 ns | −0.981 ns |
| Worst setup slack (core clock, Slow −40C) | +6.656 ns | +5.507 ns | −1.149 ns |
| Worst hold slack (core clock, Slow 100C) | +0.383 ns | +0.354 ns | −0.029 ns |
| Worst hold slack (core clock, Slow −40C) | +0.359 ns | +0.335 ns | −0.024 ns |
| Worst hold slack (core clock, Fast 100C / −40C) | +0.179 ns / +0.166 ns | +0.179 ns / +0.160 ns | 0.000 ns / −0.006 ns |
| Design-wide worst setup slack (Slow 100C) | +1.574 ns (HPS DDR write clock) | +1.574 ns (HPS DDR write clock) | 0.000 ns |
| Design-wide worst hold slack (Slow 100C) | +0.164 ns (HPS DDR write clock) | +0.164 ns (HPS DDR write clock) | 0.000 ns |
| Critical setup path (Slow 100C) | `instruction[6]` → `decode_0` → `regfile_0` → `ingrid_machine_csr_0\|mtvec_r[54]`: 10 levels, 18.149 ns data delay | `uop_q.alu_b[0]` → `u_alu` barrel shifter/result mux → `u_core` range/trap cone → `u_csr\|mtval_q[49]` (`sclr`): 13 levels, 19.116 ns data delay | +3 levels, +0.967 ns longer data delay |
| Core wrapper ALMs | 4,083.9 | 2,914.1 | −1,169.8 (−28.6%) |
| Core wrapper ALMs used for memory | 0.0 | 80.0 | +80.0 |
| Core wrapper combinational ALUTs | 5,720 | 4,295 | −1,425 (−24.9%) |
| Core wrapper dedicated logic registers / I/O registers | 3,628 / 0 | 1,539 / 0 | −2,089 (−57.6%) |
| Core wrapper M10K / DSP blocks | 0 / 9 | 0 / 9 | identical |
| Whole-design ALMs needed | 7,985 / 41,910 (19%) | 6,784 / 41,910 (16%) | −1,201 (−15.0%) |
| Whole-design combinational ALUTs (logic) | 11,288 | 9,887 | −1,401 (−12.4%) |
| Whole-design memory ALUTs | 0 | 128 | +128 |
| Whole-design dedicated logic registers / I/O registers / total | 9,979 / 226 / 10,205 | 7,870 / 226 / 8,096 | −2,109 (−20.7%) |
| Whole-design M10K RAM blocks / DSP blocks / block memory bits | 134 / 9 / 1,051,392 | 134 / 9 / 1,051,392 | identical |
| Whole-design MLAB memory bits | 0 | 4,096 | +4,096 |
| Unconstrained clocks / input ports / output ports | 3 / 34 / 39 | 3 / 34 / 39 | identical |

**The SV-core reimplementation uses substantially fewer ALMs and registers while
meeting the 40 MHz core clock with +5.239 ns setup slack, trading 2.65 MHz of
headroom against the baseline on this single-seed fit.** On the same Quartus
version, device, wrapper, constraints, and seed (1) at `7092ae4`, both cores
clear the 40.0 MHz (25.000 ns) request with >5 ns margin: reported core-clock
Fmax is 53.25 MHz (baseline) vs 50.60 MHz (SV-core) at Slow 100C (−2.65 MHz,
setup slack +6.220 vs +5.239 ns), and 54.51 MHz vs 51.30 MHz at Slow −40C
(−3.21 MHz, setup slack +6.656 vs +5.507 ns). Hold slack remains positive in
both builds across all corners (+0.383 vs +0.354 ns Slow 100C; +0.179 vs
+0.179 ns Fast 100C; +0.166 vs +0.160 ns Fast −40C). The core clock is not the
design-wide critical clock: the HPS DDR write clock remains worst at +1.574 ns
setup and +0.164 ns hold in both builds. Both timing reports keep the
pre-existing incomplete-constraint finding (3 unconstrained clocks, 34 input
ports, 39 output ports), so these are single-seed positive-slack statements at
40 MHz, not timing-closure or hardware claims.

The resource shift is dominated by the SV-core register file and microarchitecture:

* Wrapper ALMs fall from 4,083.9 to 2,914.1 (−1,169.8 ALMs, −28.6%), wrapper
  combinational ALUTs from 5,720 to 4,295 (−1,425, −24.9%), and wrapper
  dedicated registers from 3,628 to 1,539 (−2,089, −57.6%).
* The SV-core `ingrid_svc_regfile` uses its default MLAB style
  (`REGFILE_STYLE = "mlab"`): three replicated 32×64-bit synchronous-write /
  asynchronous-read arrays (`mem_rs1`, `mem_rs2`, `mem_dbg`) plus a 31-bit
  written-since-reset valid mask. Because `soc_system.qsys` leaves the wrapper
  `dbg_addr`/`dbg_value` conduit unconnected in the GHRD, Quartus sweeps
  `mem_dbg` and infers two 2,048-bit MLAB blocks (`mem_rs1_rtl_0` and
  `mem_rs2_rtl_0`, 40.0 memory ALMs each), explaining the wrapper's `80.0` ALMs
  used for memory, `128` memory ALUTs, and `4,096` MLAB memory bits versus
  baseline `0.0`/`0`/`0` (the baseline generated Spade core implements its
  register file in flip-flops; standalone `ingrid_svc_core` synthesis with top
  debug ports keeps all three replicas at 6,144 MLAB bits per docs/30 §4.6).
  MLAB bits and memory ALMs are separate from the unchanged 1,051,392 M10K
  block memory bits (134 M10K blocks).
* Whole-design ALMs drop from 7,985 (19%) to 6,784 (16%) (−1,201 ALMs,
  −15.0%), combinational ALUTs (logic) from 11,288 to 9,887 (−1,401, −12.4%),
  and total registers from 10,205 to 8,096 (−2,109, −20.7%; dedicated logic
  registers 9,979 → 7,870, I/O registers unchanged at 226). DSP blocks remain
  9 and whole-design M10K block memory bits remain 1,051,392.

**Critical path change and source mapping.**

* **Baseline (`build/ghrd`, Slow 100C, +6.220 ns slack, 10 levels, 18.149 ns
  data delay, −0.521 ns clock skew):** launches from `instruction[6]`
  (`src/main.spade`), traverses combinational decode (`decode_0`, 5 levels)
  and the flip-flop register-file read mux (`regfile_0`, 3 levels), and feeds
  the CSR source/write mux (`ingrid_machine_csr_0`, 2 levels) into
  `mtvec_r[54]` (`src/csr.spade`).
* **SV-core (`build/ghrd-sv-core`, Slow 100C, +5.239 ns slack, 13 levels,
  19.116 ns data delay, −0.535 ns clock skew):** launches from
  `uop_q.alu_b[0]` (the Execute-stage operand-B selector registered in
  `ST_DECODE` in `rtl/sv_core/ingrid_svc_core.sv`), traverses the combinational
  ALU barrel shifter and result muxes (`u_alu` in `rtl/sv_core/ingrid_svc_alu.sv`,
  7 levels), flows through the upper-32-bit physical-range check and trap
  selector (`Equal45` → `trap_taken_v` in `rtl/sv_core/ingrid_svc_core.sv`,
  5 levels), and lands on `u_csr|mtval_q[49]` synchronous clear
  (`rtl/sv_core/ingrid_svc_csr.sv`, 1 level). Because `ST_EXECUTE` feeds the
  full `alu_result_v` mux into `target_v` (JALR) and `mem_addr_full_v`
  (load/store range check) in the same cycle, the barrel shifter lies in the
  static cone of `trap_taken_v` → `mtval_q`, even though JALR and load/store
  addressing only require the adder. Registering `alu_result` or splitting out
  a dedicated adder output for address/JALR checks is a straightforward
  follow-up if higher Fmax than ~50 MHz is ever required.

The comparison is one fit per source tree at fitter seed 1, not a multi-seed
study or timing-closure claim; the SV-core result uses the default MLAB
register-file style (standalone flop-style core synthesis numbers in docs/30
§4.6 are separate Analysis & Synthesis evidence and not a full GHRD compile).

## 4. Differential CPI comparison

### 4.1 Bench, metric, and corpus

`sim/diff/sv_core_diff_top.sv` instantiates the generated Spade core (module
`ingrid_spade_core` from `build/spade.sv`) and `ingrid_svc_core` side by side,
each driven by its own sparse memory and Avalon-MM timing model with identical
`StallPattern` parameters but independent cycle/pending state. The Cocotb bench
`sim/test/test_sv_core_differential.py` compares the ordered accepted Avalon
command sequence (read/write, address, byte-enable, write data), final
architectural registers x0..x31 (through the debug port), final memory bytes,
mailbox completion, and inactive legacy halt outputs. All 5 differential test
functions passed in both Verilator and Questa; the log records 73 `SV_CORE_DIFF_METRIC`
JSON entries. CPI here means **cycles-to-mailbox divided by accepted
instruction-fetch count** (not a pipeline CPI claim).

The corpus is 73 metric pairs in 14 groups: two directed base fetch-stall
cases, one RV64M multiply/divide stall, one CSR stall, one MRET stall, seven
branch/jump target fault cases, two sequential-PC/overflow faults, one MRET
target fault, six illegal-encoding/CSR cases, three ECALL/EBREAK traps, ten
load/store misaligned/access-fault cases, eighteen held interrupt priority/wake
cases plus three held interrupt body cases, ten seeded random programs, and
eight QEMU-reference RV64 programs (QEMU `qemu-riscv64` 11.1.3 external
functional reference). The differential bench ran under Verilator 5.054 and
Questa Altera Starter FPGA Edition-64 2025.2 with cocotb 2.0.1.

### 4.2 Results

Table columns use group means where multiple metrics are grouped; cycles are
the sum of both cores' cycle counts for that group. Total cycle ratio is
`SV cycles / Spade cycles`; the mean per-metric ratio is the mean of the
individual ratios across all 73 entries. Full individual JSON lines are in
`build/sv-core-verilator-d6.log`.

| Corpus group | Metrics | Spade CPI | SV CPI | CPI Δ | Spade / SV cycles | Total cycle ratio |
|---|---:|---:|---:|---:|---:|---:|
| Directed base fetch stalls | 2 | 7.391 | 8.006 | +8.3% | 1,153 / 1,249 | 1.083 |
| RV64M multiply/divide stall | 1 | 31.080 | 24.920 | −19.8% | 777 / 623 | 0.802 |
| CSR op stall | 1 | 4.639 | 5.972 | +28.7% | 167 / 215 | 1.287 |
| MRET stall | 1 | 6.778 | 7.667 | +13.1% | 183 / 207 | 1.131 |
| Branch/jump target faults | 7 | 7.240 | 8.294 | +14.6% | 1,064 / 1,218 | 1.145 |
| Sequential PC/overflow faults | 2 | 7.217 | 8.174 | +13.3% | 332 / 376 | 1.133 |
| MRET target faults | 1 | 7.200 | 8.080 | +12.2% | 180 / 202 | 1.122 |
| Illegal encoding/CSR | 6 | 7.250 | 8.350 | +15.2% | 870 / 1,002 | 1.152 |
| ECALL/EBREAK traps | 3 | 7.250 | 8.350 | +15.2% | 435 / 501 | 1.152 |
| Load/store misaligned/access faults | 10 | 7.232 | 8.252 | +14.1% | 1,562 / 1,782 | 1.141 |
| Held interrupt priority/wake scenarios | 18 | 7.519 | 8.531 | +13.5% | 2,351 / 2,684 | 1.142 |
| Held interrupt body scenarios | 3 | 7.900 | 9.030 | +14.3% | 553 / 632 | 1.143 |
| Seeded random programs | 10 | 8.744 | 9.148 | +4.6% | 1,455 / 1,524 | 1.047 |
| QEMU-reference RV64 programs | 8 | 6.946 | 7.251 | +4.4% | 7,417 / 7,738 | 1.043 |
| **All** | **73** | **7.797343** | **8.559711** | **+9.77%** | **18,499 / 19,953** | **1.078599** (mean per-metric ratio **1.112526**) |

Representative individual cases (CPI and cycles/fetches from the same JSON lines):

| Individual metric | Spade CPI | SV CPI | CPI Δ | Spade cycles / fetches | SV cycles / fetches | Cycle ratio |
|---|---:|---:|---:|---:|---:|---:|
| `base-nostall-lat0` | 6.064 | 6.423 | +5.9% | 473 / 78 | 501 / 78 | 1.059 |
| `base-stalled-lat2` | 8.718 | 9.590 | +10.0% | 680 / 78 | 748 / 78 | 1.100 |
| `m-stalled-lat3` (RV64M divide stress) | 31.080 | 24.920 | −19.8% | 777 / 25 | 623 / 25 | 0.802 |
| `csr-stalled-lat0` | 4.639 | 5.972 | +28.7% | 167 / 36 | 215 / 36 | 1.287 |
| `mret-stalled-lat1` | 6.778 | 7.667 | +13.1% | 183 / 27 | 207 / 27 | 1.131 |

Reading the CPI numbers:

* Across all 73 metric pairs the mean CPI is 7.797343 for the generated Spade
  core and 8.559711 for `ingrid_svc_core` (+9.77%); summed cycles are 18,499
  vs 19,953 (1.078599 ratio), while the mean per-metric cycle ratio is 1.112526
  because the long QEMU-reference programs carry lower per-program differences.
* The SV-core is faster on the single heavily stalled RV64M divide case
  (`m-stalled-lat3`: CPI 24.920 vs 31.080, −19.8%; 623 vs 777 cycles, 0.802
  ratio). Every other grouped corpus has SV CPI higher: scalar/fault/trap
  groups +13–15%, held-interrupt groups +13–14%, directed base +8.3%, CSR
  +28.7%, and random/QEMU +4–5%. The CPI gap reflects explicit FSM/memory
  handshake scheduling differences between the reimplementations under their
  independent Avalon timing, not architectural behavior differences (which all
  matched).
* All 73 cases matched the architectural checks: ordered accepted command
  sequence, final debug-visible registers, final memory contents, mailbox
  completion and legacy halt inactive. Functional agreement on this finite
  corpus is not formal equivalence or exhaustive RV64IM+Zicsr proof; cycle
  counts legitimately differ and are not cycle-by-cycle equality claims.

## 5. Validation, line counts, build times, and caveats

### 5.1 RTL and bench sizes (final tree)

| Area | Files | Lines |
|---|---:|---:|
| Core RTL `rtl/sv_core/*.sv` | 9 | 2,318 |
| Thin unit DUT simulation tops `sim/sv_core/*.sv` | 7 | 324 |
| Unit/black-box Cocotb test modules `sim/test/sv_core/*.py` (includes `__init__.py`) | 8 | 2,534 |
| Differential top `sim/diff/sv_core_diff_top.sv` | 1 | 106 |
| Differential bench `sim/test/test_sv_core_differential.py` | 1 | 1,401 |
| System SV simulation copies `sim/bringup/sv_core_*.sv` | 2 | 290 |
| Bundle producer `pybuild/sv_core_bundle.py` | 1 | 157 |

Core RTL by file: `rtl/sv_core/ingrid_svc_pkg.sv` 301, `ingrid_svc_decode.sv`
369, `ingrid_svc_regfile.sv` 86, `ingrid_svc_alu.sv` 192, `ingrid_svc_mul.sv`
138, `ingrid_svc_div.sv` 208, `ingrid_svc_csr.sv` 219, `ingrid_svc_core.sv`
756, `ingrid_svc_spade_alias.sv` 49; total 2,318 lines. These counts include
comments and lint declarations, not only synthesizable logic.

### 5.2 Build, extraction, and simulation times

| Flow / stage | Baseline `build/ghrd` | SV-core `build/ghrd-sv-core` |
|---|---|---|
| QSys generation (`platform-generate*`, wall-clock) | 00:01:36 (96 s) | 00:01:32 (92 s) |
| Analysis & Synthesis (`flow.rpt`) | 00:01:37 | 00:01:19 |
| Fitter (`flow.rpt`) | 00:03:53 | 00:03:13 |
| Assembler (SOF, `flow.rpt`) | 00:00:15 | 00:00:14 |
| Timing Analyzer (compile flow, `flow.rpt`) | 00:00:51 | 00:00:49 |
| Quartus flow total (`flow.rpt`) | 00:06:36 | 00:05:35 |
| Ninja `ghrd-bitstream*` wall-clock | 00:09:53 (593 s) | 00:10:20 (620 s) |
| Read-only `quartus_sta` evidence extraction (`core_paths.tcl`) | 00:00:14 (14 s) | 00:00:12 (12 s) |

Both fresh compile runs executed sequentially on the same host at `7092ae4`
from clean `build/ghrd` and `build/ghrd-sv-core` directories
(`build/baseline-{qsys,compile,sta}-fresh.log` and
`build/sv-core-{qsys,compile,sta}-fresh.log`). Clean-state simulation build +
run times on the final rebased branch (`codex/sv-core-reimpl`, after clearing
`build/test/*.stamp`):

| Suite | Edges / Tests | Total wall-clock (build + run) | Summed Cocotb sim real time |
|---|---:|---:|---:|
| `uv run ingrid test` (smoke + sw + hps + lint) | 12 smoke edges / 51 tests + 46 HPS Rust tests | 23 s | 0.21 s |
| `uv run ingrid test spade --sim verilator` | 23 edges / 124 tests | 100 s | 47.74 s |
| `uv run ingrid test sv-core --sim verilator` | 18 edges / 115 tests | 56 s | 32.76 s |
| `uv run ingrid test sv-core --sim questa` | 18 edges / 115 tests | 342 s | 304.86 s |

### 5.3 Verification matrix (final rebased tree)

| Check | Result | Evidence |
|---|---|---|
| `uv run pytest` (clean env) | PASS exit 0 (**195 passed, 3 skipped**) | `build/final-pytest.log` |
| `uv run ingrid test` (smoke + sw + hps + lint) | PASS exit 0 (12 smoke edges / 51 tests, 46 Rust HPS tests, sw + lint clean; pre-existing `rtl/ingrid/` Verilator warnings only) | `build/final-ingrid-test.log` |
| `uv run ingrid build firmware` | PASS exit 0 | `build/final-firmware.log` |
| `uv run ingrid build docs` | PASS exit 0 (`sphinx-build -W`, 51 pages, 0 warnings) | `build/final-docs.log` |
| `uv run ingrid test spade --sim verilator` | PASS exit 0 (23 edges / 124 tests, 0 FAIL) | `build/final-spade-verilator.log` |
| `uv run ingrid test sv-core --sim verilator` | PASS exit 0 (18 registered DUT edges / 115 tests: 12 unit+black-box, 6 system+differential; differential 5/5 PASS, 73 metric pairs) | `build/final-sv-core-verilator.log` |
| `uv run ingrid test sv-core --sim questa` | PASS exit 0 (18 registered DUT edges / 115 tests, 0 FAIL; identical 73 differential metrics; Questa 2025.2 Starter via `toolchain/env-quartus.sh`) | `build/final-sv-core-questa.log` |
| Opt-in exclusion / archive preservation | default `soc`, `lint`, `test-smoke-verilator`, `test-spade-verilator`, `ghrd-bitstream` queries contain 0 `sv-core`/`sv_core` references; archive targets `platform-generate-archive-sv`, `ghrd-bitstream-archive-sv`, `ghrd-rbf-archive-sv` preserved; archived variant break evidence remains §1.2 | config/ninja pytest assertions + `ninja -t query` |
| Default GHRD builds and SV-core compile are opt-in only | default flows never run `-sv-core`; `ghrd-bitstream-sv-core` produced SOF only, no hardware programming/SD write | project config + fresh compile logs |

### 5.4 Limitations, caveats, and open issues

* These are single-seed post-fit Quartus estimates for one compiled RTL tree
  on the DE10-Nano GHRD, not hardware measurements and not timing-closure
  claims. Both 40 MHz (25.000 ns) builds have positive setup/hold slack across
  all corners with the same pre-existing incomplete-constraint findings. Timing
  models are Final with fitter initial placement seed 1. Fmax under a loose
  40 MHz constraint is sensitive to placement noise (docs/24): on this fresh
  seed-1 pair baseline measured 53.25 MHz and SV-core 50.60 MHz (−2.65 MHz),
  whereas an earlier pre-lint SV compile at `bbe32e9` measured 54.67 MHz;
  single-seed Fmax deltas of a few MHz should not be over-interpreted.
* The SV-core register file uses its default MLAB style (`REGFILE_STYLE = "mlab"`).
  That accounts for the `80.0` wrapper memory ALMs / `4,096` MLAB bits and the
  large register-file area reduction in this comparison; a flop-style full GHRD
  build was not compiled here. Standalone synthesis numbers are docs/30 §4.6
  evidence, not a full GHRD measurement.
* The differential equivalence/comparison is architectural and finite: 73
  metric pairs in the corpus above (including QEMU-reference seeds 1–8 and
  random seeds), not formal equivalence/complete RV64IM+Zicsr proof and not
  hardware boot. CPI differences reflect explicitly modeled FSM/handshake
  schedules under independent memory timing; cycle counts are not required to
  match.
* The SV-core option is opt-in (`ghrd-bitstream-sv-core` / `test-sv-core-*`),
  absent from default `test smoke|spade|all`, default lint, default `soc`, and
  `ghrd-bitstream`; the archived variant remains untouched/broken as §1.2 and
  retains its historical target names/behavior.
* Questa 2025.2 node-locked licensing via `toolchain/env-quartus.sh`
  (`SALT_LICENSE_SERVER`) worked for the SV-core suite; earlier lint-only RTL
  was rejected by Quartus/Questa and fixed in A's `2259b4f`/`d6daa4d` commits.
  No simulator substitution was made (`Questa` is not silently replaced by
  Verilator or another simulator).
* No board programming, hardware run, or SD card write occurred. A built SOF
  and static verification are not evidence of a DE10-Nano hardware boot.

### 5.5 Reproduction summary

```bash
# final full verification (opt-in SV-core flows)
source toolchain/env-quartus.sh
uv run ingrid graph soc
uv run pytest
uv run ingrid test sv-core --sim verilator
uv run ingrid test sv-core --sim questa
uv run ingrid test smoke --sim verilator
uv run ingrid test spade --sim verilator

# GHRD compile/STA comparison (no hardware programming/SD writes)
ninja -f build/build.ninja ghrd-bitstream
ninja -f build/build.ninja ghrd-bitstream-sv-core
cd build/ghrd && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
cd ../ghrd-sv-core && quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD
uv run python experiments/fmax_report.py build/ghrd build/ghrd-sv-core
```

Source revision of this work: integration branch `codex/sv-core-integration`
at `7092ae4` (stacked on A's final tip `7adbee2` / RTL tip `d6daa4d`).
Environment: Verilator 5.054, Questa Altera Starter FPGA Edition-64 2025.2,
cocotb 2.0.1, Python 3.12 (`uv` venv); Quartus Prime Lite 25.1std.0 Build 1129
SC Lite Edition.
