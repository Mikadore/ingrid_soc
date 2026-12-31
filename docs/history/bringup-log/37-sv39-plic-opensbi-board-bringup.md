# 37 — DE10-Nano live verification of Sv39 MMU, SiFive PLIC, OpenSBI v1.6, and S-mode Zig kernel with live Sv39 paging

Status date: `2026-12-31` (`02:02Z–02:08Z`). Baseline commit: `c44bfc2` (`master`).

This immutable bring-up record documents the first live **Terasic DE10-Nano**
(`5CSEBA6U23I7`) + **Raspberry Pi Zero 2 W** fabric-UART hardware verification
of the integrated **Sv39 MMU**, standard **SiFive PLIC** (`0x0C00_0000`,
Contexts 0/1, 4 sources), **OpenSBI v1.6** (`platform/generic`, `fw_jump.bin`),
and **S-mode Zig kernel** (`kernel-opensbi.bin`) running with live `frame_alloc`
and hardware Sv39 virtual memory enabled (`satp = 0x8000000000080040`):

- **Zero-JTAG U-Boot FPGA load (`boot.scr`):** U-Boot loaded the compressed
  50 MHz timing-closed bitstream (`/boot/soc_system.rbf`, `2,648,860 B`, ASM
  checksum `0x03DE433E`, GHRD timestamp `0x6b35af2c`), enabled `lwhps2fpga` and
  `fpga2sdram`, preserved the 64 MiB HighMem DDR3 carveout
  (`0x3000_0000..0x33FF_FFFF`), and bound all four UIO devices (`ghrd-bram`,
  `ingrid-mbox` on GIC SPI `43` / ID `75`, `ingrid-cache` with 16 KiB L1
  `CAPS = 0x1a010010050f0001`, and `ingrid-ddr`).
- **Triple-stage OpenSBI v1.6 → live Sv39 Zig kernel boot:** Captured verbatim
  on the Pi Zero 2 W fabric UART (`115200 8N1`, `/dev/serial0`): full OpenSBI
  v1.6 banner (`ingrid_uart`, `ingrid_clint_timer @ 50000000Hz`,
  `ingrid_clint_ipi`, `ingrid_srst`, 5/8 PMP regions, `MIDELEG = 0x222`,
  `MEDELEG = 0xb109`, `Next Address = 0x80200000`, `Next Arg1 = 0x801f0000`,
  `Next Mode = S-mode`), Zig early `DBCN` (`SBI spec=2.0 impl_id=1`), dynamic
  FDT discovery (`64 MiB` RAM, 3 OpenSBI reserved regions, PLIC/UART/mbox/cache
  control/shared BRAM), `frame_alloc` (`16,384` frames, `79` reserved, `16,305`
  free), **live hardware Sv39 activation** (`sv39=on satp=0x8000000000080040
  root=0x80040000 pt_frames=4 free=16301`), PLIC Context 1 (`ctx=1 thresh=0
  enabled_irqs=[1,2]`), OpenSBI `TIME` timer (`opensbi_timer=ok wfi_wakes=1`),
  and `INFO(boot): READY`.
- **Direct S-mode PLIC `SEIP` interrupts under live Sv39:**
  - **Source 2 (UART RX):** Sending `Z` (`0x5a`) from Pi Zero immediately
    logged `[87.315s] INFO(irq): uart rx=0x5a count=1` (and `!` = `0x21` after
    final reboot logged `[2.491s] INFO(irq): uart rx=0x21 count=1`).
  - **Source 1 (Mailbox doorbell) + GIC SPI 43:** `ingrid-hps ipc smoke --echo
    "opensbi-board-ok"` passed (`PING`, exact `ECHO`, `STATS`, `HOST_CALL_DONE`,
    `ERR = 0`, `LATE_RSP = 0`), incrementing GIC-0 ID `75` (`ingrid-mbox`)
    from `2` to `7` (`+5`).
