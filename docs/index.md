# Ingrid SoC Documentation

**Ingrid** is a custom RV64IM RISC-V SoC targeting the **Terasic DE10-Nano**
(Intel/Altera Cyclone V SoC, `5CSEBA6U23I7`), combining an FPGA soft core
written in [Spade](https://spade-lang.org/), Platform Designer (QSys)
integration with the Cyclone V ARM Cortex-A9 HPS, freestanding **Zig**
soft-core firmware, a **Rust** HPS userspace boundary library/CLI, and a
typed **Python + Ninja** build system.

> [!NOTE]
> Everything under `docs/` is pure GitHub-Flavored Markdown. Living docs
> describe how the system works today and are updated in place; files under
> `docs/history/` are immutable point-in-time records of decisions,
> experiments, and hardware bring-up runs.

## Current System Status

| Area | Implemented & Verified | Details |
|---|---|---|
| **Spade RV64IMACSU core & L1 cache** (`src/`) | RV64IMACSU + `Zicsr` + `Zicntr` (`cycle`/`time`/`instret`) + `Zihpm` (**0-mapped**: `mhpmcounter3..31`, `hpmcounter3..31`, `mhpmevent3..31` hardwired `0`) + `Zifencei` (`FENCE.I`) + `Zba`/`Zbb`/`Zbs` + `Zcb` + `Zicbom` v1.0 (`cbo.{inval,clean,flush}`, `menvcfg`/`senvcfg`) + `Zicbop` + `Zihintntl` + `Zihintpause` + `Zimop` + `Zcmop`, M/S/U modes (`satp=Bare`, no MMU) + `medeleg`/`mideleg` + 8-entry PMP, genuine `WFI`, single Avalon-MM master, 16 KiB direct-mapped write-through unified L1 DDR cache (`ingrid_cache_l1_v0`), configurable `core_pll` clock (50 MHz default) | [Ingrid Core Overview](core-overview/index.md), [CSR & Traps / HPM Roadmap](core-overview/csr-and-traps.md), [S-Mode & M-Monitor](features/s-mode-and-monitor.md), [DDR3 & L1 Cache](features/ddr3-and-l1-cache.md), [M-mode traps](subsystems/spade-core/m-mode-traps.md), [RV64M](subsystems/spade-core/rv64m-extension.md) |
| **Platform Designer / GHRD** (`platform/ghrd/`) | Split 32 KiB dual-port `onchip_memory2_0` (BRAM) + direct 256-bit 64 MiB DDR3 carveout (`f2h_sdram0`, `0x8000_0000` ↔ `0x3000_0000`), `ingrid_spade_core`, `ingrid_bringup` (4-bit drain stages), `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, dual-clock `ingrid_cache_ctrl` (`0x20300` / LW `0x9000`) | [GHRD Baseline](subsystems/platform-designer/ghrd-baseline.md), [Memory & IRQ Map](architecture/memory-and-irq-map.md), [DDR3 & L1 Cache](features/ddr3-and-l1-cache.md) |
| **HPS boot handoff, UIO IRQ, warm restart & UART** | Quartus-initialized Zig bootloader (32 KiB BRAM) loading DDR3 payloads (`0x8000_0000..0x83FF_FFFF`) with pre-jump `CACHE_CTRL.CMD.INVAL_ALL`, shadow-latching doorbell mailbox (`f2h_irq0[3]` / SPI `43` UIO IRQ), repeatable `ingrid_bringup` warm core restart (with DDR drain/inval), Rust `ingrid-hps` UIO library/CLI (`ghrd-bram`, `ingrid-mbox`, `ingrid-ddr`, `ingrid-cache`), bidirectional fabric UART TX/RX on Arduino D0 (`PIN_AG13`) / D2 (`PIN_AG10`) | [HPS Boot Handoff](features/hps-boot-handoff.md), [Fabric UART](features/fabric-uart.md), [2026-12-26 Board Evidence](history/bringup-log/28-hps-uart-board-evidence.md), [2026-12-30 50 MHz Bring-Up](history/bringup-log/30-50mhz-single-source-clock-bringup.md), [2026-12-30 UIO IRQ & Warm Restart Bring-Up](history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md), [2026-12-30 DDR3 & S-Mode Bring-Up](history/bringup-log/32-ddr3-smode-rv64imacsu-bringup.md), [2026-12-31 Sv39 + PLIC + OpenSBI Bring-Up](history/bringup-log/37-sv39-plic-opensbi-board-bringup.md) |
| **Standalone Zig S-mode kernel (`kernel/`)** | RV64IMAC+Zbb+Zicntr S-mode (`satp=Bare`) kernel linked in DDR3 (`0x8000_0000`, `-mcmodel=medium`, ~63.9 MiB heap + 8 KiB stack + 64 B guard) behind the resident BRAM M-mode monitor (`0x0000..0x3FFF`), SBI `ECALL`s, `m2s_events` (`0x4800..0x4FFF`, `USB_TX_DATA` + `UART_RX`), `SSIP`/`STIP`+`WFI` timer queue, negative privilege/PMP/MMIO-AMO self-tests, and bidirectional `INGRIPC1` v2 IPC (`0x5000..0x7FFF`) | [Zig Kernel Baseline](subsystems/firmware/zig-kernel.md), [S-Mode & M-Monitor](features/s-mode-and-monitor.md) |
| **CLINT timer, software IRQ & `time` CSR** | Core-domain Avalon-MM `MSIP`/`MTIME`/`MTIMECMP` at `0x20200` wired to `irq_software` / `irq_timer` plus direct `mtime_value` conduit feeding `Zicntr` `time` (`0xC01`) | [CLINT Contract](features/clint.md) |
| **Build & verification** | `uv` + `ingrid` CLI (`pybuild/` + `build.py`) → Ninja, Bender HDL source sets, Swim Spade builds, Verilator/Questa cocotb, standalone Verilator ↔ Rust HPS E2E sim (`ingrid build/test hps-sim`), Sphinx docs | [Build System](getting-started/build-system.md) |

## Documentation Map

### Getting Started
- [Repository Layout](getting-started/repo-layout.md) — Directory structure, commands, cocotb notes, and JTAG bring-up.
- [Toolchain Setup](getting-started/toolchain-setup.md) — Open-source installs and manual Quartus/Questa setup.
- [Build System](getting-started/build-system.md) — Typed Python config (`build.py` / `pybuild/`), Ninja graph, Bender, Swim, and SD-image builds.
- [DE10-Nano DDR3 & S-Mode Acceptance Runbook](getting-started/ddr-acceptance-runbook.md) — Reproducible `/boot` backup/rollback, HighMem/UIO/F2SDRAM checks, 64 MiB `ddr-proof` diagnostic, S-mode kernel + `USB_TX_DATA` + warm-restart board acceptance, and 50 MHz timing margin gate.
- [DE10-Nano Sv39 + PLIC + OpenSBI On-Board Verification Runbook](getting-started/opensbi-board-runbook.md) — Supervised 4-corner 50 MHz Quartus STA, `ingrid-hps boot run --mode opensbi` / `core reboot --mode opensbi` staging, Pi Zero UART banner checks, and PLIC `SEIP` / IPC v2 verification.

### Architecture & Ingrid Core
- [System Overview](architecture/system-overview.md) — High-level RV64IM SoC architecture, ownership boundaries, and roadmap.
- [Memory & IRQ Map](architecture/memory-and-irq-map.md) — Core and HPS address spaces, BRAM layout, and interrupt routing.
- [Unified Memory Model, PMAs, Ordering & Coherence](architecture/memory-model-and-coherence.md) — Authoritative living contract for PMAs, fault precedence, 16 KiB L1 cache, ISA ordering/`Zicbom`/`Zifencei`/`RV64A`, Cyclone V SDRAM inter-bank barriers, and HPS↔core coherence.
- [Ingrid Core Overview](core-overview/index.md) — Guided visual walkthrough of the core microarchitecture, Avalon-MM signaling, Platform Designer/HPS boundaries, and per-component reference pages (including the standalone verified [Sv39 MMU](core-overview/mmu-sv39.md)).

### Subsystems
- **Spade Core:** [Workspace & Simulation](subsystems/spade-core/workspace-and-sim.md) · [M-mode Traps & Interrupts](subsystems/spade-core/m-mode-traps.md) · [RV64M Extension](subsystems/spade-core/rv64m-extension.md)
- **RTL & Verification:** [Dual-Port RAM (`ingrid_dpram`)](subsystems/rtl/dpram.md) · [Portable Avalon-MM Verification](subsystems/rtl/avalon-verification.md)
- **Platform Designer & IP:** [GHRD Baseline](subsystems/platform-designer/ghrd-baseline.md) · [HPS Platform Baseline](subsystems/platform-designer/hps-platform-baseline.md)
- **HPS (ARM Cortex-A9):** [HPS Linux & SD Image Notes](subsystems/hps/linux-and-sd-image.md) (and `hps/README.md`)
- **Soft-Core Firmware (Zig):** [Zig Firmware Tree](subsystems/firmware/zig-firmware.md) · [Zig Kernel Baseline](subsystems/firmware/zig-kernel.md) (and `sw/zig/README.md`, `sw/bootloader/README.md`, `kernel/README.md`)

### Cross-Cutting Features
- [HPS Boot Handoff](features/hps-boot-handoff.md) — Split BRAM/DDR3 boot layout, `ingrid_mailbox` doorbell, `WFI`, bootloader handoff, and HPS Rust API.
- [Supervisor Mode (`satp=Bare`), Resident M-Monitor & M→S Event Queue](features/s-mode-and-monitor.md) — M/S/U delegation, no-MMU boundary, 8-entry PMP confinement, SBI `ECALL`s, and `m2s_events` (`USB_TX_DATA` / `UART_RX`).
- [DDR3 Main Memory & Unified L1 Cache](features/ddr3-and-l1-cache.md) — `ingrid_cache_l1_v0` (16 KiB direct-mapped write-through unified L1) contract, `f2h_sdram0` translation, Cyclone V bank ordering, `ingrid_cache_ctrl`, and single-hart RV64A atomicity boundary.
- [Physical-Frame Allocator Exercise](features/frame-allocator-exercise.md) — Locked `kernel/src/frame_alloc.zig` public interface, stubbed post-acceptance exercise, and host-side contract test suite (`kernel/src/frame_alloc_test.zig`).
- [Fabric UART & Combined IRQ](features/fabric-uart.md) — Non-16550 Avalon-MM UART, `clk_0`→`core_pll` IRQ CDC, and DE10-Nano header wiring.
- [CLINT (`mtime` / `mtimecmp` / `msip`)](features/clint.md) — Machine timer and software interrupts.
- [Platform-Level Interrupt Controller (PLIC)](features/plic.md) — Standard SiFive PLIC (`0x0C00_0000`, 4 sources, M/S contexts, level-triggered claim/complete gateway).

### History & Evolution
- [Development Changelog & Legacy Doc Index](history/changelog.md) — Chronological record of decisions, Fmax experiments, hardware bring-up logs, and mapping from legacy `docs/01`–`29` IDs (including [ADR-35: Sv39 MMU Architecture & Contract](history/decisions/35-sv39-mmu-architecture-and-contract.md) and [Experiment 36: Memory, Cache & 50 MHz Timing Lessons](history/experiments/36-memory-cache-and-50mhz-timing-lessons.md)).
