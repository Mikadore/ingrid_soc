# 06 — Build system: the `ingrid` CLI + generated Ninja graph

Status: implemented (version 1). This document describes the Python/Ninja
build system that replaced the handwritten Makefiles (root `Makefile`,
`quartus/Makefile`, `platform/Makefile` are retired — their behavior lives
in the CLI + generated Ninja targets, all validated on this host).

## Principles

- **Python is the authoritative configuration and orchestration layer.**
  The project description lives in the root `build.py` (the authoritative
  entry point, analogous to a FuseSoC core file), expressed with the typed
  schema from `pybuild/config/` (`dataclasses`, `enums`, `pathlib`,
  explicit result types). No loose `dict[str, Any]` anywhere.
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
- **Bender manages HDL dependencies and source sets inside Ninja.** It does
  not replace Python configuration or the generated Ninja graph.
- **Nothing is faked.** Blocked targets are *reported* with the exact
  missing tool, unfetched source, or open decision — never silently
  substituted or claimed to work.

## Build & Verification Pipeline

```mermaid
flowchart LR
    BP["build.py (PlatformMapConfig, ProjectConfig)"]
    PB["pybuild (config, tools, mapgen, ninja, cpp_ops, docs_stage)"]
    NJ["build/build.ninja (Generated, Content-Stable)"]

    SPADE["Spade / Swim (src/*.spade -> build/spade.sv + spade.quartus.sv)"]
    MAP["Mapgen / DTB / OpenSBI (build/generated/*, ingrid.dts -> dtc -> ingrid.dtb, fw_jump.bin + audit)"]
    ZIG["Zig 0.17.1 Firmware & Kernel (sw/, kernel/ -> .elf/.bin/.hex + check_rv64i.py + test-kernel-host)"]
    RUST["Rust Cargo Workspace (hps/ -> armv7-musl ingrid-hps + cargo test)"]
    SIM["Verilator / Questa & HPS-Sim (Bender flists, cocotb runner, Conan 2 + CMake C++20 ingrid_fabric_sim, clang-tidy)"]
    GHRD["Quartus / QSys & SD Image (soc_system.qsys -> .sof/.rbf; ingrid-image container -> U-Boot/Linux/Debian .img)"]
    DOCS["Sphinx Docs (docs-site/nav.toml + docs/ + READMEs + generated map -> build/docs/html/)"]

    BP --> PB
    PB --> NJ
    NJ --> SPADE
    NJ --> MAP
    NJ --> ZIG
    NJ --> RUST
    NJ --> SIM
    NJ --> GHRD
    NJ --> DOCS

    MAP -->|"ingrid_platform.zig/.ld"| ZIG
    MAP -->|"ingrid_platform.rs"| RUST
    MAP -->|"ingrid_platform.h/.json + *_map_pkg.sv"| SIM
    MAP -->|"ingrid_*_map_pkg.sv"| GHRD
    MAP -->|"generated-platform-map.md"| DOCS
    SPADE -->|"build/spade.sv"| SIM
    SPADE -->|"build/spade.quartus.sv"| GHRD
    ZIG -->|"bootloader.hex"| GHRD
    ZIG -->|"bootloader.bin / kernel.bin"| SIM
```

## Commands