- **Repeatable warm reboot & DDR3 persistence:** Staged `ingrid-hps core reboot
  --mode opensbi` succeeded across multiple epochs (`0 -> 1`, `4 -> 5`,
  `7 -> 8`), reset CLINT `mtime` cleanly (`[0.971s]` post-reboot log), preserved
  the `0x83F0_0000` (`0x03f00000`) DDR3 canary `0xcafebabe12345678` intact across
  all 8 reboot epochs, passed post-reboot `ipc smoke`, and ended with zero
  `ingrid_cache_ctrl` errors (`OVERLAP`, `TIMEOUT`, `PROTOCOL`, `UNMAPPED` all
  clear).
- **Backward compatibility & real hardware observations:** Legacy M-mode
  (`payload.bin`) and `c44bfc2` legacy S-mode M-monitor (`kernel.bin`, both
  staged and `--no-stage` zero-DDR-write reboot) passed with `USB_TX_DATA`
  checksum verification. Testing `--mode opensbi --no-stage` confirmed that
  upstream OpenSBI `fw_jump.bin` is not in-place re-entrant without re-staging
  `fw_jump.bin` and `ingrid.dtb` (documented as an explicit follow-up below).

---

## 1. Post-Fit 50 MHz 4-Corner PVT Timing & Resource Utilization

Compiled with Quartus Prime Lite **25.1std.0 Build 1129**, device
**`5CSEBA6U23I7`**, ASM checksum **`0x03DE433E`**, GHRD System ID
`0x494e4752`, Timestamp `0x6b35af2c`.

### 4-Corner PVT Timing Closure (`DE10_NANO_SoC_GHRD.sta.summary` / `.sta.rpt` — `TNS = 0.000 ns` Everywhere)

| Corner | `core_pll.outclk0` (`divclk`, 50.0 MHz / 20.0 ns) | `FPGA_CLK1_50` (50.0 MHz / 20.0 ns) | `hps_sdram` (`afi_clk_write_clk`) | Verdict |
|---|---|---|---|---|
| **Slow 1100mV 100C** | **Fmax `50.63 MHz`**, Setup **`+0.250 ns`**, Hold `+0.338 ns`, Rec `+14.027 ns`, Rem `+1.553 ns` | **Fmax `86.15 MHz`**, Setup `+8.393 ns`, Hold `+0.274 ns`, Rec `+13.591 ns`, Rem `+0.757 ns` | Setup `+1.574 ns`, Hold `+0.164 ns`, Rec `+3.040 ns`, Rem `+0.562 ns` | **PASS** |
| **Slow 1100mV -40C** | **Fmax `50.34 MHz`**, Setup **`+0.136 ns`**, Hold `+0.260 ns`, Rec `+14.363 ns`, Rem `+1.477 ns` | **Fmax `88.20 MHz`**, Setup `+8.662 ns`, Hold `+0.243 ns`, Rec `+13.926 ns`, Rem `+0.715 ns` | Setup `+1.573 ns`, Hold `+0.216 ns`, Rec `+3.130 ns`, Rem `+0.590 ns` | **PASS** |
| **Fast 1100mV 100C** | Setup **`+9.183 ns`**, Hold **`+0.169 ns`**, Rec `+16.269 ns`, Rem `+0.857 ns` | Setup `+12.993 ns`, Hold `+0.159 ns`, Rec `+15.807 ns`, Rem `+0.342 ns` | Setup `+2.113 ns`, Hold `+0.083 ns`, Rec `+3.731 ns`, Rem `+0.497 ns` | **PASS** |
| **Fast 1100mV -40C** | Setup **`+10.883 ns`**, Hold **`+0.155 ns`**, Rec `+16.985 ns`, Rem `+0.696 ns` | Setup `+14.191 ns`, Hold `+0.062 ns`, Rec `+16.614 ns`, Rem `+0.298 ns` | Setup `+2.113 ns`, Hold `+0.076 ns`, Rec `+3.843 ns`, Rem `+0.463 ns` | **PASS** |

### Cyclone V Resource Utilization (`DE10_NANO_SoC_GHRD.fit.summary`)

