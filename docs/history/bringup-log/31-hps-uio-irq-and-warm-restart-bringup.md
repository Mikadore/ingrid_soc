# 31 — DE10-Nano live verification of RISC-V-to-HPS UIO interrupts & repeatable warm core restart

Status date: 2026-12-30. Tested commit: `master` at `9a0de7223c5203ecfd6b5dd4782ada12026255ff`
(clean working tree during build and board session).

This document records the first live Terasic DE10-Nano + Raspberry Pi Zero 2 W
hardware verification of:

- **RISC-V-to-HPS interrupts over Linux `uio_pdrv_genirq`:** `ingrid_mailbox.irq_hps`
  (`HPS_NOTIFY[0]`, `CAPS` bit 21) wired to `hps_0.f2h_irq0[3]` (`FPGA_IRQ3`,
  Cyclone V GIC SPI `43`, GIC ID `75`, active-high level `4`) via the
  incremental DT patch `image/kernel-de10-nano-uio-mbox-irq.patch`, exercised
  by `ingrid-hps mbox notify-{status,ack,wait}` and `boot run --wait-mode irq|auto`;
- **Legacy IRQ-less DTB backward compatibility:** explicit `UIO_IRQ_NONE` (`EIO`)
  rejection under `--wait-mode irq` and automatic polling fallback
  (`strategy: poll (fallback)`) under `--wait-mode auto` prior to deploying the
  patched DTB;
- **Repeatable HPS-requested warm core restart (`ingrid_bringup`):**
  cross-clock Avalon-MM quiesce + 4-slave write-commit barrier + synchronous
  soft-reset of the core, `ingrid_uart`, `ingrid_clint`, and `ingrid_mailbox`
  while keeping `mm_interconnect_0` and 128 KiB shared BRAM continuously out of
  reset, verified in both `--hold` (`AUTO_RESUME=0`) and `--auto-resume`
  (`AUTO_RESUME=1`) modes across 5 consecutive payload-switching cycles;
- **Spade Avalon-MM shared abstraction refactor (`bb9a94f`):** full 50 MHz
  post-fit Quartus timing closure and live execution including fabric UART TX
  (`INGRID\r\n`, divisor `27`) captured on `pi-zero` across repeated warm
  restarts.

> [!IMPORTANT]
> **Warm core restart vs. FPGA reconfiguration:** `ingrid-hps core restart`
> resets only the soft-core subsystem (core, UART, CLINT, mailbox) inside an
> already-configured FPGA image while keeping `mm_interconnect_0` and shared
> BRAM intact. **FPGA reconfiguration** in this session was performed manually
> from the host over **JTAG** (`quartus_pgm`). Rust-controlled FPGA programming
> and runtime Linux configfs FPGA overlays remain unimplemented/pending.

## 1. Post-fit Quartus timing and utilization (50 MHz target)

Compiled from clean `master` (`9a0de72`) with Quartus Prime Lite
**25.1std.0 Build 1129**, device **5CSEBA6U23I7**, default fitter seed 1, via
`ninja -f build/build.ninja platform-generate ghrd-bitstream` (`0 errors`):

| Metric | Value | Notes |
|---|---|---|
| Core clock (`core_pll.outclk0`) | **50.0 MHz** (`20.000 ns` period) | `u0\|core_pll\|...\|divclk` |
| Reported / restricted Fmax (Slow 1100mV 100°C) | **58.74 MHz** | — |
| Reported / restricted Fmax (Slow 1100mV -40°C) | **58.83 MHz** | — |
| Core worst setup / hold slack (Slow 100°C) | **`+2.975 ns`** / **`+0.354 ns`** | `0.000` TNS across all 4 PVT corners |
| Core worst recovery / removal slack (Slow 100°C) | **`+16.318 ns`** / **`+1.094 ns`** | `0.000` TNS |
| `FPGA_CLK1_50` Fmax / slack (Slow 100°C) | **80.42 MHz**, `+7.565 ns` setup / `+0.281 ns` hold | `83.01 MHz` at Slow -40°C; `0.000` TNS |
| Logic utilization (ALMs) | **8,232 / 41,910 (20%)** | `10,460` total registers |
| Block memory / DSPs / PLLs | **1,051,392 / 5,662,720 bits (19%)**, **9 / 112 DSPs (8%)**, **1 / 6 PLLs (17%)** | `134 / 553` RAM blocks (24%) |

## 2. Tested artifacts and hosts