```
uv run ingrid --help
uv run ingrid doctor [--target soc|spade|firmware|hps|linux|sd-image|all]
uv run ingrid graph [soc|spade|firmware|hps|image|all] [--list] [--no-generate]
uv run ingrid build [soc|spade|firmware|hps|hps-sim|hps-sim-cosim|linux|sd-image|docs] [--dry-run] [-j N]
uv run ingrid lint [rtl|cpp|all] [--dry-run]
uv run ingrid test [smoke|spade|hps|hps-sim|hps-sim-cosim|sw|lint|lint-cpp|all] [--sim verilator|questa]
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
- `build` regenerates, then runs Ninja on the requested target (`soc`,
  `firmware`, `hps`, `hps-sim`, ...). If the target is blocked it prints the
  exact blockers and exits 1 **without running Ninja and without downloading
  anything**. `hps-sim` is an explicit opt-in target (`in_group_alias=False`)
  that delegates through `pybuild.cpp_ops` to **Conan 2** (`sim/verilator/conanfile.txt`
  + committed `sim/verilator/conan.lock`, providing `{fmt}`) and **CMake
  (Ninja generator)** (`sim/verilator/CMakeLists.txt`, enforcing C++20 and
  consuming Verilator's `verilator-config.cmake` + Bender target
  `ingrid_fabric_sim_top` + `build/generated/ingrid_platform.h`) to emit both
  `build/sim/verilator-hps/ingrid_fabric_sim` and
  `build/sim/verilator-hps/compile_commands.json` without adding
  Verilator/Swim/CMake/Conan requirements to `ingrid build hps` or
  `ingrid build soc`.
- `lint` runs RTL and/or C++20 static analysis through the same graph:
  - `rtl` (default, matching `ingrid test lint`) — Verilator `-Wall -Wno-fatal --lint-only`
    of the RV64 core and memory tops using Bender-generated source lists (`lint`).
  - `cpp` (also runnable as `ingrid test lint-cpp`) — runs the Ninja `lint-cpp`
    alias: builds the C++20 Verilator harness under strict compiler warnings
    (`-Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror` on project C++
    targets while Verilated/external headers are `SYSTEM` includes), runs
    `clang-tidy` against `.clang-tidy` (`WarningsAsErrors: '*'`) using CMake's
    `compile_commands.json` (`lint-cpp-tidy`), runs `clang-format --dry-run
    --Werror` against `.clang-format` (`lint-cpp-format`), and runs `cppcheck`
    (`lint-cpp-cppcheck`) automatically when `cppcheck` is installed.
  - `all` — runs both `lint` and `lint-cpp`.
- `test` runs suites through the same graph:
  - `smoke` — cocotb smoke tests, the portable Avalon-MM fixture, RV64
    ALU/decoder tests, the raw and Avalon-MM RAM tests, and the core-slot
    tests (10 DUTs), simulator selectable with
    `--sim verilator|questa`; Questa runs are serialized through the
    single-slot `questa` pool and pre-flight the `SALT_LICENSE_SERVER`
    license env (same BLOCKED messages as the old `make test-questa`).
    Expected-failure boundary-check runs (the RAM's same-word cross-port
    write collision) live outside this suite under the
    `test-xfail-verilator` / `test-xfail-questa` Ninja aliases: each edge
    stamps only when the run failed with the boundary message in the sim
    log (docs/11-dpram.md).
  - `sw` — builds the Zig `sw/hello` image and runs it in
    `qemu-system-riscv32 -M virt` (the program exits through the sifive-test
    finisher, so the edge succeeds cleanly). `build firmware` builds all Zig
    soft-core images (`hello`, `rv64-bringup`, `bootloader`, `payload`,
    `uart-payload`, `umode-payload`, `uart-rx-probe`, `ddr-proof`, and
    `ingrid-kernel`).
  - `lint` — Verilator `-Wall -Wno-fatal --lint-only` of the RV64 core and
    memory tops using Bender-generated, package-first source lists.
  - `spade` — opt-in Cocotb test of the generated inactive Spade core shell.
    The repository root is the Swim project (`swim.toml` + `swim.lock` at
    the root, Spade sources under `src/`); `swim` compiles it to
    `build/spade.sv`; Bender then provides the generated module to the
    standard Cocotb runner. This checks the Spade-to-Verilog-to-Cocotb path
    and the Avalon-MM host ports on the idle shell. It stays separate from
    `smoke` until there is a real core.
  - `hps` — Rust HPS workspace `cargo check --all-targets` + `cargo test` (`test-hps-rust`).
  - `hps-sim` — opt-in end-to-end Rust HPS ↔ Verilator fabric integration suite
    (`test-hps-sim`). Builds `build/sim/verilator-hps/ingrid_fabric_sim` and
    the Zig `bootloader.bin`, `payload.bin`, and `uart-payload.bin` images,
    then runs Cargo integration tests `verilator_e2e` (package `ingrid-hps`)
    and `verilator_cli_e2e` (package `ingrid-hps-cli`) with `INGRID_SIM_BIN`
    and `INGRID_ROOT` set. Stays opt-in outside `test all` so `test all` does
    not require Swim.
  - `all` (default) — lint + smoke + sw + hps.
- `sources fetch` is the **only** place sources are downloaded, always as
  pinned immutable refs (tags/commits; branch refs are refused by the
  configuration types). Dry-run supported.

## Tool discovery

Resolution order (first hit wins), centralized in
`pybuild/tools/`:

1. `--tool NAME=PATH` CLI overrides (repeatable),
2. `INGRID_TOOL_<NAME>` environment variables (e.g. `INGRID_TOOL_MKIMAGE`),
3. documented install-root variables: `QUARTUS_ROOTDIR` (quartus_sh/
   quartus_cpf/quartus_pgm/qsys-*), `QUESTA_HOME` (vsim),
4. `ingrid.toml` / `ingrid.local.toml` `[tools]` overrides
   (`<tool-id> = "/path"`; unknown ids are rejected loudly),
5. repository-local toolchains (`toolchain/riscv-none-elf-gcc-*/`,
   `toolchain/zig-*/` for firmware) and build outputs (Bender at
   `build/tools/bender/bin/bender`, Swim at `build/tools/swim/bin/swim`,
   Conan 2 at `build/tools/conan/bin/conan` or `.venv/bin/conan`,
   U-Boot host tools at
   `build/src/u-boot/tools/mkimage`),
6. the vendors' default Linux install locations under `$HOME`
   (`~/altera_lite/<ver>/quartus|questa_fse`, `~/intelFPGA/<ver>/...`),
   newest version first,
7. `PATH` lookup (for `cxx`, `g++` is preferred with automatic fallback to
   `clang++` when `g++` is absent; override explicitly with `--tool cxx=...`
   or `INGRID_TOOL_CXX`).

No user home directory or machine-specific absolute path is hardcoded:
host-specific values enter through env vars or `ingrid.local.toml`.

## HDL source sets and register-map generation

- `Bender.yml` declares the RV64 core, portable memory, unit-test, smoke,
  boot-slice, and standalone Verilator HPS fabric (`ingrid_fabric_sim_top`)
  source sets. `Bender.lock` is committed; it is currently empty because the
  project has no external HDL packages. Add resolved revisions there when an
  external dependency is introduced.
- `toolchain/install-bender.sh` installs Bender 0.31.0 into ignored
  `build/tools/`. Ninja generates `build/hdl/*.f` through `bender script
  flist`, then passes those files to Verilator or the cocotb runner. Questa
  uses the same cocotb source sets.
- `toolchain/install-swim.sh` installs Swim 0.21.0 from a pinned Codeberg commit.
  The Swim project's compiler commit is separately pinned in the root
  `swim.toml` and `swim.lock`; Ninja owns the `spade` target and runs Swim at
  the repository root, so Swim writes its generated output into the root
  `build/` directory (`build/spade.sv`, its compiler clone `build/spade/`,
  and `build/spade-language-server`). **`swim clean` deletes the whole
  shared `build/` directory** — the generated Ninja graph, installed tools
  (`build/tools/`), fetched sources (`build/src/`), and every other build
  output go with it. It is safe to run (ingrid regenerates `build/build.ninja`
  from build.py + pybuild/ on the next command and Bender/Swim tools can be
  reinstalled), but it is not a routine cleanup command. There are no
  output-path collisions because Swim writes only its own files at the top
  of `build/` (`spade.sv`, `spade.spmir`, `items.ron`, `libraries.json`,
  `spadec`, `state.bincode`, `compiler_hash`, `swim.log`) and its own
  directories (`spade/`, `spade-language-server/`), none of which ingrid
  uses for anything else. The `SPADE_BUILD` edge runs Swim through
  `pybuild.spade_ops`, which passes `--skip-surfer-plugin` (editor-only
  integration) and caches the pinned `spadec` binary across fresh worktrees:
  `INGRID_SPADE_CACHE_DIR` overrides the cache root, otherwise
  `$XDG_CACHE_HOME/ingrid/spade-compiler` (or `~/.cache/...`) is used keyed
  by `swim.toml`/`swim.lock` content and host platform. Set
  `INGRID_SPADE_NO_CACHE=1` (or `INGRID_SPADE_CACHE_DIR=off`) for a fully
  uncached build; cache failures fall back transparently to building from
  source and a corrupt/stale entry is discarded and rebuilt.
- `build.py` is the single declarative source for both the local AXI-Lite smoke
  register window (`ProjectConfig.maps`) and the DE10-Nano platform map
  (`ProjectConfig.platform_map`, including `core_clock_hz` and `uart_target_baud`).
  The Ninja `register-map` alias runs `pybuild.mapgen` to emit synchronized
  SystemVerilog (`smoke_axil_regs_pkg.sv`, `ingrid_bringup_map_pkg.sv`,
  `ingrid_mbox_map_pkg.sv`, `ingrid_uart_map_pkg.sv`,
  `ingrid_clint_map_pkg.sv`, `ingrid_cache_ctrl_map_pkg.sv`), C, GNU `ld`,
  Rust, Zig, and JSON views under `build/generated/`.
- **Single-source core clock reconfiguration:** Changing `core_clock_hz` in
  `build.py` (default `80_000_000` Hz) automatically updates CLINT's
  `clint_tick_hz`, derives and range-checks `ingrid_uart`'s 16× oversampling
  `INGRID_UART_BAUD_DIVISOR` (failing fast if integer baud error exceeds 3%),
  patches `core_pll.gui_output_clock_frequency0` in the staged
  `build/ghrd/soc_system.qsys` via `pybuild.qsys_stage` without modifying
  `platform/ghrd/soc_system.qsys`, and updates simulation bench clock/baud
  timings through `build/generated/ingrid_platform.json`. `core_pll` and the
  `clk_0`↔`core_pll` CDC crossings remain in place so the core clock stays
  reconfigurable.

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
- A `REGENERATE` edge rebuilds `build/build.ninja` when any implementation
  source (`pybuild/**/*.py`), the project description (`build.py`),
  `pyproject.toml`, `uv.lock`, or an `ingrid.toml`/`ingrid.local.toml`
  override changes. The rule is `generator = 1` + `restat = 1`, and the
  writer only touches the file on content changes.
- Vendor commands that genuinely produce several files together use
  multiple outputs (the Quartus project edge emits `.qpf` + `.qsf` on one
  edge).
- Resource pools: `pool quartus` (depth 1 — heavyweight synthesis),
  `pool questa` (depth 1 — one license seat), `pool kbuild` (depth 1) and
  `pool verilator_build` (depth 2 — caps concurrent Verilator/`g++` model
  builds while simulations run independently). Licensed sim and synthesis
  work can never run concurrently with itself. The CLI invokes Ninja with a
  bounded default job count (min(6, max(2, cpu_count // 2))) unless `-j` is
  given, so nested Verilator `make` jobs cannot oversubscribe the host.
- **Verilator build/run split:** one `VERILATOR_BUILD` edge per unique
  `(dut, parameters, source set, build flags)` compiles
  `sim_build/<dut>__<hash>__verilator/<dut>` once (in the
  `verilator_build` pool; short unit/core DUTs use `-O1`, long SoC DUTs
  listed in `SimConfig.verilator_slow_duts` use `-O2`, and `ccache` is
  wired through Verilator's `OBJCACHE` hook automatically when present on
  `PATH`). Every `COCOTB_RUN` edge is run-only (`--run-only`) and executes
  in its own isolated `sim_build/<dut>__<test_module>__<simulator>/` work
  directory so parallel runs never race on `results.xml` or trace files.
  Direct `python -m pybuild.sim.runner --root . --sim verilator --dut ...
  --test-module ...` keeps building/reusing the same shared binary. Questa
  keeps its per-test build+run flow, serialized by the `questa` pool.
- **Parallel long test cases:** `SimConfig.test_case_splits` emits one
  `COCOTB_RUN` edge per test case with `--test-case` (cocotb
  `COCOTB_TEST_FILTER`), so the long kernel-boot, UART-rx-probe and DDR
  wrapper cases run in parallel with identical assertions.
- **Content-preserving QSys staging:** a separate `QSYS_STAGE` edge
  (`pybuild.qsys_ops` + `pybuild.qsys_stage`) copies/patches the staged
  GHRD inputs only when bytes change and writes a content-digest stamp; with
  `restat = 1`, mtime bumps from `git checkout`/rebase with identical
  content skip the ~90s `qsys-generate` edge, while any `.qsys`,
  `*_hw.tcl`, generated `_map_pkg.sv` or `ingrid_platform.json` content
  change regenerates QSys.
- Blocked targets are excluded from the manifest and surfaced through
  `ingrid graph` / the build commands.
- Default Ninja targets: the ready group aliases (`soc`, `firmware`, `hps`).

Aliases: `soc`, `firmware`, `hps`, `hps-sim`, `hello`, `rv64-bringup`,
`bootloader`, `payload`, `uart-payload`, `test-hps-rust`, `test-hps-sim`,
`lint`, `lint-cpp`, `lint-cpp-tidy`, `lint-cpp-format`, `lint-cpp-cppcheck`
(when `cppcheck` is installed), `quartus-project`, `bitstream`, `rbf`,
`test-smoke-verilator`, `test-smoke-questa`, `test-sw`, `register-map`.

## Source-built SD-card image: implemented

The first image configuration is decided and implemented:

| Decision | Resolution (verified) |
|---|---|
| `linux-kernel-source` | Linux **6.18.68** (mainline stable LTS; commit `a3c82e3f4eda6662daba4bc5b67b4078cc76aa60`, verified against kernel.org stable tag v6.18.68). Built from source with `socfpga_defconfig` + `image/kernel-fragment.config` (configfs overlays, UIO, IPv6). A local full-history checkout may be reused for git objects (`[sources.linux] mirror` in `ingrid.local.toml`); the fetch adds an `ingrid-stable` remote + tag and creates a detached worktree under `build/src/linux` — the mirror's checked-out branch is never touched. |
| `arm-cross-toolchain` | Debian **gcc-arm-linux-gnueabihf 14.2.0** from the pinned `ingrid-image` container, declared through the typed toolchain system (`container_tool` records, batched in-container probe). |
| `rootfs-distribution` | **Debian 13 "trixie" armhf** from the pinned snapshot.debian.org run **20261218T204649Z** (Debian 13.8 stable; armhf verified in its `dists/trixie/Release`), minimal explicit headless package list in `config/image.py`. |
| `rootfs-fill-method` | The rootfs tree is produced **inside the container as its real root** (uid 0), so numeric ownership, setuid modes, symlinks and device nodes are genuine; the ext4 partition is populated with **`mkfs.ext4 -d`** — no loop mounts, no host privileges. Validated read-only with `e2fsck -fn` + `debugfs`. |
| `sd-image-first-config` | Upstream U-Boot **v2026.07** (commit `ece349ade2973e220f524ce59e59711cc919263f`), `image/uboot-fragment.config`, and the tracked guard correction in `image/uboot-fix-dead-socfpga-guard.patch`; layout: p1 type **0xa2** (4 MiB) with `u-boot-with-spl.sfp` at the partition start, p2 FAT32 (128 MiB) with zImage/DTB/`boot.scr`, p3 ext4 remainder of the 4 GiB image; a first-boot systemd unit grows p3 and ext4 to the SD card's full capacity; U-Boot env at card offset 0x4400 (MBR gap). |

### Boot flow grounding (verified, not assumed)

- The Cyclone V SoC BootROM scans the **MBR** for exactly **one partition of
  type 0xa2** and loads the boot image from its very first sector — verified
  against Intel SoC EDS 20.1's own tooling
  (`~/intelFPGA/20.1/embedded/host_tools/altera/diskutils/alt_boot_disk_util.py`:
  MBR parse, `type == 0xa2`, ≥ 256 KiB, image written at `start_sector`).
  Placing `u-boot-with-spl.sfp` on FAT alone does **not** boot.
- U-Boot is built from the pinned source with the official
  `socfpga_de10_nano_defconfig`, then `image/uboot-fragment.config` is merged
  before `olddefconfig`, and the combined `u-boot-with-spl.sfp` target is built.
  The fragment selects the MBR partition by type `0xa2`. Its SPL hook must add
  the padded U-Boot payload offset to that partition's start: with
  `CONFIG_SPL_PAD_TO=0x10000`, the source formula `(CONFIG_SPL_PAD_TO * 4) /
  512` is 512 sectors (`0x200`). Thus the expected read is LBA 2560
  (`A2.start` 2048 + 512), not LBA 2048, where the SPL itself begins.
  `CONFIG_ENV_OFFSET=0x4400` lives in the MBR gap, which is why partition 1
  starts at sector 2048.
- The boot script loads `zImage` at `0x01000000`, inside the first 128 MiB of
  HPS RAM. This kernel has `CONFIG_AUTO_ZRELADDR`; its ARM decompressor
  estimates the RAM base by aligning its current address to 128 MiB. Loading
  the image at `0x10000000` made it infer a false RAM base of 256 MiB. The
  kernel then excluded physical address zero, and SoCFPGA's SMP startup faulted
  while copying the CPU1 trampoline to `phys_to_virt(0)` (`0xb0000000`).
  Keeping the zImage in the first 128 MiB lets the decompressor infer the real
  RAM base at zero.
- The kernel source patches preserve the lightweight-bridge description,
  add the GHRD BRAM/mailbox/IRQ/UART0 nodes, and via
  `image/kernel-de10-nano-ddr-cache.patch` shrink `ghrd-bram` to 32 KiB, add
  the 64 MiB `/reserved-memory` `no-map` DDR3 carveout (`0x3000_0000..0x33FF_FFFF`)
  with UIO `ingrid-ddr`, expose `ingrid_cache_ctrl` (`0xFF20_9000`) as UIO
  `ingrid-cache`, and enable `&fpga_bridge3` (`altr,socfpga-fpga2sdram-bridge`)
  on `base_fpga_region`.
- `boot.scr` (generated from `BootConfig.render_boot_cmd()`, standalone Ninja
  target `boot-script`, wrapped by `mkimage -T script`) handles boot-time FPGA
  loading and F2SDRAM bridge activation before Linux boots: if compressed
  `soc_system.rbf` is present on `mmc 0:2`, U-Boot loads it to `0x0220_0000`,
  runs `fpga load 0`, and runs `bridge enable 2` (`BIT(1)` = LWHPS2FPGA only
  while unconditionally applying `fpgaport_rst = 0x1FF` and
  `staticcfg.applycfg` safely from U-Boot I-cache while DDR is idle); if
  absent (e.g., JTAG-loaded FPGA across warm reboot), it checks
  `fpgamgr.stat`/`gpio_ext_porta` (`fpga_power_on` + `conf_done`) for User
  Mode before running `bridge enable 2`.
  It then loads `zImage` + `socfpga_cyclone5_de10nano.dtb` and boots with
  `console=ttyS0,115200 root=/dev/mmcblk0p3 rootwait rw earlycon
  uio_pdrv_genirq.of_id=uio_pdrv_genirq`.
- The DE10-Nano defconfig leaves `CONFIG_USE_BOOTCOMMAND` unset, so the
  compiled default environment has no `bootcmd`; when the saved environment has
  a bad CRC U-Boot falls back to those defaults and stops at its prompt. The
  image fragment now enables a two-second autoboot command that loads
  `boot.scr` from `mmc 0:2` and sources it. Press a key during the countdown to
  interrupt autoboot and reach the prompt.

The first hardware boot attempt reached U-Boot SPL and printed `Trying to boot
from MMC1`, but did not reach U-Boot proper. The first attempted correction
only enabled partition-type loading. Source inspection then showed why that
was insufficient in the pinned v2026.07 source: `board.c` guarded
`board_spl_mmc_get_uboot_raw_sector()` with undefined
`CONFIG_TARGET_SOCFPGA_ARRIA10` / `CONFIG_TARGET_SOCFPGA_GEN5` symbols, while
the DE10-Nano defconfig sets `CONFIG_ARCH_SOCFPGA_GEN5`. SPL consequently
linked the weak default hook, which returns no padded-payload offset, and read
the SPL bytes at A2's start. The Ninja U-Boot config edge now applies the
tracked upstream guard correction before configuration/build; it is a
repeatable, idempotent patch step against the pinned source. The rebuilt SPL
had a strong `board_spl_mmc_get_uboot_raw_sector` symbol, and the board reached
U-Boot proper and Linux 6.18.68. Early console then caught an SMP startup panic:
the zImage had been loaded at `0x10000000`, causing `CONFIG_AUTO_ZRELADDR` to
infer a 256 MiB RAM base. The kernel excluded physical address zero and faulted
copying its CPU1 trampoline to `phys_to_virt(0)` (`0xb0000000`). `BootConfig`
now loads zImage at `0x01000000`, in the first 128 MiB so the decompressor
infers the board's actual RAM base at zero. The hardware-tested image
(`5ff7f97a25cad13bebad74d8c22d0ad3d5ae0b58dd5a0172a5533b4b7b535766`) brought up
both CPUs, mounted the ext4 root, reached Debian's `multi-user.target`, started
`ssh.service`, and accepted an SSH login. This confirms a hardware userspace
boot. Its serial getty displayed the username prompt, but restarted before
asking for a password. Inspection of the live rootfs found `/usr/bin/login` and
`/etc/pam.d/login` absent: Debian 13 no longer includes the `login` package in
its Essential closure. The image added that package, and a later flashed
candidate reached a serial root shell, confirming the login fix.

That candidate's first-boot growth service succeeded: p3 grew from 8,116,224
sectors to 124,770,271, and `resize2fs` expanded `/` to 59 GiB with about 56 GiB
free on the nominal 64 GB card. `apt update` then failed to resolve Debian
mirrors. Inspection of the generated rootfs found the `systemd-resolved.service`
and `resolvectl` missing even though customization enabled the service and
linked `/etc/resolv.conf` to the resolver stub. Debian 13 splits the resolver
into a separate package; the image now includes `systemd-resolved` and
`ca-certificates`, with customization checks for the resolver unit, CLI, and
CA bundle. The rebuilt candidate needs a fresh flash to verify DNS and APT.
The earlier ext4 orphan-checksum panic came from a different card image; the
card's root UUID and MBR partition ID matched the hardware-tested image only
after it was rewritten.

Those serial-login observations apply to earlier image candidates.

This follows the useful sequence in
[Zangman's U-Boot guide](https://github.com/zangman/de10-nano/blob/master/docs/Building-the-Universal-Bootloader-U-Boot.md)
and [SD-card image guide](https://github.com/zangman/de10-nano/blob/master/docs/Building-the-SD-Card-image.md): use the DE10-Nano defconfig, build the combined SPL/U-Boot
image, place it raw at the start of the MBR partition of type `0xa2`, then
populate separate FAT and root partitions. Zangman's guide uses U-Boot v2021.07;
this project pins v2026.07, so it retains that packaging and build method while
carrying a small source compatibility fix for the newer hook guard. The first
serial checkpoint is U-Boot proper's prompt; Linux/network checks come only
after that checkpoint succeeds.

The built DTB enables GMAC1
with `rgmii-id` and the DE10-Nano DTS describes its KSZ9031, but the DTB has no
`ethernet0` alias or explicit `phy-handle`/MDIO child. The pinned stmmac driver
uses its legacy MDIO scan when no PHY handle is present. The rootfs networkd
file matches `eth0`; serial login and DHCP on the LAN have been observed, but
DNS and external APT access still need verification on the corrected image.

### Prerequisites (explicit, visible)

1. `ingrid sources fetch uboot` / `fetch linux` — always explicit, pinned
   commits only (verified; mutable branches are refused by the types).
2. The toolchain container `ingrid-image` is a regular Ninja edge
   (`image-container`) built from the digest-pinned `toolchain/Containerfile.image`.
3. **One reversible host setup step** (like the JTAG udev rule): the kernel
   binfmt_misc handler for armhf,
   `sudo toolchain/install-qemu-binfmt.sh` — it extracts the container's
   static `qemu-arm` to `/var/usrlocal/bin` and registers one handler so
   `mmdebstrap --architectures=armhf --mode=fakechroot` can execute Debian
   armhf maintainer scripts (the documented mmdebstrap foreign-arch path;
   the kernel already ships an aarch64 handler but not armv7).  Reversible:
   `sudo rm /proc/sys/fs/binfmt_misc/qemu-arm`.  A pinned upstream
   `proot` 5.5.0 static build (`toolchain/dl/proot-5.5.0-x86_64`,
   sha256-verified) is kept as the no-sudo fallback analysis path.
4. First-boot credentials — `[image.credentials]` in `ingrid.local.toml`
   (git-ignored): `root_password_hash` (from `openssl passwd -6`) and/or
   `root_authorized_keys`.  The build **refuses** to produce an image
   without them. The image uses SSH for Linux access. Root SSH uses
   `prohibit-password` when keys are present.
5. Board MAC — optional `[image.network] mac_address` in the same ignored
   file pins a unicast address with a systemd `.link` rule matching the
   DE10-Nano HPS Ethernet path. This keeps the address stable across image
   reflashes even when Debian generates a fresh machine ID.

### What `ingrid build sd-image` produces

`build/image/ingrid-de10-nano-sd.img` (4 GiB) + `build/image/image-info.txt`
(typed provenance: exact source commits, snapshot URL, package list, tool
versions, layout).  Rootfs contents: minimal headless Debian (systemd, SSH,
`apt`, `ca-certificates`, systemd-networkd DHCP with systemd-resolved DNS,
and the 6.18.68 kernel with its
matching modules (`/lib/modules`, depmod'ed). The rootfs also includes
i2c-tools/dtc/u-boot-tools/busybox for FPGA bring-up. Its APT source list
points at deb.debian.org; package indexes are cleared during the build, so run
`apt update` before installing packages. On first boot, a one-time systemd
service uses `growpart` and `resize2fs` to expand p3 and ext4 to the card's
capacity. The remaining card space then becomes available in `/` for packages,
programs, and user data. The expansion has been hardware-verified on the
nominal 64 GB card; the resolver fix still needs hardware verification.
Nothing is flashed to any physical card by the build.

## Platform Designer baseline and Ingrid revision

The opt-in `platform-generate` and `ghrd-bitstream` Ninja targets build the
reviewed GHRD baseline from `platform/ghrd/`. See
[the baseline guide](../subsystems/platform-designer/ghrd-baseline.md) for commands, provenance, report
interpretation, and hardware limitations. The existing `soc` group remains
the independent blinky smoke flow.

`ingrid-platform-generate` remains blocked on `qsys-hps-revision-1`: the
baseline establishes the saved reference system, not the address, IRQ,
reset, and memory contract of the future Ingrid platform. The old
`platform/hps_minimal.tcl` is a nonfunctional historical skeleton and must
not be used to generate a system.

## Remaining manual steps

- Quartus download/install + `QUARTUS_ROOTDIR` (docs/03) — the GUI flow and
  native Quartus project files remain usable directly; ingrid only wraps the
  headless compile. The baseline uses the checked-in reviewed Qsys inputs;
  the later Ingrid-specific platform revision remains blocked.
- Questa Starter license: `SALT_LICENSE_SERVER` must point at the
  node-locked `.dat` (docs/03 §1b; renewal 2027-11-29).
- The **one-time reversible binfmt step** for the armhf rootfs bootstrap
  (see above): `sudo toolchain/install-qemu-binfmt.sh`.
- Flashing the built image to a physical SD card — deliberate manual step:
  `ingrid deploy` stays an honest not-implemented stub; nothing writes to a
  device implicitly.
- First-boot credentials for each built image (`ingrid.local.toml`).
- The remaining Ingrid-specific platform decisions and explicit board test.

## Tool boundary: host, distrobox, container

The image toolchain lives in the `ingrid-image` container, so the build works
from the host shell **and** from inside a distrobox where host tools are not
visible:

- `podman` is resolved via PATH, and — when absent — via
  `distrobox-host-exec` (typed `ToolOrigin.DISTROBOX` resolution).  Paths
  crossing the boundary are translated (`/run/host/...` -> host path).
- Container-provided tools (cross GCC, mmdebstrap, mkimage, sfdisk, mtools,
  mkfs/e2fsck, dtc, dd, fakeroot) are declared with `container_tool=True`
  and probed with ONE batched `podman run` (cached) — `doctor` shows each
  tool's version from inside the pinned container.
- Host-provided tools (python, uv, ninja, git, podman, quartus, verilator,
  questa, zig, riscv gcc) keep their existing discovery order.
- Never copied anywhere: no binaries are installed into the SoC EDS tree;
  `mkimage` policy (no EDS paths) is enforced by `forbid_substrings`.

## The `zig cc` cross-compilation experiment

Zig 0.17.1 (repo-local) was evaluated as the C cross toolchain for
U-Boot/Linux.  Verdict (empirical, inside the pinned container):

- sanity: `zig cc -target arm-linux-gnueabihf` compiles plain C to ARM
  objects (verified); the earlier `zig build-exe` HPS CLI build is superseded
  by the Rust HPS workspace (docs/25).
- U-Boot attempt with `CROSS_COMPILE` pointing at a `zig cc` wrapper:
  kbuild's arch/arm Makefile passes `-march=armv7-a`/`-msoft-float`/
  `-mgeneral-regs-only` style flags; zig cc (clang-based, Zig-native CPU
  model) answers `unknown CPU feature: 'armv7'` and
  `unsupported option '-mgeneral-regs-only'`.  GCC's two-argument
  `-mcpu cortex_a9` form is rejected outright (`unknown clang option`).
  **Not viable for U-Boot or the kernel without a maintained
  flag-translation layer and upstream porting work** -- both trees are
  GCC/Clang-first.
- Conclusion: `zig cc` remains validated for self-contained cross checks
  (and Zig is used for soft-core firmware under `sw/`); the HPS userspace
  tooling is now Rust under `hps/` (docs/25). The Linux/U-Boot cross builds
  use the container's Debian arm GCC 14.2.0.

## Package layout

```
pyproject.toml        single uv project (CLI + cocotb env, python >=3.12,<3.14)
build.py              the project description (authoritative; loaded by pybuild)
pybuild/              reusable build-system implementation (single package)
  cli/                the ingrid CLI (Typer, Annotated params, Rich output)
  reporting.py        Rich panels/tables (all dynamic text escaped)
  errors.py           user-facing error types
  config/             typed schema (board, filesets, maps, sources,
                      decisions, project, TOML overrides); the values live
                      in build.py
  tools/              tool specs, resolution order, version probing
  ninja/              manifest model, emitter, graph generator, runner
  sim/runner.py       cocotb runner
  cpp_ops.py          Conan 2 + CMake (Ninja) helper for C++20 sim targets
  mapgen.py           register-map view generator (reads ProjectConfig.maps)
  sources_ops.py      explicit pinned-source fetch
sim/test/             cocotb benches (sim.test.* modules)
tests/                pytest: config, tools, ninja graph, CLI
build/                generated build.ninja + stamps/logs (git-ignored;
                      also holds Swim's build/spade.sv -- see above)
```