| Resource | Used / Available | Utilization |
|---|---:|---:|
| **Logic utilization (ALMs)** | `14,242 / 41,910` | `34%` |
| **Total registers** | `13,737` | — |
| **Block memory bits** | `401,664 / 5,662,720` | `7%` |
| **M10K RAM blocks** | `54 / 553` | `10%` |
| **DSP blocks** | `9 / 112` | `8%` |
| **PLLs** | `1 / 6` | `17%` |

---

## 2. Environment & Deployed Artifact SHA-256 Inventory

- **DE10-Nano HPS (`de10nano`):** `Linux ingrid-de10 6.18.68 #16 SMP Fri Dec 25 08:31:46 UTC 2026 armv7l GNU/Linux`
- **Pi Zero 2 W UART logger (`pi-zero`):** `Linux pi-zero 6.18.65+rpt-rpi-v8 #1 SMP PREEMPT Debian 1:6.18.65-1+rpt1 (2026-11-27) aarch64 GNU/Linux`, `/dev/serial0 -> ttyS0` at `115200 8N1` raw
- **Rollback backup preserved on `/boot`:** `/boot/soc_system.rbf.pre-sv39.bak` (`2,594,160 B`, SHA-256 `bedda900f27b97de93a40f09714441d77e7093077e234767618cab4f9c20166c`)
- **Unchanged `/boot` files (already matched `c44bfc2`):**
  - `/boot/socfpga_cyclone5_de10nano.dtb` (`19,684 B`, `b9656573bac083a4068c5c89fa98ca30e9a75e5c1fb78ca2913f790271e874ec`)
  - `/boot/boot.scr` (`1,195 B`, `16c604c1c1711581135cd912b66541febc2c0e8eb3039fcac2152b13b315eabc`)

| Host Artifact | Board Path | Size | SHA-256 |
|---|---|---:|---|
| `build/ghrd/DE10_NANO_SoC_GHRD.rbf` | `/boot/soc_system.rbf` | `2,648,860 B` | `cfd1440e301ddc74a152759006517962a9693d43f646695b0027e915375cd87e` |
| `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` | Host-side (unused; zero JTAG needed) | `7,466,157 B` | `f1f402542c0b78c6e2806dc187acb4544468c5f598bb0dc4781307657d4f8e56` |
| `build/opensbi/fw_jump.bin` | `/root/opensbi-mvp/fw_jump.bin` | `135,656 B` | `69a7bf113d28341d0fc7ce1535bfffc6f14b8fc5c1dfcd9a30e322d4ef79e237` |
| `build/generated/ingrid.dtb` | `/root/opensbi-mvp/ingrid.dtb` | `1,745 B` | `283ab4565b38a14e7c1e751e43f54a72de14a984f3ac4e8e866ea406e71e70f3` |
| `build/kernel/kernel-opensbi.bin` | `/root/opensbi-mvp/kernel-opensbi.bin` | `34,424 B` | `f23964b1be9d39824557f3d92e5ff3c87cd68c6575f61e403cf4a0ec99d5bccf` |
| `build/hps/ingrid-hps` | `/root/opensbi-mvp/ingrid-hps` | `2,639,268 B` | `5ada2c5adb47efc769607ab5ba03601715624e16c90d9fb04b8fbf009b4f4e42` |
| `build/sw/payload/payload.bin` | `/root/opensbi-mvp/payload.bin` | `160 B` | `a96e7b573f04839b62c1c6466d0b7ead64e6fe7576e3fa65e76a98ec85fb8ed4` |
| `build/kernel/kernel.bin` (`c44bfc2`) | `/root/opensbi-mvp/kernel-c44bfc2.bin` | `23,712 B` | `c23eeed62ecc2aaab7fd8102f97985fa67f5419883d1f907ae85ebd174708ab0` |

---

## 3. Hardware Verification Pass/Fail Matrix

