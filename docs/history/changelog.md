# Development Changelog & Legacy Doc Index

This page records the chronological evolution of `ingrid_soc_reborn` and maps
legacy numbered doc references (`docs/01`–`docs/29`, still cited in code
comments and git commits) to their current locations.

All documents under `docs/history/` are preserved as **immutable point-in-time
records**. For current behavior, always consult the living docs under
`docs/architecture/`, `docs/core-overview/`, `docs/subsystems/`, and
`docs/features/`.

## Evolution Timeline

### Phase 1 — Foundation, Audit & Build System (2026-12-18 – 2026-12-20)
- Audited prior Ingrid iterations and removed the local `old-stuff/` archive
  ([01-audit-old-work](decisions/01-audit-old-work.md)).
- Evaluated Quartus 25.1std, Questa Starter licensing, Verilator, cocotb 2.x,
  and Bazzite container strategy
  ([02-toolchain-research](decisions/02-toolchain-research.md),
  [toolchain setup](../getting-started/toolchain-setup.md)).
- Replaced handwritten Makefiles with the typed Python + Ninja build system
  (`build.py` + `pybuild/` + `ingrid` CLI), Bender HDL source sets, and
  source-built DE10-Nano SD image flow
  ([build system](../getting-started/build-system.md)).
- Defined the initial RV64 roadmap and sprint plan before any core RTL existed
  ([07-rv64-architecture](decisions/07-rv64-architecture.md),
  [08-next-stage-sprint](decisions/08-next-stage-sprint.md),
  [core-slot-v0](decisions/core-slot-v0.md)).

### Phase 2 — Memory, Platform Designer & GHRD Baseline (2026-12-20 – 2026-12-22)
- Verified handwritten portable Avalon-MM verification fixtures
  ([avalon verification](../subsystems/rtl/avalon-verification.md)) and
  documented the `ingrid_dpram` dual-port RAM collision/inference rules
  ([dpram](../subsystems/rtl/dpram.md)).
- Audited the DE10-Nano HPS/DDR/Platform Designer candidate and established
  the reviewed `platform/ghrd/` baseline with 128 KiB dual-port
  `onchip_memory2_0` and a 40 MHz core clock
  ([hps-platform-baseline](../subsystems/platform-designer/hps-platform-baseline.md),
  [12-qsys-hps-evidence-ledger](decisions/12-qsys-hps-evidence-ledger.md),
  [13-hps-ddr-source-audit](decisions/13-hps-ddr-source-audit.md),
  [ghrd-baseline](../subsystems/platform-designer/ghrd-baseline.md)).

### Phase 3 — Spade RV64I Core Bring-Up & Fmax Experiments (2026-12-22 – 2026-12-24)
- Established the root Swim project (`src/main.spade` → `build/spade.sv`) and
  brought up the sequential RV64I Spade core with controlled DE10-Nano board
  execution under the initial EBREAK-halt contract
  ([workspace-and-sim](../subsystems/spade-core/workspace-and-sim.md),
  [15-core-program-bringup](bringup-log/15-core-program-bringup.md)).
- Benchmarked an archived hand-written SystemVerilog twin against generated
  Spade HDL ([16-spade-core-sv-fmax](experiments/16-spade-core-sv-fmax.md))
  and adopted **registered ALU inputs**, lifting post-fit core Fmax from
  44.78 MHz to 54.10 MHz
  ([17-registered-alu-inputs](experiments/17-registered-alu-inputs.md)).

### Phase 4 — M-Mode Traps, HPS Boot Handoff & Fabric UART (2026-12-24 – 2026-12-25)
- Implemented the M-mode trap/interrupt MVP (8 machine CSRs, Zicsr, MRET,
  level-sensitive interrupts, mailbox completion) and analyzed its post-fit
  critical path
  ([m-mode-traps](../subsystems/spade-core/m-mode-traps.md),
  [24-m-mode-fmax](experiments/24-m-mode-fmax.md)).
- Designed, built, and verified the HPS-controlled boot handoff: Quartus-init
  bootloader, genuine `WFI`, `ingrid_mailbox` doorbell, and DE10-Nano board
  bring-up including the Intel HEX byte-order fix
  ([hps-boot-handoff](../features/hps-boot-handoff.md),
  [20-hps-boot-evidence](bringup-log/20-hps-boot-evidence.md),
  [21-de10-nano-bringup-status](bringup-log/21-de10-nano-bringup-status.md)).
