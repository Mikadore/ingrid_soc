# ingrid_soc_reborn

Reborn workspace for the `ingrid` custom RV64IM RISC-V SoC targeting the
Terasic DE10-Nano (Cyclone V SoC, `5CSEBA6U23I7`).

## Documentation

All documentation lives under `docs/` in pure GitHub-Flavored Markdown and can
also be built into a standalone Read the Docs-themed Sphinx HTML site
(`build/docs/html/`) via `uv run ingrid build docs`:

- **[Documentation Index](docs/index.md)** — Current system status and full navigation.
- **[Ingrid Core Overview](docs/core-overview/index.md)** — Guided visual walkthrough of the Spade RV64IM core, Avalon-MM signaling, Platform Designer/HPS boundaries, and component reference pages.
- **Getting Started:** [Repo Layout](docs/getting-started/repo-layout.md) · [Toolchain Setup](docs/getting-started/toolchain-setup.md) · [Build System](docs/getting-started/build-system.md)
- **Architecture:** [System Overview](docs/architecture/system-overview.md) · [Memory & IRQ Map](docs/architecture/memory-and-irq-map.md)
- **Subsystems:**
  - Spade Core: [Workspace & Sim](docs/subsystems/spade-core/workspace-and-sim.md) · [M-mode Traps](docs/subsystems/spade-core/m-mode-traps.md) · [RV64M](docs/subsystems/spade-core/rv64m-extension.md)
  - RTL: [Dual-Port RAM (`ingrid_dpram`)](docs/subsystems/rtl/dpram.md) · [Avalon Verification](docs/subsystems/rtl/avalon-verification.md) · [Reference RTL](rtl/ingrid/README.md)
  - Platform Designer / IP: [GHRD Baseline](docs/subsystems/platform-designer/ghrd-baseline.md) · [HPS Platform Baseline](docs/subsystems/platform-designer/hps-platform-baseline.md) · [Mailbox IP](platform/ghrd/ip/ingrid_mailbox/README.md)
  - HPS (ARM Cortex-A9): [HPS Linux & SD Image](docs/subsystems/hps/linux-and-sd-image.md) · [Rust `ingrid-hps` Library/CLI](hps/README.md)
  - Soft-Core Firmware (Zig): [Zig Firmware Tree](docs/subsystems/firmware/zig-firmware.md) · [`sw/zig` Library](sw/zig/README.md) · [Bootloader](sw/bootloader/README.md)
- **Features:** [HPS Boot Handoff](docs/features/hps-boot-handoff.md) · [Fabric UART & Combined IRQ](docs/features/fabric-uart.md) · [CLINT (`mtime`/`mtimecmp`/`msip`)](docs/features/clint.md)
- **History & Evolution:** [Development Changelog & Legacy `docs/01`–`29` Index](docs/history/changelog.md) (decisions, Fmax experiments, and DE10-Nano bring-up evidence logs)

## Quick start (open-source flow — all working today)

```bash
uv sync                                # python env (uv): cocotb 2.0.1, typer, rich
uv sync --group docs                   # optional: standalone Sphinx RTD docs build
toolchain/install-bender.sh            # pinned HDL dependency/source-set manager (cargo)
toolchain/install-swim.sh              # pinned Spade project/build tool (cargo)
toolchain/install-zig.sh               # pinned Zig firmware toolchain (soft core)
toolchain/install-rust.sh              # Rust + ARM Cortex-A9 musl target for HPS library/CLI
uv run ingrid doctor                   # tool/dependency report (required vs optional)
uv run ingrid test                     # lint + cocotb + QEMU + HPS CLI tests
uv run ingrid build spade              # Swim -> generated SystemVerilog under build/spade.sv
uv run ingrid test spade --sim verilator  # Cocotb against the generated Spade core & units
uv run ingrid test smoke --sim questa  # cocotb tests under Questa (license-gated)
uv run ingrid test hps                 # Rust HPS workspace check + behavioral tests
uv run ingrid build firmware           # Zig soft-core firmware images
uv run ingrid build hps                # Rust HPS library/CLI cross-build (ARM Cortex-A9)
uv run ingrid build docs               # Sphinx HTML docs under build/docs/html/
```

Requirements: `uv`, `ninja`, `verilator`, `qemu-system-riscv32`, and Rust
`cargo` for the one-time Bender/Swim installs and HPS workspace; the Zig
firmware toolchain and legacy xPack RISC-V GCC are vendored under `toolchain/`.
Bender 0.31.0 and Swim 0.21.0 install into ignored `build/tools/`. Python
remains the typed build configuration — the root `build.py` is the
authoritative project description, `pybuild/` holds the reusable build system,
and Ninja executes the generated graph; Bender supplies the ordered HDL source
sets. The repository root is itself a Swim project (`swim.toml` + `swim.lock`),
so the Spade LSP works from a plain editor window on the repo folder.