| # | Check | Result | Key Evidence |
|---|---|---|---|
| 1 | U-Boot zero-JTAG RBF load, bridges, HighMem carveout, 4 UIO devices | **PASS** | `fpga0: operating`, `br0: lwhps2fpga enabled`, `br1: fpga2sdram enabled`, `System RAM` split around `0x30000000..0x33ffffff`, `Timestamp 0x6b35af2c`, `CAPS = 0x1a010010050f0001` (16 KiB unified L1), `/proc/interrupts` GIC-0 `75` = `0` after boot |
| 2 | Test 1 — Cold triple-stage OpenSBI v1.6 banner (`boot run --mode opensbi`) | **PASS** | `ingrid_uart`, `ingrid_clint_timer @ 50000000Hz`, `ingrid_clint_ipi`, `ingrid_srst`, 5/8 PMP regions, `MIDELEG=0x222`, `MEDELEG=0xb109`, `Next Address=0x80200000`, `Next Arg1=0x801f0000`, `Next Mode=S-mode` |
| 3 | Test 1 — Zig early `DBCN` & dynamic FDT discovery | **PASS** | `SBI spec=2.0 impl_id=1 hart=0 dtb=0x801f0000 ext[dbcn=1 time=1 srst=1]`; FDT parsed `ram[0]=0x80000000..0x84000000`, 3 reserved regions, `plic=0xc000000`, `uart=0x20100`, `mbox=0x20000`, `cache_ctrl=0x20300`, `shared_bram=0x4000` |
| 4 | Test 1 — Live `frame_alloc` & hardware Sv39 activation (`satp`) | **PASS** | `frame_alloc total=16384 free=16305 reserved=79 alloc=0`; **`sv39=on satp=0x8000000000080040 root=0x80040000 pt_frames=4 free=16301`** |
| 5 | Test 1 — PLIC Context 1, OpenSBI `TIME` timer, `READY`, BRAM evidence | **PASS** | `stvec=0x80205b74 ctx=1 thresh=0 enabled_irqs=[1,2]`, `opensbi_timer=ok wfi_wakes=1`, `READY hart=0 pc=0x8020367e sp=0x83ffea70 satp=0x8000000000080040`, BRAM `0x4040 = INGRIDOK` |
| 6 | Test 2A — Direct S-mode PLIC `SEIP` UART RX (Source 2) | **PASS** | Sending `Z` (`0x5a`) → `[87.315s] INFO(irq): uart rx=0x5a count=1`; post-reboot `!` (`0x21`) → `[2.491s] INFO(irq): uart rx=0x21 count=1` |
| 7 | Test 2B — Direct S-mode PLIC `SEIP` Mailbox IPC v2 (Source 1) & GIC SPI 43 | **PASS** | `ipc smoke --echo "opensbi-board-ok"` PASS (`PING`, exact `ECHO`, `STATS`, `HOST_CALL_DONE`, `ERR=0`, `LATE_RSP=0`); GIC-0 `75` (`ingrid-mbox`) incremented `2 -> 7` (`+5`) |
| 8 | Test 3A — Staged warm reboot (`core reboot --mode opensbi`) & DDR3 canary | **PASS** | `epoch 0 -> 1` (and `4 -> 5`, `7 -> 8`), CLINT `mtime` reset cleanly (`[0.971s]`), DDR3 canary `0xcafebabe12345678` at `0x83F0_0000` persisted across all 8 epochs, post-reboot `ipc smoke --echo "opensbi-board-reboot-ok"` PASS, `cache status` zero errors |
| 9 | Test 3B — OpenSBI `--no-stage` warm reboot probe | **EXPECTED LIMITATION** | Hardware reset/handoff completed (`epoch 1 -> 2`), but upstream OpenSBI `fw_jump.bin` is not in-place re-entrant across warm reboots without re-staging `fw_jump.bin` + `ingrid.dtb` (0 UART bytes, `DDR_DIRTY: no`); see §5 |
| 10 | Test 4 — Legacy compatibility (`--mode m`, `--mode s` staged & `--no-stage`) | **PASS** | Legacy M-mode `payload.bin` (`epoch 2 -> 3`, `INGRIDOK`) PASS; `c44bfc2` legacy S-mode `kernel.bin` (`epoch 5 -> 6` staged + `6 -> 7` `--no-stage` zero DDR writes, `USB_TX_DATA` FNV-1a PASS); final return to OpenSBI Sv39 (`epoch 7 -> 8`) PASS (`GIC-0 75` final count `42`) |

