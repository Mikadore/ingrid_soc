# 38 — DE10-Nano Live Bring-Up of Buildroot RV64IMAC Linux 6.12.91 LTS to Interactive BusyBox Shell

Status date: `2026-12-31` (`03:32Z–03:41Z`). Feature branch:
`codex/buildroot-linux-rv64-bringup` (branched from `master` `d06b2f5`; live
FPGA silicon running the unmodified `c44bfc2` timing-closed bitstream).

This immutable bring-up record documents the **first live Linux boot on Ingrid's
custom Spade RV64IMACSU soft core** on **Terasic DE10-Nano (`5CSEBA6U23I7`) +
Raspberry Pi Zero 2 W** hardware — with **zero RTL changes and zero Quartus
recompile** against the existing 50 MHz `c44bfc2` bitstream:

- **Zero Quartus recompile (`c44bfc2` silicon unchanged):** Targeted the already
  loaded `/boot/soc_system.rbf` (`2,648,860 B`, SHA-256 `cfd1440e…`, ASM
  checksum `0x03DE433E`, GHRD timestamp `0x6b35af2c`, `50.000 MHz` `core_pll`).
- **Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS (`platform/linux-rv64/`):**
  Built via `uv run ingrid build linux-rv64` using strict soft-float
  `RV64IMAC` / `lp64` (GCC `14.3.0`, static `musl`, BusyBox, embedded gzip
  initramfs, `CONFIG_FPU=n`, `CONFIG_VECTOR=n`, `CONFIG_SMP=n`,
  `CONFIG_HZ_100=y`, `CONFIG_STRICT_KERNEL_RWX=n`, `earlycon=sbi` +
  `CONFIG_HVC_RISCV_SBI=y`).
- **Compact image & clean static ABI/ISA audit:**
  - `build/linux-rv64/Image`: **`2,712,552 B` (`2.59 MiB`)**, leaving `59.21 MiB`
    above runtime footprint inside the 64 MiB DDR3 carveout.
  - `build/linux-rv64/vmlinux`: `495,853` executable instructions (`e_flags=0x1`,
    soft-float `lp64` + RVC) — **`0` FP/V, `0` `Zicboz`, `0` `Zicond`**.
  - `build/linux-rv64/busybox`: `216,544` executable instructions (`829,928 B`,
    static musl, `e_flags=0x1`) — **`0` FP/V, `0` `Zicboz`, `0` `Zicond`**.
  - `build/linux-rv64/ingrid-linux.dtb`: `2,001 B`, omitting `zicboz`/`zicond`
    for `c44bfc2` compatibility and setting `/chosen/bootargs = "earlycon=sbi
    console=hvc0 loglevel=7 rdinit=/init"`.
- **Verilator `hps-sim` handoff pre-check PASS:** Booted `fw_jump.bin` +
  `ingrid-linux.dtb` + `Image` in `ingrid_fabric_sim`, confirming OpenSBI v1.6
  banner, jump to `0x8020_0000`, `Linux version 6.12.91-ingrid`, SBI v2.0
  `TIME`/`IPI`/`RFENCE`/`SRST`/`DBCN` detection, `earlycon: sbi0`, OpenSBI
  `/reserved-memory` parsing, and entry into `Zone ranges:` at `1,491.72 ms`
  simulated time with **`0` DDR protocol violations**.
- **Live DE10-Nano + Pi Zero 2 W hardware boot to interactive `/bin/sh`:**
  - `ingrid-hps core reboot --mode opensbi` staged all 3 segments (`fw_jump.bin`,
    `ingrid-linux.dtb`, `Image`) and handed off in **`0.64 s`** (`epoch 19 -> 20`).
  - Linux `6.12.91-ingrid` booted cleanly under live Sv39 (`ASID allocator
    disabled (0 bits)`, `Memory: 60500K/65536K available`), switched console
    from `earlycon [sbi0]` to `[hvc0]` at `7.596 s`, and executed `/init` in
    U-mode at **`20.095 s`**.
  - Interactive BusyBox `/bin/sh` on `/dev/hvc0` (`ingrid-rv64:~#`) executed
    and returned verbatim outputs for `uname -a`, `cat /proc/cpuinfo`,
    `free -m` (`61 MiB total`, `3 MiB used`, `57 MiB free`),
    `cat /proc/interrupts` (`2,587` `riscv-timer` IRQs), `cat /proc/cmdline`,
    and `ls /` with zero kernel faults and zero `ingrid_cache_ctrl` errors
    (`OVERLAP`, `TIMEOUT`, `PROTOCOL`, `UNMAPPED` all clear).

