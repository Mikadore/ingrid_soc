# Reviewed DE10-Nano GHRD Baseline

> [!NOTE]
> **Current system state:** The saved system in `platform/ghrd/soc_system.qsys`
> includes the **32 KiB** Quartus-initialized `onchip_memory2_0` (carrying the
> 4096-word linked Zig bootloader HEX at LW `0x20000..0x27FFF` / HPS
> `0xFF22_0000..0xFF22_7FFF`), the `core_pll` RV64IM `ingrid_spade_core`
> (80 MHz default, staged from `PlatformMapConfig.core_clock_hz` in `build.py`)
> with its embedded Spade `ingrid_cache_l1_v0` (16 KiB unified L1) and direct 256-bit `avm_ddr`
> master wired 1:1 to `hps_0.f2h_sdram0_data` on `core_pll` (replacing the
> unused `f2sdram_only_master`, giving core `0x8000_0000..0x83FF_FFFF` ↔ HPS
> physical `0x3000_0000..0x33FF_FFFF`, 64 MiB), the 64-byte `ingrid_bringup`
> warm-restart sequencer (`0x7000..0x703F` LW / `0xFF20_7000..0xFF20_703F` HPS,
> 4-bit Gray-coded `drain_stage_gray[3:0]`), the 50 MHz `ingrid_mailbox`
> doorbell (`0x20000` core / `0xFF20_8000` HPS) with `irq_hps` wired to
> `hps_0.f2h_irq0[3]` (GIC SPI `43`, active-high level `4`), the
> `core_pll`-domain `ingrid_uart` (`0x20100`, Arduino D0/D1, build-generated
> baud divisor), the `core_pll`-domain `ingrid_clint` (`0x20200`, driving
> `irq_software` and `irq_timer`), the dual-clock `ingrid_cache_ctrl`
> (`0x20300` core / `0xFF20_9000` HPS, `maint` conduit to the core wrapper),
> and the `core_pll`-domain SiFive `ingrid_plic` (`0x0C00_0000`, 4 sources,
> 2 contexts driving `irq_m_external` and `irq_s_external`).
> Synchronous soft-reset conduits (`mbox_soft_rst`, `uart_soft_rst`,
> `clint_soft_rst`, `cache_ctrl_soft_rst`, `plic_soft_rst`) allow repeatable
> HPS-requested warm core restart (with 6 low-bus barriers + DDR bank-reordering
> drain + L1 cache invalidation) without resetting `mm_interconnect_0`,
> `onchip_memory2_0`, or `f2h_sdram0`. `ghrd-rbf` emits a compressed `.rbf`
> (`-o bitstream_compression=on`) matching DE10-Nano `MSEL=0x0A`. Mailbox
> (Source 1 via the single `clk_0`→`core_pll` `altera_irq_clock_crosser`) and
> UART (Source 2) external interrupts feed `ingrid_plic`. See
> [DDR3 Main Memory & Unified L1 Cache](../../features/ddr3-and-l1-cache.md),
> [HPS Boot Handoff](../../features/hps-boot-handoff.md),
> [Fabric UART](../../features/fabric-uart.md),
> [CLINT](../../features/clint.md),
> [Platform Wrapper and Bus](../../core-overview/platform-wrapper-and-bus.md),
> and [Memory & IRQ Map](../../architecture/memory-and-irq-map.md) for current
> contracts. Earlier historical 2026-12-21/22 bring-up sections below are
> retained for provenance.

This opt-in build stages the saved GHRD Platform Designer system and Quartus
project into `build/ghrd/`. It does not program the FPGA or write an SD card.
It is a reference baseline, not the finished Ingrid shell.

## QSys Interconnect, Clock Domains, Reset Tree & Interrupt Wiring