---

## 4. Verbatim Captured Logs

### 4.1 Post-Reboot Pre-Flight (`de10nano`)

```text
Linux ingrid-de10 6.18.68 #16 SMP Fri Dec 25 08:31:46 UTC 2026 armv7l GNU/Linux
operating
br0: lwhps2fpga enabled
br1: fpga2sdram enabled
00000000-2fffffff : System RAM
34000000-3fffffff : System RAM
uio0: name=ghrd-bram addr=0xff220000 size=0x00008000
uio1: name=ingrid-mbox addr=0xff208000 size=0x00001000
uio2: name=ingrid-cache addr=0xff209000 size=0x00001000
uio3: name=ingrid-ddr addr=0x30000000 size=0x04000000
 31:          0          0 GIC-0  75 Level     ingrid-mbox
System ID: 0x494e4752 (expected 0x494e4752)
Timestamp: 0x6b35af2c
ID: 0x494e475243414348 (ok)
CAPS: 0x1a010010050f0001 (version 1, expected 1: ok)
  HAS_CACHE_STORAGE: yes
  UNIFIED_I_D:       yes
  HAS_DRAIN:         yes
  HAS_INVAL_ALL:     yes
  HAS_WRITEBACK:     no
  LINE_BYTES:        32 (log2=5)
  SIZE_KIB:          16 KiB; WAYS: 1
  DDR_WINDOW:        64 MiB (log2=26)
```

### 4.2 Cold OpenSBI v1.6 → Live Sv39 Zig Kernel & UART RX IRQ (Pi Zero `/dev/serial0`)

