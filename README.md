# ingrid_soc_reborn

Reborn workspace for the `ingrid` custom RISC-V processor targeting the
Terasic DE10-Nano (Cyclone V SoC, 5CSEBA6U23I7).

- Docs index: `docs/01`–`04` (audit of old work, toolchain research + compat
  matrix, manual actions required, repo guide + porting plan + HPS notes).
- The previous iterations live untouched in `old-stuff/`.

## Quick start (open-source flow — all working today)

```bash
make setup          # python env (uv): cocotb 2.0.1, cocotbext-axi 0.1.28
make test-verilator # 5 cocotb tests over Verilator 5.054
make test-sw        # RV32I bare-metal hello built by xPack GCC 15.2 + run in QEMU
make test           # everything above
```

Requirements: `uv`, `verilator` (brew), `qemu-system-riscv32` (brew) — already
installed on this host; vendored RISC-V gcc lives in `toolchain/`.

## Vendor flow (one manual download required)

Quartus Prime Lite 25.1std + bundled Questa-Altera Starter (64-bit).
See `docs/03-manual-actions.md` for the exact product/version/URL, then:

```bash
./toolchain/install-quartus.sh     # headless install from the downloaded tar
export QUARTUS_ROOTDIR=/var/data/ingrid-tools/quartus-lite-25.1std/quartus
make bitstream                     # headless compile -> SOF -> RBF
make generate-platform             # qsys-script HPS system generation
```

## Layout

See `docs/04-repo-guide.md` for the full tree, cocotb API notes, and the
plan for porting the surviving RTL/testbench parts of the old projects.