```mermaid
flowchart TB
    subgraph CLK50["50 MHz Fabric Domain (clk_0 / clk_0.clk_reset from hps_0.h2f_reset)"]
        HPS["hps_0 (ARM Cortex-A9: h2f_lw_axi_master, f2h_irq0, f2h_sdram0)"]
        MMB["mm_bridge_0 (32-bit LW Bridge @ 0xFF20_0000)"]
        BRINGUP["ingrid_bringup (LW 0x7000, 64 B, 4-bit Gray stage)"]
        MBOX["ingrid_mailbox (s1 LW 0x8000 / s0 Core 0x20000)"]
        BRAM["onchip_memory2_0 (32 KiB Dual-Port BRAM, s1 LW 0x20000 / s2 Core 0x0)"]
        IRQ_CDC["mailbox_irq_crosser (altera_irq_clock_crosser clk_0 -> core_pll)"]
        PLL["core_pll (altera_pll: 50 MHz ref -> core_clock_hz)"]
    end

    subgraph CLKCORE["Core PLL Domain (core_pll.outclk0 / core_reset_controller)"]
        CRST["core_reset_controller (SYNC_DEPTH=2: h2f_reset + !core_pll.locked)"]
        CORE["ingrid_spade_core_wrapper (ingrid_spade_core + ingrid_cache_l1_v0)"]
        AVM["soc_system_mm_interconnect_0 (64-bit avm + QSys handshake clock crossers)"]
        UART["ingrid_uart (Core 0x20100, Arduino D0/D2)"]
        CLINT["ingrid_clint (Core 0x20200, MSIP/MTIME/MTIMECMP)"]
        CCTRL["ingrid_cache_ctrl (s0 Core 0x20300 / s1 LW 0x9000 internal CDC)"]
        PLIC["ingrid_plic (Core 0x0C00_0000, 4 MiB, 4 sources, Context 0 M / Context 1 S)"]
    end

    HPS --> MMB
    MMB --> BRINGUP
    MMB --> MBOX
    MMB --> BRAM
    MMB -->|"s1 (clk_0)"| CCTRL

    PLL -->|"outclk0"| CRST
    CRST -->|"hard rst (core_pll)"| CORE
    CRST -->|"hard rst"| UART
    CRST -->|"hard rst"| CLINT
    CRST -->|"hard rst"| CCTRL
    CRST -->|"hard rst"| PLIC

    CORE -->|"avm (low valid windows)"| AVM
    AVM -->|"QSys CDC"| BRAM
    AVM -->|"QSys CDC"| MBOX
    AVM --> UART
    AVM --> CLINT
    AVM --> CCTRL
    AVM --> PLIC
    CORE -->|"avm_ddr (256-bit WORDS direct 1:1, 0x3000_0000..0x33FF_FFFF)"| HPS

    BRINGUP -->|"core_release / restart_req / reset_phase_go (CDC)"| CORE
    BRINGUP -->|"mbox_soft_rst (clk_0)"| MBOX
    CORE -->|"uart/clint/cache_ctrl/plic soft_rst (core_pll)"| UART
    CORE -.->|"soft_rst"| CLINT
    CORE -.->|"soft_rst"| CCTRL
    CORE -.->|"soft_rst"| PLIC
    CCTRL <-->|"maint conduit (clk_core)"| CORE

    MBOX -->|"irq_hps -> f2h_irq0[3] (GIC SPI 43 / ID 75)"| HPS
    MBOX -->|"irq (PENDING)"| IRQ_CDC
    IRQ_CDC -->|"Source 1"| PLIC
    UART -->|"Source 2"| PLIC
    PLIC -->|"irq_m_external / irq_s_external"| CORE
    CLINT -->|"irq_software / irq_timer / mtime_value"| CORE
```

## Source and changes

The inputs in `platform/ghrd/` come from the reviewed working copy
`ghrd-ignore-partitions-test-2026-12-19-ingrid-working-copy`. The saved
`soc_system.qsys` retains the existing HPS, clocks, reset, bridge, peripheral
and interrupt configuration. It now also contains the user-configured
dual-port 128 KiB on-chip RAM (`onchip_memory2_0`, 64-bit, single clock,
one-cycle reads, `OLD_DATA`) and the connected Spade core wrapper:

- HPS path: `hps_0.h2f_lw_axi_master -> mm_bridge_0.s0` and
  `mm_bridge_0.m0 -> onchip_memory2_0.s1` at `0x00020000–0x0003ffff`.
