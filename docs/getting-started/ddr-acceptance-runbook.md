# DE10-Nano DDR3 & S-Mode Hardware Acceptance Runbook

This runbook provides the reproducible, operator-explicit procedure to deploy,
verify, and (if needed) roll back the **64 MiB DDR3 main-memory**,
**50 MHz RV64IMACSU + `Zbb` + `Zicntr`**, and **S-mode (`satp=Bare`)** release
on a live **Terasic DE10-Nano** (`5CSEBA6U23I7`).

> [!IMPORTANT]
> **Explicit Hardware Boundary:** No build, test, or validation command in this
> repository ever flashes an SD card or programs the FPGA automatically. Every
> deployment, JTAG programming, or reboot step below is executed explicitly by
> the operator, and passing simulation/Quartus checks is never a substitute for
> live board execution.

---

## 1. Prerequisites & Verified Build Artifacts

Verify all host-built deployment artifacts exist and match the verified 50 MHz
timing-closed `cache-l1-v0` build (Quartus ASM checksum `0x03A48C63`):

| Artifact | Size | SHA-256 | Purpose / Board Path |
|---|---:|---|---|
| `build/ghrd/DE10_NANO_SoC_GHRD.rbf` | `2,594,160 B` | `bedda900f27b97de93a40f09714441d77e7093077e234767618cab4f9c20166c` | Compressed FPGA bitstream (`MSEL=0x0A`, `bitstream_compression=on`, 16 KiB unified L1) -> `/boot/soc_system.rbf` |
| `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` | `7,463,176 B` | `d06be35e72e5035ebb8defa7993b785659ee3d6e874615ed6d3fa2b417eb86f2` | JTAG FPGA programming file (host-side `quartus_pgm`) |
| `build/linux/arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dtb` | `19,684 B` | `b9656573bac083a4068c5c89fa98ca30e9a75e5c1fb78ca2913f790271e874ec` | DTB with `/reserved-memory` `0x3000_0000..0x33FF_FFFF` (`no-map`), UIO `ingrid-ddr`, `ingrid-cache`, `ingrid-mbox` (SPI 43), 32 KiB `ghrd-bram` -> `/boot/socfpga_cyclone5_de10nano.dtb` |
| `build/image/bootfiles/boot.scr` | `1,195 B` | `16c604c1c1711581135cd912b66541febc2c0e8eb3039fcac2152b13b315eabc` | U-Boot script (`fpga load 0 0x02200000`, `bridge enable 2`, JTAG warm-reboot guard) -> `/boot/boot.scr` |
| `build/hps/ingrid-hps` | `2,613,140 B` | `1e7a5e9bcebd6db8f62ee5a0f2f2b95ea961c6796ffd4f00cb9203f12f2730fc` | Static ARM Cortex-A9 musl CLI (`armv7-unknown-linux-musleabihf`) -> `/tmp/ingrid-hps` |
| `build/sw/bootloader/bootloader.bin` | `2,820 B` | `cdbc879e952d9a5a24ecc547e74e9197d8208b9713341357a1fa6ebea55e125b` | Resident M-mode bootloader/monitor (embedded in `.sof`/`.rbf` via 353-word `bootloader.hex`; clears `HANDOFF`/`RESULT`/`m2s_events`/`IPC_BASE`) |
| `build/sw/ddr-proof/ddr-proof.bin` | `139,304 B` | `7f98b16ba89620e76309b1177c1d272a2263a2612533d1df6ea8b3b47f36077d` | >128 KiB 11-stage full 64 MiB DDR3 diagnostic payload -> `/tmp/ddr-proof.bin` |
| `build/kernel/kernel.bin` | `23,704 B` | `41552ab6a1166c95c31870b2d4b3c5f8c76e86c6b42ad50e18f43021ff6de106` | S-mode (`satp=Bare`) RV64IMAC+`Zbb`+`Zicntr` Zig kernel -> `/tmp/kernel.bin` |
| `build/sw/payload/payload.bin` | `160 B` | `a96e7b573f04839b62c1c6466d0b7ead64e6fe7576e3fa65e76a98ec85fb8ed4` | Minimal M-mode DDR3 payload (warm-restart mode-switch check) -> `/tmp/payload.bin` |
| `build/sw/uart-payload/uart-payload.bin` | `665 B` | `f73367b580b11c231b0e3053c9a78f5b3585d9757af2de1050d301e8310fe2c0` | Fabric UART echo/TX probe payload -> `/tmp/uart-payload.bin` |

