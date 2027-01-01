# System Architecture Overview

This page describes the **current** Ingrid SoC architecture on the Terasic
DE10-Nano (`5CSEBA6U23I7`). For the historical pre-core roadmap that preceded
the Spade core implementation, see
[history/decisions/07-rv64-architecture.md](../history/decisions/07-rv64-architecture.md).

## High-Level Topology

```mermaid
flowchart TB
    subgraph HPS["ARM Cortex-A9 HPS"]
        direction LR
        CLI["ingrid-hps CLI & UIO"]
        LWHPS["h2f_lw_axi_master<br/>0xFF20_0000"]
        SDRAM["HPS DDR3 SDRAM<br/>Carveout 0x3000_0000..0x33FF_FFFF (64 MiB)<br/>UIO ingrid-ddr · f2h_sdram0"]
        GIC["GIC f2h_irq0[3]<br/>SPI 43 · ID 75"]
        CLI --> LWHPS
        CLI -- "UIO ingrid-ddr (no-map)" --> SDRAM
        GIC -- "uio_pdrv_genirq (ingrid-mbox)" --> CLI
    end

    subgraph CLK50["50 MHz Fabric Domain (clk_0)"]
        direction LR
        MMB["mm_bridge_0"]
        BRINGUP["ingrid_bringup<br/>0x7000 · 64 B · 4-bit stage"]
        MBOX["ingrid_mailbox<br/>HPS 0x8000 · Core 0x20000"]
        BRAM["onchip_memory2_0<br/>32 KiB single-clock dual-port BRAM"]
        CDC["altera_irq_clock_crosser<br/>clk_0 -> core_pll"]
        LWHPS --> MMB
        MMB --> BRINGUP
        MMB --> MBOX
        MMB -- "s1 (HPS 0x20000..0x27FFF)" --> BRAM
        MBOX -- "mbox_irq" --> CDC
        MBOX -- "irq_hps (level)" --> GIC
        BRINGUP -- "mbox_soft_rst" --> MBOX
    end

    subgraph CLKCORE["Core PLL Domain (core_pll)"]
        direction LR
        CORE["ingrid_spade_core_wrapper<br/>RV64IMACSU + Sv39 MMU + M/S/U + PMP + ingrid_cache_l1_v0"]
        UART["ingrid_uart<br/>0x20100"]
        CLINT["ingrid_clint<br/>0x20200"]
        CCTRL["ingrid_cache_ctrl<br/>Core 0x20300 · HPS LW 0x9000"]
        PLIC["ingrid_plic<br/>0x0C00_0000 · 4 src · M/S ctx"]

        CORE -- "avm (QSys clock crossing)" --> BRAM
        CORE -- "avm (QSys clock crossing)" --> MBOX
        CORE --> UART
        CORE --> CLINT
        CORE --> CCTRL
        CORE --> PLIC
        MMB -- "s1 (HPS 0x9000 · internal CDC)" --> CCTRL
        CORE -- "avm_ddr (256-bit WORDS · direct 1:1)" --> SDRAM
        CDC -- "src[1]" --> PLIC
        UART -- "src[2]" --> PLIC
        PLIC -- "irq_external_m / irq_external_s" --> CORE
        CLINT -- "irq_software / irq_timer" --> CORE
        BRINGUP -- "core_release / restart / 4b stage" --> CORE
        CORE -- "soft_rst (uart / clint / cache_ctrl / plic)" --> UART
        CORE --> CLINT
        CORE --> PLIC
        CCTRL <-->|"maint conduit"| CORE
    end
```

For detailed signaling diagrams and per-module internals of the core itself,
continue to the [Ingrid Core Overview](../core-overview/index.md); for the
authoritative PMA, fault-precedence, L1 cache, ISA ordering/atomics, and
HPS↔core coherence contract, see
[Unified Memory Model, PMAs, Ordering & Coherence](./memory-model-and-coherence.md).

## Architectural Parameters

