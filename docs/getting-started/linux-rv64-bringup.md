# Buildroot RV64IMAC Linux 6.12 LTS Bring-Up (`linux-rv64`)

This guide documents Ingrid's **soft-float RV64IMAC Linux 6.12 LTS + embedded
BusyBox & CPython 3 initramfs** build flow (`platform/linux-rv64/`) and
supervised live DE10-Nano hardware boot over OpenSBI v1.6.

> [!NOTE]
> **Historical 50 MHz live DE10-Nano silicon run (`c44bfc2`, 2026-12-31) vs.
> current `master` (`80 MHz` + `Svpbmt` + `Sstc`):**
> - The baseline Buildroot `2026.02.3` LTS + Linux `6.12.91` LTS `Image`
>   (`2,712,552 B` / `2.59 MiB`) was verified on live DE10-Nano silicon on the
>   50 MHz `c44bfc2` FPGA bitstream (`/boot/soc_system.rbf`, SHA-256
>   `cfd1440e…`, ASM `0x03DE433E`) through OpenSBI v1.6 (`earlycon=sbi` +
>   `console=hvc0`) to an interactive U-mode BusyBox `/bin/sh` prompt in
>   `20.1 s` with `57 MiB` free RAM and zero `ingrid_cache_ctrl` errors
>   ([Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md)).
> - Current `master` enables `CONFIG_RISCV_ISA_ZBA=y`, `CONFIG_RISCV_ISA_ZBB=y`,
>   `CONFIG_RISCV_ISA_ZICBOM=y` (`CONFIG_RISCV_DMA_NONCOHERENT=y`),
>   `CONFIG_RISCV_ISA_ZICBOZ=y`, `CONFIG_RISCV_ISA_SVPBMT=y`, and the built-in
>   interrupt-driven `ingrid_uart` serial driver (`/dev/ttyING0`, PLIC Source 2,
>   `CONFIG_SERIAL_INGRID_UART=y` + `CONFIG_SERIAL_INGRID_UART_CONSOLE=y`, while
>   keeping `CONFIG_HVC_RISCV_SBI=y` selectable via `--console hvc0`), and
>   renders `ingrid-linux.dtb` from `PlatformMapConfig` at `80 MHz` with
>   `zba`, `zbb`, `zbs`, `zicbom`, `zicboz`, `zicond`, `sstc`, `svpbmt`, and
>   `svvptc` (`Svvptc`, `Zicond`, `Sstc`, and `Zbs` have no separate Linux 6.12
>   Kconfig toggle and are auto-detected from DT `riscv,isa-extensions`). Booting artifacts built by
>   Section 3 requires a **rebuilt 80 MHz `Svpbmt` + `Sstc` FPGA bitstream**
>   (closed at `82.39 / 83.09 MHz` 4-corner Quartus STA, `TNS = 0.000 ns`) —
>   **not** the legacy `c44bfc2` bitstream. Live DE10-Nano silicon re-bring-up
>   of the updated 80 MHz Linux build remains an explicit operator step.

---

## 1. Architecture & Boot Chain

Linux runs on `ingrid_spade_core` using the exact same 3-segment DDR3 handoff
as the OpenSBI Zig kernel (zero `ingrid-hps` boot-format changes and zero
RTL changes):

