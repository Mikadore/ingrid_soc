# ingrid_soc_reborn

Reborn workspace for the `ingrid` custom RISC-V processor targeting the
Terasic DE10-Nano (Cyclone V SoC, 5CSEBA6U23I7).

- Docs index: `docs/01`–`07` (audit of old work, toolchain research +
  compat matrix, manual actions required, repo guide + porting plan,
  HPS Linux notes, build system, and RV64 architecture roadmap).
- [Next-stage sprint plan](docs/08-next-stage-sprint.md) covers the platform,
  core interface, verification, live deployment, and repository layout.
- [Portable Avalon-MM fixture verification](docs/09-portable-avalon-verification.md)
  documents the handwritten Avalon-MM cocotb target.
- [Spade workspace](docs/12-spade-workspace.md) documents the generated-HDL
  build edge, inactive slot shell, and dedicated Cocotb smoke target.
- [ARCHIVED Spade core SystemVerilog twin + historical Fmax comparison](docs/16-spade-core-sv-fmax.md)
  documents the archived hand-written SystemVerilog comparison artifact
  under `rtl/archive/spade_sv/`, its explicit opt-in verification route
  (`ingrid test spade-archive-sv`; excluded from default paths), and the
  preserved single-seed post-fit Fmax evidence with its scope and limits.
- [Registered ALU inputs](docs/17-registered-alu-inputs.md) documents the
  two-cycle execute experiment in the Spade core (registered ALU operands,
  operation and context) and its post-fit Fmax measurement: 44.78 →
  54.10 MHz on the core clock at one extra execute cycle per implemented
  instruction.
- [HPS boot handoff contract](docs/19-hps-boot-handoff.md), its
  [delivery/evidence report](docs/20-hps-boot-evidence.md), and the
  [DE10-Nano bring-up status report](docs/21-de10-nano-bringup-status.md)
  document the HPS-controlled boot milestone: the Quartus-initialized RV64
  bootloader, genuine WFI, the shadow-latching `ingrid_mailbox` doorbell
  peripheral, the bootloader/handoff contract, the reusable Rust HPS boundary
  library/CLI, and the first board bring-up results.
- [Bare-metal Rust payload bring-up](docs/22-rust-payload-bringup.md)
  records the pre-migration `sw/rust-payload/` target/toolchain setup
  (custom RV64I-only target, pinned nightly + `rust-src`, `build-std`,
  final-instruction audit), startup/linker/panic/memory-init behavior,
  simulation evidence, and UART console integration; the current Zig firmware
  tree supersedes it (docs/26).
- [Fabric Avalon-MM UART and combined IRQ contract](docs/23-uart.md)
  documents the non-16550 register map/FIFOs/fixed baud, the QSys UART
  component and 50→40 MHz IRQ clock-crosser integration, the combined
  `irq_external` source handling, and the DE10-Nano Arduino D0/D1 header
  wiring for a Pi Zero 2 W or external 3.3 V USB-UART adapter.
- [M-mode Fmax analysis](docs/24-m-mode-fmax.md) records the historical
  post-fit comparison of the M-mode trap/interrupt MVP, the critical-path
  change into CSR trap capture, and the separate 50 MHz-constrained build.
- [HPS/firmware migration baseline](docs/25-hps-firmware-migration-baseline.md)
  records the agreed repository conflict resolution, frozen hardware contract,
  and ownership boundaries.
- [Zig soft-core firmware tree](docs/26-zig-firmware-tree.md) documents the
  migrated Zig firmware library/apps, Ninja build path, ISA audits, and
  validation scope.
- [RV64M multiply and divide extension](docs/27-rv64-m-extension.md)
  documents all 13 RV64M instructions (`OP` and `OP-32`), the registered
  multiplier and 64-step restoring divider, unit/core verification, and
  single-seed Quartus timing snapshots.
- [DE10-Nano Rust HPS, Zig UART payload, and Pi Zero board evidence](docs/28-hps-uart-board-evidence.md)
  records live DE10-Nano + Raspberry Pi Zero 2 W hardware verification of the
  Rust `ingrid-hps` CLI, Zig `uart-payload.bin`, fabric UART `INGRID\r\n` TX
  banner, and `PAYLOAD_ACTIVE` rejection across a cold power cycle.
- [Core-local interruptor (CLINT: mtime/mtimecmp/msip)](docs/29-clint-mtime-msip.md)
  documents the 40 MHz core-domain Avalon-MM CLINT at `0x20200` (`MSIP`,
  `MTIME`, `MTIMECMP`), direct `irq_software`/`irq_timer` wiring into the
  Spade core, Zig firmware helpers, and unit/vertical-slice verification.
- [HPS userspace component](hps/README.md) documents the Rust boundary
  library/CLI, modular mailbox/boot protocols, GHRD shared BRAM binding, and
  manual board-test steps; Zig soft-core firmware lives under `sw/` and is
  not part of Cargo.
