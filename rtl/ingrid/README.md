# Historical RV64 RTL reference

This directory records earlier RV64 SystemVerilog experiments and their
regression targets. There is no current core implementation here. Treat these
modules as reference material; the new core is developed primarily under
`src/`, with Avalon-MM at its memory/peripheral boundary. The old implementation
uses architectural width `XLEN=64`, instruction width 32, and independent
physical address width; these are reference values, not a finished core
interface.

## Reference implementation

- RV64I integer decode and execution, including 64-bit shifts, `LD`/`SD`,
  `LWU`, and the RV64 word operations (`ADDIW`, `ADDW`, `SUBW`, `SLLW`,
  `SRLW`, `SRAW`, and their immediate forms). Every word operation sign-
  extends its 32-bit result to XLEN.
- Parameterized register file, PC, ALU, branch comparison, memory wrapper,
  and portable inferred dual-port RAM (`rtl/ingrid/ingrid_dpram.sv`;
  module name unchanged, docs/11-dpram.md is its contract).
- A local AXI-Lite register map is declared in `build.py`; the Ninja graph
  generates a SystemVerilog package and C header under `build/generated/`.
  This describes a reference local peripheral window, not the new HPS map.
- Bender owns ordered HDL source sets in `Bender.yml` and the dependency lock
  in `Bender.lock`. The existing Python/Ninja graph runs Bender-generated
  file lists for Verilator and cocotb. Bender currently has no external HDL
  dependencies.

The reference implementation was assembled from older projects (see the audit
in docs/01; the local archive was removed in the 2026-12 layout refactor). The
old `reference/mdl.sv` remains an RV32 model and is not an RV64 architectural
reference.

## Verification state

The following checks are currently runnable through the existing workflow:

- `uv run ingrid test lint` runs Bender-backed Verilator lint on the core and
  memory tops.
- `uv run ingrid test smoke --sim verilator` runs the cocotb smoke tests,
  directed RV64 ALU/decoder checks, the dual-port RAM tests
  (docs/11-dpram.md), and the core-slot contract tests
  (docs/core-slot-v0.md). The RAM's expected-failure collision boundary
  check runs separately under the `test-xfail-*` Ninja aliases.
- `uv run ingrid test smoke --sim questa` uses the same cocotb tests when the
  Questa license environment is available.

Lint and unit tests do not establish integration of a new core, Quartus RAM
mapping, or hardware behavior. The DE10-Nano Linux boot and GHRD
HPS-to-fabric SYSID/LED smoke are recorded in docs/14-ghrd-build.md; no new
core implementation has been programmed onto the board.

## Known limits of this reference

1. **Synchronous RAM latency is not handled by the single-cycle core.**
   `ingrid_core` expects the current instruction and load data in the same
   cycle. `ingrid_memory` and `ingrid_dpram` return reads one cycle later.
   Add and verify a simple fetch/execute control stage or another explicit
   latency protocol before connecting the modules. This does not require a
   cache.
2. **Privileged behavior is absent.** ECALL, EBREAK, and CSR encodings only
   raise the existing system flags; there are no traps, CSR state, interrupts,
   or illegal-instruction exceptions. Unsupported encodings have no side
   effects.
3. **Misaligned accesses and RAM bounds are unchecked.** Add alignment and
   address-decode faults with the trap path. The current local RAM wrapper
   addresses its configured word array; high address bits are not a finished
   system memory map.
4. **Synthesis remains unverified.** The Quartus inference experiment
   (`experiments/dpram-synth/`) established that the contracted
   read-first, byte-enabled true dual-port RAM does **not** infer M10K on
   Quartus Prime Lite 25.1std / Cyclone V (it maps to registers; see
   docs/11-dpram.md and the experiment README for the exact matrix). A
   production RAM path to the fabric needs an explicit RDW-mode and
   byte-enable decision, then Quartus synthesis re-verification. The
   register-file reset style is also unverified for synthesis.
5. **No Ingrid core is integrated with Platform Designer.** The reviewed
   DE10-Nano GHRD now builds and has passed an HPS-to-fabric SYSID/LED smoke
   test; see docs/14-ghrd-build.md. The new core's own windows and IRQs still
   need to be declared from its generated Platform Designer map.
6. **Later roadmap only:** after the core/memory contract and architectural
   tests are stable, decide whether to add caches and a privileged execution
   path. RISC-V Linux support requires that architecture, MMU/page-table
   support, device map, and boot chain to be designed and verified first. No
   cache or Linux execution feature is implemented here.

## Module map

| Module | Responsibility |
|---|---|
| `ingrid_pkg.sv` | RV64 ALU, branch, writeback, PC, and memory operation enums |
| `ingrid_decode.sv` | 32-bit RV64I instruction decode and XLEN-wide immediates |
| `ingrid_alu.sv` | XLEN arithmetic, six-bit RV64 shifts, and sign-extending word ops |
| `ingrid_regfile.sv` | 32 x XLEN state with x0 hardwired to zero |
| `ingrid_branch.sv` | XLEN signed and unsigned comparisons |
| `ingrid_fetch.sv` | XLEN architectural PC and fixed-width instruction increment |
| `ingrid_dpram.sv` | Portable synchronous, byte-enabled true dual-port RAM (in `rtl/ingrid/`; docs/11-dpram.md) |
| `ingrid_memory.sv` | XLEN load/store lanes and 32-bit instruction selection |
| `ingrid_core.sv` | Single-cycle datapath shell; currently uses combinational memory |
| `ingrid_core_slot.sv` | Flat valid/ready core-slot contract with a RAM-backed reference endpoint (docs/core-slot-v0.md) |
| `reference/mdl.sv` | Historical RV32 model; reference only |