- Added the non-16550 Avalon-MM fabric UART (`src/uart.spade`), 50→40 MHz
  combined IRQ clock crossing, and Arduino D0/D1 header wiring
  ([fabric-uart](../features/fabric-uart.md)).

### Phase 5 — Rust HPS / Zig Firmware Split, RV64M & CLINT (2026-12-25 – 2026-12-26)
- Explored bare-metal Rust soft-core payloads
  ([22-rust-payload-bringup](decisions/22-rust-payload-bringup.md)), then
  standardized on **Rust for HPS userspace** (`hps/`) and **Zig for soft-core
  firmware** (`sw/`)
  ([25-hps-firmware-migration-baseline](decisions/25-hps-firmware-migration-baseline.md),
  [zig-firmware](../subsystems/firmware/zig-firmware.md)).
- Added full **RV64M** multiply/divide support (registered multiplier +
  64-step restoring divider)
  ([rv64m-extension](../subsystems/spade-core/rv64m-extension.md)).
- Verified the migrated Rust `ingrid-hps` CLI + Zig `uart-payload.bin` +
  Pi Zero 2 W UART capture on live DE10-Nano hardware across a cold power cycle
  ([28-hps-uart-board-evidence](bringup-log/28-hps-uart-board-evidence.md)).
- Added the core-domain Avalon-MM **CLINT** (`src/clint.spade`) providing
  `MSIP`, `MTIME`, and `MTIMECMP` wired to `irq_software` and `irq_timer`
  ([clint](../features/clint.md)).

### Phase 6 — Opt-In From-Scratch SystemVerilog Core Reimplementation (2026-12-30)
- Implemented an opt-in, from-scratch SystemVerilog RV64IM + Zicsr M-mode core
  (`ingrid_svc_core` under `rtl/sv_core/`) matching the exact `ingrid_spade_core`
  boundary while leaving `src/*.spade`, `platform/ghrd/`, and default flows
  unchanged
  ([SV core interface & implementation](../30-sv-core-interface.md),
  [GHRD integration & Spade/SV comparison](../31-sv-core-integration-and-comparison.md)).
- Generalized GHRD core variants into a tuple, added the deterministic bundle
  producer (`pybuild/sv_core_bundle.py`) that renames only `ingrid_spade_core`
  while keeping generated `ingrid_uart`/`ingrid_clint`, wired opt-in
  `ingrid test sv-core` (Verilator & Questa) and `ghrd-bitstream-sv-core`, and
  recorded differential CPI plus fresh DE10-Nano GHRD post-fit comparisons.

---

## Legacy Document ID Lookup (`docs/01`–`docs/29`)

Code comments, test docstrings, and commit messages may refer to documents by
their original numbered path (for example `docs/19 §6.4` or `docs/18 §9`).
Use this table to resolve any legacy reference:

