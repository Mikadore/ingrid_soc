# Registered ALU inputs in the Spade core: post-fit Fmax experiment

This document records a timing experiment on the sequential Spade RV64I
core (`src/main.spade`): the ALU operands, operation and execution context
were moved behind edge-triggered registers, adding one core clock to
instruction execution, and the change was measured with fresh post-fit
Quartus compilations of the full DE10-Nano GHRD. **Result in one line: the
registered inputs raised the core-clock reported/restricted Fmax from
44.78 MHz to 54.10 MHz (+9.32 MHz, +20.8%) in the Slow 1100mV 100C corner,
at the cost of one execute cycle for every implemented instruction; the
critical path moved from "instruction → decode → operand mux → ALU →
writeback" to "registered operand → ALU → writeback", and core resources
measured slightly *lower* (−109 ALMs, −110 ALUTs, −142 registers).**

These are single-seed post-fit Timing Analyzer estimates, not hardware
measurements and not a claim of full timing closure. No hardware was
programmed and no SD card was written.

## 1. Starting point and revisions

Both measurements were made in a dedicated Git worktree
(`/var/data/code/ingrid_soc_reborn_alu_reg`, branch
`codex/spade-core-registered-alu-inputs`); the existing
`/var/data/code/ingrid_soc_reborn` checkout and its uncommitted state were
not touched.

