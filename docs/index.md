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
| **Spade RV64IM core** (`src/`) | RV64I + RV64M (all 13 mul/div ops), Zicsr, M-mode traps & interrupts, genuine `WFI`, single Avalon-MM master, configurable `core_pll` clock (50 MHz default) | [Ingrid Core Overview](core-overview/index.md), [M-mode traps](subsystems/spade-core/m-mode-traps.md), [RV64M](subsystems/spade-core/rv64m-extension.md) |
| **Platform Designer / GHRD** (`platform/ghrd/`) | Dual-port 128 KiB `onchip_memory2_0`, `ingrid_spade_core`, `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, `clk_0`→`core_pll` IRQ CDC | [GHRD Baseline](subsystems/platform-designer/ghrd-baseline.md), [Memory & IRQ Map](architecture/memory-and-irq-map.md) |
| **HPS boot handoff, UIO IRQ, warm restart & UART** | Quartus-initialized Zig bootloader, shadow-latching doorbell mailbox (`f2h_irq0[3]` / SPI `43` UIO IRQ), repeatable `ingrid_bringup` warm core restart (distinct from JTAG FPGA reconfiguration), Rust `ingrid-hps` UIO library/CLI, bidirectional fabric UART TX/RX on Arduino D0 (`PIN_AG13`) / D2 (`PIN_AG10`) | [HPS Boot Handoff](features/hps-boot-handoff.md), [Fabric UART](features/fabric-uart.md), [2026-12-26 Board Evidence](history/bringup-log/28-hps-uart-board-evidence.md), [2026-12-30 50 MHz Bring-Up](history/bringup-log/30-50mhz-single-source-clock-bringup.md), [2026-12-30 UIO IRQ & Warm Restart Bring-Up](history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md) |
| **Standalone Zig RV64IM kernel (`kernel/`)** | Minimal kernel baseline (M1–M6): boot handoff, explicit BRAM ownership (`ipc` `0x5000..0x7FFF`), 8 KiB stack + 64 B guard + `FixedBufferAllocator` heap, CLINT-timestamped `std.log` + `FullPanic`, full 31-GPR `TrapFrame` + `MEI`/`MSI`/`MTI`/`ecall` dispatch, tickless CLINT timer queue + `WFI` idle, and ordered ownership-based `INGRIPC1` mailbox IPC | [Zig Kernel Baseline](subsystems/firmware/zig-kernel.md) |
| **CLINT timer & software IRQ** | Core-domain Avalon-MM `MSIP`/`MTIME`/`MTIMECMP` at `0x20200` wired to `irq_software` / `irq_timer` | [CLINT Contract](features/clint.md) |
| **Build & verification** | `uv` + `ingrid` CLI (`pybuild/` + `build.py`) → Ninja, Bender HDL source sets, Swim Spade builds, Verilator/Questa cocotb, standalone Verilator ↔ Rust HPS E2E sim (`ingrid build/test hps-sim`), Sphinx docs | [Build System](getting-started/build-system.md) |

## Documentation Map

### Getting Started
- [Repository Layout](getting-started/repo-layout.md) — Directory structure, commands, cocotb notes, and JTAG bring-up.
- [Toolchain Setup](getting-started/toolchain-setup.md) — Open-source installs and manual Quartus/Questa setup.
- [Build System](getting-started/build-system.md) — Typed Python config (`build.py` / `pybuild/`), Ninja graph, Bender, Swim, and SD-image builds.

### Architecture & Ingrid Core
- [System Overview](architecture/system-overview.md) — High-level RV64IM SoC architecture, ownership boundaries, and roadmap.
- [Memory & IRQ Map](architecture/memory-and-irq-map.md) — Core and HPS address spaces, BRAM layout, and interrupt routing.
- [Ingrid Core Overview](core-overview/index.md) — Guided visual walkthrough of the core microarchitecture, Avalon-MM signaling, Platform Designer/HPS boundaries, and per-component reference pages.

### Subsystems
- **Spade Core:** [Workspace & Simulation](subsystems/spade-core/workspace-and-sim.md) · [M-mode Traps & Interrupts](subsystems/spade-core/m-mode-traps.md) · [RV64M Extension](subsystems/spade-core/rv64m-extension.md)
- **RTL & Verification:** [Dual-Port RAM (`ingrid_dpram`)](subsystems/rtl/dpram.md) · [Portable Avalon-MM Verification](subsystems/rtl/avalon-verification.md)
- **Platform Designer & IP:** [GHRD Baseline](subsystems/platform-designer/ghrd-baseline.md) · [HPS Platform Baseline](subsystems/platform-designer/hps-platform-baseline.md)
- **HPS (ARM Cortex-A9):** [HPS Linux & SD Image Notes](subsystems/hps/linux-and-sd-image.md) (and `hps/README.md`)
- **Soft-Core Firmware (Zig):** [Zig Firmware Tree](subsystems/firmware/zig-firmware.md) · [Zig Kernel Baseline](subsystems/firmware/zig-kernel.md) (and `sw/zig/README.md`, `sw/bootloader/README.md`, `kernel/README.md`)

### Cross-Cutting Features
- [HPS Boot Handoff](features/hps-boot-handoff.md) — BRAM layout, `ingrid_mailbox` doorbell, `WFI`, bootloader handoff, and HPS Rust API.
- [Fabric UART & Combined IRQ](features/fabric-uart.md) — Non-16550 Avalon-MM UART, `clk_0`→`core_pll` IRQ CDC, and DE10-Nano header wiring.
- [CLINT (`mtime` / `mtimecmp` / `msip`)](features/clint.md) — Machine timer and software interrupts.

### History & Evolution
- [Development Changelog & Legacy Doc Index](history/changelog.md) — Chronological record of decisions, Fmax experiments, hardware bring-up logs, and mapping from legacy `docs/01`–`29` IDs.