```text
BRAM stage-0 bootloader (0x0000, BOOT_FLAG_OPENSBI)
  -> OpenSBI v1.6 fw_jump.bin @ 0x8000_0000 (135,656 B; ingrid_uart + ingrid_clint + ingrid_srst + PLIC; enables menvcfg.{STCE,PBMTE,CBZE,CBCFE,CBIE})
  -> Ingrid Linux DTB (ingrid-linux.dtb) @ 0x801F_0000 (chosen bootargs + stdout-path=/soc/uart@20100 + canonical PlatformMapConfig ISA)
  -> Linux 6.12.91 LTS Image + embedded BusyBox & Python 3.14 initramfs @ 0x8020_0000
       - Higher-half Sv39 paging (Svade read-only PTW + Svpbmt + Svvptc via RISCV_ALTERNATIVE, ASIDLEN=0, 32-bit PA)
       - Synced ISA: RV64IMAC + Zba/Zbb/Zbs + Zicbom/Zicboz + Zicond + Sstc + Svpbmt (+ Svvptc via DT)
       - Default console: earlycon (ingrid_uart0) -> console=ttyING0 (native built-in ingrid_uart, PLIC Source 2 RX IRQ, hrtimer TX)
       - Alternate console: earlycon=sbi -> console=hvc0 (CONFIG_HVC_RISCV_SBI, selectable via gen_linux_dts.py --console hvc0 for HPS shared-BRAM console without rebuilding Image)
       - Timer: Sstc direct S-mode stimecmp (auto-detected by CONFIG_RISCV_TIMER; falls back to SBI TIME when absent; CONFIG_HZ_100=y, NO_HZ_IDLE=y, HIGH_RES_TIMERS=y)
       - Userspace: shared musl BusyBox + CPython 3.14 (.pyc-only, readline, zlib; /init attaches to active console= device, preferring /dev/ttyING0)
```

### Key Hardware Constraints Enforced by the Build

| Constraint | Enforcement in `platform/linux-rv64/` |
|---|---|
| **No FPU (`F`/`D`) or Vector (`V`)** | Buildroot `BR2_riscv_custom=y`, `RV64IMAC`, `BR2_RISCV_ABI_LP64=y`, `BR2_TOOLCHAIN_BUILDROOT_MUSL=y`, `BR2_SHARED_LIBS=y`; Linux `CONFIG_FPU=n`, `CONFIG_VECTOR=n`, `CONFIG_SMP=n`. Audited to `0` FP/V instructions across `vmlinux`, `busybox`, and every target ELF/shared library (`python3`, `libpython3.14.so`, `libc.so`, `libffi.so`, and all C extension `.so` modules). |
| **Canonical ISA sync (`Zba`/`Zbb`/`Zbs`, `Zicbom`/`Zicboz`, `Zicond`, `Sstc`, `Svpbmt`, `Svvptc`)** | `platform/linux-rv64/gen_linux_dts.py` renders `build/linux-rv64/ingrid-linux.dtb` directly from `build.py`'s `PlatformMapConfig` (`riscv,isa`, `riscv,isa-base = "rv64i"`, `riscv,isa-extensions`, `riscv,cbom-block-size = <32>`, `riscv,cboz-block-size = <32>`). Linux enables `CONFIG_RISCV_ISA_ZBA=y`, `CONFIG_RISCV_ISA_ZBB=y`, `CONFIG_RISCV_ISA_ZICBOM=y` (`CONFIG_RISCV_DMA_NONCOHERENT=y`), `CONFIG_RISCV_ISA_ZICBOZ=y`, `CONFIG_RISCV_ISA_SVPBMT=y`, and `CONFIG_RISCV_TIMER=y`; extensions with no Linux 6.12 Kconfig toggle (`Svvptc`, `Zicond`, `Sstc`, `Zbs`, `Zcb`) are auto-detected from DT `riscv,isa-extensions`. `audit_linux_rv64.py` counts `Zba`/`Zbb`/`Zbs`/`Zicbom`/`Zicboz`/`Zicond`/`Sstc` instructions while enforcing `0` FP/V instructions and strict soft-float ABI. |
| **64 MiB DDR3 budget (`0x8000_0000..0x83FF_FFFF`)** | Unneeded subsystems (`MODULES`, `BLOCK`, `NET`, `PCI`, `USB`, `DRM`, `DEBUG_INFO`, `STRICT_KERNEL_RWX`) disabled; `CC_OPTIMIZE_FOR_SIZE=y` + gzipped `.pyc`-only embedded initramfs yields an `11.43 MiB` `Image` (within the 16 MiB audit cap) leaving `50.37 MiB` above the kernel image before rootfs extraction. |
| **Sequential soft core (80 MHz default `core_pll`)** | `CONFIG_HZ_100=y`, `CONFIG_NO_HZ_IDLE=y`, `CONFIG_HIGH_RES_TIMERS=y`, `CONFIG_RISCV_EMULATED_UNALIGNED_ACCESS=y` (avoiding boot-time probing overhead). |
| **Dual console selection (`ttyING0` default + `hvc0` fallback)** | Built-in `drivers/tty/serial/ingrid_uart.c` (`CONFIG_SERIAL_INGRID_UART=y`, `CONFIG_SERIAL_INGRID_UART_CONSOLE=y`, `OF_EARLYCON_DECLARE` + `EARLYCON_DECLARE`) drives `/dev/ttyING0` with PLIC Source 2 RX/error interrupts and `hrtimer`-paced depth-8 TX refill (never stalling Avalon `waitrequest`). `CONFIG_NONPORTABLE=y`, `CONFIG_SERIAL_EARLYCON_RISCV_SBI=y`, `CONFIG_HVC_RISCV_SBI=y`, and `CONFIG_RISCV_SBI_V01=y` stay enabled so `--console hvc0` selects the OpenSBI/HPS shared-BRAM console at boot time without rebuilding `Image`. |