Handoff verification (`build/ghrd/hps_isw_handoff/soc_system_hps_0/hps.xml`):
`F2SDRAM_COMMAND_PORT_USED=0x1`, `READ=0xF`, `WRITE=0xF`, and
`F2SDRAM_RESET_PORT_USED=0x1FF` (matches existing U-Boot SPL; no SPL rebuild
required).

---

## 2. 50 MHz Timing Margin & Resource Summary (4-Corner Cyclone V STA)

> [!TIP]
> **Timing Gate CLOSED (`0.000 ns` TNS across all 4 PVT corners):**
> Verified from `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sta.rpt` and
> `DE10_NANO_SoC_GHRD.fit.summary` (Quartus ASM checksum `0x03A48C63`, 0 errors;
> see [34-l1-cache-v0-board-results.md](../history/experiments/34-l1-cache-v0-board-results.md)).
> Worst-case `core_pll.outclk0` (`divclk`) achieves **`52.16 MHz`** with
> **`+0.827 ns`** setup slack at Slow 1100 mV 100 C.

### 4-Corner PVT Timing Closure (`TNS = 0.000` Everywhere)

| Corner | `core_pll.outclk0` (`divclk`, 50.0 MHz / 20.0 ns) | `FPGA_CLK1_50` (50.0 MHz / 20.0 ns) | `hps_sdram` (`afi_clk_write_clk`) | Verdict |
|---|---|---|---|---|
| **Slow 1100mV 100C** | Fmax **`52.16 MHz`**, Setup **`+0.827 ns`**, Hold `+0.313 ns`, Rec `+16.145 ns`, Rem `+1.131 ns` | Fmax **`87.60 MHz`**, Setup `+8.584 ns`, Hold `+0.269 ns`, Rec `+13.349 ns`, Rem `+0.694 ns` | Setup `+1.574 ns`, Hold `+0.164 ns`, Rec `+3.040 ns`, Rem `+0.562 ns` | **PASS** |
| **Slow 1100mV -40C** | Fmax **`52.42 MHz`**, Setup **`+0.922 ns`**, Hold `+0.265 ns`, Rec `+16.403 ns`, Rem `+1.071 ns` | Fmax **`87.56 MHz`**, Setup `+8.579 ns`, Hold `+0.250 ns`, Rec `+13.746 ns`, Rem `+0.648 ns` | Setup `+1.573 ns`, Hold `+0.216 ns`, Rec `+3.130 ns`, Rem `+0.590 ns` | **PASS** |
| **Fast 1100mV 100C** | Setup **`+9.454 ns`**, Hold **`+0.178 ns`**, Rec `+17.730 ns`, Rem `+0.563 ns` | Setup `+13.925 ns`, Hold `+0.136 ns`, Rec `+15.686 ns`, Rem `+0.306 ns` | Setup `+2.113 ns`, Hold `+0.083 ns`, Rec `+3.731 ns`, Rem `+0.497 ns` | **PASS** |
| **Fast 1100mV -40C** | Setup **`+11.184 ns`**, Hold **`+0.155 ns`**, Rec `+18.130 ns`, Rem `+0.456 ns` | Setup `+14.788 ns`, Hold `+0.074 ns`, Rec `+16.520 ns`, Rem `+0.268 ns` | Setup `+2.113 ns`, Hold `+0.076 ns`, Rec `+3.843 ns`, Rem `+0.463 ns` | **PASS** |

