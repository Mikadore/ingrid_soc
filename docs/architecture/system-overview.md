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
        GIC["GIC f2h_irq0[3]<br/>SPI 43 · ID 75"]
        CLI --> LWHPS
        GIC -- "uio_pdrv_genirq (ingrid-mbox)" --> CLI
    end

    subgraph CLK50["50 MHz Fabric Domain (clk_0)"]
        direction LR
        MMB["mm_bridge_0"]
        BRINGUP["ingrid_bringup<br/>0x7000 · 64 B"]
        MBOX["ingrid_mailbox<br/>HPS 0x8000 · Core 0x20000"]
        BRAM["onchip_memory2_0<br/>128 KiB single-clock dual-port BRAM"]
        CDC["altera_irq_clock_crosser<br/>clk_0 -> core_pll"]
        LWHPS --> MMB
        MMB --> BRINGUP
        MMB --> MBOX
        MMB -- "s1 (HPS 0x20000..0x3FFFF)" --> BRAM
        MBOX -- "mbox_irq" --> CDC
        MBOX -- "irq_hps (level)" --> GIC
        BRINGUP -- "mbox_soft_rst" --> MBOX
    end

    subgraph CLKCORE["Core PLL Domain (core_pll)"]
        direction LR
        CORE["ingrid_spade_core<br/>RV64IM + M-mode"]
        UART["ingrid_uart<br/>0x20100"]
        CLINT["ingrid_clint<br/>0x20200"]

        CORE -- "avm (QSys clock crossing)" --> BRAM
        CORE -- "avm (QSys clock crossing)" --> MBOX
        CORE --> UART
        CORE --> CLINT
        CDC -- "irq_external[0]" --> CORE
        UART -- "irq_external[1]" --> CORE
        CLINT -- "irq_software / irq_timer" --> CORE
        BRINGUP -- "core_release / restart / status" --> CORE
        CORE -- "uart_soft_rst" --> UART
        CORE -- "clint_soft_rst" --> CLINT
    end