| Parameter | Value | Notes |
|---|---|---|
| `XLEN` | 64 bits | Architectural registers, PC, immediates, ALU, multiplier/divider, CSRs, and Avalon-MM data path |
| `INSTR_WIDTH` | 16 / 32 bits | Variable-length RV64C (`Zca`+`Zcb`+`Zcmop`, IALIGN=16) + 32-bit base/M/A/`Zba`/`Zbb`/`Zbs`/`Zifencei`/`Zicbom`/`Zicboz`/`Zicond`/`Zimop`/Zicsr encodings (separate from `XLEN`) |
| `ADDR_WIDTH` | 32 bits | External byte-address interface width (separate from `XLEN`) |
| Implemented ISA | RV64IMACSU + `Zicsr` + `Zicntr` + `Zihpm` (0-mapped) + `Zifencei` + `Zba` + `Zbb` + `Zbs` + `Zcb` + `Zicbom` + `Zicbop` + `Zicboz` + `Zicond` + `Zihintntl` + `Zihintpause` + `Zimop` + `Zcmop` + **`Sstc` v1.0** + **`Svpbmt` v1.0** + **Sv39/Bare MMU (`Svade`)** + 8-entry PMP | `misa = 0x8000_0000_0014_1105`; single-hart RAM-only `Zaamo`+`Zalrsc` (`amo_allowed`); `FENCE.I` runs platform barrier + 1-cycle L1 `inval_all`; `Zicbom` (`cbo.{inval,clean,flush}`) & `Zicboz` (`cbo.zero`, 32 B block, `menvcfg`/`senvcfg.{CBIE,CBCFE,CBZE}`); `Zicond` (`czero.{eqz,nez}`); `Zihintntl` (`ntl.*`/`c.ntl.*`) and `Zicbop` (`prefetch.{i,r,w}`) execute as non-faulting NOPs with zero bus accesses in M/S/U; `Zihintpause` (`pause`, `0x0100000F`) executes as a non-ordering ALU NOP without asserting `order_req`; `Zimop` (`mop.r.*`/`mop.rr.*`) writes `0` to `rd` and `Zcmop` (`c.mop.{1..15}`) executes as canonical NOP; `Zihpm` CSRs (`mhpmcounter3..31`, `hpmcounter3..31`, `mhpmevent3..31`) are mapped to hardwired `0` (no live event counters yet); **`Sstc` v1.0** (`stimecmp` `0x14D`, `menvcfg.STCE`, direct delegated `STIP` via registered `mtime_value >= next_stimecmp`); **`Svpbmt` v1.0** (`menvcfg.PBMTE`, Sv39 leaf PTE `[62:61]` `PMA`/`NC`/`IO` enforced with true hardware L1 bypass & `IO` dirty-bank ordering via `avm_pbmt[1:0]`); **Bare + Sv39 virtual memory** (`satp` MODE `0`/`8`, `ASIDLEN = 0`, 16-entry FF TLB, `SFENCE.VMA`, `mstatus.{MPRV,MXR,SUM,TVM}`, delegated page faults `12`/`13`/`15`); see [Sv39 MMU](../core-overview/mmu-sv39.md), [CLINT](../features/clint.md), [PLIC](../features/plic.md), [S-Mode & M-Monitor](../features/s-mode-and-monitor.md), and [CSR & Traps](../core-overview/csr-and-traps.md) |
| Core Bus | Single 64-bit Avalon-MM master, split in wrapper | Low valid windows (`0x0..0x7FFF`, `0x20000..0x206FF`, HDMI Font/Cell RAM `0x24000..0x24FFF` / `0x28000..0x2FFFF`, `0x0C00_0000..0x0C3F_FFFF` PLIC) → `avm`; DDR (`0x8000_0000..0x83FF_FFFF`) → `ingrid_cache_l1_v0` → 256-bit `avm_ddr`; unmapped 32-bit addresses intercepted locally (`ERR_UNMAPPED`) |
| Shared BRAM | 32 KiB true dual-port `onchip_memory2_0` | Port `s1` on HPS LW bridge (`0xFF22_0000..0xFF22_7FFF`, UIO `ghrd-bram`); port `s2` on core `avm` (`0x0..0x7FFF`); holds Zig bootloader (16 KiB) + handoff/result/IPC v2 (16 KiB), uncached |
| Main Memory (DDR3) | 64 MiB HPS SDRAM carveout (`f2h_sdram0`) | Core alias `0x8000_0000..0x83FF_FFFF` ↔ HPS physical `0x3000_0000..0x33FF_FFFF` (DT `/reserved-memory` `no-map` + UIO `ingrid-ddr`); accessed via 16 KiB direct-mapped write-through `ingrid_cache_l1_v0` and hardware-bounded 256-bit `avm_ddr` with Cyclone V `dirty_bank_mask[7:0]` ordering ([DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md)) |
| Core Clock | 80 MHz default (`core_pll.outclk0`) | Configured in one place via `PlatformMapConfig.core_clock_hz` in `build.py` (drives staged `soc_system.qsys` PLL, CLINT tick rate, and UART baud divisor; `80 MHz` closed at `82.39 / 83.09 MHz` across all 4 Cyclone V corners with `TNS = 0.000 ns`); `core_pll` and CDC crossings remain in place for easy reconfiguration; reset release controlled by `ingrid_bringup` |

## Subsystem Ownership Boundaries

