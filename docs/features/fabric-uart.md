# 23 — Fabric Avalon-MM UART, combined IRQ, and DE10-Nano console wiring

This document is the software/hardware contract for the non-16550 fabric
UART implemented in `src/uart.spade` and integrated into the DE10-Nano
Platform Designer system (`platform/ghrd/soc_system.qsys`).

## 1. Register map and software contract

### Hardware RTL Block Diagram (`src/uart.spade`)

```mermaid
flowchart LR
    subgraph AVM["Avalon-MM Slave (64-bit, lane 0, core_pll)"]
        BUS["AvalonSlaveMM (64b data, 32b addr)\nregister_grid_word(s_address)\nwaitrequest = rst || (tx_wr && tx_full)\n0-cycle s_readdatavalid"]
    end

    subgraph TXPATH["Transmit Path (8N1 LSB-First)"]
        TXF["TX sync_fifo\n8 x 8-bit"]
        TXFSM["TxState FSM\nTxIdle -> TxStart -> TxData -> TxStop\ntx_count vs baud_divisor * 16\ntx_shift[7:0]"]
        TXPIN["tx output (FF)\nPIN_AG13 (Arduino_IO0)"]
    end

    subgraph RXPATH["Receive Path (16x Oversampling)"]
        RXPIN["rx input\nPIN_AG10 (Arduino_IO2)\nweak pull-up ON"]
        RXSYNC["2-FF Sync\nrx_meta -> rx_sync"]
        RXFSM["RxState FSM\nRxIdle -> RxStart -> RxData -> RxStop\nrx_baud_count vs baud_divisor\nsample at rx_tick_idx == 7"]
        RXF["RX sync_fifo\n8 x 8-bit"]
    end

    subgraph IRQBLK["Status, Sticky Errors & Interrupt"]
        BAUD["baud_divisor[15:0]\n(43 @ 80 MHz -> ~116,279 baud;\n0 clamped to 1)"]
        ERR["Sticky Errors\nrx_overrun, frame_error\n(new event beats W1C IRQ_CLEAR)"]
        IRQ["irq_enable[2:0] & irq_pending[2:0]\n(rx_ready, rx_overrun, frame_error)\n-> irq_uart = !rst && |(en & pend)"]
    end

    BUS -->|"DATA wr (lane 0)"| TXF
    TXF --> TXFSM
    BAUD --> TXFSM
    TXFSM --> TXPIN

    RXPIN --> RXSYNC
    RXSYNC --> RXFSM
    BAUD --> RXFSM
    RXFSM -->|"valid stop bit & !rx_full"| RXF
    RXFSM -->|"low stop bit / rx_full"| ERR
    RXF -->|"DATA rd (pop)"| BUS
    RXF -->|"rx_ready"| IRQ
    ERR --> IRQ
    BUS <-->|"STATUS / IRQ_ENABLE / IRQ_CLEAR"| IRQ
    BUS <-->|"W1C bits 1,2"| ERR
```

The UART is an Avalon-MM slave on the `core_pll.outclk0` core clock/reset
(80 MHz default, configured via `PlatformMapConfig.core_clock_hz` in `build.py`)
with 64-bit data and 8 byte enables, byte-addressed on an 8-byte-aligned grid. All
registers use byte lane 0; wider accesses complete normally, other lanes
read zero, and writes with lane 0 disabled are ignored.

| Offset | Register | Access | Reset | Description |
|---|---|---|---|---|
| `0x00` | `DATA` | R/W | `0` | Write lane 0: enqueue one TX byte in the depth-8 FIFO. Read lane 0: pop one RX byte; if the RX FIFO is empty the read completes normally, returns `0`, and pops nothing. |
| `0x08` | `STATUS` | RO | `0x06` | bit0 `RX_READY`, bit1 `TX_SPACE`, bit2 `TX_IDLE`, bit3 sticky `RX_OVERRUN`, bit4 sticky `FRAME_ERROR` |
| `0x10` | `IRQ_ENABLE` | R/W | `0` | bits 0–2: enable RX-not-empty, RX-overrun, frame-error interrupts |
| `0x18` | `IRQ_PENDING` | RO | `0` | bits 0–2: same conditions, independent of the enable mask |
| `0x20` | `IRQ_CLEAR` | W1C | — | bits 1/2 clear sticky RX overrun/frame error; bit 0 is ignored because RX-not-empty is a FIFO level |