### Slow 100C Critical & L1 Cache Margins

- **Worst `divclk` setup (Slow 100 C)**: `u_ingrid_spade_core|state[4]~DUPLICATE -> pmp_access_allowed_precomp -> regfile_0|regs[1976]` (`+0.827 ns`, data delay `18.607 ns`)
- **L1 cache (`ingrid_cache_l1_v0`) Slow 100 C setup**: **`+6.744 ns`** (from: `req_index[1]~DUPLICATE -> saved_rdata[44]`, `13.036 ns`) / **`+6.025 ns`** (to: `ingrid_spade_memory_0|pending[101] -> req_wdata[26]`, `13.433 ns`)
- **Worst `divclk` hold (Fast -40 C)**: `hps_0|f2sdram~FF_1785 -> simple_dual_port_ram_1|ram_block1a5~porta_datain_reg2` (`+0.155 ns`, data delay `0.623 ns`)

### Cyclone V (`5CSEBA6U23I7`) Resource Utilization

| Resource | Used / Available | Utilization | Notes |
|---|---:|---:|---|
| **ALMs** | `12,742 / 41,910` | `30%` | `ingrid_spade_core` `8,085.8`, `wrapper` self `465.6`, `ingrid_cache_l1_v0` `801.5`, `ingrid_mailbox` `375.9`, `ingrid_cache_ctrl` `184.6`, `ingrid_uart` `172.2`, `ingrid_clint` `128.4`, `ingrid_bringup` `125.5` |
| **Registers** | `12,550` | — | Includes `681` dedicated L1 cache registers (`512`-bit valid mask + request/output FFs), `TrapEntry`, `CsrCommit`, registered `pc_plus_2_r`, and pre-registered PMP masks |
| **Block Memory / M10Ks** | `401,664 / 5,662,720 bits` (`54 / 553 M10Ks`) | `7%` (`10%`) | `32` M10Ks shared BRAM + `17` M10Ks L1 cache (`1` tag RAM + `4×4` data lane RAMs, all `ALTSYNCRAM` Simple Dual Port) + `5` M10Ks HPS/GHRD (`499` free) |
| **DSP Blocks** | `9 / 112` | `8%` | RV64M multiplier |
| **PLLs** | `1 / 6` | `17%` | `core_pll` (`50.0 MHz` single-source clock) |

---

## 3. Step 1 — Mandatory `/boot` Backup & Recovery Plan

Before modifying any boot artifact on the DE10-Nano, take a timestamped backup
on the board (and verify free space on `/boot`):

```bash
ssh de10nano '
  set -euo pipefail
  BK="/boot/backup-$(date -u +%Y%m%dT%H%M%SZ)"
  sudo mkdir -p "$BK"
  for f in soc_system.rbf socfpga_cyclone5_de10nano.dtb boot.scr; do
    [ -f "/boot/$f" ] && sudo cp -a "/boot/$f" "$BK/"
  done
  ls -la "$BK"
  sync
'
```

### Rollback Procedure

- **Over SSH (board boots Linux):**
  ```bash
  ssh de10nano 'sudo cp -a /boot/backup-<TIMESTAMP>/* /boot/ && sync && sudo reboot'
  ```
- **Offline (SD card mounted on host if U-Boot/Linux fails to boot):**
  Mount the FAT32 boot partition (`p1`) on the host and copy the files from
  `backup-<TIMESTAMP>/` back to the root of the FAT32 partition, then `sync`
  and unmount.

---

## 4. Step 2 — Stage Deployment Artifacts & Reboot

Copy the verified artifacts to the DE10-Nano, record SHA-256 checksums, install
the bootfiles atomically, and reboot (or program the `.sof` explicitly over
JTAG):

