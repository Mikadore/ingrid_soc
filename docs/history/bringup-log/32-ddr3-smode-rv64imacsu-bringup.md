# 32 — DE10-Nano live verification of 64 MiB DDR3 main memory, 50 MHz RV64IMACSU + `Zbb` + `Zicntr`, S-mode (`satp=Bare`), and unified core reboot

Status date: `2026-12-30` (`16:15Z–16:18Z`). Branch: `codex/ddr3-main-memory`
(based on `master` at `ce1f3ce376eddc008db16dd5432c320b77a750f5`).

This immutable bring-up record documents the first live **Terasic DE10-Nano**
(`5CSEBA6U23I7`) hardware acceptance of the complete DDR3 main-memory,
50 MHz RV64IMACSU + `Zbb` + `Zicntr`, S-mode (`satp=Bare`) + resident
M-monitor, and unified HPS-controlled core reset & DDR3 reboot release:

- **Zero-JTAG U-Boot auto-configuration (`boot.scr`):** U-Boot loaded the
  compressed bitstream (`/boot/soc_system.rbf`, `2,511,276 B`, `MSEL=0x0A`),
  ran `bridge enable 2` (latching `sdr.fpgaportrst = 0x1FF` and
  `rstmgr.brgmodrst = 0x5`), and booted Linux 6.18.68 with the updated DTB on
  both the initial deployment reboot and the post-acceptance persistence reboot
  without JTAG intervention.
- **64 MiB HighMem DDR3 carveout & UIO bindings:** Linux excluded
  `0x3000_0000..0x33FF_FFFF` (`no-map`) from `System RAM` and bound all four
  UIO devices (`ghrd-bram`, `ingrid-mbox` on GIC SPI `43` / ID `75`,
  `ingrid-cache`, `ingrid-ddr`).
- **50 MHz 4-corner PVT timing closure (`0.000` TNS):** `core_pll.outclk0`
  closed at **`53.50 MHz`** (`+1.308 ns` setup slack at Slow 1100 mV 100 C)
  with **97 M10K blocks freed** (`37 / 553 M10Ks`, `7%`, vs `134 M10Ks` / `24%`
  in the 128 KiB BRAM baseline `9a0de72`).
- **11-stage >128 KiB DDR3 diagnostic (`ddr-proof.bin`, `139,304 B`):**
  Passed all 11 stages on live silicon including full 64 MiB `A[25:5]`
  address-bit aliasing, all 8 SDRAM banks × 4 lanes × all 11 RV64I load/store
  instructions, BRAM/DDR separation, `0x8400_0000` out-of-window isolation +
  `ERR_UNMAPPED` W1C recovery, and HPS readback of core-written DDR3 bytes all
  the way to the final byte `0x83FF_FFFF`.
- **DDR-linked S-mode (`satp=Bare`) Zig kernel (`kernel.bin`, `23,704 B`):**
  Booted `RV64IMAC + Zbb + Zicntr` from DDR3 behind the 32 KiB BRAM resident
  M-mode monitor (`pc = 0x8000195a` 2-byte-aligned RV64C, `67,076,672 B`
  DDR heap), passed all S-mode/SBI/U-ECALL/PMP/MMIO-AMO/`Zicntr`/`C`/`Zbb`/`A`
  boot self-tests, forwarded `USB_TX_DATA` via Mailbox → M-monitor → `SSIP` →
  S-handler with exact FNV-1a checksums over bidirectional async BRAM IPC v2,
  rejected malformed `CMD_EVENT` (`--event-id 99`) cleanly, and enforced the
  active-payload ownership guard.
- **Repeated unified HPS-controlled `core reboot` (staged + `--no-stage`):**
  Pre-rejected `InvalidBootRange` (`--base 0x84000000`) before asserting reset,
  performed `--no-stage` zero-DDR-write S-mode reboot clearing stale
  mailbox/`IPC_BASE`/`m2s_events` state, switched `S -> M (ddr-proof.bin) -> S
  (kernel.bin)` without JTAG or power-cycle while preserving the `0x83F0_0000`
  DDR3 canary (`0xcafebabe12345678`) intact and keeping Linux/SSH continuously
  responsive.