---

## 1. Deployed Artifact SHA-256 Inventory

- **DE10-Nano HPS (`de10nano`):** `Linux ingrid-de10 6.18.68 #16 SMP Fri Dec 25 08:31:46 UTC 2026 armv7l GNU/Linux`
- **Pi Zero 2 W UART logger (`pi-zero`):** `Linux pi-zero 6.18.65+rpt-rpi-v8 #1 SMP PREEMPT Debian 1:6.18.65-1+rpt1 (2026-11-27) aarch64 GNU/Linux`, `/dev/serial0 -> ttyS0` at `115200 8N1` raw
- **FPGA bitstream:** unchanged `c44bfc2` `/boot/soc_system.rbf` (zero `/boot` writes during this bring-up)

| Host Artifact | Board Path | Size | SHA-256 |
|---|---|---:|---|
| *(existing `c44bfc2` bitstream)* | `/boot/soc_system.rbf` | `2,648,860 B` | `cfd1440e301ddc74a152759006517962a9693d43f646695b0027e915375cd87e` |
| `build/opensbi/fw_jump.bin` | `/root/opensbi-mvp/fw_jump.bin` | `135,656 B` | `69a7bf113d28341d0fc7ce1535bfffc6f14b8fc5c1dfcd9a30e322d4ef79e237` |
| `build/hps/ingrid-hps` | `/root/opensbi-mvp/ingrid-hps` | `2,639,424 B` | `9cafd724ac921a6b208530aa750c7bbaa8b762f08ffea7125a1fba95443991f0` |
| `build/linux-rv64/ingrid-linux.dtb` | `/root/linux-rv64/ingrid-linux.dtb` | `2,001 B` | `2bdff5894d3bb86c9393d1e4a89cac7d62942672a149dc4289d1b56194875c50` |
| `build/linux-rv64/Image` | `/root/linux-rv64/Image` | `2,712,552 B` | `05df11a131c41560fd611ad2cfaea2e9aac5b040310936c50331cb1893d3b3b6` |
| `build/linux-rv64/vmlinux` | Host-side audit artifact | `3,355,704 B` | `6fdb3d9764f7efbe813e6ff40152b2bc9ae635968934a015b2f847bb4f1125a3` |
| `build/linux-rv64/busybox` | Host-side audit artifact | `829,928 B` | `7c9955cdb32c9636b43caaf0bd5335c930027754cd31475f5832f009f13e05c4` |

---

## 2. Verification Matrix (Static Audit, Verilator Sim & Live Silicon)

| # | Verification Level | Result | Key Evidence |
|---|---|---|---|
| 1 | Static binary / ABI / ISA / DTB audit (`build/linux-rv64/linux-rv64.audit.txt`) | **PASS** | `Image` `2.59 MiB` (`RISCV` / `RSC\x05`), `ingrid-linux.dtb` `2,001 B` (no `zicboz`/`zicond`), `vmlinux` (`495,853` insns) & `busybox` (`216,544` insns) soft-float `e_flags=0x1`, `0` FP/V, `0` `Zicboz`, `0` `Zicond` |
| 2 | Verilator `hps-sim` handoff (`ingrid_fabric_sim`) | **PASS** | OpenSBI v1.6 banner → jump to `0x8020_0000` → `Linux version 6.12.91-ingrid` → SBI v2.0 `TIME`/`IPI`/`RFENCE`/`SRST`/`DBCN` → `earlycon: sbi0` → `/reserved-memory` → `Zone ranges:` (`1,491.72 ms` sim time, `0` DDR violations) |
| 3 | Live DE10-Nano HPS staging & warm reboot (`ingrid-hps core reboot --mode opensbi`) | **PASS** | `epoch 19 -> 20`, staged `fw_jump.bin` + `ingrid-linux.dtb` + `2.59 MiB` `Image` with byte-for-byte readback verification in `0.64 s`, `Boot handoff: accepted` |
| 4 | Live DE10-Nano Linux 6.12.91 LTS boot (`earlycon=sbi` → `hvc0` → `/init`) | **PASS** | `Memory: 60500K/65536K available`, `ASID allocator disabled (0 bits)`, `riscv-plic` 4 sources / 2 contexts, `console [hvc0] enabled` at `7.596 s`, `Run /init as init process` at `20.095 s` |
| 5 | Live DE10-Nano interactive BusyBox `/bin/sh` session (`/dev/serial0`) | **PASS** | Executed `uname -a`, `cat /proc/cpuinfo`, `free -m`, `cat /proc/interrupts`, `cat /proc/cmdline`, `ls /` verbatim over `hvc0` |
| 6 | Live DE10-Nano post-boot cache & bring-up status | **PASS** | `ingrid-hps cache status`: `OVERLAP clear, TIMEOUT clear, PROTOCOL clear, UNMAPPED clear`; `ingrid-hps core status`: `HALTED no, CORE_RELEASED yes, RESTART_EPOCH 20` |

