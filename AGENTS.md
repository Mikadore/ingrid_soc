# Project guidance

## GitHub workflow

- Do all repository work, including documentation-only changes, on feature
  branches and submit it through pull requests; do not commit or push directly
  to the default branch. Continue on an existing PR branch when the task
  belongs to that PR. For new work, use the `codex/` branch prefix unless the
  user specifies another name.
- Rebase feature branches onto the latest base branch and use the PR rebase
  merge method (`gh pr merge --rebase`). Do not create merge commits unless a
  Git emergency requires one; document the reason when that exception applies.
- Use the `gh` CLI to inspect, create, and update pull requests. Keep PR titles
  and descriptions current with the branch contents and verified results.
- When `agent-run` is configured, prefer `agent-run git ...` and
  `agent-run gh ...` for commits, pushes, and PR changes so the GitHub App bot
  is the author. Check availability with `agent-run doctor`; if unavailable,
  use the available authenticated `gh` identity and report that limitation.
- Do not create bot attribution manually or bypass the configured wrapper to
  make a commit or PR appear bot-authored.

## Project shape

- Keep Python as the typed source of build policy and Ninja as the command
  runner. New build steps belong in the generated Ninja graph; do not replace
  this flow with a second top-level build system.
- Use Bender for HDL dependencies and ordered, target-specific HDL source
  sets. Bender feeds the existing Ninja graph.
- The repository root is the Swim project: `swim.toml`/`swim.lock` at the
  root, Spade sources under `src/` (`src/main.spade` today), generated
  SystemVerilog at `build/spade.sv` (Ninja invokes the pinned Swim project;
  Bender consumes the generated output). `swim clean` wipes the whole shared
  `build/` directory — document that consequence before relying on it. Do
  not add non-Spade directories under `src/`: Swim treats each directory
  there as a Spade module. Keep Cocotb on the existing runner.
- There is no current core implementation. Treat `rtl/ingrid` as reference
  material and `rtl/` as a reusable component library. The new core belongs
  primarily in the `src/` core workspace and may be written in Spade or in
  SystemVerilog with a Spade wrapper. Preserve Swim's module layout and route
  source ordering through Bender and the existing Ninja graph.
- Keep Rust HPS userspace library/CLI code under `hps` in the root Cargo
  workspace, built through the existing Python/Ninja graph. Do not replace
  its ARM Cortex-A9 cross-build with the RISC-V GCC or the Linux image cross
  compiler. Zig is reserved for software that runs on the FPGA soft core
  (`sw`), kept in the repository without forcing Zig into Cargo. See
  `docs/25-hps-firmware-migration-baseline.md` for the agreed baseline.
- Keep the reusable build-system implementation in `pybuild` (CLI under
  `pybuild/cli/`) and the project-specific description in the root
  `build.py`; pybuild loads the description from `build.py`, so values
  appear in exactly one place.
- Keep generated files under `build/` or other documented output directories.
  Edit their declarations or generators, not generated copies.

## RTL architecture

- The new core targets RV64. Architectural registers, the PC, immediates, ALU
  operands/results, and register-file values use `XLEN`.
- RV32 instruction encoding width is a separate fixed parameter
  (`INSTR_WIDTH=32`). Physical fetch/data address width is separately
  configurable as `ADDR_WIDTH`; do not infer either width from `XLEN`.
- Implement the RV64I base integer behavior and RV64 word operations with
  their required 32-bit result sign extension. Keep unsupported extensions
  and privileged behavior explicit in decode/documentation.
- Use Avalon-MM as the core-facing memory/peripheral interface. A single
  Avalon-MM master can arbitrate instruction and data requests, but can issue
  only one command at a time; define how the unselected request is held or
  stalled, how read responses are tagged, and what latency the core accepts.
- RAM may use portable inferred RTL or Quartus On-Chip Memory IP behind the
  Avalon-MM boundary. Keep vendor-specific IP outside the core interface.
  Document and verify the selected width, ports, clocks, byte enables, read
  latency, and read-during-write/collision behavior against the core contract.
  Keep memory/register maps declarative and generate their RTL/software
  constants through Ninja.
- Do not assume the reference modules in `rtl/ingrid` are the new core or its
  RAM implementation. Claim a working system only after the new core and the
  selected memory contract pass functional, program-level verification.

## Build and verification

- Preserve the `uv` project, `ingrid` CLI, generated Ninja graph, and existing
  smoke flows. Typical checks are `uv run pytest`, `uv run ingrid test`, and
  `uv run ingrid build firmware`.
- Keep cocotb tests runnable under Verilator and Questa. Questa remains
  license-gated; report that blocker instead of silently substituting another
  simulator.
- Keep the Rust HPS library/CLI ARM Cortex-A9 cross-build and compile-check
  path, and the Zig soft-core firmware build path.
- Keep RTL source ordering explicit through Bender targets; package files
  must precede modules that import them.
- A lint result is not functional verification. A built SD image and static
  partition/filesystem checks are not evidence of a DE10-Nano hardware boot.
  State which level was actually checked.

## Platform and scope boundaries

- Do not invent Platform Designer HPS component parameters, bridge choices,
  pin assignments, address maps, or IRQ assignments. Keep
  `qsys-hps-revision-1` blocked until those facts are confirmed.
- Document caches, traps/CSRs, Linux support, and other later features as
  roadmap items. Do not implement caches or Linux execution features before
  their architecture and verification plan are agreed.
- Never write to an SD card or program hardware as a side effect of a build,
  test, or validation command. Keep flashing and board boot explicit.
- Keep first-boot credentials machine-local and out of source control.