`STATUS.TX_SPACE` is `!TX FIFO full`; `TX_IDLE` is `TX FIFO empty &&
serializer idle`. `RX_OVERRUN` is set and the new byte discarded when a
byte completes while the depth-8 RX FIFO is full. A low stop bit sets
`FRAME_ERROR` and discards the malformed byte. `IRQ_CLEAR` clears only the
sticky error bits; a simultaneous new error wins over the clear so events
are not lost.

`irq_uart = |(IRQ_ENABLE & IRQ_PENDING)` is an active-high level, deasserted
by reset. Pending bits are:

| Bit | `IRQ_PENDING` / `IRQ_ENABLE` source | Clear |
|---|---|---|
| 0 | RX FIFO non-empty (`STATUS.RX_READY`) | Pop all RX bytes by reading `DATA` lane 0 |
| 1 | sticky RX overrun (`STATUS.RX_OVERRUN`) | Write `IRQ_CLEAR[1] = 1` |
| 2 | sticky frame error (`STATUS.FRAME_ERROR`) | Write `IRQ_CLEAR[2] = 1` |

Serial format is fixed 8N1, LSB first, idle high, with no 16550/DLAB
registers and no software baud divisor. The `ingrid_uart` Spade entity takes a
`baud_divisor: uint<16>` input port (16× RX oversampling; `0` clamped to `1`),
which `ingrid_uart_wrapper` binds directly to
`ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR` generated from
`PlatformMapConfig.core_clock_hz` and `uart_target_baud` (115200 nominal). At
the default 80 MHz core clock, the derived divisor is `43` (688 clocks per bit,
80,000,000 / 688 ≈ 116,279 baud, +0.94% error; previously `27` at 50 MHz).

### Avalon-MM handshake

- `s_waitrequest` is asserted while reset is active and while a `DATA` lane-0
  write targets a full TX FIFO; all other writes complete immediately. The
  request bundle must be held while stalled.
- Reads never stall and complete on the acceptance edge with
  `s_readdatavalid` (same-edge read data).
- Simultaneous `s_read` and `s_write` is unsupported by the core profile.
- Reset clears both FIFOs, sticky errors, `IRQ_ENABLE`, and returns TX idle
  high; a reset during an active frame drops queued bytes.

The Spade implementation uses the shared `AvalonSlaveMM` reversed view of
`src/avalon_mm.spade` locally while keeping the exported `no_mangle(all)` ports
flat with the original `s_*` names, widths, and directions. The shared
`read_accepted`/`write_accepted` predicates encode reset-gated,
`waitrequestAllowance = 0` acceptance, while FIFO backpressure, read/write side
effects, lane-0 semantics, register decode, and interrupt behavior remain local
to UART. Its 8-byte register-grid decode uses the shared `register_grid_word`
helper; that grid convention is UART/CLINT-specific and is not a universal
Avalon-MM address requirement.

### Address map and generated constants

The single source of truth is `build.py`'s `PlatformMapConfig`:

- UART core window: base `0x00020100`, span `0x100` (next free 256-byte
  8-byte-aligned window after the mailbox at `0x20000..0x20100`, followed by
  `ingrid_clint` at `0x20200` and `ingrid_cache_ctrl` at `0x20300`; it does
  not overlap the 32 KiB shared BRAM at `0x00000..0x08000` or the 64 MiB DDR3
  window at `0x8000_0000..0x8400_0000`).
