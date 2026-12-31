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

## Core Address Space (`core_pll.outclk0`, 50 MHz default — `ingrid_spade_core_wrapper`)

All addresses below are 32-bit byte addresses seen by the RV64IMACSU core on
its single 64-bit Avalon-MM master. `ingrid_spade_core_wrapper` routes the
valid low-bus windows (`0x0000_0000..0x0000_7FFF`, `0x0002_0000..0x0002_06FF`,
`0x0002_4000..0x0002_4FFF`, `0x0002_8000..0x0002_FFFF`, and PLIC `0x0C00_0000..0x0C3F_FFFF`) onto `avm`
(`mm_interconnect_0`), routes the 64 MiB DDR3 alias (`0x8000_0000..0x83FF_FFFF`)
through `ingrid_cache_l1_v0` onto direct 256-bit `avm_ddr`
(`hps_0.f2h_sdram0_data`), and intercepts any other 32-bit address locally
(read returns `0`, write dropped, sticky `CACHE_CTRL.STATUS.ERR_UNMAPPED`, zero
transactions emitted on `avm` or `avm_ddr`). Nonzero upper-32-bit addresses
(`addr >> 32 != 0`) trap pre-bus inside `src/main.spade`.

The core clock frequency is declared once in `build.py`
(`PlatformMapConfig.core_clock_hz = 50_000_000`), which drives the staged
`core_pll` frequency, CLINT `MTIME` tick rate, and `ingrid_uart` baud divisor:

| Base | End (excl.) | Size | Target | Clock Domain | Contract |
|---|---|---|---|---|---|
| `0x0000_0000` | `0x0000_8000` | 32 KiB | `onchip_memory2_0.s2` (shared single-clock dual-port BRAM, uncached) | 50 MHz `clk_0` (QSys clock crossing) | [HPS Boot Handoff](../features/hps-boot-handoff.md) |
| `0x0002_0000` | `0x0002_0100` | 256 B | `ingrid_mailbox.s0` (core slave) | 50 MHz `clk_0` (QSys clock crossing) | [HPS Boot Handoff](../features/hps-boot-handoff.md) |
| `0x0002_0100` | `0x0002_0200` | 256 B | `ingrid_uart.s0` (64-bit lane 0 registers) | `core_pll` (50 MHz default) | [Fabric UART](../features/fabric-uart.md) |
| `0x0002_0200` | `0x0002_0300` | 256 B | `ingrid_clint.s0` (`MSIP`, `MTIME`, `MTIMECMP`) | `core_pll` (50 MHz default) | [CLINT](../features/clint.md) |
| `0x0002_0300` | `0x0002_0400` | 256 B | `ingrid_cache_ctrl.s0` (DDR/cache control & status) | `core_pll` (50 MHz default) | [DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md) |
| `0x0002_0400` | `0x0002_0600` | 512 B | `ingrid_hdmi.s_ctrl` (variable-mode HDMI CSRs, timing/preset regs, shadow CDC, palette, VSYNC IRQ → PLIC Source 3) | `core_pll` (50 MHz default) | [Variable-Mode HDMI Framebuffer Shell](../features/hdmi-text-console.md) |
| `0x0002_0600` | `0x0002_0700` | 256 B | `hdmi_pll_reconfig.mgmt_avalon_slave` (`altera_pll_reconfig` AN 661, dynamic Fractional-N `hdmi_pll` reconfiguration) | 50 MHz `clk_0` (QSys clock crossing) | [Variable-Mode HDMI Framebuffer Shell](../features/hdmi-text-console.md) |
| `0x0002_4000` | `0x0002_5000` | 4 KiB | `ingrid_hdmi.s_font` (dual-clock `256 × 16 × 8b` runtime-loadable Video Font RAM, MIF pre-initialized) | `core_pll` / `hdmi_pll` (dynamic `25.175..148.5 MHz`) | [Variable-Mode HDMI Framebuffer Shell](../features/hdmi-text-console.md) |
| `0x0002_8000` | `0x0003_0000` | 32 KiB | `ingrid_hdmi.s_fb` (dual-clock `64 × 256 × 16b` Cell Framebuffer RAM) | `core_pll` / `hdmi_pll` (dynamic `25.175..148.5 MHz`) | [Variable-Mode HDMI Framebuffer Shell](../features/hdmi-text-console.md) |
| `0x0C00_0000` | `0x0C40_0000` | 4 MiB | `ingrid_plic.s0` (`sifive,plic-1.0.0`, 4 sources, 2 contexts M/S) | `core_pll` (50 MHz default) | [PLIC](../features/plic.md) |
| `0x8000_0000` | `0x8400_0000` | 64 MiB | `ingrid_cache_l1_v0` → `avm_ddr` → `hps_0.f2h_sdram0_data` (HPS phys `0x3000_0000..0x33FF_FFFF`) | `core_pll` (direct 1:1 256-bit WORDS) | [DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md) |