```

For detailed signaling diagrams and per-module internals of the core itself,
continue to the [Ingrid Core Overview](../core-overview/index.md).

## Architectural Parameters

| Parameter | Value | Notes |
|---|---|---|
| `XLEN` | 64 bits | Architectural registers, PC, immediates, ALU, multiplier/divider, CSRs, and Avalon-MM data path |
| `INSTR_WIDTH` | 32 bits | Fixed RV32/RV64 base instruction encoding width (separate from `XLEN`) |
| `ADDR_WIDTH` | 32 bits | External byte-address interface width (separate from `XLEN`) |
| Implemented ISA | RV64IM + Zicsr + MRET + WFI + FENCE (no-op) | Machine-mode only; see [M-mode Traps](../subsystems/spade-core/m-mode-traps.md) and [RV64M](../subsystems/spade-core/rv64m-extension.md) |
| Core Bus | Single 64-bit Avalon-MM master | Serializes instruction fetch and data load/store; byte enables select sub-word lanes |
| Shared Memory | 128 KiB true dual-port `onchip_memory2_0` | Port `s1` on HPS lightweight bridge; port `s2` on core Avalon-MM master; initialized with the Zig bootloader Intel HEX |
| Core Clock | 50 MHz default (`core_pll.outclk0`) | Configured in one place via `PlatformMapConfig.core_clock_hz` in `build.py` (drives staged `soc_system.qsys` PLL, CLINT tick rate, and UART baud divisor); `core_pll` and CDC crossings remain in place for easy reconfiguration; reset release controlled by `ingrid_bringup` |

## Subsystem Ownership Boundaries

| Layer | Location | Language / Tooling | Role |
|---|---|---|---|
| **Spade core & core peripherals** | `src/` | Spade (`swim.toml` → `build/spade.sv`) | `ingrid_spade_core`, `ingrid_uart`, `ingrid_clint`, ALU/mul/div/CSR/memory units |
| **Reusable & reference RTL** | `rtl/` | SystemVerilog (ordered via `Bender.yml`) | Portable `ingrid_dpram`, Avalon fixtures, AXI/blinky smoke RTL, archived comparisons |
| **Platform Designer / IP** | `platform/ghrd/` | QSys Tcl + Quartus Prime Lite 25.1std | Reviewed DE10-Nano GHRD system, custom QSys wrappers (`ingrid_spade_core`, `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, `ingrid_bringup`), pin/SDC constraints |
| **Soft-core firmware** | `sw/` | Freestanding Zig 0.17.1 (outside Cargo) | Shared `sw/zig/` library, bootloader (`sw/bootloader/`), bring-up and UART payloads, ISA audit scripts (`sw/tools/`) |
| **HPS userspace** | `hps/` | Rust (root Cargo workspace, `armv7-unknown-linux-musleabihf`) | `ingrid-hps` shared HAL (`LinuxBackend` UIO/`/dev/mem` + `SimBackend` Unix-socket client) and CLI (`bram`, `mbox`, `boot`, `core`, `uio`, `--sim-socket`) |
| **HPS ↔ fabric simulation** | `sim/verilator/` | SystemVerilog + C++17 (Verilator, Bender target `ingrid_fabric_sim_top`) | Standalone Verilator fabric simulator (`build/sim/verilator-hps/ingrid_fabric_sim`) exposing BRAM/mailbox/bring-up, level-IRQ model, and UART serial bridge to `ingrid-hps` over a Unix socket |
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
  core, `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, a
  portable 128 KiB dual-port BRAM, and a 2-clock CDC bridge
  (`sim/verilator/ingrid_fabric_sim_top.sv`) into a standalone C++ Verilator
  binary (`build/sim/verilator-hps/ingrid_fabric_sim`) and drives it directly
  from the unmodified Rust `ingrid-hps` library and CLI binary via `SimBackend`
  over a Unix domain socket. Verifies end-to-end Zig bootloader + payload boot
  (`payload.bin`, `uart-payload.bin`), 8/16/32/64-bit BRAM access,
  `WaitMode::Irq` and `WaitMode::Auto` (`UIO_IRQ_NONE` fallback) against a
  `uio_pdrv_genirq`-style level IRQ model, reject/recovery paths, repeatable
  warm core restart (`--hold` with BRAM preservation and `--auto-resume`), and
  UART TX (`INGRID\r\n`) through the C++ serial bridge. It does **not** verify
  the hard Cyclone V ARM Cortex-A9 HPS or SoCFPGA bridges (`ghrd` and
  `fpga-manager` commands fail explicitly on `SimBackend`), the real Linux
  kernel UIO/GIC/DTB driver path, QSys-generated `mm_interconnect_0`, board
  pins/electricals, Quartus timing closure, or FPGA programming — all of those
  remain hardware-only (or vendor-tool) checks.
- **Hardware (DE10-Nano):** Live board verification has confirmed explicit
  **JTAG** FPGA fabric programming (`quartus_pgm`), Rust `ingrid-hps` UIO BRAM
  and mailbox access (both polled fallback on a legacy IRQ-less DTB and live
  Linux `uio_pdrv_genirq` SPI `43` / `f2h_irq0[3]` interrupt delivery on the
  patched DTB), bootloader `WFI` handoff, `BAD_ENTRY` and `PAYLOAD_ACTIVE`
  rejections, repeatable HPS-requested **warm core restart** (`--hold` with
  BRAM preservation and 5× consecutive `--auto-resume` payload-switching
  cycles, distinct from JTAG FPGA reconfiguration), 50 MHz operation, and
  fabric UART TX (`INGRID\r\n` on Arduino D0/D1 captured by Pi Zero 2 W)
  ([2026-12-26 board evidence](../history/bringup-log/28-hps-uart-board-evidence.md),
  [2026-12-30 50 MHz evidence](../history/bringup-log/30-50mhz-single-source-clock-bringup.md),
  [2026-12-30 UIO IRQ & warm-restart evidence](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md)).
  Fabric UART **RX** board validation, dedicated live-board **RV64M** and
  **CLINT** payload runs, and **Rust-controlled FPGA programming** (and runtime
  configfs overlays) remain pending.
- **Explicit non-claims:** A passing lint check, simulation run, QSys
  generation, or static SD-image build is never evidence of a physical board
  run. Each milestone records the exact level verified.

## Roadmap (Explicitly Deferred)

The following items remain out of scope until their architecture and
verification contracts are agreed:
- Supervisor/User modes (`S`/`U`), trap delegation, virtual memory (`Sv39`),
  PMP, and RISC-V Linux execution on the soft core.
- Instruction/data caches and `FENCE.I`.
- `A`, `F`, `D`, and `C` RISC-V extensions.
- PLIC (current external interrupts use a 2-bit wired vector reduced into
  `mip.MEIP`).
- Automated board flashing or SD-card writing (both remain explicit manual
  steps).