- Shell path: `ingrid_spade_core.avm -> onchip_memory2_0.s2`; the shell
  runs from `core_pll.outclk0`, generated at 40 MHz from the 50 MHz
  `clk_0` reference. Its reset controller combines the base reset and PLL
  unlock, with deassertion synchronized to the core clock. *(Initial bring-up
  baseline note: during the initial 2026-12-22 run below, the wrapper tied
  `irq_software` low, `irq_timer` was unconnected, and the core used a
  halt-on-fault RV64I environment; the current system replaces that with
  RV64IM, M-mode traps/`WFI`, and `ingrid_clint` driving `irq_software` and
  `irq_timer` as summarized in the banner above and in
  [Platform Wrapper and Bus](../../core-overview/platform-wrapper-and-bus.md).)*
  The core is held in reset by default and released by HPS control; the first
  controlled program-level run on the board is documented in
  [docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md). The
  component also exposes
  `status` (halt/halt_reason/halt_pc/core_released) and `debug`
  (dbg_addr/dbg_value) conduits. The `status` conduit and the new `control`
  conduit (`core_release`) are connected to the 50 MHz
  `ingrid_bringup` register block at `0x00007000–0x0000701f` (HPS physical
  `0xff207000–0xff20701f`); `debug` remains unconnected. The wrapper holds
  the core in reset until the HPS writes the sticky release bit, and
  synchronizes the stable halt snapshot to the HPS-facing clock; see
  [docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md).
- `mm_bridge_0.m0 -> ILC.avalon_slave` (and the JTAG debug master mapping)
  is at `0x00006000–0x000060ff`, resolving the old `0x30000` mapping.

The QSF and top-level are derived from the Terasic DE10-Nano GHRD; the
debounce source retains its Altera license notice. Generated vendor files and
the external GHRD's compilation databases are not checked in. The supplied
GHRD copy did not include a general redistribution license; the applicable
terms for the imported Terasic and Altera sources have not been independently
established.

One Platform Designer integration detail: the Swim-generated `build/spade.sv`
ends with an active `default_nettype none` and never resets it. Platform
Designer copies that file into the system's submodule list ahead of other
components, so the directive leaks and the first later file that relies on
implicit nets (`hps_sdram_pll.sv`) fails Analysis & Synthesis with Error
10162. The component wrapper
(`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`) therefore
resets `default_nettype wire` at its end; it sits directly after `spade.sv`
in the component filesets, so the rest of the compile order is unaffected.

Spade's generated escaped module identifiers include `::` namespace
separators, and Swim emits Yosys-style `(* src = "..." *)` source-location
attributes. Quartus 25.1 parses `::` as a scope operator (failing compilation)
and emits thousands of `Warning (10335)` diagnostics for `src` attributes, so
the Ninja graph produces `build/spade.quartus.sv` via `pybuild.spade_verilog`
with `(* src = "..." *)` stripped (preserving all other synthesis attributes)
and deterministic flat module names for Platform Designer. The original
`build/spade.sv` remains the Bender and simulation input; neither generated
file should be edited by hand.

The QSF now explicitly registers the top-level HDL and removes the dangling
`intr_capturer.v` entry, which did not exist in the reviewed copy. The
previous generated `hps_reset` wrapper is replaced by a small explicit
`altsource_probe` instance with the same parameter values. Other pin and
system settings remain as observed. The original source stays untouched.

## Build

With Quartus Prime Lite 25.1std installed:

```bash
source toolchain/env-quartus.sh
uv run ingrid graph soc
ninja -f build/build.ninja platform-generate      # Qsys, sopcinfo, staged Spade & bootloader HEX
ninja -f build/build.ninja ghrd-bitstream         # full sign-off compile, SOF, and 4-corner STA
ninja -f build/build.ninja ghrd-rbf               # optional SOF to RBF conversion
ninja -f build/build.ninja ghrd-bitstream-fast    # fast dev compile (FAST FIT, skips STA -> *_fast.sof)
ninja -f build/build.ninja ghrd-rbf-fast          # optional fast dev SOF to RBF conversion
ninja -f build/build.ninja ghrd-update-mif        # bootloader-only HEX refresh in DE10_NANO_SoC_GHRD.sof (~20s)
ninja -f build/build.ninja ghrd-update-mif-fast   # bootloader-only HEX refresh in DE10_NANO_SoC_GHRD_fast.sof (~20s)
ninja -f build/build.ninja test-ip-questa         # Questa cocotb suite for the RAM IP
```

