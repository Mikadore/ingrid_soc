# ingrid_soc_reborn

Reborn workspace for the `ingrid` custom RISC-V processor targeting the
Terasic DE10-Nano (Cyclone V SoC, 5CSEBA6U23I7).

- Docs index: `docs/01`–`06` (audit of old work, toolchain research +
  compat matrix, manual actions required, repo guide + porting plan,
  HPS Linux notes, **build system**).
- The previous iterations live untouched in `old-stuff/`.

## Quick start (open-source flow — all working today)

```bash
uv sync                                # python env (uv): cocotb 2.0.1, typer, rich
uv run ingrid doctor                   # tool/dependency report (required vs optional)
uv run ingrid test                     # lint + cocotb/verilator smoke tests + QEMU sw run
uv run ingrid test smoke --sim questa  # same smoke tests under Questa (license-gated)
uv run ingrid build firmware           # RV32 bare-metal hello + Zig HPS userspace cross-build
```

Requirements: `uv`, `ninja`, `verilator`, `qemu-system-riscv32` — already
installed on this host; the xPack RISC-V GCC and Zig are vendored under
`toolchain/`. Everything runs through one generated Ninja graph
(`build/build.ninja`, disposable + git-ignored); see `docs/06`.

## Vendor flow (one manual download required)

Quartus Prime Lite 25.1std + bundled Questa-Altera Starter (64-bit).
See `docs/03-manual-actions.md` for the exact product/version/URL, then:

```bash
./toolchain/install-quartus.sh     # headless install from the downloaded tar
source toolchain/env-quartus.sh    # QUARTUS_ROOTDIR/QUESTA_HOME + SALT license env
uv run ingrid build soc            # headless Quartus compile -> SOF -> RBF (via ninja)
uv run ingrid graph soc            # QSys/HPS platform target + its blockers
```

Programming the fabric over JTAG stays an explicit manual step (docs/04);
nothing in the CLI ever flashes or deploys implicitly.

## Source-built SD image (in progress — blocked on decisions)

```bash
uv run ingrid sources list         # pinned sources (U-Boot tag v2026.07)
uv run ingrid sources fetch uboot   # explicit fetch of pinned sources
uv run ingrid build sd-image       # reports the exact open decisions (see docs/06)
```

The image workflow builds **from source**; it never falls back to the
factory image and never downloads mutable branches.

## Layout

See `docs/04-repo-guide.md` for the full tree and `docs/06-build-system.md`
for the Python/Ninja architecture, tool discovery order, and the list of
open configuration decisions (kernel pin, cross toolchain, rootfs, QSys/HPS
revision one).
