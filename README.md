# Ingrid SoC

Ingrid is a custom 64-bit RISC-V (`RV64IMACSU` + Sv39) soft-core System-on-Chip targeting the **Terasic DE10-Nano** (Altera Cyclone V SoC, `5CSEBA6U23I7`).

The processor core, cache, and core-domain peripherals are written from scratch in [Spade](https://spade-lang.org/) and integrated with the Cyclone V hardened ARM Cortex-A9 HPS through Platform Designer (QSys) and Quartus Prime Lite `25.1std.0`. The repository also contains freestanding **Zig** soft-core firmware and an S-mode kernel, a **Rust** Linux userspace HAL/CLI for the HPS (`ingrid-hps`), a C++20/Verilator HPS-to-fabric simulator (`ingrid_fabric_sim`), a pinned **Buildroot / Linux 6.12 LTS** RV64 target, and a typed **Python + Ninja** build and verification flow.

On live DE10-Nano silicon at 50 MHz, the soft core boots mainline **OpenSBI v1.6** and **Linux 6.12.91 LTS** (soft-float `RV64IMAC`, static musl BusyBox) under hardware Sv39 virtual memory to an interactive user-mode shell, with repeatable HPS-driven warm core restarts over Linux UIO.

---

## Verified Milestones & Evidence

Each milestone below states the exact level verified. Passing lint, simulation, or Quartus static timing analysis is not treated as hardware bring-up.

| Milestone | Verification Level | Key Numbers & Artifacts | Evidence |
|---|---|---|---|
| **Buildroot + Linux 6.12.91 LTS boot** | Live DE10-Nano silicon (`c44bfc2`, 50 MHz, ASM `0x03DE433E`) | Boots OpenSBI v1.6 -> Linux 6.12.91 LTS (`2.59 MiB` `Image`) -> interactive BusyBox `/bin/sh` over `hvc0` in `20.1 s`; live Sv39 (`60,500 KiB / 65,536 KiB` available, `57 MiB` free RAM); `2,587` `riscv-timer` IRQs; `0` cache/DDR errors | [Bring-Up Log 38](docs/history/bringup-log/38-buildroot-linux-rv64-board-bringup.md) |
| **OpenSBI v1.6, Sv39 MMU, SiFive PLIC & Zig S-mode kernel** | Live DE10-Nano silicon (`c44bfc2`, 50 MHz) + 4-corner Quartus STA | Zero-JTAG U-Boot RBF load (`boot.scr`); live hardware Sv39 (`satp = 0x8000000000080040`); direct S-mode PLIC Context 1 `SEIP` (UART RX + Mailbox IPC v2); GIC SPI `43` UIO interrupts; DDR3 canary persisted across 8 warm-reboot epochs | [Bring-Up Log 37](docs/history/bringup-log/37-sv39-plic-opensbi-board-bringup.md) |
| **80 MHz Core Fmax, Variable HDMI & Live CoreMark** | Live DE10-Nano silicon (`1ddc25e`, `79.990 MHz` calibrated clock, ASM `0x04B0F110`) + 4-corner Quartus STA + full Verilator/`hps-sim` E2E | Slow `100 C` / `-40 C`: **`81.87 / 82.22 MHz`** (`+0.285 / +0.338 ns` @ 80 MHz, `TNS = 0.000 ns` all 4 corners, core `-10.5%` ALMs); live CoreMark v1.02 (`>= 10 s`, 6/6 validated): **25.95 CoreMark** (`0.324 CM/MHz`, `8.80 CPI`) M-mode and **25.70 CoreMark** (`0.321 CM/MHz`, `8.89 CPI`) S-mode (**1.60x** vs. 50 MHz L1, **3.79x** vs. uncached); peak DDR3 copy `35.98 MiB/s` | [Experiment 40](docs/history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md) |
| **16 KiB Unified L1 Cache (`ingrid_cache_l1_v0`) & 50 MHz Baseline** | Live DE10-Nano silicon (`5d2c689`, `49.997 MHz` calibrated clock) | EEMBC CoreMark v1.02 (`>= 10 s`, 6/6 validated, 0-cycle spread): **16.27 CoreMark** (`0.325 CM/MHz`, `8.78 CPI`) in M-mode and **16.11 CoreMark** (`0.322 CM/MHz`, `8.86 CPI`) in S-mode (**2.37x** vs. uncached DDR3); L1-resident DDR3 reads at `16.85 MiB/s`; `+17` M10Ks (`0` MLABs) | [Experiment 34](docs/history/experiments/34-l1-cache-v0-board-results.md) |
| **Variable-Mode HDMI Shell & Loadable M10K Font RAM (`ingrid_hdmi`)** | 4-corner Quartus STA (`1ddc25e`) + Verilator cocotb + `hps-sim` E2E *(live monitor bring-up pending)* | Programmable timing + 5 presets (`480p60`/`SVGA`/`XGA`/`720p60`/`1080p60`), Fractional-N `hdmi_pll` + `altera_pll_reconfig` (`92.33 / 90.68 MHz` STA), mode-aware ADV7513 I2C FSM, dual-clock 32 KiB Cell RAM + 4 KiB MIF-initialized loadable 8x16 Font RAM (`CAPS = 0x7D0001`), PLIC Source 3 VSYNC IRQ | [Variable-Mode HDMI Shell](docs/features/hdmi-text-console.md) |
| **HPS <-> Fabric E2E & RTL Regression Suites** | Verilator (`5.054`) + Questa-Altera Starter (`2025.2`, license-gated) + `pytest` + `cargo test` | Cocotb unit/core/peripheral/QSys-interconnect suites; standalone C++20 Verilator simulator driven by the unmodified Rust `ingrid-hps` library and CLI over a Unix socket (`verilator_e2e`, `verilator_cli_e2e`) | [Build System](docs/getting-started/build-system.md) |

<details>
<summary>Verbatim DE10-Nano serial capture: OpenSBI v1.6 -> Linux 6.12.91 LTS -> interactive BusyBox shell (50 MHz, Bring-Up Log 38)</summary>

```text
OpenSBI v1.6
Platform Name               : Ingrid RV64IMACSU SoC (DE10-Nano, Linux 6.12)
Platform HART Count         : 1
Platform Timer Device       : ingrid_clint_timer @ 50000000Hz
Platform Console Device     : ingrid_uart
Boot HART Base ISA          : rv64imac
Boot HART ISA Extensions    : zicntr,zihpm,zicbom
Boot HART PMP Count         : 8
...
[    0.000000] Linux version 6.12.91-ingrid (riscv64-buildroot-linux-musl-gcc.br_real (Buildroot 2026.02.3) 14.3.0) #6
[    0.000000] SBI specification v2.0 detected
[    0.268522] ASID allocator disabled (0 bits)
[    0.303963] Memory: 60500K/65536K available (1234K kernel code, 257K rwdata, 459K rodata, 693K init, 200K bss, 4168K reserved)
[    4.290971] riscv-plic: interrupt-controller@c000000: mapped 4 interrupts with 1 handlers for 2 contexts.
[    7.596327] printk: legacy console [hvc0] enabled
[   20.095739] Run /init as init process

ingrid-rv64:~# uname -a
Linux ingrid-rv64 6.12.91-ingrid #6 Thu Dec 31 04:40:29 CET 2026 riscv64 GNU/Linux
ingrid-rv64:~# cat /proc/cpuinfo
processor	: 0
hart		: 0
isa		: rv64imac_zicbom_zicntr_zicsr_zifencei_zihintntl_zihintpause_zihpm_zimop_zca_zcb_zcmop_zba_zbb_zbs
mmu		: sv39
ingrid-rv64:~# free -m
              total        used        free      shared  buff/cache   available
Mem:             61           3          57           1           1          55
ingrid-rv64:~# cat /proc/interrupts
           CPU0
  5:       2587  RISC-V INTC   5 Edge      riscv-timer
```

Full logs, SHA-256 inventories, and static ISA/ABI audits are recorded in [Bring-Up Log 38](docs/history/bringup-log/38-buildroot-linux-rv64-board-bringup.md).

</details>

---

## Architecture

```mermaid
flowchart TB
    subgraph HPS["ARM Cortex-A9 HPS (Linux 6.18.68)"]
        CLI["ingrid-hps Rust HAL & CLI (UIO)"]
        LWHPS["h2f_lw_axi_master (0xFF20_0000)"]
        SDRAM["HPS DDR3 Carveout (64 MiB @ 0x3000_0000, f2h_sdram0)"]
        GIC["GIC f2h_irq0[3] (SPI 43 / ID 75)"]
        CLI --> LWHPS
        CLI --> SDRAM
        GIC --> CLI
    end

    subgraph CLK50["50 MHz Fabric Domain (clk_0)"]
        MMB["mm_bridge_0"]
        BRINGUP["ingrid_bringup (0x7000)"]
        MBOX["ingrid_mailbox (HPS 0x8000 / Core 0x20000)"]
        BRAM["onchip_memory2_0 (32 KiB Dual-Port BRAM)"]
        I2C["ingrid_adv7513_i2c (50 kHz)"]
        LWHPS --> MMB
        MMB --> BRINGUP
        MMB --> MBOX
        MMB --> BRAM
        MBOX --> GIC
    end

    subgraph CLKCORE["Core Domain (core_pll, 80 MHz default)"]
        CORE["ingrid_spade_core + ingrid_cache_l1_v0 (16 KiB WT)"]
        UART["ingrid_uart (0x20100)"]
        CLINT["ingrid_clint (0x20200)"]
        CCTRL["ingrid_cache_ctrl (0x20300 / HPS 0x9000)"]
        PLIC["ingrid_plic (0x0C00_0000, 4 src, M/S ctx)"]
        HDMI["ingrid_hdmi (0x20400 CSR + 0x20600 PLL Reconf + 0x24000 Font + 0x28000 Cell)"]

        CORE --> BRAM
        CORE --> MBOX
        CORE --> UART
        CORE --> CLINT
        CORE --> CCTRL
        CORE --> PLIC
        CORE --> HDMI
        CORE -->|"256-bit avm_ddr"| SDRAM
        MMB --> CCTRL
        BRINGUP -->|"release / warm restart"| CORE
        MBOX -->|"CDC irq src[1]"| PLIC
        UART -->|"src[2]"| PLIC
        HDMI -->|"src[3]"| PLIC
        PLIC -->|"MEIP / SEIP"| CORE
        CLINT -->|"MSIP / MTIP"| CORE
    end

    subgraph CLKPIX["Pixel Domain (Fractional-N hdmi_pll, 74.25 MHz boot / dynamic reconfig)"]
        PIX["ingrid_hdmi_timing + ingrid_hdmi_pixel_gen -> ADV7513"]
        HDMI --> PIX
        I2C --> PIX
    end
```

### Technical Summary

| Subsystem | Implementation |
|---|---|
| **Target FPGA** | Terasic DE10-Nano, Altera Cyclone V SoC (`5CSEBA6U23I7`), Quartus Prime Lite `25.1std.0` |
| **Processor Core** | Multi-cycle RV64 soft core in Spade (`src/main.spade`); `XLEN = 64`, `INSTR_WIDTH = 16/32`, `ADDR_WIDTH = 32`; 2-bank M10K `regfile_sync` |
| **ISA & Privilege** | `RV64IMACSU` + `Zicsr`, `Zicntr`, `Zihpm` (0-mapped), `Zifencei`, `Zba`, `Zbb`, `Zbs`, `Zcb`, `Zicbom`, `Zicbop`, `Zicboz`, `Zicond`, `Zihintntl`, `Zihintpause`, `Zimop`, `Zcmop`, `Sstc` v1.0 (`stimecmp`), `Svpbmt` v1.0 (`PMA`/`NC`/`IO`), `Svvptc` v1.0; M/S/U modes, `medeleg`/`mideleg`, genuine `WFI` |
| **MMU & Protection** | Integrated Bare / Sv39 MMU (`src/mmu.spade`, `Svade` + `Svpbmt` with true L1 bypass/`IO` ordering + `Svvptc` v1.0 zero negative/non-leaf caching, 16-entry FF TLB, `SFENCE.VMA`, `ASIDLEN = 0`) and 8-entry PMP (`pmp_access_allowed_pa32`) |
| **Memory Hierarchy** | 32 KiB dual-port M10K BRAM (`0x0000_0000..0x0000_7FFF`, uncached, shared with HPS); 16 KiB direct-mapped write-through unified L1 (`src/cache_l1_v0.spade`, `512 x 32 B`) over 64 MiB DDR3 carveout (`0x8000_0000..0x83FF_FFFF` <-> HPS `0x3000_0000..0x33FF_FFFF`, 256-bit `f2h_sdram0` with Cyclone V bank-ordering tracking) |
| **Peripherals** | SiFive-compatible PLIC (`0x0C00_0000`, 4 sources, M/S contexts), CLINT (`0x20200`, `msip`/`mtime`/`mtimecmp`), non-16550 Fabric UART (`0x20100`, 115200 8N1 on DE10-Nano Arduino D0/D2), shadow-latching HPS Mailbox (`0x20000`), Bring-Up/Warm-Restart controller (`0x7000` HPS), dual-clock Cache Control (`0x20300` / `0x9000` HPS), variable-mode HDMI framebuffer shell (`0x20400` CSRs / `0x20600` `altera_pll_reconfig` / `0x24000` 4 KiB M10K Font RAM / `0x28000` 32 KiB Cell RAM) |
| **Firmware & OS Stack** | Quartus-initialized Zig bootloader in BRAM (`sw/bootloader/`), freestanding Zig S-mode kernel (`kernel/`), OpenSBI v1.6 (`platform/generic` + Ingrid FDT drivers), Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS (`platform/linux-rv64/`), Rust `ingrid-hps` UIO HAL/CLI (`hps/`) |
| **Build & Map Single Source** | Declarative platform/register map in `build.py` (`PlatformMapConfig`) -> `pybuild/mapgen.py` generates synchronized SystemVerilog packages, C headers, linker scripts, Rust/Zig constants, DTB, and Markdown tables into a Ninja graph |

---

## Repository Layout

| Path | Contents |
|---|---|
| `src/` | Active Spade RTL (`main.spade`, `mmu.spade`, `pmp.spade`, `cache_l1_v0.spade`, `alu.spade`, `bitmanip.spade`, `csr.spade`, `regfile.spade`, `uart.spade`, `clint.spade`, `hdmi_*.spade`, `adv7513_i2c.spade`); root `swim.toml`/`swim.lock` |
| `rtl/` | Reusable SystemVerilog components (`ingrid_dpram`, Avalon/AXI fixtures, smoke designs) and archived comparison RTL, ordered via `Bender.yml` |
| `platform/ghrd/` | DE10-Nano Platform Designer system (`soc_system.qsys`), Quartus constraints (`.qsf`/`.sdc`), and custom QSys IP wrappers (`ip/ingrid_*`) |
| `platform/linux-rv64/` | Pinned Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS `br2-external` configuration and static ABI/ISA audit scripts |
| `sw/`, `kernel/` | Freestanding Zig `0.17.1` soft-core library, BRAM bootloader, DDR3 payloads/diagnostics, and S-mode Zig kernel |
| `hps/` | Rust Cargo workspace (`ingrid-hps` library and CLI, cross-compiled to `armv7-unknown-linux-musleabihf`) |
| `sim/` | Cocotb unit/core/IP testbenches (`sim/test/`) and standalone C++20 Verilator HPS-to-fabric simulator (`sim/verilator/`, CMake + Conan 2) |
| `build.py`, `pybuild/` | Typed Python project configuration, register-map generator, tool discovery, and Ninja graph emitter (`ingrid` CLI) |
| `docs/`, `docs-site/` | Pure GitHub-Flavored Markdown documentation (living docs + immutable history logs) and Sphinx HTML staging config |

---

## Quick Start

### 1. Open-source simulation & software flow (no Quartus required)

Prerequisites: `uv`, `ninja`, `verilator`, `qemu-system-riscv32`, and Rust `cargo` (for one-time Bender/Swim installs and the HPS workspace).

```bash
uv sync                                   # Python environment (cocotb 2.0.1, typer, rich, pytest)
uv sync --group docs                      # Optional: Sphinx documentation build
toolchain/install-bender.sh               # Bender 0.31.0 -> build/tools/
toolchain/install-swim.sh                 # Swim 0.21.0 -> build/tools/
toolchain/install-zig.sh                  # Pinned Zig 0.17.1 for soft-core firmware
toolchain/install-rust.sh                 # Rust stable + armv7-unknown-linux-musleabihf

uv run ingrid doctor                      # Check required vs. optional tools
uv run ingrid test                        # RTL lint + cocotb smoke + QEMU + Rust HPS tests
uv run ingrid build spade                 # Spade -> build/spade.sv + build/spade.quartus.sv
uv run ingrid test spade --sim verilator  # Cocotb suites against the generated Spade core & units
uv run ingrid test hps-sim                # C++20 Verilator fabric sim <-> Rust ingrid-hps E2E
uv run ingrid lint cpp                    # Strict C++20 warnings, clang-tidy, clang-format, cppcheck
uv run ingrid build firmware              # Zig bootloader, payloads, and S-mode kernel
uv run ingrid build hps                   # Cross-compile ARM Cortex-A9 ingrid-hps binary
uv run ingrid build linux-rv64            # Buildroot RV64IMAC Linux 6.12 LTS Image + ISA audit
uv run ingrid build docs                  # Build Sphinx HTML docs under build/docs/html/
```

### 2. Quartus synthesis & bitstream flow (DE10-Nano)

Requires Quartus Prime Lite `25.1std.0` (with bundled 64-bit Questa-Altera Starter); see [Toolchain Setup](docs/getting-started/toolchain-setup.md).

```bash
./toolchain/install-quartus.sh                     # Headless install from downloaded tar
source toolchain/env-quartus.sh                    # QUARTUS_ROOTDIR / QUESTA_HOME / SALT env
uv run ingrid graph soc                            # Generate Ninja graph and inspect targets

ninja -f build/build.ninja platform-generate       # QSys generation + staged Spade RTL & HEX
ninja -f build/build.ninja ghrd-bitstream          # Full sign-off compile, SOF, and 4-corner STA
ninja -f build/build.ninja ghrd-rbf                # Compressed SOF -> RBF for U-Boot FPGA load
ninja -f build/build.ninja ghrd-bitstream-fast     # Fast dev compile (FAST FIT, skips STA)
ninja -f build/build.ninja ghrd-update-mif         # Refresh bootloader HEX in SOF without refit (~20 s)
uv run ingrid test smoke --sim questa              # Run cocotb smoke suite under Questa
```

### 3. Source-built HPS Linux SD image

```bash
uv run ingrid sources fetch linux                  # Pinned v6.18.68
uv run ingrid sources fetch uboot                  # Pinned v2026.07
sudo toolchain/install-qemu-binfmt.sh              # One-time armhf binfmt registration
uv run ingrid build linux                          # U-Boot + ARM HPS Linux kernel + modules
uv run ingrid build sd-image                       # Debian rootfs + build/image/ingrid-de10-nano-sd.img
```

First-boot credentials are read from git-ignored `ingrid.local.toml` (no default credentials are committed). Neither the CLI nor Ninja ever flashes an SD card or programs the FPGA implicitly; board deployment remains an explicit manual step.

---

## Current Limitations & Roadmap

- **Multi-cycle microarchitecture:** The current core is a single-issue, non-pipelined multi-cycle FSM (`7.00 CPI` on aligned ALU/branch loops; `8.80–8.89 CPI` on CoreMark at 80 MHz with the 2-stage multiplier). Pipelining and a write-back / set-associative L1 cache (`v1`) are future architecture work.
- **Single-hart atomics & memory model:** `RV64A` (`Zaamo` + `Zalrsc`) is implemented for a single hart; multi-hart coherence is out of scope.
- **HDMI bring-up in progress:** `ingrid_hdmi` (4 KiB loadable M10K 8x16 font RAM, variable modes, and Fractional-N `hdmi_pll` reconfiguration) closes 4-corner Quartus STA at `92.33 / 90.68 MHz` (covering 480p60–720p60) and passes Verilator cocotb and `hps-sim` E2E tests; physical DE10-Nano monitor bring-up and 1080p60 (`148.5 MHz`) pixel-pipeline closure are pending.
- **Zig S-mode kernel scope:** Live `frame_alloc`, hardware Sv39 identity mapping, PLIC `SEIP`, and Mailbox IPC v2 work on hardware; higher-half kernel mappings and Sv39-isolated U-mode user processes in the Zig kernel remain deferred (Linux 6.12 already exercises full S/U Sv39 paging).
- **Compile-time iteration on Quartus Lite:** Because Quartus Prime Lite disables Design Partitions (`IGNORE_PARTITIONS ON`), every RTL edit triggers a flat compile of the full GHRD (`~13 min` wall time on this host: `~6 min` Fitter, `~5.7 min` Analysis & Synthesis, `~1 min` 4-corner STA). Pure Spade edits already skip the `~90 s` `qsys-generate` step, and bootloader edits use `quartus_cdb --update_mif` (`~20 s`).

---

## Documentation

All documentation under `docs/` is pure GitHub-Flavored Markdown and also builds into a Sphinx HTML site (`build/docs/html/`) via `uv run ingrid build docs`:

- **Overview & Navigation:** [Documentation Index](docs/index.md) · [Core Overview](docs/core-overview/index.md) · [System Architecture](docs/architecture/system-overview.md) · [Memory & IRQ Map](docs/architecture/memory-and-irq-map.md) · [Memory Model & Coherence](docs/architecture/memory-model-and-coherence.md)
- **Getting Started & Runbooks:** [Repo Layout](docs/getting-started/repo-layout.md) · [Toolchain Setup](docs/getting-started/toolchain-setup.md) · [Build System](docs/getting-started/build-system.md) · [OpenSBI Board Runbook](docs/getting-started/opensbi-board-runbook.md) · [Linux RV64 Bring-Up Guide](docs/getting-started/linux-rv64-bringup.md)
- **Subsystems & Features:** [Spade Workspace & Sim](docs/subsystems/spade-core/workspace-and-sim.md) · [GHRD Baseline](docs/subsystems/platform-designer/ghrd-baseline.md) · [HPS Boot Handoff](docs/features/hps-boot-handoff.md) · [DDR3 & L1 Cache](docs/features/ddr3-and-l1-cache.md) · [PLIC](docs/features/plic.md) · [CLINT](docs/features/clint.md) · [Fabric UART](docs/features/fabric-uart.md) · [HDMI Framebuffer Shell](docs/features/hdmi-text-console.md) · [HPS Linux & SD Image](docs/subsystems/hps/linux-and-sd-image.md) · [Rust `ingrid-hps`](hps/README.md) · [Zig Firmware](docs/subsystems/firmware/zig-firmware.md) · [Zig Kernel](kernel/README.md)
- **Immutable History & Evidence:** [Development Changelog](docs/history/changelog.md) · [Exp 34 — L1 Cache & CoreMark](docs/history/experiments/34-l1-cache-v0-board-results.md) · [Exp 39 — Cyclone V >60 MHz Fmax](docs/history/experiments/39-sv39-fmax-optimization.md) · [Exp 40 — 80 MHz Fmax, Variable HDMI & Live CoreMark](docs/history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md) · [Bring-Up 37 — Sv39, PLIC & OpenSBI](docs/history/bringup-log/37-sv39-plic-opensbi-board-bringup.md) · [Bring-Up 38 — Linux 6.12 LTS Shell](docs/history/bringup-log/38-buildroot-linux-rv64-board-bringup.md)