```text
OpenSBI v1.6
   ____                    _____ ____ _____
  / __ \                  / ____|  _ \_   _|
 | |  | |_ __   ___ _ __ | (___ | |_) || |
 | |  | | '_ \ / _ \ '_ \ \___ \|  _ < | |
 | |__| | |_) |  __/ | | |____) | |_) || |_
  \____/| .__/ \___|_| |_|_____/|____/_____|
        | |
        |_|

Platform Name               : Ingrid RV64IMACSU SoC (DE10-Nano)
Platform Features           : medeleg
Platform HART Count         : 1
Platform IPI Device         : ingrid_clint_ipi
Platform Timer Device       : ingrid_clint_timer @ 50000000Hz
Platform Console Device     : ingrid_uart
Platform HSM Device         : ---
Platform PMU Device         : ---
Platform Reboot Device      : ingrid_srst
Platform Shutdown Device    : ingrid_srst
Platform Suspend Device     : ---
Platform CPPC Device        : ---
Firmware Base               : 0x80000000
Firmware Size               : 193 KB
Firmware RW Offset          : 0x20000
Firmware RW Size            : 65 KB
Firmware Heap Offset        : 0x27000
Firmware Heap Size          : 37 KB (total), 2 KB (reserved), 11 KB (used), 23 KB (free)
Firmware Scratch Size       : 4096 B (total), 416 B (used), 3680 B (free)
Runtime SBI Version         : 2.0
Standard SBI Extensions     : time,rfnc,ipi,base,hsm,srst,pmu,dbcn,legacy
Experimental SBI Extensions : fwft,sse

Domain0 Name                : root
Domain0 Boot HART           : 0
Domain0 HARTs               : 0*
Domain0 Region00            : 0x0000000000020200-0x00000000000202ff M: (I,R,W) S/U: ()
Domain0 Region01            : 0x0000000080000000-0x000000008001ffff M: (R,X) S/U: ()
Domain0 Region02            : 0x0000000080020000-0x000000008003ffff M: (R,W) S/U: ()
Domain0 Region03            : 0x000000000c000000-0x000000000c3fffff M: (I,R,W) S/U: (R,W)
Domain0 Region04            : 0x0000000000000000-0xffffffffffffffff M: () S/U: (R,W,X)
Domain0 Next Address        : 0x0000000080200000
Domain0 Next Arg1           : 0x00000000801f0000
Domain0 Next Mode           : S-mode
Domain0 SysReset            : yes
Domain0 SysSuspend          : yes

Boot HART ID                : 0
Boot HART Domain            : root
Boot HART Priv Version      : v1.12
Boot HART Base ISA          : rv64imac
Boot HART ISA Extensions    : zicntr,zihpm,zicbom
Boot HART PMP Count         : 8
Boot HART PMP Granularity   : 2 bits
Boot HART PMP Address Bits  : 30
Boot HART MHPM Info         : 0 (0x00000000)
Boot HART Debug Triggers    : 0 triggers
Boot HART MIDELEG           : 0x0000000000000222
Boot HART MEDELEG           : 0x000000000000b109
INGRID KERNEL OPENSBI S-MODE
SBI spec=2.0 impl_id=1 hart=0 dtb=0x801f0000 ext[dbcn=1 time=1 srst=1]
[67.744s] INFO(fdt): ram[0]=0x80000000..0x84000000 (64 MiB)
[67.749s] INFO(fdt): reserved[0]=0x801f0000..0x801f0af1
[67.754s] INFO(fdt): reserved[1]=0x80020000..0x80040000
[67.759s] INFO(fdt): reserved[2]=0x80000000..0x80020000
[67.764s] INFO(fdt): timebase=50000000Hz plic=0xc000000(ndev=4) uart=0x20100(irq=2) mbox=0x20000(irq=1)
[67.773s] INFO(fdt): cache_ctrl=0x20300..0x20400 shared_bram=0x4000..0x8000
[67.780s] INFO(mem): img=0x80200000..0x8020a3e0 heap=0x8020a3e0..0x83ffdfc0 stack=0x83ffe000..0x84000000 ipc=0x5000..0x8000 guard=ok
[67.795s] INFO(vm): frame_alloc total=16384 free=16305 reserved=79 alloc=0
[67.814s] INFO(vm): sv39=on satp=0x8000000000080040 root=0x80040000 pt_frames=4 free=16301
[67.822s] INFO(ipc): magic=INGRIPC1 ver=2 slots=8 slot_bytes=256 base=0x7080
[67.829s] INFO(plic): stvec=0x80205b74 ctx=1 thresh=0 enabled_irqs=[1,2]
[67.837s] INFO(timer): opensbi_timer=ok wfi_wakes=1
[67.841s] INFO(boot): READY hart=0 pc=0x8020367e sp=0x83ffea70 satp=0x8000000000080040
[87.315s] INFO(irq): uart rx=0x5a count=1
```

### 4.3 Mailbox IPC v2 (`de10nano` Test 2B)

```text
IPC smoke OK:
  PING uptime_ticks: 4910327870
  ECHO (match): "opensbi-board-ok"
  STATS: heartbeat 30356, heap_used 0, heap_remaining 64961504, wfi_wakes 30354
  HOST_CALL_DONE: corr_id 1, outcome 0, data "cli-smoke-host-call"
IPC: magic 0x494e475249504331, version 2 (v2 (INGRIPC1 ok)), slots 8 x 256 B
  KERNEL_RX / TX / ERR: 5 / 22 / 0
  DROPPED_EVT / LATE_RSP: 30357 / 0
 31:          7          0 GIC-0  75 Level     ingrid-mbox
```

### 4.4 Post-Warm-Reboot OpenSBI → Sv39 Kernel Boot & DDR3 Canary (Test 3A)