| Artifact / Host | Details | Size / SHA-256 / Identifier |
|---|---|---|
| Programmed GHRD SOF | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` (Phase 7 + Avalon-MM refactor, 50 MHz `core_pll`, `INGRID_UART_BAUD_DIVISOR = 27`) | `7,464,562` B, SHA-256 `558c88a8bcc6713c789367af0033df54532b27aa034ccd0d045bb82717526d4c`, Quartus checksum `0x04979797` |
| Patched DE10-Nano DTB | `build/linux/arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dtb` (`mbox@8000`: `interrupt-parent = <0x02>; interrupts = <0x00 0x2b 0x04>;`) | `19,291` B, SHA-256 `0f89cb312dd17d275aa125c5679a58763e1fe9a167db398f9a24cbaa2e092840` (prior Dec 25 DTB backed up on board to `/boot/socfpga_cyclone5_de10nano.dtb.bak`, `2df52088…`) |
| Rust HPS CLI | `build/hps/ingrid-hps` (static ARMv7 musl, deployed to `de10nano:/tmp/ingrid-hps`) | `1,680,108` B, SHA-256 `51ce0acf97c5d37da780cd062d25c50f5f5c2cca8e9dbfe4f1a65dd7c610c982` |
| Zig bootloader (baked into BRAM HEX) | `build/sw/bootloader/bootloader.bin` (`88` × 8-byte words in `bootloader.hex`, ISA audit `PASS`, `.data`/`.sdata == 0`) | `704` B, SHA-256 `7f6aed6b95ddb71d5e504af556225ae11bef5ffc7780330d3a854080216ea694` |
| Zig UART payload | `build/sw/uart-payload/uart-payload.bin` (deployed to `de10nano:/tmp/uart-payload.bin`) | `665` B, SHA-256 `447f589bc5f6c19ddf8b02f6ea82960768c826d578191246563b6793af54116d` |
| Zig example payload | `build/sw/payload/payload.bin` (deployed to `de10nano:/tmp/payload.bin`) | `56` B, SHA-256 `00f43a243e3b88b568cc3dbee4a18faeca1bb1cd68c131befbbd94d79f39e223` |
| DE10-Nano (`de10nano`) | `Linux ingrid-de10 6.18.68 #16 SMP armv7l`; UIO bindings `uio0: ghrd-bram`, `uio1: ingrid-mbox` | JTAG `DE-SoC [3-1]`, `@2` `5CSEBA6U23` (`0x02D020DD`) |
| Raspberry Pi Zero 2 W (`pi-zero`) | `Linux pi-zero 6.18.65+rpt-rpi-v8 aarch64`; `/dev/serial0 -> ttyS0` (`GPIO14=TXD1`, `GPIO15=RXD1`), `serial-getty@ttyS0` inactive | 115200 8N1 raw Python `termios` capture |

Build commands executed from clean `master` (`9a0de72`):

```bash
uv run ingrid build spade
uv run ingrid build firmware
uv run ingrid build hps
ninja -f build/build.ninja platform-generate ghrd-bitstream
ninja -f build/build.ninja kernel
```

## 3. Pre-reboot check: legacy IRQ-less DTB fallback

Before updating `/boot/socfpga_cyclone5_de10nano.dtb` on `de10nano`, the new
SOF was programmed manually over JTAG (`quartus_pgm -c "DE-SoC [3-1]" -m jtag -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"`,
`0 errors, 0 warnings`) against the existing Dec 25 IRQ-less DTB
(`uio irq-info --device ingrid-mbox` reported `DT interrupt: none (UIO_IRQ_NONE expected)`):

- `mbox info` confirmed `ID: 0x494e47524d424f58 (ok)` and
  `CAPS: 0x00000000003f0001` (`HPS_NOTIFY: set`).
- `core status` confirmed `RESTART_CAPABLE yes`, `CORE_HELD yes`,
  `RESTART_EPOCH: 0`, `RESTART_TIMEOUT: 5000000 cycles`.
- `core release` brought up the bootloader (`CORE_READY: yes`,
  `HPS_NOTIFY: PENDING=yes, NOTIFY_COUNT=1`).
- **`boot run --payload /tmp/payload.bin --seq 1 --wait-mode irq`** exited `1`
  with the explicit error `UIO device has no interrupt attached (UIO_IRQ_NONE; kernel returned EIO)`
  (no silent fallback to polling).