- `pybuild.mapgen` renders the base/span/register/bitfield constants into
  `build/generated/ingrid_platform.h`, `ingrid_platform.ld`,
  `ingrid_platform.rs`, `ingrid_platform.zig`, `ingrid_uart_map_pkg.sv`, and
  `ingrid_platform.json`; `tests/test_platform_map.py` and
  `tests/test_uart_integration.py` cross-check them against the QSys map.

## 2. Core and Platform Designer integration

- `platform/ghrd/ip/ingrid_uart/` provides the QSys component
  (`ingrid_uart_hw.tcl` + `ingrid_uart_wrapper.sv`) around the Swim-generated
  `ingrid_uart` entity supplied by `build/spade.quartus.sv`.
  - `clk`/`reset`: `core_pll.outclk0` (80 MHz default, staged from `build.py`) and
    `core_reset_controller.reset_out`.
  - `s0`: 64-bit byte-addressed Avalon slave with an 8-bit local byte
    address (256-byte span, `explicitAddressSpan 256`), read latency 0,
    mapped at `0x00020100` on `ingrid_spade_core.avm`; the wrapper
    zero-extends the local address into the generated `ingrid_uart` entity
    and ties `baud_divisor` to `ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR`.
  - `serial` conduit exported from QSys as top-level `uart_tx`/`uart_rx`.
  - `irq_sender`: active-high level interrupt sender in the `core_pll` domain.
- `ingrid_mailbox.irq` is an Avalon interrupt sender in the 50 MHz `clk_0`
  domain.
- `ingrid_plic` (`0x0C00_0000`, `sifive,plic-1.0.0`, native `core_pll` domain)
  aggregates external interrupt sources:
  - Source 1 (`irq_sources[0]`): `mailbox_irq_crosser.sender`, where
    `mailbox_irq_crosser` (`altera_irq_clock_crosser`, `IRQ_WIDTH=1`) receives
    `ingrid_mailbox.irq` on `clk_0` and outputs into `core_pll.outclk0`;
  - Source 2 (`irq_sources[1]`): `ingrid_uart.irq_sender` (native `core_pll`
    domain).
- The mailbox clock crosser is the **single CDC owner** for the mailbox
  external IRQ. `ingrid_plic` drives `irq_m_external` (Context 0 → `mip.MEIP`)
  and `irq_s_external` (Context 1 → `mip.SEIP`) directly into
  `ingrid_spade_core_wrapper` (see [PLIC](./plic.md)). The SDC false-paths
  `clk_0` to `*mailbox_irq_crosser*` and has no stale wrapper `irq_meta`
  constraint.
- CLINT timer and software interrupts remain separate `irq_timer` /
  `irq_software` conduits from `ingrid_clint` directly into
  `ingrid_spade_core_wrapper`.
- Firmware claims and completes external IRQ sources through `ingrid_plic`
  (and checks mailbox `IRQ_STATUS.PENDING` / UART `IRQ_PENDING & IRQ_ENABLE`).
  The bootloader services valid boot requests. After the UART demo payload
  replaces `mtvec`, its handler drains UART RX, clears sticky errors, and
  rejects any later mailbox request with `PAYLOAD_ACTIVE`, publishing the
  handoff and `CORE_STATUS` before ACK.
- **Linux 6.12 native driver (`/dev/ttyING0`, PLIC Source 2):**
  `platform/linux-rv64/board/ingrid/patches/linux/0001-tty-serial-add-ingrid-uart.patch`
  adds built-in `drivers/tty/serial/ingrid_uart.c` (`CONFIG_SERIAL_INGRID_UART`,
  `CONFIG_SERIAL_INGRID_UART_CONSOLE`), matching `compatible = "ingrid,uart-v1"`
  (and `"ingrid,uart"`). It provides `OF_EARLYCON_DECLARE` / `EARLYCON_DECLARE`,
  level-triggered PLIC Source 2 RX/error interrupt handling (W1C `IRQ_CLEAR`
  followed by full RX FIFO drain before PLIC complete), and `hrtimer`-paced
  depth-8 TX refill that always checks `STATUS.TX_SPACE` before writing `DATA`
  so Avalon `s_waitrequest` never stalls the soft core (see
  [RV64 Linux Bring-Up](../getting-started/linux-rv64-bringup.md)).