```text
Core reboot completed (epoch 0 -> 1, mode: OpenSBI, DDR: staged 135656 bytes at 0x80000000 (non-overlapping DDR preserved))
Bootloader ready: CORE_READY yes (strategy: irq)
Boot handoff: entry 0x80000000, seq 1, result accepted (reason none, strategy: irq)
0x03f00000: 0xcafebabe12345678
IPC smoke OK:
  PING uptime_ticks: 105522931
  ECHO (match): "opensbi-board-reboot-ok"
  STATS: heartbeat 1037, heap_used 0, heap_remaining 64961504, wfi_wakes 1036
  HOST_CALL_DONE: corr_id 1, outcome 0, data "cli-smoke-host-call"
STATUS: 0x000000010000840c
  ERRORS:          OVERLAP clear, TIMEOUT clear, PROTOCOL clear, UNMAPPED clear
```

Post-reboot UART kernel excerpt (note clean CLINT reset from `67.744s` → `0.971s`):

```text
INGRID KERNEL OPENSBI S-MODE
SBI spec=2.0 impl_id=1 hart=0 dtb=0x801f0000 ext[dbcn=1 time=1 srst=1]
[0.971s] INFO(fdt): ram[0]=0x80000000..0x84000000 (64 MiB)
[0.976s] INFO(fdt): reserved[0]=0x801f0000..0x801f0af1
[0.981s] INFO(fdt): reserved[1]=0x80020000..0x80040000
[0.986s] INFO(fdt): reserved[2]=0x80000000..0x80020000
[0.991s] INFO(fdt): timebase=50000000Hz plic=0xc000000(ndev=4) uart=0x20100(irq=2) mbox=0x20000(irq=1)
[1.000s] INFO(fdt): cache_ctrl=0x20300..0x20400 shared_bram=0x4000..0x8000
[1.006s] INFO(mem): img=0x80200000..0x8020a3e0 heap=0x8020a3e0..0x83ffdfc0 stack=0x83ffe000..0x84000000 ipc=0x5000..0x8000 guard=ok
[1.021s] INFO(vm): frame_alloc total=16384 free=16305 reserved=79 alloc=0
[1.040s] INFO(vm): sv39=on satp=0x8000000000080040 root=0x80040000 pt_frames=4 free=16301
[1.049s] INFO(ipc): magic=INGRIPC1 ver=2 slots=8 slot_bytes=256 base=0x7080
[1.055s] INFO(plic): stvec=0x80205b74 ctx=1 thresh=0 enabled_irqs=[1,2]
[1.063s] INFO(timer): opensbi_timer=ok wfi_wakes=1
[1.067s] INFO(boot): READY hart=0 pc=0x8020367e sp=0x83ffea70 satp=0x8000000000080040
```

---

## 5. Observed Anomalies & Follow-Ups

1. **`ingrid-hps core reboot --mode opensbi --no-stage` is not supported by
   upstream OpenSBI `fw_jump.bin`:** OpenSBI mutates `.data` boot-lottery/status
   globals (`_relocate_lottery`, `_boot_status`) and patches the DTB at
   `0x801f_0000` in place on the first boot, so jumping back into `0x8000_0000`
   without re-staging produces no UART output and `DDR_DIRTY: no`. Follow-up:
   make `ingrid-hps core reboot` reject `--no-stage` combined with
   `--mode opensbi` (it remains fully supported for legacy `--mode s` /
   `--mode m`, verified in Test 4C).
2. **Double CR (`\r\r\n`) on early `DBCN` lines:** The two early Zig `DBCN`
   banner lines emitted `\r\r\n` on the wire (whereas OpenSBI banner lines and
   post-FDT direct-UART `INFO(...)` lines emitted `\r\n`).
3. **Stale pre-`6f39048` legacy `kernel.bin` negative confirmation:** An older
   pre-`6f39048` `build/kernel/kernel.bin` (`41552ab6…`, whose boot self-test
   wrote `satp = 8 << 60` expecting Bare-only WARL rejection) immediately
   faulted on this bitstream because hardware Sv39 actually activated; rebuilding
   `build/kernel/kernel.bin` from `c44bfc2` (`c23eeed6…`, which tests unsupported
   mode `9` = Sv48) passed both staged and `--no-stage` legacy `--mode s`
   reboots cleanly.