- **`core restart --auto-resume`** completed cleanly (`epoch 0 -> 1`,
  `DOORBELL_COUNT: 0`, `CORE_READY: yes`, `HPS_NOTIFY: PENDING=yes, NOTIFY_COUNT=1`).
- **`boot run --payload /tmp/payload.bin --seq 1 --wait-mode auto`** logged
  `UIO mailbox IRQ unavailable; falling back to polling` and succeeded with
  `(strategy: poll (fallback))` (`INGRIDOK`, counter `0x7b -> 0x101e2`).

## 4. Patched DTB deployment, reboot, and post-reboot verification

The patched DTB (`0f89cb31…`) was copied explicitly to
`de10nano:/boot/socfpga_cyclone5_de10nano.dtb` (after backing up the Dec 25
DTB to `/boot/socfpga_cyclone5_de10nano.dtb.bak`), `sync`'d, and `de10nano`
was rebooted via `sudo reboot`. No full SD-card image was flashed.

After reboot, `/sys/class/uio/uio1/device/of_node/` contained
`interrupt-parent` and `interrupts`, and `/proc/interrupts` registered:

```text
 31:          0          0 GIC-0  75 Level     ingrid-mbox
```

The fresh SOF was explicitly re-programmed over JTAG (`quartus_pgm`,
`0 errors, 0 warnings`), `/tmp/ingrid-hps`, `/tmp/payload.bin`, and
`/tmp/uart-payload.bin` were copied to `de10nano:/tmp/`, and
`ghrd bridge enable` succeeded (`SYSID 0x494e4752`, `Timestamp 0x6b34aa42`).
`uio irq-info --device ingrid-mbox` reported `DT interrupt: declared`.

> [!NOTE]
> During JTAG fabric reconfiguration, `GIC-0 75 Level ingrid-mbox` recorded 1
> transient count (`0 -> 1`) while the FPGA was reprogramming; Linux
> `uio_pdrv_genirq` (`IRQ_DISABLE_UNLAZY`) masked SPI `43` immediately with no
> interrupt storm, and `ingrid-hps` cleanly filtered the stale kernel event
> count on subsequent waits.

Observed results across the post-reboot test matrix (tracking `/proc/interrupts`
for `31: … GIC-0 75 Level ingrid-mbox` throughout):

1. **Bootloader `READY` notification via SPI 43 UIO IRQ (`mbox notify-wait` + `core release`):**
   - Started `ingrid-hps mbox notify-wait --timeout 5000` before releasing the core;
     `core release` woke it via UIO IRQ (`PENDING before ack: yes`,
     `NOTIFY_COUNT: 1`, `PENDING after ack: no`, `Waited on UIO IRQ: yes`,
     `UIO IRQ count: 2`). GIC count: `1 -> 2`.
2. **Strict UIO IRQ boot (`boot run --payload /tmp/uart-payload.bin --seq 1 --wait-mode irq`):**
   - Accepted (`strategy: irq`, `Handoff` valid, `INGRIDOK` advancing
     `0x2b -> 0x8454`, `NOTIFY_COUNT: 2`, `PENDING: no`). GIC count: `2 -> 3`.
3. **Second doorbell `PAYLOAD_ACTIVE` rejection via UIO IRQ (`--seq 2 --wait-mode irq`):**
   - Rejected (`payload_active (0x6)`), `DOORBELL_COUNT: 2`,
     `NOTIFY_COUNT: 3`, `PENDING: clear`; payload counter kept advancing
     (`0x2c6ab8 -> 0x2d8d5f`). GIC count: `3 -> 4`.
4. **Synchronized Pi Zero UART TX/RX after warm restart (`core restart --auto-resume` + `uart-payload.bin`):**
   - Warm restart completed (`epoch 0 -> 1`, `ERR_TIMEOUT no`, `ERR_OVERLAP no`,
     `STALL_ACTIVE no`); `boot run --payload /tmp/uart-payload.bin --seq 1 --wait-mode irq`
     accepted (`strategy: irq`, `INGRIDOK` advancing `0x2c -> 0x8458`). GIC count: `4 -> 5`.
   - `pi-zero` (`/dev/serial0`, 115200 8N1 raw, confirmed ready before restart)
     captured **`494e475249440d0a` (`b'INGRID\r\n'`)** cleanly at 50 MHz
     (divisor `27`).
   - Transmitting `b'Hi50!\r\n'` from `pi-zero` still returned `b''` (see §5).