---

## 2. Repository Layout (`platform/linux-rv64/`)

All Buildroot external-tree files live under `platform/linux-rv64/` (never under
`src/`, which Swim reserves exclusively for Spade modules):

- `platform/linux-rv64/external.desc`, `external.mk`, `Config.in` — Buildroot
  `br2-external` metadata (`INGRID_RV64`).
- `platform/linux-rv64/configs/ingrid_rv64imac_defconfig` — strict soft-float
  `RV64IMAC`/`lp64` shared musl + BusyBox + CPython 3.14 (`.pyc`-only,
  `readline`, `zlib`) + Linux `6.12.91` LTS + embedded initramfs configuration.
- `platform/linux-rv64/board/ingrid/linux-6.12.config` — minimal UP Sv39 Linux
  6.12 kernel configuration with synced ISA extensions (`Zba`/`Zbb`/`Zicbom`/
  `Zicboz`/`Svpbmt`) and both `ingrid_uart` (`/dev/ttyING0`) and `hvc0`
  enabled.
- `platform/linux-rv64/board/ingrid/patches/linux/0001-tty-serial-add-ingrid-uart.patch` —
  in-tree Linux 6.12 patch adding `drivers/tty/serial/ingrid_uart.c`
  (`compatible = "ingrid,uart-v1"`, `/dev/ttyING0`, `earlycon`, PLIC Source 2
  interrupt-driven RX, `hrtimer`-paced TX refill).
- `platform/linux-rv64/board/ingrid/rootfs_overlay/init` & `etc/profile` — PID 1
  `/init` mounting `/proc`, `/sys`, `/dev`, `/tmp`, `/run`, `/dev/pts` and
  launching a respawning interactive BusyBox shell on the active `console=`
  device (`/dev/ttyING0` by default, falling back to `/dev/hvc0` / `/dev/console`).
- `platform/linux-rv64/gen_linux_dts.py` — renders `build/linux-rv64/ingrid-linux.dts`
  from `PlatformMapConfig` in `build.py` (`--console ttyING0` default, or
  `--console hvc0` for the HPS shared-BRAM console).
- `platform/linux-rv64/build_linux_rv64.py` — out-of-tree Buildroot runner
  (sanitizes `PATH`/env, handles minimal host Perl via complete Perl shim when
  present on `PATH`, uses `BR2_JLEVEL=<cpus>` and `mold` for host linking when
  available, hashes `patches/linux/*` to trigger `linux-dirclean` on kernel
  patch edits, and supports fast incremental kernel/overlay rebuilds).
- `platform/linux-rv64/audit_linux_rv64.py` — static ABI, ISA, `Image` header,
  DDR3 budget, and DTB gate producing `build/linux-rv64/linux-rv64.audit.txt`.