---

## 1. Post-Fit 50 MHz 4-Corner PVT Timing & Resource Utilization

Compiled with Quartus Prime Lite **25.1std.0 Build 1129**, device
**`5CSEBA6U23I7`** (`11m44s`, 0 errors, ASM checksum `0x03407E9C`, compressed
`.rbf` `2,511,276 B`, 0 errors / 0 warnings).

### 4-Corner PVT Timing Closure (`DE10_NANO_SoC_GHRD.sta.rpt` — `TNS = 0.000` Everywhere)

| Corner | `core_pll.outclk0` (`divclk`, 50.0 MHz) | `FPGA_CLK1_50` (50.0 MHz) | `hps_sdram` (`afi_clk_write_clk`) |
|---|---|---|---|
| **Slow 1100mV 100C** | **Fmax `53.50 MHz`**, Setup **`+1.308 ns`**, Hold `+0.338 ns`, Rec `+14.034 ns`, Rem `+1.482 ns` | **Fmax `88.94 MHz`**, Setup `+8.757 ns`, Hold `+0.274 ns`, Rec `+14.870 ns`, Rem `+0.697 ns` | Setup `+1.574 ns`, Hold `+0.164 ns`, Rec `+3.040 ns`, Rem `+0.562 ns` |
| **Slow 1100mV -40C** | **Fmax `53.54 MHz`**, Setup **`+1.323 ns`**, Hold `+0.272 ns`, Rec `+14.412 ns`, Rem `+1.391 ns` | **Fmax `90.96 MHz`**, Setup `+9.006 ns`, Hold `+0.262 ns`, Rec `+15.072 ns`, Rem `+0.643 ns` | Setup `+1.573 ns`, Hold `+0.216 ns`, Rec `+3.130 ns`, Rem `+0.590 ns` |
| **Fast 1100mV 100C** | Setup **`+9.073 ns`**, Hold **`+0.175 ns`**, Rec `+16.310 ns`, Rem `+0.780 ns` | Setup `+13.424 ns`, Hold `+0.146 ns`, Rec `+16.857 ns`, Rem `+0.300 ns` | Setup `+2.113 ns`, Hold `+0.083 ns`, Rec `+3.731 ns`, Rem `+0.497 ns` |
| **Fast 1100mV -40C** | Setup **`+10.993 ns`**, Hold **`+0.159 ns`**, Rec `+17.015 ns`, Rem `+0.621 ns` | Setup `+14.474 ns`, Hold `+0.082 ns`, Rec `+17.401 ns`, Rem `+0.255 ns` | Setup `+2.113 ns`, Hold `+0.076 ns`, Rec `+3.843 ns`, Rem `+0.463 ns` |

- **Slow 100C critical & subsystem margins (`quartus_sta`):**
  - Worst `divclk` path: `core|state[2]~DUPLICATE -> core|regfile_0|regs[261]` (`+1.308 ns`, data delay `18.101 ns`, `13` levels)
  - `ingrid_cache_seam`: **`+7.403 ns`** (from) / **`+8.022 ns`** (to)
  - `ingrid_cache_ctrl`: **`+9.954 ns`** (from) / **`+5.828 ns`** (to)
  - `ingrid_clint` (`mtime_reg`): **`+4.722 ns`**
  - `mm_interconnect_0`: **`+8.135 ns`**
  - CDC (`divclk <-> FPGA_CLK1_50`): Setup **`+10.481 ns`** (`drain_stage_gray`) & **`+18.739 ns`** (`hps_cmd_bits_h`), Hold **`+95.184 ns`** / **`+103.179 ns`**

### Cyclone V Resource Utilization (`DE10_NANO_SoC_GHRD.fit.summary`)