---

## 3. Verbatim Logs

### 3.1 Static Audit (`build/linux-rv64/linux-rv64.audit.txt`)

```text
Linux RV64IMAC (c44bfc2) audit: PASS
image: .../build/linux-rv64/Image (2712552 bytes / 2.59 MiB)
image_header: magic2=b'RSC\x05' text_offset=0x200000 runtime_size=2920488 bytes (2.79 MiB)
ddr_window: 0x80200000..0x84000000 (avail=62 MiB, free_after_image=59.21 MiB)
dtb: .../build/linux-rv64/ingrid-linux.dtb (2001 bytes)
vmlinux: .../build/linux-rv64/vmlinux (e_flags=0x1, exec=1366874 B, insns=308269+187584, fp_vec=0, zicboz=0, zicond=0, zicbom=0)
busybox: .../build/linux-rv64/busybox (e_flags=0x1, exec=621202 B, insns=122487+94057, fp_vec=0, zicboz=0, zicond=0, zicbom=0)
```

### 3.2 Verilator `hps-sim` Handoff Excerpt (`ingrid_fabric_sim`)

```text
[    0.000000] Linux version 6.12.91-ingrid (mikadore@desktop) (riscv64-buildroot-linux-musl-gcc.br_real (Buildroot 2026.02.3) 14.3.0, GNU ld (GNU Binutils) 2.44) #4 Thu Dec 31 04:29:00 CET 2026
[    0.000000] Machine model: Ingrid RV64IMACSU SoC (DE10-Nano, Linux 6.12)
[    0.000000] SBI specification v2.0 detected
[    0.000000] SBI implementation ID=0x1 Version=0x10006
[    0.000000] SBI TIME extension detected
[    0.000000] SBI IPI extension detected
[    0.000000] SBI RFENCE extension detected
[    0.000000] SBI SRST extension detected
[    0.000000] SBI DBCN extension detected
[    0.000000] earlycon: sbi0 at I/O port 0x0 (options '')
[    0.000000] printk: legacy bootconsole [sbi0] enabled
[    0.000000] OF: reserved mem: 0x0000000080020000..0x000000008003ffff (128 KiB) nomap non-reusable mmode_resv1@80020000
[    0.000000] OF: reserved mem: 0x0000000080000000..0x000000008001ffff (128 KiB) nomap non-reusable mmode_resv0@80000000
[    0.000000] Zone ranges:

=== Verilator Handoff Summary ===
sim_time=1491.72 ms, wall=137.4s, uart_bytes=3590, ddr_violations=0
saw_opensbi=True, saw_linux=True, saw_earlycon=True, saw_memory=True
```

### 3.3 Live DE10-Nano + Pi Zero 2 W Boot & Interactive BusyBox Shell (`/dev/serial0`)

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