5. **Warm restart-and-hold (`core restart --hold`) + BRAM preservation + resume:**
   - Completed (`epoch 1 -> 2`, `mode: held in reset`, `CONTROL 0x0`,
     `CORE_HELD yes`, `CORE_RELEASED no`, `DOORBELL_COUNT: 0`,
     `CORE_STATUS: 0x0`, `HPS_NOTIFY: 0x0`).
   - Verified shared BRAM remained intact while parked (`0x0000` bootloader
     words `0x00004137`, `0x00000297`; `0x4040` prior `INGRIDOK` + counter
     `0xd8da1a`).
   - Started `mbox notify-wait --timeout 5000` and issued `core release`: woke
     on SPI 43 (`NOTIFY_COUNT: 1`, `PENDING after ack: no`, `UIO IRQ count: 6`),
     and confirmed the restarted bootloader zeroed `HANDOFF` (`0x4000`) and
     `RESULT` (`0x4040`). GIC count: `5 -> 6`.
6. **Bootloader `BAD_ENTRY` rejection via UIO IRQ, then valid boot via `--wait-mode auto`:**
   - `boot run --payload /tmp/payload.bin --entry 0x8001 --seq 1 --wait-mode irq`
     rejected cleanly (`bad_entry (0x3)`, `DOORBELL_COUNT: 1`,
     `NOTIFY_COUNT: 2`), returning the bootloader to `WFI`.
   - Subsequent `boot run --payload /tmp/payload.bin --entry 0x8000 --seq 2 --wait-mode auto`
     selected **`strategy: irq`** and succeeded (`INGRIDOK`, counter
     `0x7d -> 0x101e3`). GIC count: `6 -> 8`.
7. **5× consecutive back-to-back warm restarts (`--auto-resume`, epochs `2 -> 7`):**
   - Alternated `uart-payload.bin` (cycles 1, 3, 5) and `payload.bin`
     (cycles 2, 4), each using `core restart --auto-resume` followed by
     `boot run --seq 1 --wait-mode irq`.
   - All 5 cycles completed with `ERR_TIMEOUT no`, `ERR_OVERLAP no`,
     `STALL_ACTIVE no`, `strategy: irq`, and advancing `INGRIDOK` counters.
   - GIC count rose strictly 1-for-1 (`8 -> 13`, zero IRQ storms).
   - `pi-zero` captured all 3 UART TX banners cleanly with zero framing errors:
     `24 bytes`, `b'INGRID\r\nINGRID\r\nINGRID\r\n'`.
8. **Watchdog register & explicit `notify-ack` CLI checks:**
   - `core restart-timeout` read/write/restore (`5000000 -> 6000000 -> 5000000`)
     verified.
   - After an additional `core restart --auto-resume`, `mbox notify-ack`
     cleared `PENDING: yes -> no` with MMIO readback (`NOTIFY_COUNT: 1`); GIC
     count remained `13`.

## 5. Remaining open items (explicitly pending)

The following items were **not** verified on live DE10-Nano hardware in this
session and remain pending:

- **Fabric UART RX board validation:** transmitting `b'Hi50!\r\n'` from
  `pi-zero` (`GPIO14=TXD1`) toward DE10-Nano Arduino D1 (`PIN_AF13` /
  `FABRIC_UART_RX`) still returned `b''` on hardware (same physical wiring /
  signal-integrity check pending; Verilator `test_ingrid_boot_slice_zig_uart`
  passes RX-IRQ echo at 50 MHz / divisor 27).
- **Dedicated live-board RV64M & CLINT IRQ payloads:** while the programmed
  50 MHz bitstream includes RV64M and `ingrid_clint`, dedicated live-board
  RV64M multiply/divide and CLINT timer/software-IRQ payload runs remain
  pending.
- **Rust-controlled FPGA programming & runtime configfs overlays:** FPGA
  configuration in this session was performed manually over JTAG via
  `quartus_pgm` (not via `ingrid-hps` or Linux FPGA manager overlays);
  Rust-controlled FPGA programming remains unimplemented/pending.
- **Fault-injected watchdog recovery & unsolicited payload `HPS_NOTIFY`:**
  stalled-target `ERR_TIMEOUT` / late-unstall recovery and unsolicited payload
  `HPS_NOTIFY` (without an HPS-to-core doorbell) remain verified in RTL
  simulation (`ingrid_restart_qsys_sim` / `ingrid_boot_slice_sim`), not
  fault-injected on live hardware.
