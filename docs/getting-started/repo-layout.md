# Repository Layout & Developer Guide

## What's in this repo

```
pyproject.toml           single uv project: ingrid CLI + cocotb env (+ optional docs group)
.clang-tidy              C++20 clang-tidy static analysis rules (WarningsAsErrors: '*')
.clang-format            C++20 LLVM-based formatting style (100 cols, 4-space indent)
build.py                 the authoritative project description (loaded by pybuild)
pybuild/                 the reusable build-system implementation (see build-system.md)
  cli/                     the ingrid CLI (Typer + Rich)
  config/                  typed schema: board/filesets/maps/sources/decisions/
                           project (dataclasses; values come from build.py)
  cpp_ops.py               Conan 2 + CMake (Ninja) helper invoked by Ninja for C++20 targets
  mapgen.py                generated SV/C/Zig/Rust/ld/JSON/Markdown views of the platform map
  docs_stage.py            pure-Markdown -> Sphinx staging helper (invoked by Ninja)
  qsys_stage.py            patch staged .qsys core PLL frequency from platform JSON
  qsys_ops.py              content-preserving QSys/GHRD staging + input digest stamp
  spade_ops.py             Swim runner with portable cached spadec compiler
  tools/                   tool specs + resolution order + version probing
  ninja/                   manifest model, emitter, graph generator, bounded Ninja jobs
  sim/runner.py            cocotb runner (shared Verilator build + isolated test runs)
swim.toml / swim.lock    the root Swim project: pinned Spade compiler revision
src/                     Spade sources (Swim treats every subdirectory as a Spade module)
  main.spade               active RV64IM M-mode core (`ingrid_spade_core`)
  decode.spade, alu.spade, multiplier.spade, divider.spade, csr.spade,
  pmp.spade, mmu.spade, regfile.spade, avalon_mm.spade, memory_unit.spade,
  cache_l1_v0.spade, uart.spade, clint.spade, common.spade
hps/                     Rust library + thin CLI for the Ingrid HPS boundary (Cargo workspace)
rtl/                     project SystemVerilog
  ingrid/                  historical RV64 reference components and tests
                           (see rtl/ingrid/README.md); not the active core
  archive/spade_sv/        archived SV twin for opt-in historical Fmax comparison
  reference/               nonsynthesizable RV32 reference model
  smoke_blinky.sv          counter/LED (Verilator+cocotb sanity)
  smoke_axil_periph.sv     AXI4-Lite register block (ID/SCRATCH/COUNT/CTRL)
  smoke_axi_mem.sv         AXI4 slave RAM with W-backpressure + variable R latency
  de10_nano_blinky.sv      board-facing top matching the ported pin constraints
sim/                     cocotb benches + standalone Verilator harness
  test/                    unit and single-DUT cocotb benches (sim.test.*)
  ip/                      verification IP + nonsynthesizable helpers
  verilator/               portable fabric top + C++20 Verilator harness (CMake + Conan 2 + {fmt}) for Rust HPS E2E sim
  run_tests.py             thin wrapper (preserved CLI)
  run_soc.py               reserved whole-chip/stack entry point (not implemented)
tests/                   pytest: config, tools, ninja graph, CLI behavior
build/                   generated build.ninja + stamps/logs + build/spade.sv + build/docs/
                         (disposable, git-ignored; shared with Swim -- swim
                         clean wipes it all, see build-system.md)
Bender.yml               ordered HDL source sets; Bender.lock pins HDL dependencies
quartus/                 headless Quartus project scripts + ported SDC/pins
platform/                Platform Designer (Qsys) HPS Tcl + reviewed GHRD (`platform/ghrd/`)
sw/                      Zig soft-core firmware tree (library + bootloader + probes/apps) + tools
kernel/                  Standalone Zig 0.17.1 RV64IM kernel baseline (`kernel/README.md`)
toolchain/               Zig firmware + legacy xPack RISC-V GCC; Rust, Bender, Swim, Conan 2 install scripts; container recipes
docs/                    pure GFM Markdown documentation (living + history/)
docs-site/               standalone Sphinx (Read the Docs theme) wrapper config
```

## Proven commands (all passing)

The workflow is `uv run ingrid ...` (docs/06). The old handwritten
Makefiles are retired; every entry point now goes through the generated
Ninja graph:

```bash
uv sync                          # python env (uv): cocotb 2.0.1, typer, rich
toolchain/install-bender.sh      # pinned Bender in ignored build/tools/
toolchain/install-swim.sh        # pinned Swim in ignored build/tools/
toolchain/install-conan.sh       # pinned Conan 2 in ignored build/tools/conan/
toolchain/install-zig.sh         # pinned Zig firmware toolchain (soft core)
toolchain/install-rust.sh        # Rust + ARM Cortex-A9 musl target for HPS library/CLI
uv run ingrid doctor             # per-target dependency report (versions, paths, blockers)
uv run ingrid test               # lint + cocotb + QEMU + HPS check/tests
uv run ingrid test spade         # Cocotb suites for the generated Spade core & peripherals
uv run ingrid test smoke --sim questa   # cocotb tests under licensed Questa-Altera Starter
uv run ingrid build firmware     # Zig soft-core firmware build
uv run ingrid build hps          # Rust HPS library/CLI ARM Cortex-A9 cross-build
uv run ingrid test hps           # Rust HPS workspace check + behavioral tests
uv run ingrid build hps-sim      # Standalone Verilator fabric simulator binary (C++20, CMake + Conan 2)
uv run ingrid lint cpp           # C++20 strict warnings + clang-tidy + clang-format (+ optional cppcheck)
uv run ingrid test hps-sim       # End-to-end Rust HPS <-> Verilator fabric tests
uv run ingrid build soc          # headless Quartus compile -> SOF -> RBF
uv sync --group docs             # one-time optional Sphinx RTD docs dependencies
uv run ingrid build docs         # build standalone Sphinx HTML docs under build/docs/html/
```

Vendor toolchain env: `source toolchain/env-quartus.sh` (Quartus/Questa on
PATH + `SALT_LICENSE_SERVER`). The CLI also auto-discovers the
vendor-default install locations (`~/altera_lite/<ver>/...`) and honors
`QUARTUS_ROOTDIR`/`QUESTA_HOME`/`INGRID_TOOL_*` env overrides
([Build System](build-system.md)).

See [Toolchain Research](../history/decisions/02-toolchain-research.md) for the
initial compatibility matrix, [Toolchain Setup](toolchain-setup.md) for the
manual Quartus/Questa setup, and [Build System](build-system.md) for the
build-system architecture.

Once Quartus is installed and `QUARTUS_ROOTDIR` is set:

```bash
uv run ingrid build soc           # headless compile of de10_nano_blinky -> SOF -> RBF
uv run ingrid graph soc           # shows the QSys/HPS platform target and its blockers
```

## cocotb/Verilator flow notes (hard-won API details)

- Ninja asks Bender for each ordered HDL fileset. Verilator DUTs are built
  once per `(dut, parameters, source set, build flags)` in
  `sim_build/<dut>__<param_hash>__verilator/` by a `VERILATOR_BUILD` edge
  (bounded by the `verilator_build` pool, depth 2) and reused by every
  `COCOTB_RUN` edge via `--run-only`; each run uses its own isolated
  `sim_build/<dut>__<test_module>[__<case>]__<simulator>/` work directory
  for `results.xml` and trace output. Questa keeps the per-test
  `sim_build/<dut>__<test_module>__questa/` build/run directory (serialized
  by the `questa` pool). Direct `python -m pybuild.sim.runner ...` builds
  the shared Verilator binary only when absent/stale and otherwise reuses it.
- Verilator build args: `-Wno-fatal --timing --threads 1 -CFLAGS <opt>`
  (`-O1` for short unit/core DUTs, `-O2` for the long SoC DUTs declared in
  `SimConfig.verilator_slow_duts`; timing is needed for `always @(posedge)`
  style RTL; -Wno-fatal keeps lint noise non-fatal until the code is cleaned
  deliberately). `ccache` is detected on `PATH` and passed through
  Verilator's `OBJCACHE` hook; it is optional and cleanly disabled when
  absent or with `INGRID_CCACHE=0`.
- Slow test modules can be split case-by-case through
  `SimConfig.test_case_splits` (`COCOTB_TEST_FILTER` via `--test-case`);
  UART-heavy boot-slice benches use the simulation-only
  `UART_BAUD_DIVISOR=1` parameter override and derive their bit period from
  `INGRID_PARAM_UART_BAUD_DIVISOR`. The boot-slice and restart-torture benches
  use cocotb's GPI `Clock` and event-driven idle-waiting BFMs instead of
  Python timer/edge polling loops. The multi-ms soak flows remain on the RTL
  Verilator+cocotb benches (same assertions, full RTL coverage); the standalone
  C++20 `ingrid_fabric_sim` harness stays focused on Rust HPS end-to-end tests
  rather than duplicating RTL bench coverage.
- cocotbext-axi buses: `AxiLiteBus.from_prefix(dut, "s_axil")` — **no trailing
  underscore** in the prefix (the library adds `_`). AXI4 requires
  `awid/arid/bid/rid` present in the DUT or the bus constructor crashes.
- Transaction API: `read(address, length_in_bytes)` returns an object whose
  `.data` is `bytes`; `write(address, bytes)`.
- Event-driven measurement of handshakes beats polling (`RisingEdge(signal)`
  works on non-clock signals; polling after `RisingEdge(clk)` races with
  one-cycle-long valid pulses).

## Historical porting order & current roadmap

The initial RV64 porting sequence (RV64 core, memory latency contract, M-mode
traps/interrupts, GHRD/DE10-Nano bring-up) has been completed and is preserved
in [history/decisions/08-next-stage-sprint.md](../history/decisions/08-next-stage-sprint.md)
and [history/changelog.md](../history/changelog.md). For what is implemented
today versus deferred roadmap items (caches, S/U modes, RISC-V Linux), see
[System Overview](../architecture/system-overview.md). Do **not** port legacy
`edalize`, `modelsim.ini`, `verilog_libs/`, or generated build artifacts.