Platform Name               : Ingrid RV64IMACSU SoC (DE10-Nano, Linux 6.12)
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
[    0.000000] Linux version 6.12.91-ingrid (mikadore@desktop) (riscv64-buildroot-linux-musl-gcc.br_real (Buildroot 2026.02.3) 14.3.0, GNU ld (GNU Binutils) 2.44) #6 Thu Dec 31 04:40:29 CET 2026
[    0.000000] Machine model: Ingrid RV64IMACSU SoC (DE10-Nano, Linux 6.12)
[    0.000000] SBI specification v2.0 detected
[    0.000000] SBI implementation ID=0x1 Version=0x10006
[    0.000000] SBI TIME extension detected
[    0.000000] SBI IPI extension detected
[    0.000000] SBI RFENCE extension detected
[    0.000000] SBI SRST extension detected
[    0.000000] SBI DBCN extension detected
[    0.000000] earlycon: sbi0 at I/O port 0x0 (options '')
[    0.000000] printk: legacy bootconsole [sbi0] enabled
[    0.000000] OF: reserved mem: 0x0000000080020000..0x000000008003ffff (128 KiB) nomap non-reusable mmode_resv1@80020000
[    0.000000] OF: reserved mem: 0x0000000080000000..0x000000008001ffff (128 KiB) nomap non-reusable mmode_resv0@80000000
[    0.000000] Zone ranges:
[    0.000000]   DMA32    [mem 0x0000000080000000-0x0000000083ffffff]
[    0.000000]   Normal   empty
[    0.000000] Movable zone start for each node
[    0.000000] Early memory node ranges
[    0.000000]   node   0: [mem 0x0000000080000000-0x000000008003ffff]
[    0.000000]   node   0: [mem 0x0000000080040000-0x0000000083ffffff]
[    0.000000] Initmem setup node 0 [mem 0x0000000080000000-0x0000000083ffffff]
[    0.000000] riscv: base ISA extensions acim
[    0.000000] riscv: ELF capabilities acim
[    0.000000] Kernel command line: earlycon=sbi console=hvc0 loglevel=7 rdinit=/init
[    0.000000] Dentry cache hash table entries: 8192 (order: 4, 65536 bytes, linear)
[    0.000000] Inode-cache hash table entries: 4096 (order: 3, 32768 bytes, linear)
[    0.000000] Built 1 zonelists, mobility grouping on.  Total pages: 16384
[    0.000000] mem auto-init: stack:all(zero), heap alloc:off, heap free:off
[    0.000000] SLUB: HWalign=64, Order=0-3, MinObjects=0, CPUs=1, Nodes=1
[    0.000000] NR_IRQS: 64, nr_irqs: 64, preallocated irqs: 0
[    0.000000] riscv-intc: 64 local interrupts mapped
[    0.000000] clocksource: riscv_clocksource: mask: 0xffffffffffffffff max_cycles: 0xb8812736b, max_idle_ns: 440795202655 ns
[    0.000119] sched_clock: 64 bits at 50MHz, resolution 20ns, wraps every 4398046511100ns
[    0.021646] Calibrating delay loop (skipped), value calculated using timer frequency.. 100.00 BogoMIPS (lpj=500000)
[    0.037572] pid_max: default: 32768 minimum: 301
[    0.054977] Mount-cache hash table entries: 512 (order: 0, 4096 bytes, linear)
[    0.066478] Mountpoint-cache hash table entries: 512 (order: 0, 4096 bytes, linear)
[    0.268522] ASID allocator disabled (0 bits)
[    0.303963] Memory: 60500K/65536K available (1234K kernel code, 257K rwdata, 459K rodata, 693K init, 200K bss, 4168K reserved, 0K cma-reserved)
[    0.360148] devtmpfs: initialized
[    0.574571] clocksource: jiffies: mask: 0xffffffff max_cycles: 0xffffffff, max_idle_ns: 19112604462750000 ns
[    0.589278] futex hash table entries: 256 (order: 1, 6144 bytes, linear)
[    1.032039] clocksource: Switched to clocksource riscv_clocksource
[    1.685406] workingset: timestamp_bits=62 max_order=14 bucket_order=0
[    4.290971] riscv-plic: interrupt-controller@c000000: mapped 4 interrupts with 1 handlers for 2 contexts.
[    7.596327] printk: legacy console [hvc0] enabled
[    7.610098] printk: legacy bootconsole [sbi0] disabled
[   10.049919] clk: Disabling unused clocks
[   20.075705] Freeing unused kernel image (initmem) memory: 692K
[   20.085360] Kernel memory protection not selected by kernel config.
[   20.095739] Run /init as init process