* **Baseline revision**: `fea302a` ("Add structural comparison of generated
  Spade HDL vs the SV twin to docs/16") — the head of the
  `codex/spade-core-sv-translation` branch (draft PR #37, unmerged). The
  experiment is therefore a **stacked change**: the feature branch is based
  on `fea302a` and the draft PR targets `codex/spade-core-sv-translation`
  as its base.
* **Experiment revision**: `19c67b7` ("Register ALU operands and execution
  context in the Spade core") + `69b1dc8` (directed operand-alignment test)
  + the documentation commit. The timing evidence was produced from the
  tree at `19c67b7`'s `src/` (the later commits touch tests/docs only).
* Intended-HDL evidence per build: the staged core HDL consumed by the
  Platform Designer component was hashed before each compile
  (`build/alu-reg-baseline/baseline-spade-quartus.sha256`,
  SHA-256 `a55878e2…64bb6d3fc` for the baseline; `build/alu-reg-experiment/
  experiment-spade-quartus.sha256`, SHA-256 `449fa022…aceadb8` for the
  experiment; the generated-system copies match these hashes, and the
  experiment's fitter report contains the 48 new `prepared[*]` registers
  while the baseline report contains none).

## 2. The change (src/main.spade)

`Execute` is split across two core clocks with a new `Compute` state:

* **Execute (prepare)** — decodes the fetched instruction and captures the
  ALU operand mux outputs (`a` = PC or rs1, `b` = immediate or rs2), the
  operation (`alu_op`), the store data (rs2 as read), the destination
  register (`rd`), the instruction-class flags (alu/load/store/branch/
  jump/jalr/fence) and the branch decision (`branch_taken`, computed from
  the architectural register file) into a new 209-bit `prepared` register
  (`PreparedExec`). Unsupported encodings and SYSTEM instructions
  (ECALL/EBREAK/MRET/CSR) fault here — they need no ALU result — and halt
  directly without entering Compute.
* **Compute (commit)** — evaluates the ALU on the *registered* operands
  and commits exactly where the single-cycle core committed: register
  writeback (ALU result or the full 64-bit `pc+4` link value), next-PC
  selection (target/`alu.result`/`pc+4`), target and next-PC fault
  detection (the ALU result is available only here; `pc` is unchanged
  until the Compute commit, so PC-relative terms are valid in both
  cycles), and the transition to `DataRequest` for loads/stores or back to
  `FetchRequest`.

Architectural behavior is preserved:

* Faults stay precise: nothing commits before a fault is detected, the PC
  is held at the faulting instruction, halt reasons are unchanged, and
  faulting instructions issue no extra bus traffic (faults are detected
  before any fetch of a successor).
* Loads/stores keep their registered address (`alu.result` from stable
  registered operands), store data (`prepared.write_data`) and access
  width valid across the whole `DataRequest`/`DataResponse` transaction;
  the data-request range check uses the same registered result.
* Reset behavior, the Avalon handshake rules, the halt/latched-reason
  contract and all ports are unchanged.
* No write happens between the Execute operand capture and the Compute
  commit (instruction N commits before N+1 is fetched), so no forwarding
  or replay is needed; a directed test
  (`branch_and_operands_see_the_previous_writeback`) pins that registers
  written by the immediately preceding instruction are visible as branch
  operands, ALU operands and store data.

### Cycle cost

| Instruction class | Old cycles (fetch + execute) | New cycles | Why |
|---|---|---|---|
| ALU (reg/imm), LUI/AUIPC, FENCE | fetch + 1 | fetch + 2 | ALU evaluated on registered operands in Compute |
| Branch (taken/untaken) | fetch + 1 | fetch + 2 | branch decision captured in Execute, target from registered operands in Compute |
| JAL / JALR | fetch + 1 | fetch + 2 | target computed from registered operands in Compute |
| Load / store | fetch + 1 | fetch + 2 | address computed in Compute; `DataRequest`/`DataResponse` unchanged |
| ECALL / EBREAK | fetch + 1 (halt) | fetch + 1 (halt) | faults in Execute; no Compute cycle |
| Illegal/unsupported encoding | fetch + 1 (halt) | fetch + 1 (halt) | faults in Execute; no Compute cycle |

Amdahl context: with the RAM at one-cycle reads plus the Avalon
clock-crossing, the added cycle is a modest fraction of a
load/store round trip but doubles the execute latency of pure ALU
sequences. Program-level IPC impact depends on the workload mix; the
architectural state machine, not the IPC, is what this experiment
preserves.

## 3. Verification

All simulator runs under Verilator 5.054 and Questa 2025.2 (license
present; both used):

* **Component suite** (`test_ingrid_spade_core.py`) against the modified
  core: 32/32 pass unchanged under Verilator and Questa — including the
  new directed alignment test. The suite is architectural (runs programs
  to halt, checks registers/memory/writes/halt reason/PC), so the extra
  cycle required no assertion changes and no timeout changes.
* **QEMU differential reference** (`test_spade_core_reference.py`) against
  the modified core: passes (final architectural state matches
  qemu-riscv64 user mode).
* **SV twin**: the twin (`ingrid_sv_core`) is *not* updated — it remains
  the cycle-equivalent implementation of the **previous** core and its
  own suites pass unchanged (32 core tests + QEMU reference), so it now
  serves as a behavioral reference for the old core rather than of the
  new one. **The twin is no longer cycle-equivalent to the Spade core on
  this branch, by design.**
* **Differential suite** (`test_spade_sv_differential.py`): rewritten from
  a cycle-by-cycle comparison to an **architectural** comparison. The top
  (`sim/diff/ingrid_spade_sv_diff_top.sv`) now gives each core its own
  Avalon slave interface and reset; the bench runs the same program on
  each core sequentially against an identical slave model (same stall
  pattern, same read latency) and compares final registers, memory
  contents, accepted write transactions and halt reason/PC. 4/4 tests
  pass under Verilator and Questa (directed corpus + fault corpus with
  expected halt reason/PC, reset convergence, 24 seeded random programs).
  The cycle-by-cycle comparison of the unchanged pair remains available in
  the base branch.
* **Everything else**: `uv run pytest` 120 passed, 3 skipped (host skips:
  SD image not built in the worktree, serial patch not installed — none
  related to this change); lint clean; smoke and dpram suites pass.

## 4. Measurement method

Fresh post-fit builds of both variants in the worktree, using the existing
Python/Ninja graph and Quartus flow:

```bash
cd /var/data/code/ingrid_soc_reborn_alu_reg
source toolchain/env-quartus.sh      # from the main checkout
export PATH="$PWD/build/tools/bender/bin:$PWD/build/tools/swim:$PATH"

# baseline (src at fea302a)
ninja -f build/build.ninja platform-generate ghrd-bitstream   # -> build/ghrd
(cd build/ghrd && quartus_sta -t ../../experiments/core_paths.tcl \
     DE10_NANO_SoC_GHRD)
cp -r build/ghrd/output_files build/alu-reg-baseline/         # preserved copy

# experiment (src at 19c67b7)
ninja -f build/build.ninja platform-generate ghrd-bitstream   # -> build/ghrd
(cd build/ghrd && quartus_sta -t ../../experiments/core_paths.tcl \
     DE10_NANO_SoC_GHRD)
cp -r build/ghrd/output_files build/alu-reg-experiment/
```

Both compiles: Quartus Prime Lite **25.1std.0 Build 1129**, device
5CSEBA6U23I7, same staged `soc_system.qsys`/`.qsf`/`.sdc`/`.qpf`/wrapper
(`platform/ghrd/`, unchanged), fitter initial placement seed 1 (project
default), Timing Models Final, 0 compile errors. Core clock: the generated
`core_pll` output
`u0|core_pll|altera_pll_i|general[0].gpll~PLL_OUTPUT_COUNTER|divclk`,
requested period **25.000 ns (40.0 MHz)**, identical in both builds. All
timing metrics below are Timing Analyzer reports for that clock; Fmax is
the per-clock reported value (same-clock paths only), *not* derived from
slack arithmetically here, and slack is quoted at the configured 25 ns
period. Reports:
`build/alu-reg-{baseline,experiment}/output_files/DE10_NANO_SoC_GHRD.{sta,fit,map,asm,flow}.rpt`
and `build/alu-reg-{baseline,experiment}/core_setup_paths.rpt`
(`core_hold_paths.rpt`, `core_clocks.rpt`, `core_exceptions.rpt`).
Evidence that each build used the intended HDL is in §1 (hashed staged
core HDL + `prepared[*]` register names in the experiment's fitter
report).

## 5. Results

Slow 1100mV 100C model, core clock `divclk` (25.000 ns requested):

| Metric | Baseline (`fea302a`) | Registered inputs (`19c67b7`) | Change |
|---|---|---|---|
| Reported Fmax | 44.78 MHz | 54.10 MHz | **+9.32 MHz (+20.8%)** |
| Restricted Fmax | 44.78 MHz | 54.10 MHz | +9.32 MHz (+20.8%) |
| Reported Fmax, Slow 1100mV −40C | 46.06 MHz | 54.39 MHz | +8.33 MHz (+18.1%) |
| Worst setup slack @ 25 ns | +2.670 ns | +6.516 ns | +3.846 ns |
| Worst hold slack | +0.359 ns | +0.434 ns | +0.075 ns |
| Setup slack (−40C model) | +3.289 ns | +6.613 ns | +3.324 ns |
| Design-wide worst setup slack | +1.574 ns (HPS DDR write clock) | +1.574 ns (HPS DDR write clock) | unchanged — the core clock is below the HPS DDR clock's criticality in both builds |
| Design-wide worst hold slack | +0.164 ns (HPS) | +0.164 ns (HPS) | unchanged |
| Critical setup path | `instruction[18]~DUPLICATE` → regfile `regs[...]` write data (packed vector): 18 logic levels, 21.730 ns data delay | `prepared[78]` (registered ALU operand `b`) → memory-adapter `pending[...]` / regfile `regs[...]` (write data, store address/data capture): 11 logic levels, 17.860 ns data delay | **path moved**; startpoint is now the operand register, endpoint consumers unchanged |
| Core ALMs / ALUTs / registers (wrapper entity) | 2822.1 / 3643 / 2806 | 2713.4 / 3533 / 2664 | −109 / −110 / −142 |
| Whole-design logic utilization | 5,919 / 41,910 ALMs; 7,714 registers | 5,810 / 41,910 ALMs; 7,584 registers | −109 ALMs; −130 registers |
| Unconstrained clocks / input ports | 3 / 33 | 3 / 33 | identical |
| Critical fitter warnings | 72/172 pins without exact location; `HPS_DDR3_RZQ` without exact location | identical | identical (pre-existing, docs/14) |

Reading the numbers:

* **The critical path moved as intended.** The old path ran instruction
  register → decoder → operand muxes → ALU → writeback/target muxes →
  regfile write data (21.730 ns). After registering, the worst same-clock
  path starts at a registered operand (`prepared[78]`, a bit of operand
  `b`) and runs ALU → writeback mux → the regfile write data and the
  memory adapter's store address/data capture (17.860 ns, 11 levels).
  The prepare half (instruction → decoder → operand muxes → `prepared`
  registers) is no longer the worst path — it fits inside the same 18.5 ns
  same-clock budget with ≥6.5 ns slack.
* **Fmax +20.8% at the same requested 40 MHz period**, with setup slack at
  25 ns growing from +2.670 ns to +6.516 ns — i.e. the core would close a
  ~47–48 MHz period with similar margin, though that is an extrapolation
  from a single data point, not a measured 48 MHz fit.
* **Resources did not grow**: the registered structure removed the wide
  combinational operand fan-in of the ALU and the deep writeback muxing
  against decode outputs, and Quartus needed less register duplication
  for routability (the baseline fitter report shows extensive
  `~DUPLICATE` register insertion on `instruction[*]`; the experiment
  needs less). Net: −109 ALMs, −110 ALUTs, −142 registers on the core
  wrapper entity. The 209-bit `PreparedExec` register is inside that net
  reduction.
* Both builds carry the same pre-existing findings (unconstrained clocks/
  ports, the two critical pin-location warnings, HPS DDR calibration
  reporting) — nothing new was introduced.

## 6. Limitations and non-claims

* **Single-seed estimates.** One fitter seed, one compile per variant.
  Placement variance between compiles of identical sources was ~0.9 MHz in
  the earlier Spade/SV experiment (docs/16: 44.38 vs 44.78 MHz for the
  same source), so the +9.32 MHz delta is far outside that noise band, but
  the exact Fmax values are not canonical.
* **Latency is an architectural trade-off**, decided here for the
  experiment, not a tuning result: every implemented instruction costs one
  more core clock. Program-level throughput effects were not measured
  (no benchmark infrastructure exists for the core yet).
* No hardware was programmed; nothing here is a board measurement. The
  design remains not fully constrained overall (same findings as the
  baseline), so "met timing" refers to the reported paths only.
* The SV twin intentionally still implements the previous core; the
  differential suite on this branch compares architectures, not cycles
  (§3). Cycle-by-cycle equivalence claims now live with the base branch
  pair only.

### 5.1 The critical paths mapped to the Spade source

The Timing Analyzer node names map back to Spade through the generated
HDL's `(* src = "src/…:line,col" *)` attributes and the packed-struct bit
positions. Both critical paths are the same *architectural* path in both
builds — the precise-fault gating of the current instruction's own commit
— and both are walked here netlist stage by netlist stage
(`build/alu-reg-{baseline,experiment}/core_setup_paths.rpt`, path #1).

**Baseline** (`instruction[18]` → regfile `regs[70]`, 18 levels,
21.730 ns data delay, +2.670 ns slack). `instruction[18]` is raw bit 18 =
rs1 field bit 3 (`RawInstruction::rs1_addr`, decode.spade:68).

1. `decode_0|Equal84…/Selector37/Equal93` — the decoder's big
   `(kind, alu_op, …) = match opcode {…}` (decode.spade:128): opcode/funct
   comparators and the match-arm mux chain.
2. `decode_0|_e_3236` — the decoded `rs1` field (decode.spade:305,
   `rs1: … raw.rs1_addr()`).
3. `regfile_0|Mux16~9/10` — the 32-entry asynchronous read mux for rs1
   (regfile.spade:19, `(regs[rs1], …)`).
4. `a[16]~0` — the ALU operand-A source mux
   (main.spade:89, `let a = match decoded.alu_a { AluASource::PC => pc, …
   => rs1 }`; the generated HDL implements this match as an equality on
   the enum plus a `priority casez`).
5. `ingrid_alu_0|ShiftLeft1~9/10 → Selector0 → Selector31~8/6` — inside
   the ALU: the shift network and the 15-way result select
   (alu.spade:19 `shamt = trunc(b)`, :24 `let result = match op {…}`,
   shift arms at :27/:29/:32-35). The reported thread runs operand bits
   through the shifter into one result bit.
6. `Equal23~10/24/13` — the wide zero-comparisons on the ALU result
   consumed by `target_ok` (main.spade:140, `(target >> 32) == 0 && …`)
   and `data_in_range` (main.spade:117); Quartus shares the comparator
   logic between the two consumers.
7. `_e_7977` — `execute_faulting` / the writeback-Option tag
   (main.spade:147 `let execute_faulting = …`, main.spade:171
   `let writeback = if executing && execute_faulting { None } …`): the
   ALU-computed target *vetoes* the very register write this cycle would
   commit — that is the "nothing commits on a fault" rule (§ header
   comment of main.spade).
8. `regfile_0|regs[72]~20 → regs[70]|ena → regs[70]` — the regfile write
   condition and destination flop (regfile.spade:13-17,
   `if i == rd && rd != 0 { data } else { old }`); `regs[70]` is `x1`
   bit 6 in the packed 2048-bit register vector.

Paths 5-10 of the report repeat the same chain starting at
`instruction[24]` (rs2 field bit 4), i.e. through the operand-B mux
(main.spade:90) instead.

**Experiment** (`prepared[78]` → memory adapter `pending[69]`, 11 levels,
17.860 ns data delay, +6.516 ns slack). `prepared[78]` is bit 1 of the
registered operand `b` (the `PreparedExec` packing places `b` at
bits 140:77). The chain is the same architectural path, with the first
half now registered:

1. `prepared[78]|q` — the operand register captured in Execute
   (main.spade:215 `let next_prepared = if executing { PreparedExec {…} }`).
2. `ingrid_alu_0|ShiftLeft1~17/52 → Selector26~0/4/5` — the ALU on the
   registered operands (main.spade:135 `inst ingrid_alu(op: prepared.alu_op,
   a: prepared.a, b: prepared.b)`): here the reported thread is the shift
   *amount* path — `b` supplies `shamt` (alu.spade:19) — through the shift
   network into one result bit.
3. `_e_8102~16/31/17/27/18` — the shared zero-comparator cone on the ALU
   result: `target_ok` (main.spade:191) and `data_in_range`
   (main.spade:165), feeding `compute_faulting` (main.spade:203) and the
   data-request validity (main.spade:167).
4. `ingrid_spade_memory_0|with_readiness_0|_e_2054[101]~1 → pending[69]|ena
   → pending[69]` — the request-validity tag through the Rv merge
   (memory_unit.spade:86-97) into the captured-request register's enable
   (memory_unit.spade:99): an out-of-range ALU address must not let the
   adapter capture the request (the AddressFault rule). Sibling paths at
   ~17.6 ns end at the regfile write enable instead (the writeback
   version of the same gating).

The **prepare half** was measured explicitly (report_timing from
`instruction[*]` to `prepared[*]`, `build/ghrd/prepare_half.rpt`): the
longest path is `instruction[14]` (funct3 bit 2) → decode branch_op
selection (decode.spade:215-233) → the six-way branch comparator mux over
rs1/rs2 (main.spade:93 `let branch_taken = match decoded.branch_op {…}`)
→ `prepared[0]` (`branch_taken`), slack +7.309 ns. So after registering,
the two execute halves are nearly balanced (≈17.3 ns prepare vs
≈17.9 ns commit); the commit half remains the worst path and sets the
54.10 MHz Fmax.

The common architectural tail — ALU result → wide zero-compare →
fault/validity gating → destination register enable — is the direct HDL
consequence of the core's completion contract: an instruction's own
commit must wait for its ALU result to prove the target/data address is
servable. Any single-cycle-commit core (or a twin of it) carries this
path; splitting the commit decision from the ALU evaluation further
(e.g. committing speculatively and rolling back) would change the
architecture, not just the timing.

```bash
git worktree add /var/data/code/ingrid_soc_reborn_alu_reg \
    -b codex/spade-core-registered-alu-inputs codex/spade-core-sv-translation
ln -s <main-checkout>/build/tools /var/data/code/ingrid_soc_reborn_alu_reg/build/tools
cd /var/data/code/ingrid_soc_reborn_alu_reg
uv run ingrid graph soc
uv run ingrid test spade --sim verilator    # and --sim questa
uv run pytest
# then the two Quartus flows in §4 (baseline needs `git stash`-free
# checkout of fea302a's src/ or a second worktree; here the baseline was
# compiled first from the unmodified tree, preserved under
# build/alu-reg-baseline/, and the experiment compiled afterwards)
```

Simulation environment: Verilator 5.054, Questa 2025.2, cocotb 2.0.1,
Python 3.12 (`uv` venv). Timing environment: Quartus Prime Lite 25.1std.0
Build 1129 via the repository Ninja graph (pool `quartus`).
