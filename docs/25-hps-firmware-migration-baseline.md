# 25 — HPS/firmware migration baseline

Status: agreed migration baseline, recorded before implementation.

Base revision: `d7ba0e34566b299df548a5979ab00994bd5faae4`. Coordinator
branch: `codex/ingrid-hps-rust-migration`; soft-core firmware branch:
`codex/ingrid-firmware-zig`; isolated worktrees are used so the user's
original checkout remains untouched.

## Repository conflict reported before implementation

`AGENTS.md` requires HPS userspace tooling to stay in Zig under `hps` and
requires keeping the Zig HPS CLI cross-build/native fixture-test path. The
agreed migration baseline instead requires a Rust library/CLI for the HPS and
Zig for software running on the FPGA soft core. Repository evidence (the
existing `hps/` Zig library/CLI, docs/04, docs/06, docs/19 §9 and docs/22)
reflects that old Zig-HPS/C+assembly+rust-firmware state. This migration keeps
the agreed baseline as the target and documents the supersession explicitly;
the hardware/register-map/handoff contract is otherwise unchanged.

## Minimum baseline

- One coherent repository with a root Cargo workspace for the Rust HPS
  library and CLI.
- The Rust library owns one public API for the Ingrid HPS/FPGA boundary.
  Linux mechanisms (UIO, FPGA Manager, bridge controls, resets) stay behind
  that API and may use different kernel interfaces internally.
- Expose reusable hardware primitives and keep higher-level protocols
  composable. Preserve the current mailbox behavior during migration and
  encapsulate its implementation so it can be revisited later.
- HPS CLI is a thin client of the library; `clap` parses arguments and
  `tracing` provides diagnostics.
- Soft-core firmware runs in Zig, stays in this repository and is not forced
  into Cargo. Leave room for a future Zig runtime/OS without building one now.
- Keep RTL, register map and the existing FPGA build flow stable unless
  repository evidence requires a migration change. Do not add SSH/networking.

## Frozen shared contract

`docs/19-hps-boot-handoff.md` and `build.py`'s `PlatformMapConfig` remain the
single source of truth for BRAM layout, mailbox register offsets, handoff
records, result-area conventions and boot protocol values. Existing generated
views for firmware and RTL stay stable; the Rust HPS view is additive. The
mailbox protocol is preserved modulo its modular encapsulation; neither agent
independently changes the shared register/mailbox contract.

## Ownership boundaries (each agent works only in its own checkout)

- Coordinator: root `Cargo.toml`/Cargo workspace, Rust HPS library/CLI,
  HPS build integration and tool declarations, migration docs/policy.
- Sub-agent: `sw/**` soft-core firmware, firmware Zig build path and firmware
  graph/config sections, firmware docs where needed. Shared `build.py`,
  `pybuild/config/project.py`, `pybuild/ninja/graph.py` and `pybuild/mapgen.py`
  edits are restricted to the assigned sections and integrated only after
  contract review.

## Validation rule for this migration

Do not add or run test suites. Use existing non-test build or compile checks
where available and report exactly what was run. Never write an SD card or
program hardware; hardware boot evidence remains explicitly manual.

## Post-review follow-up (supersedes the validation rule above)

Review of PR #52 required restoring meaningful behavioral tests for the Rust
HPS library and a clean-checkout Cargo build. The migrated library now has
hardware-independent fixture/mock-MMIO tests (run by `cargo test` and the
`test-hps-rust` Ninja target), its Cargo `build.rs` renders the authoritative
platform constants from `build.py` into `OUT_DIR`, and MMIO views share
ownership of live mappings. The frozen hardware/register/mailbox contract in
`docs/19` and the generated numeric views are unchanged.