=== Ingrid RV64IMAC Linux (Buildroot + Linux 6.12 LTS) ===
Console: /dev/hvc0 (OpenSBI v1.6 DBCN/legacy over fabric UART)

ingrid-rv64:~# uname -a
Linux ingrid-rv64 6.12.91-ingrid #6 Thu Dec 31 04:40:29 CET 2026 riscv64 GNU/Linux
ingrid-rv64:~# cat /proc/cpuinfo
processor	: 0
hart		: 0
isa		: rv64imac_zicbom_zicntr_zicsr_zifencei_zihintntl_zihintpause_zihpm_zimop_zca_zcb_zcmop_zba_zbb_zbs
mmu		: sv39
mvendorid	: 0x0
marchid		: 0x0
mimpid		: 0x10000
hart isa	: rv64imac_zicbom_zicntr_zicsr_zifencei_zihintntl_zihintpause_zihpm_zimop_zca_zcb_zcmop_zba_zbb_zbs

ingrid-rv64:~# free -m
              total        used        free      shared  buff/cache   available
Mem:             61           3          57           1           1          55
Swap:             0           0           0
ingrid-rv64:~# cat /proc/interrupts
           CPU0
  5:       2587  RISC-V INTC   5 Edge      riscv-timer
ingrid-rv64:~# cat /proc/cmdline
earlycon=sbi console=hvc0 loglevel=7 rdinit=/init
ingrid-rv64:~# ls /
bin      init     linuxrc  opt      run      tmp
dev      lib      media    proc     sbin     usr
etc      lib64    mnt      root     sys      var
ingrid-rv64:~#
```

### 3.4 Post-Boot DE10-Nano HPS Cache & Core Status

```text
STATUS: 0x0000000100000004
  BUSY:            no
  DRAIN_DONE:      no
  INVAL_DONE:      yes
  DDR_DIRTY:       no
  DIRTY_BANK_MASK: 0x00
  MAINT_EPOCH:     1
  ERRORS:          OVERLAP clear, TIMEOUT clear, PROTOCOL clear, UNMAPPED clear
CONTROL 0x00000001: CORE_RELEASE yes
STATUS  0x00000016: HALTED no, CORE_RELEASED yes, RESTART_CAPABLE yes
RESTART_STATUS 0x00000002: BUSY no, DONE yes, CORE_HELD no, STALL_ACTIVE no, ERR_TIMEOUT no, ERR_OVERLAP no
  FSM_STATE:   idle (0)
  LIVE_STAGE:  idle (0)
  FAULT_STAGE: idle (0)
  RESTART_EPOCH:   20
  RESTART_TIMEOUT: 5000000 cycles
```

---

## 4. Engineering Notes & Follow-Ups

1. **Section alignment savings (`CONFIG_STRICT_KERNEL_RWX=n`):** Initial build
   with `CONFIG_STRICT_KERNEL_RWX=y` produced a `10.24 MiB` `Image` because of
   2 MiB Sv39 megapage padding between `.text`/`.init`/`.rodata`/`.data`.
   Disabling `CONFIG_STRICT_KERNEL_RWX` reduced `Image` to `2.59 MiB` (3.8×
   smaller, `0.64 s` HPS DDR3 stage + verify, `57 MiB` free RAM).
2. **BusyBox `/init` controlling TTY without `cttyhack`:** Buildroot's default
   BusyBox config omits `cttyhack`; using `setsid -c /bin/sh -l </dev/hvc0 >/dev/hvc0 2>&1`
   inside a respawning PID 1 loop cleanly attaches `/dev/hvc0` as the
   controlling terminal without exiting PID 1.
3. **Future Linux driver work (out of scope for this bring-up):** Native
   interrupt-driven Linux serial driver for `ingrid,uart-v1` (replacing polled
   `hvc0` `khvcd` via PLIC Source 2) and a Linux `ingrid,mailbox-v1` / BRAM IPC
   v2 driver (PLIC Source 1) remain clean follow-on milestones.