## HPS Linux integration notes (from zangman guide, verified current 2026)

The guide is maintained and now references 2026-era tags (U-Boot `v2026.07`).
Key points relevant to our architecture:

- **Boot chain**: BootROM → SPL+U-Boot (`u-boot-with-spl.sfp` from
  `make ARCH=arm socfpga_de10_nano_defconfig`), then kernel. U-Boot can flash
  the FPGA at boot from `soc_system.rbf` on the FAT partition (`fpga load 0
  0x2000000 0x700000`), or better, via a `u-boot.scr` boot script so we never
  rebuild U-Boot to change the design.
- **Runtime FPGA reconfiguration from Linux (FPGA manager)**:
  1. MSEL switches all ON (so BootROM doesn't consume the config image).
  2. Generate `.rbf` from the `.sof` (`quartus_cpf` — the `rbf` target of the
     generated Ninja graph, part of `ingrid build soc`).
  3. Copy `.rbf` + a small device-tree overlay (`.dtbo`) setting
     `firmware-name` under `/soc/base_fpga_region` to `/lib/firmware`.
  4. Apply via configfs: `mkdir /config/device-tree/overlays/<name>`;
     `echo -n <name>.dtbo > <name>/path`; check `<name>/status` == `applied`.
  - Kernel must be built with FPGA manager + FPGA bridge + configfs-overlay
    support (zangman's kernel build page covers the options).
- **Handoff data**: the `soc_system.rbf` used by U-Boot and the `.rbf` used by
  FPGA manager are both produced from the same `.sof`. The HPS handoff file
  (`hps-isocrd`/`handoff` data) matters only for *boot-time* FPGA
  configuration via the BootROM/U-Boot path; with the FPGA-manager runtime
  flow the bootloader does not need per-design handoff. The Quartus-generated
  `hps.xml`/`.sopcinfo` (Platform Designer handoff) feeds U-Boot's
  `socfpga_plat_ipc`/clock configuration — i.e. U-Boot builds stay coupled to
  the Platform Designer configuration, but **not** to Quartus point releases.
- **Coupling summary**:
  - Coupled to Quartus release: `qsys-generate` output (RTL + handoff),
    precompiled IP simulation libraries, `sopcinfo` for U-Boot clock config.
  - Independent: U-Boot (upstream `v2026.07` works), Linux kernel
    (5.15+ has the FPGA manager/bridge drivers for Cyclone V; newer is fine),
    device tree overlays, userspace tooling (UIO for MMIO, `uio_pdrv_genirq`
    + interrupt handling for f2h IRQs), Rust HPS library/CLI (cross-build with
    `uv run ingrid build hps`; static musl bundled).
- **MMIO/interrupts from userspace**: UIO (`uio_pdrv_genirq`) can bind to a
  confirmed FPGA-region device-tree node; confirmed FPGA→HPS lines can then
  appear as UIO IRQs. The Rust boundary library discovers devices, plans maps,
  exposes BRAM/mailbox/boot primitives, and hides the Linux adapters behind
  one API. Register access is implemented for the reviewed GHRD; confirmed
  IRQ handling still awaits the HPS address/interrupt/device-tree contract.

## JTAG / USB-Blaster II bring-up (verified on hardware 2026-12-19)

The DE10-Nano's onboard USB-Blaster II enumerates as `09fb:6810` (sometimes
`09fb:6010` "DE-SoC" after re-enumeration). Without a udev rule the device
node is `root:root 0660` and the user-level `jtagd` cannot open it — Quartus
reports "No JTAG hardware available".

Fix (already installed on this host):

```bash
sudo toolchain/install-jtag-udev.sh   # installs toolchain/60-altera-usb-blaster.rules
                                      # + udevadm reload/trigger
```

Verified result:

```
$ jtagconfig
1) DE-SoC [1-3]
  4BA00477   SOCVHPS              # ARM Cortex-A9 HPS JTAG TAP
  02D020DD   5CSEBA6(.|ES)/5CSEMA6/..   # Cyclone V fabric TAP
$ quartus_pgm -l
1) DE-SoC [1-3]
```

Programming the fabric from the host (SOFA→SOF over JTAG):

```bash
source toolchain/env-quartus.sh
quartus_pgm -m jtag -o "p;quartus/build/output_files/ingrid_smoke.sof"
```

(Only do this with explicit approval — it reconfigures the FPGA fabric.)

## Untested / blocked items (do not trust until re-verified)

- ~~Everything under `quartus/` and `platform/`~~ — the headless **Quartus
  compile flow is now verified working** (SOF + RBF, 2026-12-19). Still
  untested: `platform/` (qsys-script HPS generation — component names must be
  confirmed against 25.1's HPS IP), and compiling the old 23.1 BRAM IP.
- LED pin `W15` from the old project — verify against the DE10-Nano manual
  before wiring real I/O.
- Questa-Altera Starter simulation of cocotb 2.x on this machine — historically
  analogous combo worked (Questa-Intel Starter 64 2024.1 + cocotb 1.9.2), but
  the 25.1 bundle must be re-validated.