- Existing HPS IRQ assignments (`dipsw_pio=0`, `button_pio=1`,
  `jtag_uart=2` on `f2h_irq0`/`ILC.irq`) are unchanged; the new UART/core
  external vector is core-only and does not add an HPS IRQ.

## 3. DE10-Nano board wiring (fabric UART)

The onboard USB Mini-B J4 FT232R is connected **only to the HPS UART**
(`HPS_UART_RX=PIN_A22`, `HPS_UART_TX=PIN_B21`); it is not reachable from the
fabric UART, and those pins must not be reassigned to the fabric.

The fabric UART is exported from QSys as `uart` and wired in
`platform/ghrd/DE10_NANO_SoC_GHRD.v` / `.qsf` to the DE10-Nano Arduino Uno
expansion header. The signal names and FPGA package pins below are from the
DE10-Nano User Manual Table 3-11:

| Signal | Top-level port | FPGA package pin | Arduino header signal | Adapter/Pi connection |
|---|---|---|---|---|
| Fabric TX | `FABRIC_UART_TX` | `PIN_AG13` | D0/RX (`Arduino_IO0`) | Pi physical pin 10, GPIO15/RXD0 |
| Fabric RX | `FABRIC_UART_RX` | `PIN_AG10` | D2 (`Arduino_IO2`) | Pi physical pin 8, GPIO14/TXD0 |
| Ground | — | board GND | Arduino header GND | Pi physical pin 6, GND |

Both FPGA pins use `3.3-V LVTTL` in the QSF, and `FABRIC_UART_RX` enables
`WEAK_PULL_UP_RESISTOR ON` so an unconnected RX pin idles high instead of
generating continuous framing errors. D0/RX is the FPGA TX output in this
design; D2 (`Arduino_IO2`) is the FPGA RX input (moved from D1/`PIN_AF13`
after live bring-up found `PIN_AF13` stuck low on the target DE10-Nano). Do
not apply 5 V to these signals or connect either board's power pin. The
onboard J4 FT232R is HPS-only.

### Raspberry Pi Zero 2 W wiring

The Pi Zero 2 W can act as the 3.3 V UART receiver using its primary UART on
the 40-pin header. Your female-to-male Dupont leads fit the Pi's male header
at their female ends and the DE10-Nano Arduino female header at their male
ends. Cross TX and RX, and connect ground:

| DE10-Nano Arduino header | FPGA signal | Raspberry Pi Zero 2 W header | Pi signal |
|---|---|---:|---|
| D0/RX (`Arduino_IO0`) | FPGA TX (`FABRIC_UART_TX`, `PIN_AG13`) | physical pin 10 | GPIO15 / RXD0 (`/dev/serial0` receive) |
| D2 (`Arduino_IO2`) | FPGA RX (`FABRIC_UART_RX`, `PIN_AG10`) | physical pin 8 | GPIO14 / TXD0 (`/dev/serial0` transmit) |
| GND | common ground | physical pin 6 | GND |

The UART signals are already 3.3 V; connect only TX, RX, and ground. The Pi
TX connection is included for a later bidirectional console, though this
milestone only prints from the FPGA.

On the Pi, enable the hardware serial port and disable the serial login
console so `/dev/serial0` is available to the reader. Open it at 115200 baud,
8 data bits, no parity, one stop bit (8N1), for example with
`picocom -b 115200 /dev/serial0`. Start the reader before issuing `boot run`
so the one-time `INGRID\r\n` banner is not missed.

