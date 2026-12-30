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
| **Reserved / IPC** | `0x0000_4000` – `0x0000_7FFF` | 16 KiB | Handoff record (`0x4000`, 64 B, magic `INGRIDHO`), result area (`0x4040`, 64 B, magic `INGRIDOK`), and kernel-managed HPS↔core shared IPC window (`0x5000` – `0x7FFF`, 12 KiB, 4 KiB-aligned) |
| **Payload** | `0x0000_8000` – `0x0001_FFFF` | 96 KiB | HPS-staged Zig payload / kernel image (loaded by `ingrid-hps boot run`; kernel-private after boot handoff) |

#### Shared IPC v2 window (`0x5000` – `0x7FFF`, 12 KiB)

The reserved region's upper 12 KiB is the kernel-managed bidirectional IPC v2
channel, exposed to the HPS through the shared BRAM mapping (not the mailbox):

| IPC offset | Size | Contents |
|---|---|---|
| `0x0000` – `0x007F` | 128 B | Channel header: magic `INGRIPC1`, version `2`, ring geometry (`8 × 256 B`), four ring offsets, and kernel-owned counters |
| `0x0080` – `0x087F` | 2 KiB | `h2f_req`: HPS → kernel requests |
| `0x0880` – `0x107F` | 2 KiB | `f2h_rsp`: kernel → HPS replies |
| `0x1080` – `0x187F` | 2 KiB | `f2h_req`: kernel → HPS events and requests |
| `0x1880` – `0x207F` | 2 KiB | `h2f_rsp`: HPS → kernel replies |
| `0x2080` – `0x2FFF` | 3968 B | Reserved tail |

Each ring holds 8 slots of 256 bytes (32-byte slot header, 224-byte payload).
Slot ownership is a single 32-bit `owner` word (`0 = FREE`, `1 = READY`)
written last by the producer and cleared last by the consumer; `ring_seq`
starts at 1 and is validated strictly. HPS notifies the kernel by staging
`REQ_META` with `CMD_IPC = 2` and ringing the mailbox doorbell only when
`IRQ_STATUS.PENDING` is clear (coalesced wake; pending doorbells are never
overrun). Kernel-to-HPS notifications pulse `HPS_NOTIFY` / GIC SPI 43.
Legacy kernels expose the v1 layout (`version = 1`, 64-byte header, two rings,
64-bit owner); the Rust HPS transport detects and reports this explicitly.

### Core PMP Boundary (M/U Modes)

The RV64IM core implements eight PMP entries (`pmpcfg0` at `0x3A0`,
`pmpaddr0..7` at `0x3B0..0x3B7`) with 4-byte minimum granule (`G=0`) and
32-bit physical-address WARL masking (`pmpaddr[29:0]` stores `addr[31:2]`,
upper bits RAZ/WI). Reset leaves all entries `OFF` and the core in M-mode, so
existing M-mode firmware runs unchanged: unmatched accesses default to allow in
M-mode and deny in U-mode. Entries support `OFF`/`TOR`/`NA4`/`NAPOT`,
lowest-number-wins priority, `R/W/X` permissions, `L` lock (including locking
`pmpaddr[i-1]` for a locked TOR entry `i`), and reserved `R=0,W=1` WARL
normalization to `R=0,W=0`. A matching locked entry enforces permissions in
M-mode too.

PMP is checked before the core's Avalon-MM transaction is issued: denied
fetches trap as cause 1 and denied loads/stores as causes 5/7 with no
`avm_read`/`avm_write` assertion, so denied accesses cannot write BRAM or cause
UART/mailbox/CLINT side effects. PMP is a boundary on the **RV64IM core's
single Avalon-MM master only**. The HPS's separate Avalon-MM master path into
the shared BRAM (`onchip_memory2_0.s1`) and HPS peripherals is not confined by
core PMP. There is no S-mode, trap delegation, `satp`, or virtual memory.