| Metric | Value | Notes |
|---|---|---|
| **ALMs** | **`12,104 / 41,910 (29%)`** | `ingrid_spade_core` `8,146.2` (`core` self `1,638.7`, `pmp_access_allowed_precomp_0` `1,515.1`, `regfile` `1,366.3`, `csr` `1,088.1`, `alu` `748.6`, `div` `460.5`, `bitmanip` `440.0`, `mem` `371.5`, `mul` `246.1`, `decode` `112.8`, `decompress` `46.5`), `wrapper` `465.0`, `ingrid_mailbox` `379.9`, `ingrid_cache_ctrl` `179.6`, `ingrid_uart` `173.3`, `ingrid_clint` `131.7`, `ingrid_bringup` `123.9`, `ingrid_cache_seam` `123.5` |
| **Total registers** | **`11,985`** | vs `10,460` in `9a0de72` |
| **Block memory / M10Ks** | **`264,448 / 5,662,720 bits (5%)`**, **`37 / 553 M10Ks (7%)`** | **97 M10K blocks freed** vs `134 M10Ks (24%)` in `9a0de72` |
| **DSPs / PLLs** | **`9 / 112 (8%)`** DSPs, **`1 / 6 (17%)`** PLLs | `core_pll` single-source 50 MHz |
| **HPS handoff (`hps.xml`)** | `F2SDRAM_COMMAND_PORT_USED=0x1`, `READ=0xF`, `WRITE=0xF`, **`F2SDRAM_RESET_PORT_USED=0x1FF`** | Matches existing U-Boot SPL (no SPL rebuild required) |

---

## 2. Deployed Artifacts, `/boot` Backups & SHA-256 Inventory

### Pre-DDR3 `/boot` Backups on `de10nano` (`/dev/mmcblk0p2`, vfat)

| Backup Path | Size | SHA-256 |
|---|---:|---|
| `/boot/socfpga_cyclone5_de10nano.dtb.pre-ddr3.bak` | `19,291 B` | `0f89cb312dd17d275aa125c5679a58763e1fe9a167db398f9a24cbaa2e092840` |
| `/boot/boot.scr.pre-ddr3.bak` | `456 B` | `bc37774b042051108746af4c0109a53a2793f8975f3e3027cea2dd8e091ef1b3` |

### Deployed & Verified Artifacts (`sha256sum -c` matched bit-for-bit on board)

| Host Artifact | Board Path | Size | SHA-256 |
|---|---|---:|---|
| `build/ghrd/DE10_NANO_SoC_GHRD.rbf` | `/boot/soc_system.rbf` | `2,511,276 B` | `faed6db4466aed441f5ef558a1f19198437fe124997982815872950b78f8e6f0` |
| `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` | Host-side (unused; zero JTAG needed) | `7,463,175 B` | `8c1801e87895a4d5b3fef00281a0e4c3ada22717ca7faebd02da4b0c7553159a` |
| `build/linux/arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dtb` | `/boot/socfpga_cyclone5_de10nano.dtb` | `19,684 B` | `b9656573bac083a4068c5c89fa98ca30e9a75e5c1fb78ca2913f790271e874ec` |
| `build/image/bootfiles/boot.scr` | `/boot/boot.scr` | `1,195 B` | `16c604c1c1711581135cd912b66541febc2c0e8eb3039fcac2152b13b315eabc` |
| `build/hps/ingrid-hps` | `/root/ingrid-ddr3-acceptance/ingrid-hps` | `2,613,140 B` | `1e7a5e9bcebd6db8f62ee5a0f2f2b95ea961c6796ffd4f00cb9203f12f2730fc` |
| `build/sw/bootloader/bootloader.bin` | Embedded in `.rbf`/`.sof` (`bootloader.hex`, 353 words) | `2,820 B` | `cdbc879e952d9a5a24ecc547e74e9197d8208b9713341357a1fa6ebea55e125b` |
| `build/sw/ddr-proof/ddr-proof.bin` | `/root/ingrid-ddr3-acceptance/ddr-proof.bin` | `139,304 B` | `7f98b16ba89620e76309b1177c1d272a2263a2612533d1df6ea8b3b47f36077d` |
| `build/kernel/kernel.bin` | `/root/ingrid-ddr3-acceptance/kernel.bin` | `23,704 B` | `41552ab6a1166c95c31870b2d4b3c5f8c76e86c6b42ad50e18f43021ff6de106` |
| `build/sw/payload/payload.bin` | `/root/ingrid-ddr3-acceptance/payload.bin` | `160 B` | `a96e7b573f04839b62c1c6466d0b7ead64e6fe7576e3fa65e76a98ec85fb8ed4` |
| `build/sw/uart-payload/uart-payload.bin` | `/root/ingrid-ddr3-acceptance/uart-payload.bin` | `665 B` | `f73367b580b11c231b0e3053c9a78f5b3585d9757af2de1050d301e8310fe2c0` |

