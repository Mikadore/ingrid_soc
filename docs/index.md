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
| **Spade RV64IMACSU core & L1 cache** (`src/`) | RV64IMACSU + `Zicsr` + `Zicntr` (`cycle`/`time`/`instret`) + `Zihpm` (**0-mapped**: `mhpmcounter3..31`, `hpmcounter3..31`, `mhpmevent3..31` hardwired `0`) + `Zifencei` (`FENCE.I`) + `Zba`/`Zbb`/`Zbs` + `Zcb` + `Zicbom` v1.0 (`cbo.{inval,clean,flush}`) + `Zicboz` v1.0 (`cbo.zero`, `menvcfg`/`senvcfg.{CBIE,CBCFE,CBZE}`) + `Zicond` v1.0 (`czero.{eqz,nez}`) + `Zicbop` + `Zihintntl` + `Zihintpause` + `Zimop` + `Zcmop` + **`Sstc` v1.0** (`stimecmp` `0x14D`, `menvcfg.STCE`) + **`Svpbmt` v1.0** (`menvcfg.PBMTE`, leaf PTE `[62:61]` `PMA`/`NC`/`IO` with hardware L1 bypass & `IO` ordering), M/S/U modes + **integrated Bare/Sv39 MMU** (`src/mmu.spade`, `satp`, `SFENCE.VMA`, 16-entry TLB, `Svade`, `MPRV`/`MXR`/`SUM`/`TVM`) + `medeleg`/`mideleg` + 8-entry PMP, genuine `WFI`, single Avalon-MM master, 16 KiB direct-mapped write-through unified L1 DDR cache (`ingrid_cache_l1_v0`), configurable `core_pll` clock (**80 MHz default**, closed at `82.39 / 83.09 MHz` 4-corner STA, `TNS = 0.000 ns`; `Sstc` + `Svpbmt` verified in Verilator/`hps-sim`/QSys torture/4-corner STA, live silicon bring-up pending) | [Ingrid Core Overview](core-overview/index.md), [Sv39 MMU](core-overview/mmu-sv39.md), [CSR & Traps / HPM Roadmap](core-overview/csr-and-traps.md), [S-Mode & M-Monitor](features/s-mode-and-monitor.md), [DDR3 & L1 Cache](features/ddr3-and-l1-cache.md), [M-mode traps](subsystems/spade-core/m-mode-traps.md), [RV64M](subsystems/spade-core/rv64m-extension.md) |
| **Platform Designer / GHRD** (`platform/ghrd/`) | Split 32 KiB dual-port `onchip_memory2_0` (BRAM) + direct 256-bit 64 MiB DDR3 carveout (`f2h_sdram0`, `0x8000_0000` ↔ `0x3000_0000`), `ingrid_spade_core`, `ingrid_bringup` (4-bit drain stages), `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, standard SiFive `ingrid_plic` (`0x0C00_0000`, 4 sources, M/S contexts), dual-clock `ingrid_cache_ctrl` (`0x20300` / LW `0x9000`) | [GHRD Baseline](subsystems/platform-designer/ghrd-baseline.md), [Memory & IRQ Map](architecture/memory-and-irq-map.md), [PLIC](features/plic.md), [DDR3 & L1 Cache](features/ddr3-and-l1-cache.md) |
| **HPS boot handoff, OpenSBI, UIO IRQ, warm restart & UART** | Quartus-initialized Zig bootloader (32 KiB BRAM) supporting triple-stage **OpenSBI v1.6** (`fw_jump.bin` @ `0x8000_0000` + `ingrid.dtb` @ `0x801F_0000` + `kernel-opensbi.bin` @ `0x8020_0000`) plus legacy M/S DDR3 payloads with pre-jump `CACHE_CTRL.CMD.INVAL_ALL`, shadow-latching doorbell mailbox (`f2h_irq0[3]` / SPI `43` UIO IRQ), repeatable `ingrid_bringup` warm core restart (6 low-bus barriers incl. PLIC + DDR drain/inval), Rust `ingrid-hps` UIO library/CLI (`ghrd-bram`, `ingrid-mbox`, `ingrid-ddr`, `ingrid-cache`), bidirectional fabric UART TX/RX on Arduino D0 (`PIN_AG13`) / D2 (`PIN_AG10`) | [HPS Boot Handoff](features/hps-boot-handoff.md), [OpenSBI Board Runbook](getting-started/opensbi-board-runbook.md), [Fabric UART](features/fabric-uart.md), [2026-12-26 Board Evidence](history/bringup-log/28-hps-uart-board-evidence.md), [2026-12-30 50 MHz Bring-Up](history/bringup-log/30-50mhz-single-source-clock-bringup.md), [2026-12-30 UIO IRQ & Warm Restart Bring-Up](history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md), [2026-12-30 DDR3 & S-Mode Bring-Up](history/bringup-log/32-ddr3-smode-rv64imacsu-bringup.md), [2026-12-31 Sv39 + PLIC + OpenSBI Bring-Up](history/bringup-log/37-sv39-plic-opensbi-board-bringup.md) |
| **Standalone Zig S-mode kernel (`kernel/`)** | RV64IMAC+Zbb+Zicntr S-mode kernel: **OpenSBI + live Sv39 target** (`kernel-opensbi.bin` @ `0x8020_0000`: SBI v2.0 `DBCN`/`TIME`/`SRST`, dynamic FDT discovery, live `frame_alloc` + hardware Sv39 `mmu` activation, direct S-mode PLIC Context 1 `SEIP` for mailbox/UART RX, and bidirectional `INGRIPC1` v2 IPC) alongside legacy `--mode s` `satp=Bare` target (`kernel.bin` @ `0x8000_0000` behind BRAM M-monitor) | [Zig Kernel Baseline](subsystems/firmware/zig-kernel.md), [PLIC](features/plic.md), [S-Mode & M-Monitor](features/s-mode-and-monitor.md) |
| **Buildroot RV64IMAC Linux 6.12 LTS (`platform/linux-rv64/`)** | Strict soft-float `RV64IMAC`/`lp64` shared `musl` Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS + embedded BusyBox & CPython 3.14 (`.pyc`-only) initramfs (`~11.4 MiB` `Image`, zero FP/V instructions across `vmlinux`, `busybox`, and all target ELFs), synced Linux ISA (`Zba`/`Zbb`/`Zicbom`/`Zicboz`/`Svpbmt` + DT auto-detected `Sstc`/`Zicond`/`Zbs`/`Svvptc`), and native interrupt-driven `ingrid_uart` (`/dev/ttyING0`, PLIC Source 2, with `console=hvc0` retained for HPS shared-BRAM console) built via `uv run ingrid build linux-rv64`. Baseline 50 MHz static-BusyBox image verified on live DE10-Nano silicon (`c44bfc2`, `57 MiB` free RAM, `/bin/sh` in `20.1 s`); current 80 MHz CPython + `ttyING0` build requires a rebuilt 80 MHz `Svpbmt`+`Sstc` bitstream (live silicon re-bring-up pending) | [RV64 Linux Bring-Up Guide](getting-started/linux-rv64-bringup.md), [2026-12-31 Linux 6.12 Bring-Up Log](history/bringup-log/38-buildroot-linux-rv64-board-bringup.md) |
| **CLINT timer, software IRQ, `time` CSR & `Sstc`** | Core-domain Avalon-MM `MSIP`/`MTIME`/`MTIMECMP` at `0x20200` wired to `irq_software` / `irq_timer` plus direct `mtime_value` conduit feeding `Zicntr` `time` (`0xC01`) and `Sstc` `stimecmp` (`0x14D`, direct delegated `STIP`) | [CLINT Contract](features/clint.md) |
| **Build & verification** | `uv` + `ingrid` CLI (`pybuild/` + `build.py`) → Ninja, Bender HDL source sets, Swim Spade builds, Verilator/Questa cocotb, standalone Verilator ↔ Rust HPS E2E sim (`ingrid build/test hps-sim`), Sphinx docs | [Build System](getting-started/build-system.md) |

## Documentation Map

### Getting Started
- [Repository Layout](getting-started/repo-layout.md) — Directory structure, commands, cocotb notes, and JTAG bring-up.
- [Toolchain Setup](getting-started/toolchain-setup.md) — Open-source installs and manual Quartus/Questa setup.
- [Build System](getting-started/build-system.md) — Typed Python config (`build.py` / `pybuild/`), Ninja graph, Bender, Swim, and SD-image builds.
- [DE10-Nano DDR3 & S-Mode Acceptance Runbook](getting-started/ddr-acceptance-runbook.md) — Reproducible `/boot` backup/rollback, HighMem/UIO/F2SDRAM checks, 64 MiB `ddr-proof` diagnostic, S-mode kernel + `USB_TX_DATA` + warm-restart board acceptance, and 50 MHz timing margin gate.
- [DE10-Nano Sv39 + PLIC + OpenSBI On-Board Verification Runbook](getting-started/opensbi-board-runbook.md) — Supervised 4-corner 50 MHz Quartus STA, `ingrid-hps boot run --mode opensbi` / `core reboot --mode opensbi` staging, Pi Zero UART banner checks, and PLIC `SEIP` / IPC v2 verification.
- [Buildroot RV64IMAC Linux 6.12 LTS Bring-Up](getting-started/linux-rv64-bringup.md) — Pinned Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS `br2-external` build (`uv run ingrid build linux-rv64`), static soft-float ABI/ISA audit, canonical `PlatformMapConfig` Linux DTB (`Svpbmt`/`Sstc`/`Zicboz`/`Zicond`), and live DE10-Nano + Pi Zero interactive `/bin/sh` boot.

### Architecture & Ingrid Core
- [System Overview](architecture/system-overview.md) — High-level RV64IM SoC architecture, ownership boundaries, and roadmap.
- [Memory & IRQ Map](architecture/memory-and-irq-map.md) — Core and HPS address spaces, BRAM layout, and interrupt routing.
- [Unified Memory Model, PMAs, Ordering & Coherence](architecture/memory-model-and-coherence.md) — Authoritative living contract for PMAs, fault precedence, 16 KiB L1 cache, ISA ordering/`Zicbom`/`Zifencei`/`RV64A`, Cyclone V SDRAM inter-bank barriers, and HPS↔core coherence.
- [Ingrid Core Overview](core-overview/index.md) — Guided visual walkthrough of the core microarchitecture, Avalon-MM signaling, Platform Designer/HPS boundaries, and per-component reference pages (including the integrated [Sv39 MMU](core-overview/mmu-sv39.md)).

### Subsystems
- **Spade Core:** [Workspace & Simulation](subsystems/spade-core/workspace-and-sim.md) · [M-mode Traps & Interrupts](subsystems/spade-core/m-mode-traps.md) · [RV64M Extension](subsystems/spade-core/rv64m-extension.md)
- **RTL & Verification:** [Dual-Port RAM (`ingrid_dpram`)](subsystems/rtl/dpram.md) · [Portable Avalon-MM Verification](subsystems/rtl/avalon-verification.md)
- **Platform Designer & IP:** [GHRD Baseline](subsystems/platform-designer/ghrd-baseline.md) · [HPS Platform Baseline](subsystems/platform-designer/hps-platform-baseline.md)
- **HPS (ARM Cortex-A9):** [HPS Linux & SD Image Notes](subsystems/hps/linux-and-sd-image.md) (and `hps/README.md`)
- **Soft-Core Firmware (Zig):** [Zig Firmware Tree](subsystems/firmware/zig-firmware.md) · [Zig Kernel Baseline](subsystems/firmware/zig-kernel.md) (and `sw/zig/README.md`, `sw/bootloader/README.md`, `kernel/README.md`)

### Cross-Cutting Features
- [HPS Boot Handoff](features/hps-boot-handoff.md) — Split BRAM/DDR3 boot layout, `ingrid_mailbox` doorbell, `WFI`, bootloader handoff, and HPS Rust API.
- [Supervisor Mode, Legacy M-Monitor & M→S Event Queue](features/s-mode-and-monitor.md) — M/S/U delegation, 8-entry PMP confinement, legacy `--mode s` resident M-monitor SBI `ECALL`s, and `m2s_events` (`USB_TX_DATA` / `UART_RX`).
- [DDR3 Main Memory & Unified L1 Cache](features/ddr3-and-l1-cache.md) — `ingrid_cache_l1_v0` (16 KiB direct-mapped write-through unified L1) contract, `f2h_sdram0` translation, Cyclone V bank ordering, `ingrid_cache_ctrl`, and single-hart RV64A atomicity boundary.
- [Physical-Frame Allocator Exercise](features/frame-allocator-exercise.md) — Locked `kernel/src/frame_alloc.zig` public interface, stubbed post-acceptance exercise, and host-side contract test suite (`kernel/src/frame_alloc_test.zig`).
- [Fabric UART & Combined IRQ](features/fabric-uart.md) — Non-16550 Avalon-MM UART, `clk_0`→`core_pll` IRQ CDC, and DE10-Nano header wiring.
- [CLINT (`mtime` / `mtimecmp` / `msip`)](features/clint.md) — Machine timer and software interrupts.
- [Platform-Level Interrupt Controller (PLIC)](features/plic.md) — Standard SiFive PLIC (`0x0C00_0000`, 4 sources, M/S contexts, level-triggered claim/complete gateway).
- [Variable-Mode HDMI Framebuffer Shell (`ingrid_hdmi`)](features/hdmi-text-console.md) — Dual-clock 32 KiB Cell Framebuffer RAM (`0x28000`), 4 KiB runtime-loadable native 8×16 Video Font RAM (`0x24000`, pre-initialized ASCII/CP437), programmable mode/timing CSRs (`0x20400..0x205FF`), Cyclone V `altera_pll_reconfig` (`0x20600`) for 480p60/SVGA/XGA/720p60/1080p60, mode-aware autonomous ADV7513 I2C init, and PLIC Source 3 IRQ.

### History & Evolution
- [Development Changelog & Legacy Doc Index](history/changelog.md) — Chronological record of decisions, Fmax experiments, hardware bring-up logs, and mapping from legacy `docs/01`–`29` IDs (including [ADR-35: Sv39 MMU Architecture & Contract](history/decisions/35-sv39-mmu-architecture-and-contract.md), [Experiment 36: Memory, Cache & 50 MHz Timing Lessons](history/experiments/36-memory-cache-and-50mhz-timing-lessons.md), [Experiment 39: Sv39 Fmax Optimization](history/experiments/39-sv39-fmax-optimization.md), and [Experiment 40: 80 MHz Core Fmax, Integrated HDMI & Live Board Benchmarks](history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md)).
