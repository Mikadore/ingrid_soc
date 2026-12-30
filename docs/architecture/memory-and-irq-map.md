# Memory & Interrupt Map

The authoritative declaration of all BRAM regions, handoff/result structures,
and peripheral register offsets lives in `build.py` (`PlatformMapConfig`).
Ninja invokes `pybuild.mapgen` to generate synchronized views under
`build/generated/` for SystemVerilog, Zig, Rust, C, GNU `ld`, JSON, and the
generated Markdown reference table included in the Sphinx build.

> [!IMPORTANT]
> Never duplicate or edit generated map constants by hand. Update
> `PlatformMapConfig` in `build.py` and regenerate through Ninja
> (`uv run ingrid build firmware` or `uv run ingrid build docs`).

## Core Address Space (`core_pll.outclk0`, 50 MHz default — `ingrid_spade_core.avm`)

All addresses below are 32-bit byte addresses seen by the RV64IM core on its
single 64-bit Avalon-MM master. The core clock frequency is declared once in
`build.py` (`PlatformMapConfig.core_clock_hz = 50_000_000`), which drives the
staged `core_pll` frequency, CLINT `MTIME` tick rate, and `ingrid_uart` baud
divisor:

| Base | End (excl.) | Size | Target | Clock Domain | Contract |
|---|---|---|---|---|---|
| `0x0000_0000` | `0x0002_0000` | 128 KiB | `onchip_memory2_0.s2` (shared single-clock dual-port BRAM) | 50 MHz `clk_0` (QSys clock crossing) | [HPS Boot Handoff](../features/hps-boot-handoff.md) |
| `0x0002_0000` | `0x0002_0100` | 256 B | `ingrid_mailbox` (core slave) | 50 MHz `clk_0` (QSys clock crossing) | [HPS Boot Handoff](../features/hps-boot-handoff.md) |
| `0x0002_0100` | `0x0002_0200` | 256 B | `ingrid_uart` (64-bit lane 0 registers) | `core_pll` (50 MHz default) | [Fabric UART](../features/fabric-uart.md) |
| `0x0002_0200` | `0x0002_0300` | 256 B | `ingrid_clint` (`MSIP`, `MTIME`, `MTIMECMP`) | `core_pll` (50 MHz default) | [CLINT](../features/clint.md) |

### Shared 128 KiB BRAM Partitioning

| Region | Core Byte Range | Size | Purpose |
|---|---|---|---|
| **Bootloader** | `0x0000_0000` – `0x0000_3FFF` | 16 KiB | Quartus-initialized Zig bootloader (`sw/bootloader/`); boot stack grows down from `0x0000_4000` |
| **Reserved / IPC** | `0x0000_4000` – `0x0000_7FFF` | 16 KiB | Handoff record (`0x4000`, 64 B, magic `INGRIDHO`) and example result area (`0x4040`, 64 B, magic `INGRIDOK`) |
| **Payload** | `0x0000_8000` – `0x0001_FFFF` | 96 KiB | HPS-staged Zig payload binary (loaded by `ingrid-hps boot run`) |

## HPS Address Space (ARM Cortex-A9 `h2f_lw_axi_master`)

The Cyclone V lightweight HPS-to-FPGA bridge is anchored at physical address
`0xFF20_0000`. Userspace accesses these windows via Linux UIO devices
discovered by sysfs name (never hardcoded `/dev/uioN` indexes):

| Lightweight Offset | HPS Physical Range | Size | QSys Target | UIO Device Name |
|---|---|---|---|---|
| `0x0000_6000` | `0xFF20_6000` – `0xFF20_60FF` | 256 B | `ILC.avalon_slave` (GHRD interrupt latency counter) | — |
| `0x0000_7000` | `0xFF20_7000` – `0xFF20_701F` | 32 B | `ingrid_bringup` (core reset release & legacy status) | — |
| `0x0000_8000` | `0xFF20_8000` – `0xFF20_8FFF` | 4 KiB page (256 B regs) | `ingrid_mailbox` (HPS 32-bit half-word view) | `ingrid-mbox` |
| `0x0002_0000` | `0xFF22_0000` – `0xFF23_FFFF` | 128 KiB | `onchip_memory2_0.s1` (shared dual-port BRAM) | `ghrd-bram` |

## Interrupt Routing (Core M-mode)

The core samples three active-high level interrupt inputs at instruction
`FetchRequest` boundaries (and wakes from `WFI` on any enabled pending source,
ignoring `mstatus.MIE` during sleep):

| Core Input | `mip` / `mie` Bit | `mcause` Code | Priority | Source in `soc_system.qsys` |
|---|---|---|---|---|
| `irq_external` | bit 11 (`MEIP` / `MEIE`) | `11` (highest) | 1 | Wired OR of `ingrid_mailbox` (via `clk_0`→`core_pll` `altera_irq_clock_crosser`) and `ingrid_uart` (native `core_pll`) |
| `irq_software` | bit 3 (`MSIP` / `MSIE`) | `3` | 2 | `ingrid_clint.irq_software` (`MSIP[0]`, native `core_pll`) |
| `irq_timer` | bit 7 (`MTIP` / `MTIE`) | `7` (lowest) | 3 | `ingrid_clint.irq_timer` (`MTIME >= MTIMECMP`, native `core_pll`) |

## Generated Register Tables

The complete register, bitfield, handoff/result offset, and boot reason-code
tables are rendered automatically from `PlatformMapConfig` in `build.py` by
`pybuild.mapgen` into `build/generated/` (and published under
**Architecture → Generated Platform Map Reference** in the Sphinx build via
`uv run ingrid build docs`).