The RTL core (`src/main.spade`) is native RV64: `XLEN=64`, 32-bit instruction
encoding, and `ADDR_WIDTH=32` are separate. It implements `RV64IMACSU` +
`Zicsr`/`Zicntr`/`Zihpm` (0-mapped)/`Zifencei`/`Zba`/`Zbb`/`Zbs`/`Zcb`/
`Zicbom`/`Zicbop`/`Zicboz`/`Zicond`/`Zihintntl`/`Zihintpause`/`Zimop`/`Zcmop`,
an integrated Bare/Sv39 MMU (`src/mmu.spade`, 16-entry TLB, `SFENCE.VMA`),
8-entry PMP (`pmp_access_allowed_pa32`), a 2-bank M10K `regfile_sync` closing
`>60 MHz` Cyclone V Slow-corner STA (Experiment 39), a 16 KiB direct-mapped
write-through L1 cache (`src/cache_l1_v0.spade`) over 64 MiB DDR3
(`f2h_sdram0`), and core-domain Avalon-MM peripherals (`ingrid_uart` at
`0x20100`, `ingrid_clint` at `0x20200`, `ingrid_cache_ctrl` at `0x20300`, and
SiFive `ingrid_plic` at `0x0C00_0000`). The HPS boot flow boots a
Quartus-initialized Zig bootloader/M-monitor from the 32 KiB shared BRAM,
stages payloads or OpenSBI v1.6 + S-mode kernels / Buildroot RV64 Linux 6.12
LTS into the 64 MiB DDR3 carveout, validates an HPS-submitted `BOOT` request
through `ingrid_mailbox`, and supports repeatable warm core restarts. The Zig
soft-core firmware and Rust HPS boundary library/CLI remain separate workflows
(Zig stays outside Cargo); see
[System Overview](docs/architecture/system-overview.md),
[HPS Boot Handoff](docs/features/hps-boot-handoff.md),
[Linux RV64 Bring-Up](docs/getting-started/linux-rv64-bringup.md), and
[Zig Firmware Tree](docs/subsystems/firmware/zig-firmware.md).

## Vendor flow (one manual download required)

Quartus Prime Lite 25.1std + bundled Questa-Altera Starter (64-bit).
See [Toolchain Setup](docs/getting-started/toolchain-setup.md) for the exact
product/version/URL, then:

```bash
./toolchain/install-quartus.sh     # headless install from the downloaded tar
source toolchain/env-quartus.sh    # QUARTUS_ROOTDIR/QUESTA_HOME + SALT license env
uv run ingrid build soc            # headless Quartus compile -> SOF -> RBF (via ninja)
uv run ingrid graph soc            # QSys/HPS platform target + its blockers
ninja -f build/build.ninja ghrd-bitstream  # opt-in reviewed GHRD baseline
```

Programming the fabric over JTAG stays an explicit manual step
([Repo Layout](docs/getting-started/repo-layout.md)); nothing in the CLI ever
flashes or deploys implicitly. The [GHRD Baseline](docs/subsystems/platform-designer/ghrd-baseline.md)
records its provenance and verification boundaries.

## Source-built SD image

```bash
uv run ingrid sources fetch linux            # pinned v6.18.68 (mirror-aware)
uv run ingrid sources fetch uboot            # pinned v2026.07
sudo toolchain/install-qemu-binfmt.sh        # one-time armhf binfmt (reversible)
uv run ingrid build linux                    # U-Boot + kernel + modules
uv run ingrid build sd-image                 # + Debian rootfs + image file
uv run ingrid graph image                    # introspection + blockers
```

The image builds **from pinned sources** into `build/image/ingrid-de10-nano-sd.img`;
first-boot credentials come from the git-ignored `ingrid.local.toml` (see
[Build System](docs/getting-started/build-system.md) — no shared default
password is ever baked in). Flashing a physical card stays an explicit manual
step (`ingrid deploy` is an honest stub). Static image validation does not
establish a DE10-Nano boot; see
[Bring-Up Log 37 — Sv39, PLIC & OpenSBI v1.6 Silicon Bring-Up](docs/history/bringup-log/37-sv39-plic-opensbi-board-bringup.md)
and
[Bring-Up Log 38 — Buildroot RV64IMAC Linux 6.12 LTS Board Bring-Up](docs/history/bringup-log/38-buildroot-linux-rv64-board-bringup.md)
for the latest verified DE10-Nano silicon milestones (OpenSBI v1.6 → Sv39 Zig
kernel and interactive Buildroot BusyBox `/bin/sh` on live hardware), and
[Experiment 39 — Cyclone V Sv39 Fmax Optimization](docs/history/experiments/39-sv39-fmax-optimization.md)
for the latest `>60 MHz` 4-corner Quartus STA results.
