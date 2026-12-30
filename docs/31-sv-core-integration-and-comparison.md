# SV-core integration and Spade/SystemVerilog comparison

This document records how the opt-in from-scratch SystemVerilog reimplementation
of the Ingrid core (`ingrid_svc_core`, `rtl/sv_core/`) is integrated into the
build system, run in system-level and differential simulation, and compiled in
the DE10-Nano GHRD for comparison with the Spade-generated core. Results and
provenance will be filled in as the work lands; §1 below is the integration
outline and the build mechanism.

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

<!-- §§2 onward: provenance, Fmax/timing/resource results, differential CPI,
     line counts/run times, caveats. Filled after the two GHRD compiles finish. -->
