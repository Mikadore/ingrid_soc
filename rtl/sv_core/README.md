# Opt-in SystemVerilog Core (`rtl/sv_core/`)

From-scratch, idiomatic SystemVerilog reimplementation of the Ingrid RV64IM +
Zicsr M-mode core (`ingrid_svc_core`) designed as an opt-in drop-in replacement
for the generated `ingrid_spade_core` module inside the unchanged Platform
Designer / DE10-Nano GHRD flow.

> [!NOTE]
> The default core remains the Spade implementation in `src/main.spade`. This
> SystemVerilog core is strictly **opt-in** and never appears in `ingrid test`,
> `ingrid test smoke`, `ingrid test spade`, default `lint`, `ingrid build soc`,
> or baseline `ghrd-bitstream`. It was written from scratch against the Spade
> behavioral specification (`src/*.spade`, M-mode/RV64M/WFI/CLINT docs, and
> Cocotb contracts) without reading or copying `rtl/archive/spade_sv/`.

## Module summary

| File | Responsibility |
|---|---|
| `ingrid_svc_pkg.sv` | Typed enums, packed `uop_t`, CSR/trap constants, and lane/immediate helpers |
| `ingrid_svc_decode.sv` | Combinational RV64IM + Zicsr + M-mode system whitelist decoder |
| `ingrid_svc_regfile.sv` | 32×64 regfile (`REGFILE_STYLE = "mlab"` default with 31-bit valid mask; `"flops"` parameter option) |
| `ingrid_svc_alu.sv` | Shared 65-bit adder/subtractor, barrel shifter, branch comparator, `PC+imm`, and 65-bit `PC+4` |
| `ingrid_svc_mul.sv` | Pipelined `(* multstyle = "dsp" *)` signed 65×65 RV64M multiplier |
| `ingrid_svc_div.sv` | Iterative radix-2 restoring RV64M divider (32 steps W, 64 steps 64-bit, zero-step div-by-0/overflow fast path) |
| `ingrid_svc_csr.sv` | Eight M-mode CSRs (`mstatus`, `mie`, `mtvec`, `mscratch`, `mepc`, `mcause`, `mtval`, live `mip`) |
| `ingrid_svc_core.sv` | Top-level core with exact `ingrid_spade_core` port boundary, single-outstanding Avalon-MM sequencer, and guarded SVA |
| `ingrid_svc_spade_alias.sv` | Logic-free `ingrid_spade_core` alias wrapping `ingrid_svc_core` (used only in SV-core bundles) |

## Opt-in simulation and GHRD targets

```bash
# Unit, black-box, system-slice, and Spade-vs-SV differential Cocotb suites
uv run ingrid test sv-core --sim verilator

# Same opt-in suite under licensed Questa-Altera Starter
source toolchain/env-quartus.sh
uv run ingrid test sv-core --sim questa

# Opt-in GHRD QSys staging and Quartus compile (build/ghrd-sv-core/; no hardware programming)
source toolchain/env-quartus.sh
uv run ingrid graph soc
ninja -f build/build.ninja platform-generate-sv-core
ninja -f build/build.ninja ghrd-bitstream-sv-core
# Optional RBF conversion (never flashes or writes an SD card):
ninja -f build/build.ninja ghrd-rbf-sv-core
```

Core-domain peripherals (`ingrid_uart`, `ingrid_clint`) remain the generated
Spade modules. The deterministic bundle producer (`pybuild/sv_core_bundle.py`)
renames only the generated `ingrid_spade_core` definition to
`ingrid_spade_core_generated` and appends `rtl/sv_core/*.sv` + the alias into
`build/sv_core/spade.{quartus,sim}.sv`.

## Documentation

- [SystemVerilog Core Interface & Implementation](../../docs/30-sv-core-interface.md)
  — Exact port boundary, behavioral contract matrix, FSM diagram,
  per-instruction cycle table, trap priority, MDU latencies, standalone regfile
  synthesis comparison, and unit/black-box results.
- [SV-Core Integration & Spade/SV Comparison](../../docs/31-sv-core-integration-and-comparison.md)
  — Bundle design, tuple GHRD variant integration, broken archived-variant
  finding, differential CPI corpus, and fresh DE10-Nano GHRD post-fit timing
  and resource comparison.