Python declares the input files in `build.py` and Ninja stages only those
files, generates the system and compiles the Quartus project. The toolchain
must be installed locally; the baseline does not require the external GHRD
directory. Platform Designer component metadata and the wrapper for the
Spade core are staged under
`platform/ghrd/ip/ingrid_spade_core/`; the HPS bring-up, mailbox, UART,
CLINT, and cache/DDR control components are staged under
`platform/ghrd/ip/ingrid_{bringup,mailbox,uart,clint,cache_ctrl}/`; the
Swim-generated `build/spade.sv` is transformed into `build/spade.quartus.sv` and staged into
`build/ghrd/soc_system/synthesis/submodules/spade.sv` by a dedicated post-QSys
Ninja edge (`GHRD_STAGE_SPADE`), and `build/sw/bootloader/bootloader.hex` is
staged by `GHRD_STAGE_INIT_HEX` (both into `submodules/` and the project root
for `quartus_cdb --update_mif`). Because `QSYS_BASELINE` only has an
order-only prerequisite on `build/spade.quartus.sv`, pure Spade RTL edits and
bootloader-only edits skip the ~90s `qsys-generate` run while QSys structural
edits (`.qsys`, `*_hw.tcl`, platform map/clock) regenerate QSys and re-sync
both files automatically. The `QSYS_STAGE` edge stages all declared inputs
with content-preserving writes and a content-digest stamp (`restat = 1`), so
even after a `git checkout`/rebase bumps source mtimes, byte-identical QSys
inputs skip `qsys-generate`; any real `.qsys`, `*_hw.tcl`, `_map_pkg.sv` or
`ingrid_platform.json` content change still forces regeneration.

> [!NOTE]
> **Sign-off vs. fast developer iteration:** `ghrd-bitstream-fast` writes an
> isolated `build/ghrd/output_files/DE10_NANO_SoC_GHRD_fast.sof` using
> `FITTER_EFFORT "FAST FIT"`, `PLACEMENT_EFFORT_MULTIPLIER 0.5`,
> `ROUTER_EFFORT_MULTIPLIER 0.5`, `OPTIMIZE_MULTI_CORNER_TIMING OFF`, and
> skips `quartus_sta`. It is intended
> for rapid functional iteration only; always run `ghrd-bitstream` for full
> 4-corner timing sign-off. `ghrd-update-mif` and `ghrd-update-mif-fast`
> refresh only the on-chip RAM bootloader HEX inside an already-fitted database
> via `quartus_cdb --update_mif` + `quartus_asm` (verifying that
> `soc_system_onchip_memory2_0.hex` was processed, not skipped) and do not
> pick up RTL changes. `soc` continues to mean the existing
blinky smoke design. The future `ingrid-platform-generate` remains blocked
pending Ingrid's own map, IRQs and wiring; this reference build does not
resolve them. Connecting the core does not verify core execution,
program loading, or RAM behavior under a running core.

The result includes `build/ghrd/soc_system.sopcinfo`, the Quartus reports
under `build/ghrd/output_files/`, and HPS handoff under
`build/ghrd/hps_isw_handoff/`. The SYSID timestamp is generated at build
time, so bit-for-bit reproducibility is not expected. Repeat invocations
re-run `swim build` (a cheap no-op — Swim re-stamps its output and lock
every time) but do not regenerate the Platform Designer system or
recompile: the GHRD edges consume the content-committed Spade snapshot
`build/spade.sv.committed`, which is only rewritten when the Spade output
actually changes (restat keeps it clean when the copy is skipped).

## RAM simulation IP (Questa cocotb suite)

The saved system's actual RAM IP — `onchip_memory2_0`
(`altera_avalon_onchip_memory2`: dual-port 64-bit M10K — **32 KiB** in the
current split BRAM/DDR3 system, originally 128 KiB during initial bring-up —
single clock, one-cycle reads, OLD_DATA mixed-port read-during-write) — has a
dedicated opt-in cocotb suite that drives the *generated synthesis module*
rather than the portable reference RAM of docs/11:

- DUT wrapper: `sim/ip/ghrd_onchip_ram_sim.sv` (simulation-only; it binds
  `build/ghrd/soc_system/synthesis/submodules/soc_system_onchip_memory2_0.v`,
  a `platform-generate` byproduct, and ties the vendor control inputs the
  GHRD connections imply: ports enabled, no freeze/reset/reset-request).
- Bench: `sim/test/test_ghrd_onchip_ram.py`; Ninja alias
  `test-ip-questa` (`ninja -f build/build.ninja test-ip-questa`).
- The vendor model instantiates altera_mf `altsyncram`, which resolves from
  Questa's precompiled `altera_mf_ver` library (`--vsim-lib altera_mf_ver`
  on the runner; `-L altera_mf_ver` for vsim). There is no in-tree Verilator
  model, so the suite is Questa-only (license-gated) and never joins the
  smoke aliases; a clean checkout regenerates the HDL first because the
  sources-list edge depends on the generated system's `.qip`.

Covered: writes and reads through both ports (`s1` HPS side, `s2` shell
side), byte-enable lane masking and preservation on both ports, the
configured one-cycle synchronous read (registered output: no pre-edge
combinational update, data holds while the address is held even with the
port deselected), no-commit cases (no chipselect / no write), cross-port
visibility with partial byte writes, simultaneous same-word reads on both
ports, and concurrent different-word accesses in both directions.

Deliberately not asserted: any same-edge cross-port access to the same word
with a write on either port. The IP configures mixed-port read-during-write
as OLD_DATA, but the altera_mf behavioral model resolves that same-timestep
read/write race by internal event ordering (observed new-data), so a
simulator value is not a contract; a same-edge write-write is undefined for
M10K dual-port memory as well (docs/11 collision rule). Same-port
read-during-write is also left out. If a mixed-port same-word
read-during-write value ever matters to the platform, verify it on
hardware. The bench initializes all checked words through the ports, so the
(uninitialized) power-up contents never influence results.

## Verification boundaries

On Quartus Prime Lite 25.1std Build 1129, the staged prototype and the
Ninja-driven baseline completed full compilation. The Ninja build also
produced an RBF, and a repeat invocation reported no work. The generated
`hps.xml` and `emif.xml` were byte-identical to the saved working-copy handoff (SHA-256
`12ccd88ba4cb633726f89fc826b33b32cc528ea58884ac3c93b0a81b896ef5c8`
and `0b13a1a4b9bc35f040e2a162cd2e784732b6067bd571dc42bdaa61c0fc374ad0`,
respectively). Generated `.sopcinfo` comparison found all 1,824 HPS
parameters, bridge/clock parameters, and the endpoints and recorded base
addresses and IRQ numbers of Avalon and interrupt connections equal to the
saved reference. The system ID timestamp changed on generation.

The fitter reported critical warnings 169085 (72 of 172 pins lack exact
location assignments) and 174073 (`HPS_DDR3_RZQ` lacks an exact location
assignment); the saved reference fitter reported the same warnings. Platform
Designer also warned about clock/reset on the IRQ mappers. These observations
are not a review or a waiver of the warnings.

The original saved design was reported working on the board. A new compile
does not by itself establish that its generated handoff matches the running
preloader, that Linux can access the peripherals, or that its bitstream has
been loaded and tested. Those were checked for the 40 MHz follow-up below.
Existing Quartus pin, DDR calibration and timing warnings must still be
examined in the new reports; the build does not silence them.

## First DE10-Nano HPS-to-fabric smoke result

On 2026-12-21, the serial-enabled SD image booted to Debian 13 with SSH. The
new systemd link rule kept the board MAC fixed. Quartus Programmer loaded the
generated GHRD SOF through JTAG, explicitly bypassing the HPS TAP and
programming the Cyclone V fabric TAP.

Linux initially reported the lightweight HPS-to-FPGA bridge disabled. The
kernel's FPGA bridge `state` attribute is read-only, and this image does not
enable device-tree configfs overlays. For this one-shot check, the bridge was
enabled using the same reset-controller and L3-remap sequence as the Linux
SoCFPGA bridge driver's enable operation. The bridge state then reported
`enabled`.