- `platform/linux-rv64/hps_bram_console.py` — HPS-only interactive TTY bridge
  over OpenSBI's shared-BRAM console ring (`0x4400..0x473F` via `ghrd-bram`
  UIO), allowing OpenSBI + Linux `hvc0` console access over `ssh -t de10nano`
  without an external UART adapter or Pi Zero.

---

## 3. Host Build & Static Audit (via Ninja)

Fetch the pinned Buildroot `2026.02.3` LTS checkout (explicit, one-time) and
build the Linux `Image`, DTB, and static audit through the Ninja graph:

```sh
# 1. Fetch pinned Buildroot 2026.02.3 LTS source (commit 679b9ead7620)
uv run ingrid sources fetch --source buildroot

# 2. Build Linux DTB, soft-float RV64IMAC toolchain + BusyBox + Linux 6.12.91 Image, and run static audit
uv run ingrid build linux-rv64

# 3. Inspect the static ABI / ISA / DTB audit report
cat build/linux-rv64/linux-rv64.audit.txt
```

Host prerequisites for Buildroot: GNU `make`, `gcc`, `g++`, GNU `patch` (`>= 2.7`),
`perl` (with core modules `English`, `ExtUtils::MakeMaker`, `Thread::Queue`,
`FindBin`, `IPC::Cmd`), `bison`, `flex`, `bc`, `cpio`, `rsync`, `unzip`, `file`,
`wget`, `dtc` (and optionally `mold` for faster host linking).

Produced artifacts under `build/linux-rv64/`:

- `build/linux-rv64/Image` — uncompressed Linux 6.12.91 LTS + embedded BusyBox & Python 3.14 initramfs (`0x8020_0000`)
- `build/linux-rv64/ingrid-linux.dtb` — Linux 6.12 Device Tree Blob rendered from `PlatformMapConfig` (`0x801F_0000`)
- `build/linux-rv64/vmlinux` — ELF64 kernel image (for symbol/ISA inspection)
- `build/linux-rv64/busybox` — musl ELF64 BusyBox binary (for ISA inspection)
- `build/linux-rv64/linux-rv64.audit.txt` — static audit report (`PASS`, covering `vmlinux`, `busybox`, and all target ELFs/shared libraries including `python3`)

---

## 4. Supervised Live DE10-Nano + Pi Zero 2 W Boot

> [!IMPORTANT]
> **Bitstream compatibility:** Artifacts built by Section 3 enable
> `CONFIG_RISCV_ISA_SVPBMT=y` and advertise `timebase-frequency = <80000000>`,
> `zicboz`, `zicond`, `sstc`, and `svpbmt` in `ingrid-linux.dtb`. Program a
> **rebuilt 80 MHz `Svpbmt` + `Sstc` FPGA bitstream** (`/boot/soc_system.rbf`
> built from current `master`, 4-corner STA `82.39 / 83.09 MHz`, `TNS = 0.000 ns`)
> before booting them — do **not** reuse the legacy 50 MHz `c44bfc2` bitstream
> from [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md),
> which lacks `Svpbmt` and `Sstc` (and would trap `PageFault` on `PBMT=IO`
> `ioremap` PTEs and `Illegal Instruction` on `csrw stimecmp` `0x14D`). Live
> DE10-Nano silicon boot of this updated 80 MHz `Svpbmt` + `Sstc` Linux build
> has not yet been executed and remains an explicit operator step.

Ensure a rebuilt 80 MHz `Svpbmt` + `Sstc` FPGA bitstream (`/boot/soc_system.rbf`)
is loaded on the DE10-Nano and OpenSBI v1.6 (`fw_jump.bin`) + `ingrid-hps` are
staged under `/root/opensbi-mvp/` per
[opensbi-board-runbook.md](opensbi-board-runbook.md).

1. **Copy the Linux `Image` and `ingrid-linux.dtb` to the DE10-Nano HPS:**
   ```sh
   ssh de10nano 'mkdir -p /root/linux-rv64'
   scp build/linux-rv64/Image build/linux-rv64/ingrid-linux.dtb de10nano:/root/linux-rv64/
   ```