| Layer | Location | Language / Tooling | Role |
|---|---|---|---|
| **Spade core & core peripherals** | `src/` | Spade (`swim.toml` → `build/spade.sv`) | `ingrid_spade_core`, `ingrid_cache_l1_v0`, `ingrid_uart`, `ingrid_clint`, ALU/mul/div/CSR/PMP/memory units |
| **Reusable & reference RTL** | `rtl/` | SystemVerilog (ordered via `Bender.yml`) | Portable `ingrid_dpram`, Avalon fixtures, AXI/blinky smoke RTL, archived comparisons |
| **Platform Designer / IP** | `platform/ghrd/` | QSys Tcl + Quartus Prime Lite 25.1std | Reviewed DE10-Nano GHRD system, custom QSys wrappers (`ingrid_spade_core`, `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl`), pin/SDC constraints |
| **Soft-core firmware & kernel** | `sw/`, `kernel/` | Freestanding Zig 0.17.1 (outside Cargo) | Shared `sw/zig/` library, BRAM bootloader (`sw/bootloader/`), DDR3 `-mcmodel=medium` payloads (`sw/payload/`, `sw/uart-payload/`, `sw/umode-payload/`, `sw/uart-rx-probe/`, `sw/ddr-proof/`), standalone RV64IM kernel (`kernel/`), ISA & sign-extension audit (`sw/tools/`) |
| **HPS userspace** | `hps/` | Rust (root Cargo workspace, `armv7-unknown-linux-musleabihf`) | `ingrid-hps` shared HAL (`LinuxBackend` UIO/`/dev/mem` + `SimBackend` Unix-socket client), Tokio async IPC v2, and CLI (`bram`, `ddr`, `cache`, `mbox`, `boot`, `core`, `uio`, `--sim-socket`) |
| **HPS ↔ fabric simulation** | `sim/verilator/` | SystemVerilog + C++20 (Verilator, CMake + Conan 2, Bender target `ingrid_fabric_sim_top`) | Standalone Verilator fabric simulator (`build/sim/verilator-hps/ingrid_fabric_sim`) exposing 32 KiB BRAM, 64 MiB behavioral DDR3 (`avm_ddr` with configurable wait states/latency), `ingrid_cache_ctrl`, mailbox/bring-up, level-IRQ model, and UART bridge to `ingrid-hps` over a Unix socket |
| **Build & map generation** | `build.py`, `pybuild/` | Python (`uv`) → Ninja | Single source of truth for platform memory/register maps (`pybuild/mapgen.py`), tool discovery, simulation, Quartus, SD image, and docs |

## Verification Boundaries

- **Simulation (Verilator & licensed Questa cocotb):** Unit and program-level
  cocotb suites verify the Spade core (`RV64I`, `RV64M`, M-mode
  traps/interrupts, `WFI`, QEMU differential runs), `ingrid_uart`,
  `ingrid_clint`, `ingrid_mailbox` (including `HPS_NOTIFY`/`irq_hps` and
  `soft_reset`), `ingrid_bringup` (warm-restart handshake/watchdog/recovery),
  `ingrid_dpram`, the simplified boot slice (`ingrid_boot_slice_sim`), the
  real generated QSys interconnect & clock-crosser restart torture bench
  (`ingrid_restart_qsys_sim`), and the GHRD on-chip RAM IP.
- **Standalone Verilator ↔ Rust HPS E2E simulation (`ingrid build hps-sim`,
  `ingrid test hps-sim`, `ingrid-hps --sim-socket`):** Compiles the real Spade
  core + `ingrid_cache_l1_v0`, `ingrid_spade_core_wrapper`, `ingrid_bringup`,
  `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl`, a
  portable 32 KiB dual-port BRAM, and a 2-clock CDC bridge
  (`sim/verilator/ingrid_fabric_sim_top.sv`) into a standalone C++20 Verilator
  binary (`build/sim/verilator-hps/ingrid_fabric_sim`) backed by a shared
  64 MiB behavioral DDR3 model (with configurable wait states and read latency)
  and drives it directly from the unmodified Rust `ingrid-hps` library and CLI
  binary via `SimBackend` over a Unix domain socket. Verifies end-to-end Zig
  bootloader + DDR3 payload/kernel boot (including >128 KiB DDR payloads),
  `ingrid_cache_ctrl` maintenance, BRAM & DDR access, ownership guards,
  `WaitMode::Irq` and `WaitMode::Auto` (`UIO_IRQ_NONE` fallback), reject/recovery
  paths, repeatable warm core restart, UART TX, and full bidirectional Tokio
  async IPC v2. An opt-in Spike (`riscv-isa-sim` / `libriscv`) tandem lockstep
  addon (`uv run ingrid build/test hps-sim-cosim`, installed with
  `toolchain/install-spike.sh`) replays every retired instruction and trap on
  the reference model through the core's RVFI-lite commit/trap tap and fails any
  architectural divergence; it is a separate build directory and is never
  required by the baseline flow. See
  [Spade workspace and simulation path](../subsystems/spade-core/workspace-and-sim.md)
  and [`sim/verilator/README.md`](../../sim/verilator/README.md).
  It does **not** verify the hard Cyclone V ARM Cortex-A9 HPS,
  real `f2h_sdram0` SDRAM controller/arbitration or SoCFPGA bridges (`ghrd` and
  `fpga-manager` commands fail explicitly on `SimBackend`), the real Linux
  kernel UIO/GIC/DTB driver path, QSys-generated `mm_interconnect_0`, board
  pins/electricals, Quartus timing closure, or FPGA programming — all of those
  remain hardware-only (or vendor-tool) checks.