```bash
# 1. Stage to /tmp on the DE10-Nano
scp \
  build/ghrd/DE10_NANO_SoC_GHRD.rbf \
  build/linux/arch/arm/boot/dts/intel/socfpga/socfpga_cyclone5_de10nano.dtb \
  build/image/bootfiles/boot.scr \
  build/hps/ingrid-hps \
  build/sw/ddr-proof/ddr-proof.bin \
  build/kernel/kernel.bin \
  build/sw/payload/payload.bin \
  de10nano:/tmp/

# 2. Verify checksums, install /boot files, and reboot so U-Boot loads the new
#    RBF + DTB + `bridge enable 2` + HighMem 64 MiB DDR3 reservation
ssh de10nano '
  set -euo pipefail
  chmod +x /tmp/ingrid-hps
  sha256sum /tmp/DE10_NANO_SoC_GHRD.rbf /tmp/socfpga_cyclone5_de10nano.dtb /tmp/boot.scr \
            /tmp/ingrid-hps /tmp/ddr-proof.bin /tmp/kernel.bin /tmp/payload.bin
  sudo install -m 0644 /tmp/DE10_NANO_SoC_GHRD.rbf /boot/soc_system.rbf
  sudo install -m 0644 /tmp/socfpga_cyclone5_de10nano.dtb /boot/socfpga_cyclone5_de10nano.dtb
  sudo install -m 0644 /tmp/boot.scr /boot/boot.scr
  sync
  sudo reboot
'
```

*(Optional interactive JTAG path: if updating only the FPGA fabric after the
new DTB is already booted, run `quartus_pgm -c 1 -m jtag -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"` on the host, then re-enable bridges via `sudo /tmp/ingrid-hps ghrd status` / U-Boot.)*

Wait for SSH to come back after reboot:

```bash
until ssh -o ConnectTimeout=3 de10nano 'uname -a && uptime'; do sleep 2; done
```

---

## 5. Step 3 — Verify Linux HighMem Carveout, UIO Devices, Bridges & F2SDRAM

Confirm the kernel reserved `0x3000_0000..0x33FF_FFFF` (`no-map`), exposed all
four UIO devices with exact sizes, enabled only the lightweight bridge plus
`fpgaportrst = 0x1FF`, and brought the FPGA to `operating`:

```bash
ssh de10nano '
  set -euo pipefail
  echo "=== FPGA Manager ==="
  cat /sys/class/fpga_manager/fpga0/state

  echo "=== Reserved DDR3 Carveout (/proc/iomem) ==="
  sudo grep -iE "System RAM|30000000|ingrid|bram|mbox|cache" /proc/iomem

  echo "=== UIO Device Inventory ==="
  for u in /sys/class/uio/uio*; do
    echo "$(basename "$u"): name=$(cat "$u/name") addr=$(cat "$u/maps/map0/addr") size=$(cat "$u/maps/map0/size")"
  done

  echo "=== GIC SPI 43 / ingrid-mbox IRQ ==="
  grep -iE "ingrid|uio" /proc/interrupts || true

  echo "=== ingrid-hps UIO, GHRD, Cache & Core Discovery ==="
  sudo /tmp/ingrid-hps uio list
  sudo /tmp/ingrid-hps ghrd status
  sudo /tmp/ingrid-hps cache status
  sudo /tmp/ingrid-hps core status
'
```

### Expected Live Checks

- `/sys/class/fpga_manager/fpga0/state` == `operating`
- `/proc/iomem` shows `System RAM` split around `0x30000000..0x33ffffff` (no
  kernel linear mapping overlapping the 64 MiB carveout)
- UIO devices present:
  - `ghrd-bram`: `0xff220000`, size `0x8000` (32 KiB)
  - `ingrid-mbox`: `0xff208000`, size `0x1000` (4 KiB, GIC SPI `43` / ID `75`)
  - `ingrid-cache`: `0xff209000`, size `0x1000` (4 KiB)
  - `ingrid-ddr`: `0x30000000`, size `0x4000000` (64 MiB)