### Shared 32 KiB BRAM Partitioning (Uncached)

| Region | Core Byte Range | Size | Purpose |
|---|---|---|---|
| **Bootloader & M-Monitor** (`boot`) | `0x0000_0000` – `0x0000_3FFF` | 16 KiB | Quartus-initialized Zig bootloader + resident M-mode monitor (`sw/bootloader/`); dedicated 2 KiB M-stack (`0x3800..0x4000`, PMP M-only in S-mode) |
| **Reserved / Shared** (`reserved`) | `0x0000_4000` – `0x0000_7FFF` | 16 KiB | Handoff record (`0x4000`, 64 B, `INGRIDHO`), result area (`0x4040`, 64 B, `INGRIDOK`), M-monitor → S-mode SPSC event queue (`m2s_events`, `0x4800` – `0x4FFF`, 2 KiB, `INGRM2S1` + 896 B `USB_TX_BUF` at `0x4C80`), and HPS↔S-kernel shared IPC v2 window (`0x5000` – `0x7FFF`, 12 KiB, 4 KiB-aligned) |

#### M→S Event Queue Window (`0x4800` – `0x4FFF`, 2 KiB)

Active when booted with `REQ_META[31:8] & BOOT_FLAG_SMODE (1)` (see
[Supervisor Mode & Resident M-Monitor](../features/s-mode-and-monitor.md)):

| Offset | Core Range | Size | Contents |
|---|---|---:|---|
| `0x000` – `0x07F` | `0x4800` – `0x487F` | 128 B | Split header (`INGRM2S1`, version `1`, `16 × 64 B` geometry, `IPC_DOORBELL_EPOCH`, M producer/overflow/malformed counters, S consumer & `USB_TX_DATA` completion stats) |
| `0x080` – `0x47F` | `0x4880` – `0x4C7F` | 1 KiB | `16 × 64 B` strictly SPSC slots (M-monitor produces, S-mode kernel consumes; atomic 32-bit `owner` at `+0x00`) |
| `0x480` – `0x7FF` | `0x4C80` – `0x4FFF` | 896 B | `USB_TX_BUF`: HPS-staged data window referenced via validated `(buf_offset, len)` fields of `MBOX_CMD_EVENT (3)` (`M2S_EVENT_USB_TX_DATA = 2`) |

### DDR3 Main Memory (`0x8000_0000` – `0x83FF_FFFF`, 64 MiB)

| Region | Core Byte Range | HPS Physical Range | Size | Purpose |
|---|---|---|---|---|
| **DDR3 / Payload** (`ddr`, `payload`) | `0x8000_0000` – `0x83FF_FFFF` | `0x3000_0000` – `0x33FF_FFFF` | 64 MiB | HPS-staged Zig payloads and RV64IM kernel image + ~63.9 MiB kernel heap + 64 B stack guard + 8 KiB stack (`-mcmodel=medium`, zero-extended 64-bit addresses) |

Address translation is linear and hardwired in RTL (`avm_ddr_address[26:0] = {6'b001100, offset[25:5]}`):
`hps_phys = 0x3000_0000 + (core_addr - 0x8000_0000)` for `0 <= offset < 0x0400_0000`.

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

### Core PMP Boundary (M/S/U Modes, Shared with Sv39 PTW)