Using the generated `.sopcinfo` map through that bridge:

- Read system ID `0x494e4752` at `0xff201000`; this matches the configured
  `sysid_qsys` value.
- Wrote `0x00000001` to the output LED PIO at `0xff203000`, read it back, and
  restored its previous `0x0000007f` value.

The new ARM HPS CLI was then cross-built and copied over SSH to
`/tmp/ingrid-hps-ghrd-smoke` on the board. Running as root, it reported the
bridge enabled and read the expected system ID `0x494e4752` and timestamp. Its
`ghrd bridge enable` command repeated the enable sequence, verified that the
bridge reset was deasserted, and read the expected system ID. The L3 remap
register is write-only on Cyclone V, so it has no readable register
readback. `ghrd led get` read `0x7f`. `ghrd led set --value 1` wrote and
verified `0x01`; a final write restored and verified `0x7f`. Native HPS tests
passed (27 tests), and the ARM Cortex-A9 executable
cross-build passed. The executable is currently a build artifact copied for
this smoke test; it is not installed into the SD image.

This verifies live HPS lightweight-bridge reads and writes against the
compiled GHRD. The bitstream was loaded through JTAG rather than the Linux
FPGA manager, so `/sys/class/fpga_manager/fpga0/state` still reports
`power off`. This JTAG-loaded image is not stored for automatic reload, and
the bridge enable is volatile. After a reset or power cycle, reload and
re-enable may be necessary. The current CLI uses fixed addresses for the
reviewed GHRD and accesses `/dev/mem`; it is a one-shot bring-up path, not the
runtime lifecycle manager. The planned Rust HPS lifecycle owner will own FPGA and
bridge lifecycle, with systemd available to supervise it. This smoke result
does not verify the Ingrid CPU, shared RAM, or an Ingrid-owned Platform
Designer system.

## UIO BRAM binding and initial 50 MHz board smoke (2026-12-22)

The confirmed `onchip_memory2_0.s1` window `0x00020000–0x0003ffff` behind
`mm_bridge_0.m0` translates to HPS physical `0xff220000–0xff23ffff`
(128 KiB). The Rust `hps/ingrid-hps` library provides sysfs discovery, map-offset-aware mapping,
bounds/alignment-checked explicit 32-bit MMIO (with 64-bit helpers as two
ordered 32-bit accesses), and cleanup. `ingrid-hps bram info/read/write/fill`
provides explicit BRAM commands. `image/kernel-de10-nano-uio-bram.patch` adds
the base-DTB `bram@20000` node (`compatible = "uio_pdrv_genirq"`,
`linux,uio-name = "ghrd-bram"`, no interrupts) and the bootargs set
`uio_pdrv_genirq.of_id=uio_pdrv_genirq` for the built-in driver. Mainline
6.18 has no configfs overlay endpoint, so no runtime overlay is assumed.

For this board run, the generated `boot.scr`, DTB, and kernel were staged and
copied into `/boot` on the existing board installation, with the previous
files backed up on the board. The board then rebooted into Debian 13 kernel
`6.18.68 #14` with the UIO driver boot argument. Linux bound `uio0` as
`ghrd-bram`, reporting physical address `0xff220000`, size `0x20000`, and
offset zero. This confirms the live device-tree binding and address window.
The root filesystem was not replaced: the full SD image was built and
statically checked, but was not written to the card.

The latest generated GHRD SOF was loaded into the FPGA with Quartus Programmer
over JTAG. On the rebooted board, `ghrd bridge enable` and `ghrd status`
reported the expected system ID `0x494e4752`; the UIO CLI listed the same BRAM
window, and `ghrd bram info` confirmed the 128 KiB range. The LED PIO changed
from `0x7f` to `0x01` and was restored to `0x7f`. No BRAM contents were read or
written. RAM has no loaded test program, so these checks do not demonstrate
core instruction execution or the HPS/core RAM ownership behavior. The JTAG
image and bridge enable are volatile and may need to be reapplied after reset
or power loss.