- `ingrid-hps ghrd status`: `fpgaportrst = 0x1ff`, `brgmodrst = 0x5`
  (`lwh2f` released, `h2f`/`f2h` held in reset per `bridge enable 2`)
- `ingrid-hps cache status`: `ID = 0x494e475243414348` (`INGRCACH`),
  `CAPS = 0x1a010010050f0001` (`HAS_CACHE_STORAGE = 1`, `SIZE_KIB = 16`,
  `WAYS = 1`, `DDR_WINDOW_LOG2 = 26`),
  `has_errors = false`

---

## 6. Step 4 — Core Release & Full 64 MiB DDR3 Diagnostic (`ddr-proof.bin`)

Release the soft core (bootloader publishes `CORE_READY` + `HPS_NOTIFY` IRQ),
run the HPS-side DDR3 smoke check, and boot the >128 KiB `ddr-proof.bin`
diagnostic (covering Stages 1–11: low/high PC, DDR stack, `.ddr_rodata`,
`.data`, 8 banks × 4 lanes × 64/32/16/8-bit accesses, exact top 32 B line
`0x83FF_FFE0..0x83FF_FFFF` & last byte `0x83FF_FFFF`, full `A[25:5]` aliasing
sweep, BRAM/DDR low-15-bit separation, and `0x8400_0000` out-of-window
isolation + `ERR_UNMAPPED` recovery):

```bash
ssh de10nano '
  set -euo pipefail
  sudo /tmp/ingrid-hps core release
  sudo /tmp/ingrid-hps mbox status
  sudo /tmp/ingrid-hps boot run --mode m --payload /tmp/ddr-proof.bin --timeout 5000
  sleep 0.2
  sudo /tmp/ingrid-hps bram read --offset 0x4040 --width 64 --count 8
  sudo /tmp/ingrid-hps cache status
  sudo /tmp/ingrid-hps cache drain --force
  sudo /tmp/ingrid-hps cache status
'
```

### Interpreting `ddr-proof.bin` Results

- **PASS:**
  - `BRAM 0x4040` (`MAGIC`) == `0x494e475249444f4b` (`INGRIDOK`)
  - `BRAM 0x4048` (`COUNTER`) advances monotonically across consecutive reads
  - `BRAM 0x4050` (`low_pc`) in `0x8000_0000..0x8000_1fff`, `0x4058` (`high_pc`) == `0x8002_2000`, `0x4060` (`live_sp`) in `0x8002_b000..0x8002_d000`, `0x4070` (`span_bytes`) > `131072`, `0x4078` (`cache_caps`) == `0x1a010010050f0001`
  - Fabric UART (`PIN_AG13`, 115200 8N1) outputs `DDR_PROOF PASS`
  - `ingrid-hps cache status` reports `ERR_UNMAPPED = 0`, `ERR_PROTOCOL = 0`, `MAINT_EPOCH >= 1`
- **FAIL (`BRAM 0x4040 == 0x5252454452474e49`, `"INGRDERR"`):**
  - `0x4048`: `stage_id` (`1..11`)
  - `0x4050`: exact failing core physical address (`addr`)
  - `0x4058`: expected 64-bit value (`exp`)
  - `0x4060`: observed 64-bit value (`obs`)
  - Fabric UART prints `DDR_PROOF FAIL stage=0x... addr=0x... exp=0x... obs=0x...`

---

## 7. Step 5 — S-Mode (`satp=Bare`) Kernel + `USB_TX_DATA` + IPC v2

Boot `kernel.bin` in **S-mode (`--mode s`)**, exercise `Zicntr` + `C` + `Zbb` +
`A` + negative confinement probes at boot, verify bidirectional IPC v2 +
M-monitor `USB_TX_DATA` event forwarding, and verify the boot ownership guard:

```bash
ssh de10nano '
  set -euo pipefail
  # 1. Warm restart cleanly resets core/mailbox/UART/CLINT while keeping BRAM bootloader
  sudo /tmp/ingrid-hps core restart --auto-resume
  sudo /tmp/ingrid-hps core status

  # 2. Boot S-mode RV64IMAC+Zbb+Zicntr kernel into DDR3 (`BOOT_FLAG_SMODE = 1`)
  sudo /tmp/ingrid-hps boot run --mode s --payload /tmp/kernel.bin --timeout 5000
  sleep 0.2
  sudo /tmp/ingrid-hps bram read --offset 0x4040 --width 64 --count 8

  # 3. Verify bidirectional IPC v2 + M-monitor -> SSIP -> S-mode USB_TX_DATA + FNV-1a
  sudo /tmp/ingrid-hps ipc smoke --usb-tx-data "DE10-NANO-DDR3-SMODE-OK"
  sudo /tmp/ingrid-hps ipc status

  # 4. Verify malformed CMD_EVENT is rejected cleanly by M-monitor (malformed_count increments)
  sudo /tmp/ingrid-hps mbox send-event --event-id 99 --buf-offset 0 --len 4 --cookie 0xdead || true
  sudo /tmp/ingrid-hps ipc status

  # 5. Verify boot ownership guard refuses overwriting running kernel without restart
  if sudo /tmp/ingrid-hps boot run --mode m --payload /tmp/payload.bin --timeout 2000; then
    echo "ERROR: ownership guard should have refused!" >&2
    exit 1
  fi
'
```

---

## 8. Step 6 — HPS-Controlled Core Reset & DDR3 Reboot Acceptance

Verify repeatable, idempotent soft-core reset and DDR3 reboot directly from
Linux HPS without JTAG programming or board power-cycling.

### Reset-Domain & Memory-Preservation Contract

| Subsystem / Region | Warm Reset Behavior | Notes |
|---|---|---|
| RV64IMACSU core (`core_soft_rst`) | **Reset** (`PC=0`) | Clears GPRs, CSRs, PMP, and `LR`/`SC` reservation |
| `ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl` (`periph_soft_rst`) | **Reset** | Clears TX/RX FIFOs, timers, and maintenance error latches |
| `ingrid_mailbox` (`mbox_soft_rst`) | **Reset** | Clears pending doorbells, `overrun`, `ack_error`, `core_status`, `doorbell_count`, `hps_notify`, IRQ, and 3-FF IRQ sync pipe |
| BRAM control headers (`0x4000`, `0x4040`, `0x4800`, `0x5000`) | **Cleared by bootloader** | `bootloader.zig::bootMain` zeroes `HANDOFF`, `RESULT`, `m2s_events.hdr_magic`, and `IPC_BASE` (`0x5000` `"INGRIPC1"`) before asserting `CORE_READY` |
| BRAM bootloader (`0x0000..0x3FFF`) | **Preserved** | Resident image survives warm reset; `.bss` is zeroed by `_start` |
| **Hard HPS DDR3 controller, `f2h_sdram0`, `ingrid_cache_l1_v0`** | **Untouched (NOT reset)** | Linux and SSH stay continuously responsive; no F2SDRAM recovery needed after clean drain |
| **64 MiB DDR3 carveout (`0x3000_0000..0x33FF_FFFF`)** | **Preserved** | Staged reboot overwrites *only* `[base, base + len)` while `CORE_HELD=1`; `--no-stage` reboot performs **zero DDR writes** |

### Repeatable Staged & In-Place (`--no-stage`) Reboot Checks