2. **Attach to the console — either the Pi Zero 2 W fabric UART (`115200 8N1`)
   or the HPS-only shared-BRAM console:**
   - **Fabric UART (Pi Zero 2 W, default `console=ttyING0`):**
     ```sh
     ssh pi-zero 'picocom -b 115200 /dev/serial0'
     ```
     *(With the default native `ingrid_uart` driver on `/dev/ttyING0`, RX is
     interrupt-driven via PLIC Source 2 rather than polled. If booting with
     `--console hvc0` over `/dev/serial0`, pace scripted TX bytes at ~20–25
     ms/byte so polled `hvc0` never overruns `ingrid_uart`'s depth-8 RX FIFO.)*
   - **HPS-only shared-BRAM console (no external UART adapter needed, `--console hvc0`):**
     Render an `hvc0` DTB (no kernel `Image` rebuild needed):
     ```sh
     uv run python platform/linux-rv64/gen_linux_dts.py --root . --console hvc0 --out build/linux-rv64/ingrid-linux-hvc0.dts
     dtc -I dts -O dtb -o build/linux-rv64/ingrid-linux-hvc0.dtb build/linux-rv64/ingrid-linux-hvc0.dts
     ```
     Copy `build/linux-rv64/ingrid-linux-hvc0.dtb` and
     `platform/linux-rv64/hps_bram_console.py` to `/root/linux-rv64/` on
     `de10nano` and boot with `--dtb /root/linux-rv64/ingrid-linux-hvc0.dtb`
     into an interactive TTY (`Ctrl-]` to detach; omit `--boot` to re-attach):
     ```sh
     scp build/linux-rv64/ingrid-linux-hvc0.dtb platform/linux-rv64/hps_bram_console.py de10nano:/root/linux-rv64/
     ssh -t de10nano 'python3 /root/linux-rv64/hps_bram_console.py --boot --dtb /root/linux-rv64/ingrid-linux-hvc0.dtb'
     ```
     *(Requires `fw_jump.bin` built with the shared-BRAM console support in
     `platform/opensbi/drivers/fdt_serial_ingrid.c`, which mirrors SBI console
     TX/RX through uncached shared BRAM `0x4400..0x473F` while keeping
     `ingrid_uart` active.)*
3. **Stage and launch Linux via OpenSBI v1.6 warm reboot from the DE10-Nano HPS
   (when using the external fabric UART instead of `hps_bram_console.py --boot`):**
   ```sh
   ssh de10nano '/root/opensbi-mvp/ingrid-hps core reboot \
     --mode opensbi \
     --opensbi /root/opensbi-mvp/fw_jump.bin \
     --dtb /root/linux-rv64/ingrid-linux.dtb \
     --payload /root/linux-rv64/Image \
     --timeout-ms 15000'
   ```
4. **Confirm the interactive BusyBox prompt (`ingrid-rv64:~#`) on `/dev/serial0`
   (or the HPS shared-BRAM console with `--console hvc0`):**
   - OpenSBI v1.6 prints its banner and jumps to `0x8020_0000` (`S-mode`, `a1 = 0x801f_0000`).
   - With the default `ttyING0` DTB, Linux `6.12.91-ingrid` brings up `earlycon: ingrid_uart0`, parses OpenSBI `/reserved-memory`, enables Sv39 (`ASID allocator disabled (0 bits)`), maps `riscv-plic`, probes `ingrid_uart` on PLIC Source 2 (`console [ttyING0] enabled`), and runs `/init`.
   - At `ingrid-rv64:~#`, run `uname -a`, `cat /proc/cpuinfo`, `free -m`, `cat /proc/interrupts` (confirming `ingrid_uart` PLIC Source 2 IRQ increments on keypress), `cat /proc/cmdline`, `python3 --version`, and `ls /`.
5. **Verify post-boot cache/bus health on the DE10-Nano HPS:**
   ```sh
   ssh de10nano '/root/opensbi-mvp/ingrid-hps cache status'
   ```
   Confirm `ERRORS: OVERLAP clear, TIMEOUT clear, PROTOCOL clear, UNMAPPED clear`.