- The previous iterations were audited in `docs/01`; the local archive
  (`old-stuff/`) was removed in the 2026-12 repository-layout refactor and
  the audit stands as the record.

## Quick start (open-source flow — all working today)

```bash
uv sync                                # python env (uv): cocotb 2.0.1, typer, rich
toolchain/install-bender.sh           # pinned HDL dependency/source-set manager (cargo)
toolchain/install-swim.sh             # pinned Spade project/build tool (cargo)
toolchain/install-zig.sh              # pinned Zig firmware toolchain (soft core)
toolchain/install-rust.sh             # Rust + ARM Cortex-A9 musl target for HPS library/CLI
uv run ingrid doctor                   # tool/dependency report (required vs optional)
uv run ingrid test                     # lint + cocotb + QEMU + HPS CLI tests
uv run ingrid build spade              # Swim -> generated SystemVerilog under build/spade.sv
uv run ingrid test spade --sim verilator  # Cocotb against the generated inactive slot shell
uv run ingrid test smoke --sim questa  # cocotb tests under Questa (license-gated)
uv run ingrid test hps                 # Rust HPS workspace check + behavioral tests
uv run ingrid build firmware           # Zig soft-core firmware images
uv run ingrid build hps                # Rust HPS library/CLI cross-build (ARM Cortex-A9)
```
Requirements: `uv`, `ninja`, `verilator`, `qemu-system-riscv32`, and Rust
`cargo` for the one-time Bender/Swim installs and HPS workspace; the Zig
firmware toolchain and legacy xPack RISC-V GCC
are vendored under `toolchain/`. Bender 0.31.0 and Swim 0.21.0 install into
ignored `build/tools/`. Python remains the typed build configuration — the
root `build.py` is the authoritative project description, `pybuild/` holds
the reusable build system, and Ninja executes the generated graph; Bender
supplies the ordered HDL source sets. The repository root is itself a Swim
project (`swim.toml` + `swim.lock`), so the Spade LSP works from a plain
editor window on the repo folder. The Spade shell is inactive and proves
tool integration only; the GHRD Platform Designer system now connects it to
on-chip RAM port `s2`, but it remains idle and this does not verify core
execution. See `docs/06`, `docs/07`, `docs/12`, and `docs/14`.

The RTL core is native RV64: `XLEN=64`, 32-bit instruction encoding, and
`ADDR_WIDTH=32` are separate. It implements the RV64I base integer set,
Zicsr/MRET M-mode traps and interrupts (docs/18), and genuine `WFI`
(docs/19 section 5). The HPS boot milestone boots a Quartus-initialized
bootloader from the shared BRAM, waits in WFI, validates an HPS-submitted
BOOT request through the `ingrid_mailbox` doorbell, and transfers to the
payload (docs/19/20). The Zig soft-core firmware and Rust HPS boundary library/CLI
build remain separate workflows (Zig stays outside Cargo); see
[the RV64 architecture notes](docs/07-rv64-architecture.md),
[the migration baseline](docs/25-hps-firmware-migration-baseline.md), and
[the Zig firmware tree](docs/26-zig-firmware-tree.md).

## Vendor flow (one manual download required)

Quartus Prime Lite 25.1std + bundled Questa-Altera Starter (64-bit).
See `docs/03-manual-actions.md` for the exact product/version/URL, then:

```bash
./toolchain/install-quartus.sh     # headless install from the downloaded tar
source toolchain/env-quartus.sh    # QUARTUS_ROOTDIR/QUESTA_HOME + SALT license env
uv run ingrid build soc            # headless Quartus compile -> SOF -> RBF (via ninja)
uv run ingrid graph soc            # QSys/HPS platform target + its blockers
ninja -f build/build.ninja ghrd-bitstream  # opt-in reviewed GHRD baseline
```

Programming the fabric over JTAG stays an explicit manual step (docs/04);
nothing in the CLI ever flashes or deploys implicitly.
The [GHRD baseline guide](docs/14-ghrd-build.md) records its provenance and
the distinction between the reference bitstream and a tested Ingrid system.

## Source-built SD image (builds; hardware boot remains unverified)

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
docs/06 — no shared default password is ever baked in).  Flashing a physical
card stays an explicit manual step (`ingrid deploy` is an honest stub). Static
image validation does not establish a DE10-Nano boot. An earlier image was
reported to boot on the board; the later handoff-aligned image has not been
reported hardware-tested.

## Layout

See `docs/04-repo-guide.md` for the full tree and `docs/06-build-system.md`
for the Python/Ninja architecture, tool discovery order, and the list of
open configuration decisions (kernel pin, cross toolchain, rootfs, QSys/HPS
revision one).