The core implements eight PMP entries (`pmpcfg0` at `0x3A0`,
`pmpaddr0..7` at `0x3B0..0x3B7`) with 4-byte minimum granule (`G=0`) and
32-bit physical-address WARL masking (`pmpaddr[29:0]` stores `addr[31:2]`,
upper bits RAZ/WI). Reset leaves all entries `OFF`, `medeleg = mideleg = 0`,
and the core in M-mode, so existing M-mode firmware runs unchanged: unmatched
accesses default to allow in M-mode and deny in S-mode and U-mode. Entries
support `OFF`/`TOR`/`NA4`/`NAPOT`, lowest-number-wins priority, `R/W/X`
permissions, `L` lock (including locking `pmpaddr[i-1]` for a locked TOR entry
`i`), and reserved `R=0,W=1` WARL normalization to `R=0,W=0`. A matching locked
entry enforces permissions in M-mode too.

PMP is checked before the core's Avalon-MM transaction is issued (`FetchRequest`
for 2-byte Beat 1 at `pc`, `FetchResponse` for 2-byte Beat 2 at registered
`pc_plus_2_r` on 32-bit instructions, `DataRequest` for loads/stores/atomics on
registered `data_addr_r`, and `CboCheck` scanning 4 × 8-byte = 8 × 4-byte
granules across the 32-byte `Zicbom` cache block): denied fetches trap as cause
1 and denied loads/stores/atomics/`cbo.*` as causes 5/7 with no `avm_read`/
`avm_write` or `cbo_req` assertion, so denied accesses cannot write BRAM or
cause UART/mailbox/CLINT side effects. PMP confines **only the core's single
Avalon-MM master** — HPS's separate path into shared BRAM and peripherals is
outside PMP scope. In addition, PMP applies identically to S-mode and U-mode
(`!is_m_mode`), so it isolates M-mode from S/U-mode rather than S-mode from
U-mode. For S/U isolation and virtual addressing, `ingrid_spade_core`
integrates the **Bare + Sv39 MMU** (`src/mmu.spade`, writable `satp` MODE
`0`/`8`, 16-entry FF TLB, `SFENCE.VMA`); every Sv39 PTW PTE load shares this
same 29-bit PMP checker (`pmp_access_allowed_pa32`, 8-byte non-M Load) before
hitting memory, and the translated final physical address is checked again with
`rsp_eff_is_m_mode`.
See [Unified Memory Model, PMAs, Ordering & Coherence](./memory-model-and-coherence.md),
[Sv39 Memory Management Unit](../core-overview/mmu-sv39.md),
[PLIC](../features/plic.md), and
[Supervisor Mode & Resident M-Monitor](../features/s-mode-and-monitor.md).

## HPS Address Space (ARM Cortex-A9)

The Cyclone V lightweight HPS-to-FPGA bridge is anchored at physical address
`0xFF20_0000`, while the 64 MiB DDR3 main-memory carveout lives in HPS SDRAM
via a Linux `/reserved-memory` `no-map` region. Userspace accesses these
windows via Linux UIO devices discovered by sysfs name (never hardcoded
`/dev/uioN` indexes):

| Bus / Offset | HPS Physical Range | Size | Target | UIO Device Name |
|---|---|---|---|---|
| LW `0x0000_6000` | `0xFF20_6000` – `0xFF20_60FF` | 256 B | `ILC.avalon_slave` (GHRD interrupt latency counter) | — |
| LW `0x0000_7000` | `0xFF20_7000` – `0xFF20_703F` | 64 B | `ingrid_bringup` (core release, repeatable warm restart, 4-bit drain stage, watchdog, epoch) | — |
| LW `0x0000_8000` | `0xFF20_8000` – `0xFF20_8FFF` | 4 KiB page (256 B regs) | `ingrid_mailbox.s1` (HPS 32-bit half-word view; `irq_hps` on `f2h_irq0[3]`) | `ingrid-mbox` |
| LW `0x0000_9000` | `0xFF20_9000` – `0xFF20_9FFF` | 4 KiB page (256 B regs) | `ingrid_cache_ctrl.s1` (HPS 32-bit half-word view; internal CDC to `core_pll`) | `ingrid-cache` |
| LW `0x0002_0000` | `0xFF22_0000` – `0xFF22_7FFF` | 32 KiB | `onchip_memory2_0.s1` (shared dual-port BRAM) | `ghrd-bram` |
| SDRAM carveout | `0x3000_0000` – `0x33FF_FFFF` | 64 MiB | `/reserved-memory` `no-map` DDR3 window (`hps_0.f2h_sdram0_data` backing store) | `ingrid-ddr` |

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