---

## 3. Verbatim Live DE10-Nano Hardware Verification (4A–4F)

Target host: `de10nano` (`Linux ingrid-de10 6.18.68 #16 SMP Fri Dec 25 08:31:46 UTC 2026 armv7l GNU/Linux`, `Mem: 936Mi`, cmdline includes `uio_pdrv_genirq.of_id=uio_pdrv_genirq`).

### 4A — Kernel, DTB, HighMem 64 MiB Carveout & UIO Discovery

- Rebooted into Linux in ~20 s with **zero JTAG intervention**; U-Boot `boot.scr` loaded `/boot/soc_system.rbf` and executed `bridge enable 2`.
- `/proc/iomem` confirmed the exact 64 MiB `no-map` hole:
  - `00000000-2fffffff : System RAM`
  - `34000000-3fffffff : System RAM`
  - `/proc/device-tree/reserved-memory/ingrid-ddr@30000000/reg = 30 00 00 00 04 00 00 00`
- UIO inventory (`/sys/class/uio/uio*`):
  - `uio0`: `ghrd-bram`, `0xff220000`, size `0x8000` (32 KiB)
  - `uio1`: `ingrid-mbox`, `0xff208000`, size `0x1000` (`GIC-0 75 Level ingrid-mbox`, SPI `43`)
  - `uio2`: `ingrid-cache`, `0xff209000`, size `0x1000`
  - `uio3`: `ingrid-ddr`, `0x30000000`, size `0x04000000` (64 MiB)

### 4B — Bridges, F2SDRAM & `ingrid_cache_ctrl`

- `/sys/class/fpga_manager/fpga0/state`: `operating`
- `/sys/class/fpga_bridge/*`: `br0: lwhps2fpga enabled`, `br1: fpga2sdram enabled`
- Raw HPS registers: `fpgamgr.stat = 0x00000054`, `rstmgr.brgmodrst = 0x00000005`, `sdr.ctrlcfg = 0x000A8042`, `sdr.fpgaportrst = 0x000001FF`
- `./ingrid-hps ghrd status`: `System ID 0x494e4752`, `Timestamp 0x6b352024`
- `./ingrid-hps cache info` / `cache status` / `cache drain --force` / `cache invalidate`:
  - `ID = 0x494e475243414348 (ok)` (`INGRCACH`)
  - `CAPS = 0x1a000000050e0001` (`HAS_CACHE_STORAGE = 0`, `DDR_WINDOW_LOG2 = 26`)
  - `DDR_CORE_BASE = 0x80000000`, `DDR_SPAN = 0x04000000`, `DDR_HPS_PHYS_BASE = 0x30000000`
  - `cache drain --force` (`epoch 0 -> 1`) and `cache invalidate` (`epoch 1 -> 2`) completed cleanly with zero error bits set.

### 4C — HPS ↔ Core DDR3 & 11-Stage `ddr-proof.bin` (`139,304 B`)