**Hardware status (updated 2026-12-30; earlier TX-only run in [docs/28-hps-uart-board-evidence.md](../history/bringup-log/28-hps-uart-board-evidence.md)):**
after moving `FABRIC_UART_RX` to `PIN_AG10` (`Arduino_IO2`) with
`WEAK_PULL_UP_RESISTOR ON`, live DE10-Nano testing with the polled
`sw/uart-rx-probe` firmware verified:
- empty-header idle (`ovr = 0`, `fe = 0`),
- physical loopback (`Arduino_IO0 ↔ Arduino_IO2`: 4/4 bytes `"U5RX"` matched, `ovr = 0`, `fe = 0`), and
- bidirectional Pi Zero 2 W exchange (`pi-zero` `/dev/serial0` at 115200 8N1 sending `"HI!\n"` into `Arduino_IO2` and capturing `RX n=0x1..0x4` responses from `Arduino_IO0`, `ovr = 0`, `fe = 0`).
The onboard J4 interface remains the HPS Linux console.

## 4. Verification status in this tree

- UART standalone (cocotb `test_uart_avmm`): reset/register contract, Avalon
  handshake and reserved/lane behavior, TX framing, depth-8 TX
  ordering/backpressure/stall/reset, RX FIFO ordering/empty reads/lane
  gating/overrun, and IRQ enable/pending/clear for RX/overrun/frame-error.
  Verilator 5.55: 6/6 pass; Questa Altera Starter 2025.2: 6/6 pass.
- Integration simulation (`ingrid_boot_slice_sim`): real UART + mailbox RTL
  with the modeled 50→40 MHz IRQ crosser; `test_ingrid_uart_irq` drives a
  simultaneous mailbox doorbell and UART RX frame, verifies the single
  combined external interrupt observes both pending sources, services both,
  and drops both levels with no retrigger. Verilator and Questa: 1/1 pass
  each.
- UART demo payload (formerly Rust `test_ingrid_boot_slice_rust`; migrated
  to Zig `sw/uart-payload` as `test_ingrid_boot_slice_zig_uart`, see
  docs/26): the historical validation covered bootloader handoff, polled UART
  banner over the real UART slave, result magic/counter/BSS/stack,
  RX-not-empty IRQ echo through the payload-installed handler, plus a second
  mailbox request rejected with `PAYLOAD_ACTIVE`, published to the handoff
  and `CORE_STATUS`, and ACKed. Questa Altera Starter 2025.2: 1/1 pass for the
  historical Rust payload. The migrated Zig payload now passes
  `test_ingrid_boot_slice_zig_uart` under Verilator (including banner, `.bss`
  clear, RX-IRQ echo, and `PAYLOAD_ACTIVE` rejection) and was exercised on
  DE10-Nano hardware (TX banner and `PAYLOAD_ACTIVE` confirmed; see
  [docs/28-hps-uart-board-evidence.md](../history/bringup-log/28-hps-uart-board-evidence.md)).
- Host tests: the latest `uv run python -m pytest` run collected 180 tests;
  178 passed, 1 skipped (`tests/test_serial_patch.py`: optional serial-console
  patch is not installed), and 1 failed in setup because the host Podman
  binary could not load `libsubid.so.6` in this environment. The
  platform-map and QSys/pin checks passed. The earlier full Verilator Spade
  run recorded 17 suites / 110 cocotb cases; the new mailbox rejection path
  was revalidated under Questa.
- Platform Designer / Quartus: `ninja -f build/build.ninja ghrd-bitstream`
  completed successfully with Quartus Prime 25.1 Standard Lite for
  `5CSEBA6U23I7`. The fitter and Timing Analyzer completed; the fitted pin
  report confirms `FABRIC_UART_TX` on `AG13` (Arduino D0/RX) and
  `FABRIC_UART_RX` on `AG10` (Arduino D2, `WEAK_PULL_UP_RESISTOR ON`), both
  3.3-V LVTTL. Board programming remains explicit/manual.
