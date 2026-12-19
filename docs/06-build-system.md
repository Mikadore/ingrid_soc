# 06 — Build system: the `ingrid` CLI + generated Ninja graph

Status: implemented (version 1). This document describes the Python/Ninja
build system that replaced the handwritten Makefiles (root `Makefile`,
`quartus/Makefile`, `platform/Makefile` are retired — their behavior lives
in the CLI + generated Ninja targets, all validated on this host).

## Principles

- **Python is the authoritative configuration and orchestration layer.**
  All configuration is strongly typed (`dataclasses`, `enums`, `pathlib`,
  explicit result types) in `src/ingrid_soc/config/`. No loose
  `dict[str, Any]` anywhere.
- **Ninja is generated, never hand-edited.** `uv run ingrid graph`
  regenerates `build/build.ninja` from the typed configuration. The file is
  disposable and git-ignored. It is only rewritten when its content
  actually changes (mtime-stable, so no-op regenerations do not disturb
  Ninja's scheduling).
- **Own the build policy, not the build engine.** Native tools keep their
  specialized machinery: cocotb's runner builds/loads simulations,
  `quartus_sh --flow compile` runs the vendor flow, Kbuild owns U-Boot/Linux
  internals. ingrid declares edges with explicit inputs/outputs and lets
  the tools work.
- **Nothing is faked.** Blocked targets are *reported* with the exact
  missing tool, unfetched source, or open decision — never silently
  substituted or claimed to work.

## Commands

```
uv run ingrid --help
uv run ingrid doctor [--target soc|firmware|linux|sd-image|all]
uv run ingrid graph [soc|firmware|image|all] [--list] [--no-generate]
uv run ingrid build [soc|firmware|linux|sd-image] [--dry-run] [-j N]
uv run ingrid test [smoke|sw|lint|all] [--sim verilator|questa]
uv run ingrid sources list | status | fetch [--source NAME] [--dry-run]
uv run ingrid deploy          # planned; reports blockers, does nothing
uv run ingrid test-hardware   # planned; reports blockers, does nothing
```

- `doctor` reports tool health per target, separating **required** from
  **optional** dependencies; a missing *optional* tool is never fatal.
  It also lists the open configuration decisions and pinned sources. It
  never downloads anything and never mutates the system.
- `graph` regenerates the manifest and prints every target with its
  outputs, state, and blockers. `--list` prints a plain
  `name<TAB>state<TAB>outputs` list. Ninja's own introspection also works:
  `ninja -f build/build.ninja -t targets all`, `-t query <target>`.
- `build` regenerates, then runs Ninja on the group alias (`soc`,
  `firmware`, ...). If the group is blocked it prints the exact blockers
  and exits 1 **without running Ninja and without downloading anything**.
- `test` runs suites through the same graph:
  - `smoke` — cocotb smoke tests (3 DUTs), simulator selectable with
    `--sim verilator|questa`; Questa runs are serialized through the
    single-slot `questa` pool and pre-flight the `SALT_LICENSE_SERVER`
    license env (same BLOCKED messages as the old `make test-questa`).
  - `sw` — builds `sw/hello` and runs it in `qemu-system-riscv32 -M virt`
    (the program exits through the sifive-test finisher, so the edge
    succeeds cleanly).
  - `lint` — Verilator `-Wall -Wno-fatal --lint-only` of the assembled
    `rtl/ingrid/` core (both tops, package-first file order; the retained
    IMPORTSTAR idiom is reported, not fatal — matches rtl/ingrid/README.md).
  - `all` (default) — lint + smoke + sw.
- `sources fetch` is the **only** place sources are downloaded, always as
  pinned immutable refs (tags/commits; branch refs are refused by the
  configuration types). Dry-run supported.

## Tool discovery

Resolution order (first hit wins), centralized in
`src/ingrid_soc/tools/`:

1. `--tool NAME=PATH` CLI overrides (repeatable),
2. `INGRID_TOOL_<NAME>` environment variables (e.g. `INGRID_TOOL_MKIMAGE`),
3. documented install-root variables: `QUARTUS_ROOTDIR` (quartus_sh/
   quartus_cpf/quartus_pgm/qsys-*), `QUESTA_HOME` (vsim),
4. `ingrid.toml` / `ingrid.local.toml` `[tools]` overrides
   (`<tool-id> = "/path"`; unknown ids are rejected loudly),
5. repository-local toolchains (`toolchain/riscv-none-elf-gcc-*/`,
   `toolchain/zig-*/`) and build outputs (U-Boot host tools at
   `build/src/u-boot/tools/mkimage`),
6. the vendors' default Linux install locations under `$HOME`
   (`~/altera_lite/<ver>/quartus|questa_fse`, `~/intelFPGA/<ver>/...`),
   newest version first,
7. `PATH` lookup.

No user home directory or machine-specific absolute path is hardcoded:
host-specific values enter through env vars or `ingrid.local.toml`.

**Policy:** `mkimage` must never come from the SoC EDS install tree
(`~/intelFPGA/.../embedded/host_tools/...`). The resolver refuses
candidates whose path matches the EDS tree and reports the refusal.
Preferred sources: the distro U-Boot host tools (Fedora: `uboot-tools`) or
the U-Boot build output of the fetched source tree. The SoC EDS 20.1
install on the current host is detected and reported as informational
only.

Per-target requirements (required/optional) are declared per tool in the
registry. Notably: **Arm DS and the Linaro-style ARM cross compilers are
optional for every target** — the documented flow does not require them.

## Generated Ninja graph

`build/build.ninja` is emitted from the typed configuration. Properties:

- Every edge declares explicit inputs, outputs, and implicit dependencies
  (e.g. the Quartus compile edge tracks the `.qsf`, the RTL fileset, and
  the SDC; cocotb edges track the testbench module and the runner code).
- Commands are built as argv lists and shell-quoted with `shlex` — no
  shell string is ever assembled from untrusted paths. Paths that cannot
  be represented safely in the Ninja manifest (spaces/`$`/`:`) are rejected
  with a clear error.
- A `REGENERATE` edge rebuilds `build/build.ninja` when any package source
  (`src/ingrid_soc/**/*.py`), `pyproject.toml`, `uv.lock`, or an
  `ingrid.toml`/`ingrid.local.toml` override changes. The rule is
  `generator = 1` + `restat = 1`, and the writer only touches the file on
  content changes.
- Vendor commands that genuinely produce several files together use
  multiple outputs (the Quartus project edge emits `.qpf` + `.qsf` on one
  edge).
- Resource pools: `pool quartus` (depth 1 — heavyweight synthesis) and
  `pool questa` (depth 1 — one license seat). Licensed sim and synthesis
  work can never run concurrently with itself.
- Blocked targets are excluded from the manifest and surfaced through
  `ingrid graph` / the build commands.
- Default Ninja targets: the ready group aliases (`soc`, `firmware`).

Aliases: `soc`, `firmware`, `hello`, `deploy-tool`, `lint`,
`quartus-project`, `bitstream`, `rbf`, `test-smoke-verilator`,
`test-smoke-questa`, `test-sw`.

## Source-built SD-card image: status and blockers

The first milestone for `ingrid build sd-image` is a **source-driven
custom image** (never the factory image, never a mutable branch). The
plumbing (pinned sources, explicit fetch, image tools, partition layout
from docs/05) is in place, but image production is **blocked by explicit
open decisions** — `ingrid build sd-image` fails early with this exact
list:

| Decision | Candidates | Recommendation |
|---|---|---|
| `linux-kernel-source` | mainline stable / linux-socfpga branch | pin a mainline LTS; FPGA-manager/bridge drivers for Cyclone V have been mainline for years (docs/05 lists the required CONFIG options) |
| `arm-cross-toolchain` | distro `arm-linux-gnueabihf-` GCC / `arm-none-eabi-` / `zig cc` (unvalidated) / SoC EDS, Arm DS, Linaro (optional) | distro cross GCC as the low-risk default; validate `zig cc` on the side for a self-contained repo |
| `rootfs-distribution` | Debian armhf (zangman) / Arch ARM / minimal custom (busybox+Zig) | Debian per the zangman guide first, custom minimal later |
| `rootfs-fill-method` | privileged loop-mount / libguestfs / genext2fs-style | mtools for FAT (no root); documented privileged loop-mount for ext4 until a no-root method is validated |

Also pending: image/boot-partition sizes (docs/05 settles the 2-partition
layout — FAT boot + ext4 rootfs — but not sizes) and `mkimage` (install
`uboot-tools` or build the fetched U-Boot's host tools).

U-Boot itself is already pinned (upstream tag `v2026.07`,
`socfpga_de10_nano_defconfig`); `ingrid sources fetch uboot` fetches it
explicitly. The typed edge builders for `uboot-defconfig`/`uboot`/`kernel`
exist and activate as soon as the decisions are pinned in the
configuration. Until then no bootable image is emitted or claimed.

## QSys/HPS revision one: facts still needed

`platform/hps_minimal.tcl` remains the starting point; it is a documented
skeleton and `platform-generate` stays **blocked** (visible in
`ingrid graph soc`). Before any generation can run, revision one must
settle (decision `qsys-hps-revision-1`):

- the exact Cyclone V HPS IP **component and parameter names** in Quartus
  25.1 Lite (the file's `altera_arria10_hps` is a known-wrong placeholder —
  confirm from the HPS IP wizard or `qsys-script`),
- which FPGA-facing interfaces revision one actually exports
  (lw bridge / full AXI / f2sdram / user clock / reset / f2h IRQ0 are listed
  as *planned* in the Tcl, commented out),
- HPS pin assignments, address map, IRQ assignment and bridge
  parameterization (none are decided anywhere in the repo — they must not
  be invented),
- the first RTL that matches the generated interface names.

The shared facts that *are* settled stay in one place: DE10-Nano device
`5CSEBA6U23I7` (Cyclone V), 50 MHz input clock, Quartus project
`ingrid_smoke` with top `de10_nano_blinky`, the smoke RTL filesets, and
the boot flow preferences from docs/05 (u-boot.scr boot script, FAT+ext4
two-partition layout). When revision one lands, the qsys edges
(`qsys-script`/`qsys-generate`, pool `quartus`) activate from the same
typed configuration — no second handwritten graph.

## Remaining manual steps

- Quartus download/install + `QUARTUS_ROOTDIR` (docs/03) — the GUI flow
  and native Quartus project files remain usable directly; ingrid only
  wraps the headless compile.
- Questa Starter license: `SALT_LICENSE_SERVER` must point at the
  node-locked `.dat` (docs/03 §1b; renewal 2027-11-29).
- `mkimage`: install `uboot-tools` (or use the fetched U-Boot's host tools).
- The four image decisions above.

## Package layout

```
pyproject.toml        single uv project (CLI + cocotb env, python >=3.12,<3.14)
src/ingrid_soc/
  cli.py              Typer CLI (Annotated params, Rich output)
  reporting.py        Rich panels/tables (all dynamic text escaped)
  errors.py           user-facing error types
  config/             typed configuration (board, filesets, sources,
                      decisions, project, TOML overrides)
  tools/              tool specs, resolution order, version probing
  ninja/              manifest model, emitter, graph generator, runner
  sim/runner.py       cocotb runner (port of the old sim/run_tests.py)
  sources_ops.py      explicit pinned-source fetch
tests/                pytest: config, tools, ninja graph, CLI
build/                generated build.ninja + stamps/logs (git-ignored)
```