- `./ingrid-hps ddr info` confirmed `uio3` (64 MiB); HPS DDR R/W verified at `0x8004_0000`, `0x83FF_FFE0`, and `0x83FF_FFF8`.
- Executed `./ingrid-hps core reboot --payload ddr-proof.bin --mode m --timeout-ms 5000`:
  - `epoch 0 -> 1`, `CORE_READY (irq)`, `accepted (irq)`.
  - `BRAM 0x4040..0x4078`:
    - `MAGIC = 0x494e475249444f4b` (`INGRIDOK`)
    - `COUNTER` advancing live (`0xc373 -> 0xe8ba`)
    - `low_pc = 0x80000078`, `high_pc = 0x80022000`, `live_sp = 0x8002cf90`
    - `rodata_sum = 0x377e26240087a5c4`, `span_bytes = 0x0002d000` (`184,320 B`), `cache_caps = 0x1a000000050e0001`
  - `./ingrid-hps cache status` + `cache drain --force`: `OVERLAP`, `TIMEOUT`, `PROTOCOL`, and `UNMAPPED` all clear (confirming Stage 11 read `0x8400_0000`, observed `ERR_UNMAPPED=1`, and cleared it via W1C).
  - **HPS readback of core-written DDR3 lines:**
    - `0x00040000 = 0x5eed0000b007cafe` (Stage 10 BRAM/DDR separation pattern)
    - Top 32 B line `0x03ffffe0..0x03fffff8 = 0x93486440d9a55a45 / 0x93486438d9a55a4d / 0x93486430d9a55a55 / 0x93486428d9a55a5d` (Stage 9 final 64 MiB boundary words up to byte `0x83FF_FFFF`).

### 4D — DDR-Linked S-Mode (`satp=Bare`) Zig Kernel (`rv64imac_zbb` + `Zicntr` + `A`), `USB_TX_DATA` & IPC v2

- Executed `./ingrid-hps core reboot --payload kernel.bin --mode s --timeout-ms 5000`:
  - `epoch 1 -> 2`
  - `BRAM 0x4040 = INGRIDOK`, `pc = 0x8000195a` (2-byte-aligned RV64C instruction in DDR3), `sp = 0x83fff5f0`, `heap_base = 0x80005d80`, `heap_size = 0x03ff8240` (`67,076,672 B` / `63.97 MiB`), `m2s_events = 0x3153324d52474e49` (`INGRM2S1`).
  - Reaching `INGRIDOK` proves every boot self-test passed on live silicon: `satp=Bare` (write rejected to 0), SBI `ECALL` (`PING`/`GET_TIME`/`GET_MONITOR_STATS`), delegated U-mode `ECALL`, negative M-CSR/PMP/MMIO-AMO fault traps, `Zicntr` (`rdtime == CLINT MTIME`, `cycle`/`instret` advancing), RV64C (`Zca`), RV64 `Zbb`, and DDR3 `LR`/`SC`/`AMO`.
- Executed `./ingrid-hps ipc smoke --usb-tx-data "DE10-NANO-DDR3-SMODE-RV64IMACSU-ZBB-ZICNTR-OK"`:
  - **PASS**: `PING = 5443290`, `ECHO` exact match, `STATS heartbeat = 56 heap_remaining = 67076672 wfi_wakes = 54`, `HOST_CALL_DONE` pass, `USB_TX_DATA event_seq = 1 len = 45 checksum = 0x44031b0f7b01208b`, `ERR = 0`, `LATE_RSP = 0`, `OVERFLOW/MALFORMED = 0/0`.
- Stateless `./ingrid-hps mbox send-event`:
  - Valid `USB_TX_DATA` (`"LIVE-BOARD-EVENT-2"`, cookie `0x12345678`) matched exact FNV-1a `0x31b8e490ef1d6c88` (`PROD/CONS = 2/2`, `USB_TX_DONE_COUNT = 2`).
  - Malformed `--event-id 99` rejected cleanly (`MALFORMED = 1`, `OVERFLOW = 0`).
- Active-payload ownership guard refused `./ingrid-hps boot run --mode m --payload payload.bin` without touching DDR (`GIC-0 75` IRQ count = `10`).

### 4E — Repeated HPS-Controlled Core Reset & DDR3 Reboot (Zero JTAG / Power-Cycle)