Quartus completed Analysis & Synthesis, fitting, timing analysis, and RBF
conversion with zero compile errors. At this point the core was on the 50 MHz
`clk_0` clock and missed timing: Slow 1100 mV 100 C setup slack was
`-2.251 ns`, with reported Fmax `44.94 MHz`. The fitter also reported 72 of
172 pins without exact location assignments (warning 169085) and no exact
location assignment for `HPS_DDR3_RZQ` (warning 174073). This was only an HPS
bridge, LED, and UIO binding smoke test; it did not establish core timing or
program execution.

## 40 MHz core clock follow-up (2026-12-22)

To give the current core design timing margin, `core_pll` now takes the
existing 50 MHz `clk_0` reference and generates a 40.0 MHz core clock. The rest
of the GHRD, including `onchip_memory2_0`, remains at 50 MHz. Platform
Designer inserted handshake clock-crossing logic for both Avalon command and
response paths between the core and the 50 MHz RAM. The core reset combines
the existing base reset with PLL unlock and deasserts synchronously to the
40 MHz core clock.

The full Platform Designer, Quartus, and RBF build completed with zero compile
errors. The timing report identifies the generated core clock at 40.0 MHz.
For the Slow 1100 mV 100 C corner, the worst core-clock setup slack is
`+2.480 ns` and hold slack is `+0.461 ns`; both reports have zero violations.
The critical setup path is still the instruction-to-register-file path, with
17 logic levels and 21.895 ns data delay. Quartus still reports that the
design is not fully constrained overall; unrelated HPS DDR calibration
reports and the existing pin-location warnings remain separate items to
review. A fresh Spade Verilator run passed 43 test cases; its QEMU differential
reference case was skipped because `qemu-riscv64` is not installed.

The 40 MHz SOF was loaded into the board through JTAG. On the running Debian
system, `ghrd status` read the expected SYSID `0x494e4752`; UIO reported
`0xff220000–0xff23ffff` as a 128 KiB range; `bram info` passed its range check;
and the LED PIO changed from `0x7f` to `0x01` and was restored to `0x7f`. No
BRAM contents were read or written. No test program was loaded on the board,
so these checks do not prove program execution across the Qsys Avalon clock
crossing. The physical clock was not measured on the board; 40.0 MHz is
verified from the generated PLL configuration and Quartus timing report. The
JTAG image remains volatile and may need to be reloaded after reset or power
loss.

## Core bring-up controls and first controlled program run (2026-12-22)

The Spade GHRD shell now uses the minimal `ingrid_bringup` Platform Designer
component at `mm_bridge_0.m0` offset `0x00007000–0x0000701f` (HPS physical
`0xff207000–0xff20701f`). Its `CONTROL.CORE_RELEASE` bit resets to 0 at FPGA
configuration, holding the core in reset while the HPS bridge and RAM remain
accessible. The wrapper synchronizes the sticky release level to the 40 MHz
core clock, snapshots halt/reason/PC together, and the 50 MHz bring-up block
synchronizes/captures the payload coherently for HPS reads. The existing
40 MHz core PLL, 50 MHz RAM, and generated handshake Avalon clock crossing
are retained; the SDC exempts synchronizer inputs and bounds the status
payload's arrival time. Register
behavior, reset/transaction analysis (including the generated crosser's
partial-reset hazards measured in Questa), the test program/disassembly,
timing, and both fresh-configuration board runs are in
[docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md).

The review build (SOF BLAKE3
`672c7988200abf7d479cd6258441b7a58f4304923c0252fcfe17b37c905a6175`)
completed with zero compile errors. Slow 1100 mV 100 C core-clock setup
slack is `+2.218 ns`, hold slack `+0.448 ns`; the constrained status payload
has `+12.238 ns` worst setup slack. The overall design remains not fully
constrained and the pre-existing HPS DDR calibration and pin-location
warnings remain. Both controlled program runs (each loaded from
a fresh FPGA configuration via Quartus Programmer, after writing and
verifying the 88-byte RV64I program and sentinels through UIO) reached
`STATUS=0x3` (`halted|released`), `HaltReason=3` (`Ebreak`), `halt_pc=0x48`,
`mem64[0x400]=0x0000000000007f2a`, and `mem32[0x408]=0x00000123`. They do not
claim general RV64I correctness or full timing closure.
