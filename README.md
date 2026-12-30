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
  - Opt-In SV Core: [Overview](rtl/sv_core/README.md) · [Interface & Implementation](docs/30-sv-core-interface.md) · [GHRD Integration & Comparison](docs/31-sv-core-integration-and-comparison.md)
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
uv run ingrid test sv-core --sim verilator  # opt-in from-scratch SV core unit/system/differential suites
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
encoding, and `ADDR_WIDTH=32` are separate. It implements RV64I, RV64M (all 13
multiply/divide instructions), Zicsr/MRET M-mode traps and interrupts, genuine
`WFI`, and core-domain Avalon-MM peripherals (`ingrid_uart` at `0x20100`,
`ingrid_clint` at `0x20200`). The HPS boot flow boots a Quartus-initialized
Zig bootloader from the shared 128 KiB BRAM, waits in `WFI`, validates an
HPS-submitted `BOOT` request through the `ingrid_mailbox` doorbell, and
transfers to the payload. The Zig soft-core firmware and Rust HPS boundary
library/CLI remain separate workflows (Zig stays outside Cargo); see
[System Overview](docs/architecture/system-overview.md),
[HPS Boot Handoff](docs/features/hps-boot-handoff.md), and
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
ninja -f build/build.ninja ghrd-bitstream          # opt-in reviewed GHRD baseline (Spade core)
ninja -f build/build.ninja ghrd-bitstream-sv-core  # opt-in SV-core GHRD variant (build/ghrd-sv-core/)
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
[2026-12-26 Board Evidence](docs/history/bringup-log/28-hps-uart-board-evidence.md)
for the latest verified hardware state.