- **Hardware (DE10-Nano):** Live board verification has confirmed zero-JTAG
  U-Boot RBF programming (`boot.scr`, `bridge enable 2`), explicit JTAG
  (`quartus_pgm`) flows, 80 MHz 4-corner PVT timing closure (`81.87 / 82.22 MHz`
  Slow corners in Experiment 40 on `1ddc25e`, `79.99 MHz` calibrated silicon,
  `25.70` S-mode / `25.95` M-mode CoreMark `v1.02`; current `Svpbmt` v1.0 +
  `Sstc` v1.0 RTL closes 4-corner 80 MHz STA at `82.39 / 83.09 MHz`,
  `TNS = 0.000 ns`, with live silicon bring-up of `Svpbmt` + `Sstc` pending), 64 MiB HighMem
  DDR3 (`f2h_sdram0`) + 16 KiB unified L1 cache execution, Rust `ingrid-hps`
  UIO access across all 4 devices (`ghrd-bram`, `ingrid-mbox` with GIC SPI `43`
  interrupts, `ingrid-cache`, `ingrid-ddr`), repeatable HPS-requested warm core
  reboot (`ingrid_bringup`), **triple-stage OpenSBI v1.6 → S-mode Zig kernel
  with live `frame_alloc` and hardware Sv39 virtual memory (`satp =
  0x8000000000080040`)**, direct S-mode SiFive PLIC Context 1 `SEIP` interrupts
  (bidirectional fabric UART TX & RX on Pi Zero 2 W plus Mailbox IPC v2), and
  legacy `--mode m`/`--mode s` compatibility
  ([Bring-Up Log 28](../history/bringup-log/28-hps-uart-board-evidence.md),
  [Bring-Up Log 30](../history/bringup-log/30-50mhz-single-source-clock-bringup.md),
  [Bring-Up Log 31](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md),
  [Bring-Up Log 32](../history/bringup-log/32-ddr3-smode-rv64imacsu-bringup.md),
  [Experiment 34](../history/experiments/34-l1-cache-v0-board-results.md),
  [Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md),
  [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md),
  [Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md)).
  **Rust-controlled FPGA programming** (and runtime configfs overlays) remain
  pending.
- **Explicit non-claims:** A passing lint check, simulation run, QSys
  generation, or static SD-image build is never evidence of a physical board
  run. Each milestone records the exact level verified.

## Roadmap (Explicitly Deferred)

The following items remain out of scope until their architecture and
verification contracts are agreed:
- Zig S-mode kernel higher-half virtual mappings, Sv39-isolated U-mode user
  processes, and preemptive multitasking (the hardware Sv39 MMU, SiFive PLIC,
  OpenSBI v1.6 boot chain, and Buildroot RV64IMAC Linux 6.12 LTS interactive
  BusyBox shell are integrated and silicon-verified; see
  [Sv39 MMU](../core-overview/mmu-sv39.md),
  [PLIC](../features/plic.md),
  [Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md),
  and [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md)).
- Set-associative / write-back L1 cache (`HAS_WRITEBACK = 1`) beyond `src/cache_l1_v0.spade`
  (currently 16 KiB direct-mapped write-through; see [DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md)).
- Floating-point (`F`, `D`, `C.FLD*`/`C.FSD*`), vector (`V`), `Zabha`, `Zacas`,
  and `Zbc` (`CLMUL*`).
- Live hardware-backed performance counters (`mhpmcounter3..31` / `mhpmevent3..31`
  wired to microarchitectural/cache/DDR events, `Sscofpmf`, and SBI PMU) beyond
  the current hardwired-zero `Zihpm` v0 baseline (see the
  [Future Real Performance Counters Roadmap](../core-overview/csr-and-traps.md#7-future-real-performance-counters-roadmap)).
- Multi-hart FPGA-side coherent interconnect / atomic arbiter (current `RV64A`
  is single-hart core-local).
- Automated board flashing or SD-card writing (both remain explicit manual
  steps).