## Interrupt & Counter Routing (Core M/S/U Modes)

The core samples four active-high level hardware interrupt inputs
(`irq_m_external` from PLIC Context 0, `irq_s_external` from PLIC Context 1,
`irq_software` and `irq_timer` from CLINT) plus three software-writable S-mode
pending latches (`seip_r`/`stip_r`/`ssip_r`, delegatable via `mideleg = 0x0222`,
with `mip.SEIP` reading as `seip_r || irq_s_external`) at instruction
`FetchRequest` boundaries (and wakes from M-mode or S-mode `WFI` on any enabled
pending source, ignoring global `MIE`/`SIE` during sleep). M-mode interrupts are
always globally enabled while executing in S-mode or U-mode (gated by
`mstatus.MIE` only in M-mode); delegated S-mode interrupts are gated by
`sstatus.SIE` in S-mode and always enabled in U-mode. U-mode `WFI` (and S-mode
`WFI` when `mstatus.TW == 1`) traps as Illegal Instruction:

| Source / Bit | `mip` / `mie` Bit | Cause Code | Priority | Origin / Delivery |
|---|---|---|---|---|
| `MEIP` / `MEIE` (`irq_m_external`) | bit 11 | `11` | 1 (highest) | `ingrid_plic` Context 0 (Source 1 = `ingrid_mailbox` via `altera_irq_clock_crosser`, Source 2 = `ingrid_uart` native `core_pll`, Source 3 = `ingrid_hdmi` native `core_pll`, Source 4 spare) |
| `MSIP` / `MSIE` (`irq_software`) | bit 3 | `3` | 2 | `ingrid_clint.irq_software` (`MSIP[0]`, native `core_pll`) |
| `MTIP` / `MTIE` (`irq_timer`) | bit 7 | `7` | 3 | `ingrid_clint.irq_timer` (`MTIME >= MTIMECMP`, native `core_pll`); M-monitor / OpenSBI masks `MTIE` and injects `STIP` |
| `SEIP` / `SEIE` (`irq_s_external` \|\| `seip_r`) | bit 9 | `9` | 4 | `ingrid_plic` Context 1 hardware external interrupt ORed with software-writable `seip_r` (delegated when `mideleg[9] == 1`) |
| `SSIP` / `SSIE` | bit 1 | `1` | 5 | Software-writable `mip.SSIP` / `sip.SSIP`; raised by M-monitor / OpenSBI on IPI or `m2s_events` enqueue |
| `STIP` / `STIE` | bit 5 | `5` | 6 (lowest) | Software-writable `mip.STIP`; injected by M-monitor / OpenSBI on `MTI` and cleared by `SBI_FID_SET_TIMER` |

In addition, `ingrid_clint` exports its live 64-bit `mtime_value` (`core_pll`,
`clint_tick_hz = 50 MHz`) directly over a dedicated QSys conduit into
`ingrid_spade_core_wrapper` → `ingrid_spade_core` to drive the read-only
`Zicntr` `time` CSR (`0xC01`) with zero second counter or clock domain.

## Generated Register Tables

The complete register, bitfield, handoff/result offset, and boot reason-code
tables are rendered automatically from `PlatformMapConfig` in `build.py` by
`pybuild.mapgen` into `build/generated/` (and published under
**Architecture → Generated Platform Map Reference** in the Sphinx build via
`uv run ingrid build docs`).

## Related Pages

- [System Architecture Overview](./system-overview.md)
- [Unified Memory Model, PMAs, Ordering & Coherence](./memory-model-and-coherence.md)
- [Generated Platform Map Reference](./generated-platform-map.md)
- [Sv39 Memory Management Unit](../core-overview/mmu-sv39.md)
- [Platform-Level Interrupt Controller (PLIC)](../features/plic.md)
- [DDR3 Main Memory & Unified L1 Cache](../features/ddr3-and-l1-cache.md)