## HPS Address Space (ARM Cortex-A9 `h2f_lw_axi_master`)

The Cyclone V lightweight HPS-to-FPGA bridge is anchored at physical address
`0xFF20_0000`. Userspace accesses these windows via Linux UIO devices
discovered by sysfs name (never hardcoded `/dev/uioN` indexes):

| Lightweight Offset | HPS Physical Range | Size | QSys Target | UIO Device Name |
|---|---|---|---|---|
| `0x0000_6000` | `0xFF20_6000` – `0xFF20_60FF` | 256 B | `ILC.avalon_slave` (GHRD interrupt latency counter) | — |
| `0x0000_7000` | `0xFF20_7000` – `0xFF20_703F` | 64 B | `ingrid_bringup` (core release, repeatable warm restart, watchdog, epoch) | — |
| `0x0000_8000` | `0xFF20_8000` – `0xFF20_8FFF` | 4 KiB page (256 B regs) | `ingrid_mailbox` (HPS 32-bit half-word view; `irq_hps` on `f2h_irq0[3]`) | `ingrid-mbox` |
| `0x0002_0000` | `0xFF22_0000` – `0xFF23_FFFF` | 128 KiB | `onchip_memory2_0.s1` (shared dual-port BRAM) | `ghrd-bram` |

## Interrupt Routing (Fabric → HPS via GIC / UIO)

Cyclone V `hps_0.f2h_irq0[31:0]` maps to ARM Cortex-A9 GIC interrupt IDs `72..103`
(GIC SPI `40..71`, active-high level-sensitive; `f2h_irq1[31:0]` maps to GIC IDs
`104..135`, SPI `72..103`, currently unconnected):

| `f2h_irq0` Slot | GIC SPI (DT cell 1) | GIC ID | Trigger | Source in `soc_system.qsys` | Linux / DT Binding |
|---:|---:|---:|---|---|---|
| `0` | `40` | `72` | Level high (`4`) | `dipsw_pio.irq` | GHRD legacy (`ILC` bit 0) |
| `1` | `41` | `73` | Level high (`4`) | `button_pio.irq` | GHRD legacy (`ILC` bit 1) |
| `2` | `42` | `74` | Level high (`4`) | `jtag_uart.irq` | GHRD legacy (`ILC` bit 2) |
| `3` | `43` | `75` | Level high (`4`) | `ingrid_mailbox.irq_hps` (`HPS_NOTIFY[0]`) | `mbox@8000` (`ingrid-mbox`, `uio_pdrv_genirq`, `<0 43 IRQ_TYPE_LEVEL_HIGH>`) |

> [!NOTE]
> The DT interrupt binding lives in the incremental patch
> `image/kernel-de10-nano-uio-mbox-irq.patch` (applied after
> `image/kernel-de10-nano-uio-mbox.patch`). Because `IRQ_TYPE_LEVEL_HIGH` (`4`)
> is in `IRQ_TYPE_LEVEL_MASK`, Linux `uio_pdrv_genirq` enables
> `IRQ_DISABLE_UNLAZY` and masks SPI 43 immediately in the GIC on delivery until
> userspace clears `HPS_NOTIFY` (with MMIO readback) and re-arms `/dev/uioN`.
> Live DE10-Nano hardware delivery of SPI 43 (`GIC-0 75 Level ingrid-mbox`)
> has been verified with a rebuilt bitstream (programmed over JTAG) and
> patched DTB in
> [31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md).

## Interrupt Routing (Core M/U-mode)

The core samples three active-high level interrupt inputs at instruction
`FetchRequest` boundaries (and wakes from M-mode `WFI` on any enabled pending
source, ignoring `mstatus.MIE` during sleep). While executing in U-mode, M-mode
interrupts are always globally enabled regardless of `mstatus.MIE`; while in
M-mode they are gated by `mstatus.MIE`. Individual sources remain gated by
`mie`. U-mode `WFI` traps as Illegal Instruction rather than sleeping:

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