`ingrid-hps core reboot` (`--payload FILE | --no-stage --img-len BYTES`
`[--base ADDR] [--entry-pc ADDR] [--mode m|s] [--wait-mode auto|irq|poll]`
`[--timeout-ms MS] [--hw-timeout-cycles N] [--dev-mem]`) performs the full
idempotent sequence from any clean state (held, idle, M-mode, or S-mode):
pre-validate DDR boot range -> park core via warm reset (`--hold`) -> stage &
readback-verify `[base, base + len)` (or verify readability with zero writes
under `--no-stage --img-len`) -> release core -> wait for `CORE_READY` -> issue
mailbox `CMD_BOOT` and wait for boot acknowledgement.

```bash
ssh de10nano '
  set -euo pipefail

  # 1. Plant a 64-bit DDR3 canary at +1 MiB (outside kernel/payload images)
  sudo /tmp/ingrid-hps ddr write --offset 0x00100000 --width 64 --value 0xcafebabe12345678

  # 2. Verify invalid boot range is rejected BEFORE resetting the running core
  EPOCH_BEFORE=$(sudo /tmp/ingrid-hps core status | awk "/RESTART_EPOCH/{print \$2}")
  if sudo /tmp/ingrid-hps core reboot --mode m --payload /tmp/payload.bin \
       --base 0x83fffff0 --timeout-ms 5000; then
    echo "ERROR: InvalidBootRange should have been rejected before reset!" >&2
    exit 1
  fi
  EPOCH_AFTER=$(sudo /tmp/ingrid-hps core status | awk "/RESTART_EPOCH/{print \$2}")
  [ "$EPOCH_BEFORE" = "$EPOCH_AFTER" ]

  # 3. Verify 3x staged warm reboots switching M-mode <-> S-mode with zero JTAG/power-cycle
  for iter in 1 2 3; do
    echo "=== Staged reboot cycle $iter (M -> S) ==="
    sudo /tmp/ingrid-hps core reboot --mode m --payload /tmp/payload.bin --timeout-ms 5000
    sudo /tmp/ingrid-hps bram read --offset 0x4040 --width 64 --count 2
    sudo /tmp/ingrid-hps core reboot --mode s --payload /tmp/kernel.bin --timeout-ms 5000
    sudo /tmp/ingrid-hps ipc smoke --usb-tx-data "REBOOT-CYCLE-$iter"
  done

  # 4. Verify in-place --no-stage reboot (reuses DDR3 kernel.bin with ZERO DDR writes)
  KERNEL_LEN=$(stat -c%s /tmp/kernel.bin)
  sudo /tmp/ingrid-hps core reboot --mode s --no-stage --img-len "$KERNEL_LEN" --timeout-ms 5000
  sudo /tmp/ingrid-hps ipc smoke --usb-tx-data "INPLACE-NO-STAGE-OK"

  # 5. Verify DDR3 canary at +1 MiB survived every warm reset intact
  sudo /tmp/ingrid-hps ddr read --offset 0x00100000 --width 64 --count 1

  # 6. Final GIC SPI 43 interrupt count, core restart epoch, and cache_ctrl health
  grep -iE "ingrid|uio" /proc/interrupts || true
  sudo /tmp/ingrid-hps core status
  sudo /tmp/ingrid-hps cache status
'
```

### Timeout Diagnostics, `FAULT_STAGE` Decoding & Recovery Matrix

The hardware drain watchdog (`RESTART_TIMEOUT`, default `5,000,000` `clk_0`
cycles = `100 ms` at `50 MHz`; inspect/adjust with `ingrid-hps core restart-timeout`)
bounds every warm reset and latches the exact 4-bit `FAULT_STAGE`
(`RESTART_STATUS[11:8]`) on timeout:

| `FAULT_STAGE` | Name | Active Operation When Watchdog Expired |
|---|---|---|
| `0` | `IDLE` | Sequencer idle (no drain fault) |
| `1` | `QUIESCE_CMD` | Waiting for an active low-bus or DDR Avalon-MM command to be accepted |
| `2` | `WAIT_CORE_RD` | Waiting for an in-flight core read response |
| `3`..`7` | `BARRIER_BRAM` / `MBOX` / `UART` / `CLINT` / `CACHE_CTRL` | Low-bus readback barrier on `0x0000`, `0x20000`, `0x20108`, `0x20200`, or `0x20300` |
| `8` | `DRAIN_DDR` | `ingrid_cache_l1_v0` drain and per-dirty-bank `avm_ddr` readback barriers |
| `9` | `INVAL_CACHE` | `ingrid_cache_l1_v0` cache invalidation handshake |
| `10` | `HOLD_RESET` | Holding core in reset / closing reset handshake |

| Observed `core status` State | Meaning | Operator Recovery Action |
|---|---|---|
| `ERR_TIMEOUT=1`, `STALL_ACTIVE=0`, `CORE_HELD=1` (`S_TIMEOUT_PARKED`) | Transient bus stall expired the watchdog, then drained cleanly; core is safely parked in reset and fault remains latched for inspection | Record `FAULT_STAGE`, clear with `sudo /tmp/ingrid-hps core restart-clear --timeout` (enters `S_PARKED_READY`), then retry `ingrid-hps core reboot` or `core restart` |
| `ERR_TIMEOUT=1`, `STALL_ACTIVE=1`, `CORE_HELD=0` (`S_TIMEOUT`, persistent) | **Permanent bus wedge**: a slave never completed its transaction, so hardware intentionally holds `restart_req=1` (Avalon-MM command stability) and refuses W1C `ERR_TIMEOUT` | Wait briefly to check if stall clears; if permanently wedged, reload the FPGA bitstream (`quartus_pgm` `.sof` or U-Boot `fpga load`) or cold-reboot the board |
| `ERR_OVERLAP=1` | Concurrent `RESTART_REQ` or `CORE_RELEASE` write attempted while sequencer was busy or faulted | Clear with `sudo /tmp/ingrid-hps core restart-clear --overlap` |

---

## 9. Acceptance Criteria (All Must Pass)

1. Every `ddr-proof.bin` stage (`1..11`) succeeds (`INGRIDOK`, advancing
   `COUNTER`, zero `cache_ctrl` errors, `DDR_PROOF PASS` on UART).
2. S-mode `kernel.bin` boots cleanly (`INGRIDOK` + DDR evidence at `0x4040..0x407F`),
   proving `satp=Bare`, SBI `ECALL`, delegated U-mode `ECALL`, negative M-CSR /
   PMP / MMIO-AMO traps, `Zicntr` (`rdtime == CLINT MTIME`), `C`, `Zbb`, and
   DDR3 `LR`/`SC`/`AMO`.
3. `ingrid-hps ipc smoke --usb-tx-data` passes with exact FNV-1a checksum in
   `OP_EVT_USB_TX_DONE` (`0x8003`), `overflow_count == 0`, and malformed
   `CMD_EVENT` increments `malformed_count` without wedging subsequent events.
4. Ownership guard refuses staging over a running payload without overwriting DDR,
   and `InvalidBootRange` rejects out-of-window reboot parameters *before*
   asserting reset.
5. All 3 consecutive staged `core reboot` cycles (`M <-> S`) plus in-place
   `core reboot --no-stage` succeed without JTAG or power-cycle: HPS Linux/SSH
   stays continuously responsive, the `+1 MiB` DDR3 canary (`0xcafebabe12345678`)
   reads back intact, `RESTART_EPOCH` increments monotonically, zero stale
   `INGRIPC1`/mailbox/IRQ state leaks across boots, zero `ERR_TIMEOUT` /
   `ERR_UNMAPPED` / `ERR_PROTOCOL` errors occur, and GIC SPI `43` IRQ counts
   advance in `/proc/interrupts`.
6. Record the exact board run output, timestamps, and artifact SHA-256 hashes in
   a new numbered entry under `docs/history/bringup-log/` and `docs/history/changelog.md`.