- Planted 64-bit DDR3 canary `0xcafebabe12345678` at core address `0x83F0_0000` (DDR offset `0x03f00000`).
- `InvalidBootRange` (`--base 0x84000000`) rejected **before** asserting reset (`RESTART_EPOCH` stayed `2 == 2`).
- Executed `./ingrid-hps core reboot --no-stage --img-len 23704 --mode s`:
  - `epoch 2 -> 3` (`reused 23704 bytes at 0x80000000 (zero DDR writes)`).
  - Stale `IPC_BASE`, `m2s_events`, and mailbox state cleared completely (`PROD/CONS = 0/0`, `MALFORMED = 0`, `LAST_MBOX_SEQ = 0`).
  - `./ingrid-hps ipc smoke` passed cleanly (`checksum = 0xef5f695f7a80ff74`).
  - DDR3 canary `0xcafebabe12345678` at `0x83F0_0000` read back 100% intact.
- Mode-switch sequence without JTAG or board power-cycle:
  - `S -> M` (`./ingrid-hps core reboot --payload ddr-proof.bin --mode m`: `epoch 3 -> 4`, `INGRIDOK`)
  - `M -> S` (`./ingrid-hps core reboot --payload kernel.bin --mode s`: `epoch 4 -> 5`, `ipc smoke` PASS `checksum = 0xbfa62b7bbef939d3`)
  - DDR3 canary `0xcafebabe12345678` remained intact; `ERR_TIMEOUT`, `ERR_OVERLAP`, `ERR_PROTOCOL`, and `ERR_UNMAPPED` all clear; `GIC-0 75` IRQ count = `25`; HPS Linux/SSH remained continuously responsive.

### 4F — Post-Reboot Persistence

- Issued a full Linux `reboot` on `de10nano` and reconnected over SSH (~20 s, zero JTAG).
- Confirmed automatic `fpga0: operating`, `br0: lwhps2fpga enabled`, `br1: fpga2sdram enabled`, `fpgamgr.stat = 0x54`, `rstmgr.brgmodrst = 0x5`, `sdr.fpgaportrst = 0x1FF`, all 4 UIO devices, and the 64 MiB HighMem carveout.
- Final verification: `./ingrid-hps core reboot --payload kernel.bin --mode s` (`epoch 0 -> 1`) + `./ingrid-hps ipc smoke --usb-tx-data "POST-REBOOT-PERSISTENCE-OK"` (`PING = 3925274`, `checksum = 0x49a7838250b3bb8a`, `OVERFLOW/MALFORMED = 0/0`, `GIC-0 75` IRQ count = `9`) — **PASS**.

---

## 4. Explicit Architectural Boundaries & Honest Limitations

The following architectural boundaries remain intentional and documented at this
milestone (do not infer support beyond what was verified above):

- **`satp=Bare` only (no MMU / not Linux-ready):** S-mode executes with flat
  physical addressing (`satp` hardwired `0`); Sv39 virtual memory, TLBs,
  `SFENCE.VMA`, and Linux-capable S-mode paging are deferred to future work.
- **PMP applies identically to S-mode and U-mode:** The 8-entry PMP isolates
  the resident M-mode monitor/mailbox/CLINT from S/U, but does not isolate
  U-mode from S-mode (full S/U isolation awaits virtual memory).
- **Pass-through DDR cache seam (`HAS_CACHE_STORAGE = 0`):** `ingrid_cache_seam`
  is a verified unified pass-through placeholder; no on-chip L1 I/D SRAM cache
  storage exists yet.
- **Single-hart RV64A atomicity boundary:** `LR`/`SC` and `AMO` are atomic
  with respect to single-hart soft-core execution and traps/interrupts on
  `0x0000_0000..0x0000_7FFF` (BRAM) and `0x8000_0000..0x83FF_FFFF` (DDR3), and
  explicitly fault on MMIO (`0x0002_0000..0x0002_03FF`). They do **not**
  provide cross-agent hardware atomicity against concurrent HPS ARM Cortex-A9
  or DMA writes over `f2h_sdram0`.
- **Permanent-bus-wedge recovery boundary:** `ingrid_bringup` recovers cleanly
  from transient drain stalls via `S_TIMEOUT_PARKED` + `core restart-clear
  --timeout`; a permanently hung Avalon-MM slave (`STALL_ACTIVE = 1` in
  `S_TIMEOUT`) intentionally blocks W1C recovery to uphold Avalon-MM command
  stability and requires an FPGA bitstream reload or cold board reboot.