| Legacy Path | Category | Current Location |
|---|---|---|
| `docs/01-audit-old-work.md` | History / Decision | [history/decisions/01-audit-old-work.md](decisions/01-audit-old-work.md) |
| `docs/02-toolchain-research.md` | History / Decision | [history/decisions/02-toolchain-research.md](decisions/02-toolchain-research.md) |
| `docs/03-manual-actions.md` | Getting Started | [getting-started/toolchain-setup.md](../getting-started/toolchain-setup.md) |
| `docs/04-repo-guide.md` | Getting Started | [getting-started/repo-layout.md](../getting-started/repo-layout.md) |
| `docs/05-hps-linux-notes.md` | Subsystem (HPS) | [subsystems/hps/linux-and-sd-image.md](../subsystems/hps/linux-and-sd-image.md) |
| `docs/06-build-system.md` | Getting Started | [getting-started/build-system.md](../getting-started/build-system.md) |
| `docs/07-rv64-architecture.md` | History (superseded by [System Overview](../architecture/system-overview.md)) | [history/decisions/07-rv64-architecture.md](decisions/07-rv64-architecture.md) |
| `docs/08-next-stage-sprint.md` | History / Decision | [history/decisions/08-next-stage-sprint.md](decisions/08-next-stage-sprint.md) |
| `docs/09-portable-avalon-verification.md` | Subsystem (RTL) | [subsystems/rtl/avalon-verification.md](../subsystems/rtl/avalon-verification.md) |
| `docs/10-platform-designer-baseline.md` | Subsystem (Platform Designer) | [subsystems/platform-designer/hps-platform-baseline.md](../subsystems/platform-designer/hps-platform-baseline.md) |
| `docs/11-dpram.md` | Subsystem (RTL) | [subsystems/rtl/dpram.md](../subsystems/rtl/dpram.md) |
| `docs/12-qsys-hps-evidence-ledger.md` | History / Decision | [history/decisions/12-qsys-hps-evidence-ledger.md](decisions/12-qsys-hps-evidence-ledger.md) |
| `docs/12-spade-workspace.md` | Subsystem (Spade Core) | [subsystems/spade-core/workspace-and-sim.md](../subsystems/spade-core/workspace-and-sim.md) |
| `docs/13-hps-ddr-source-audit.md` | History / Decision | [history/decisions/13-hps-ddr-source-audit.md](decisions/13-hps-ddr-source-audit.md) |
| `docs/14-ghrd-build.md` | Subsystem (Platform Designer) | [subsystems/platform-designer/ghrd-baseline.md](../subsystems/platform-designer/ghrd-baseline.md) |
| `docs/15-core-program-bringup.md` | History / Bring-up Log | [history/bringup-log/15-core-program-bringup.md](bringup-log/15-core-program-bringup.md) |
| `docs/16-spade-core-sv-fmax.md` | History / Experiment | [history/experiments/16-spade-core-sv-fmax.md](experiments/16-spade-core-sv-fmax.md) |
| `docs/17-registered-alu-inputs.md` | History / Experiment | [history/experiments/17-registered-alu-inputs.md](experiments/17-registered-alu-inputs.md) |
| `docs/18-m-mode-trap-mvp.md` | Subsystem (Spade Core) | [subsystems/spade-core/m-mode-traps.md](../subsystems/spade-core/m-mode-traps.md) |
| `docs/19-hps-boot-handoff.md` | Feature | [features/hps-boot-handoff.md](../features/hps-boot-handoff.md) |
| `docs/20-hps-boot-evidence.md` | History / Bring-up Log | [history/bringup-log/20-hps-boot-evidence.md](bringup-log/20-hps-boot-evidence.md) |
| `docs/21-de10-nano-bringup-status.md` | History / Bring-up Log | [history/bringup-log/21-de10-nano-bringup-status.md](bringup-log/21-de10-nano-bringup-status.md) |
| `docs/22-rust-payload-bringup.md` | History / Decision | [history/decisions/22-rust-payload-bringup.md](decisions/22-rust-payload-bringup.md) |
| `docs/23-uart.md` | Feature | [features/fabric-uart.md](../features/fabric-uart.md) |
| `docs/24-m-mode-fmax.md` | History / Experiment | [history/experiments/24-m-mode-fmax.md](experiments/24-m-mode-fmax.md) |
| `docs/25-hps-firmware-migration-baseline.md` | History / Decision | [history/decisions/25-hps-firmware-migration-baseline.md](decisions/25-hps-firmware-migration-baseline.md) |
| `docs/26-zig-firmware-tree.md` | Subsystem (Firmware) | [subsystems/firmware/zig-firmware.md](../subsystems/firmware/zig-firmware.md) |
| `docs/27-rv64-m-extension.md` | Subsystem (Spade Core) | [subsystems/spade-core/rv64m-extension.md](../subsystems/spade-core/rv64m-extension.md) |
| `docs/28-hps-uart-board-evidence.md` | History / Bring-up Log | [history/bringup-log/28-hps-uart-board-evidence.md](bringup-log/28-hps-uart-board-evidence.md) |
| `docs/29-clint-mtime-msip.md` | Feature | [features/clint.md](../features/clint.md) |
| `docs/core-slot-v0.md` | History / Decision | [history/decisions/core-slot-v0.md](decisions/core-slot-v0.md) |
