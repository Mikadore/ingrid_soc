# HPS Linux Integration Notes (DE10-Nano)

> [!NOTE]
> **Hardware verification status:** The Rust `ingrid-hps` UIO library/CLI,
> `ghrd-bram` and `ingrid-mbox` device-tree bindings, and end-to-end boot
> handoff with Zig UART payload have been verified on live DE10-Nano hardware
> (see [2026-12-26 board evidence](../../history/bringup-log/28-hps-uart-board-evidence.md)).
> Runtime configfs FPGA overlays and UIO fabric-to-HPS interrupts (`f2h_irq0`)
> remain unimplemented extension points.

Sources: zangman DE10-Nano guide (referencing 2026-era tags such as U-Boot
`v2026.07`), plus Intel/Altera SoC FPGA conventions and verified DE10-Nano
board runs.

## Component inventory and coupling to Quartus

| Component | Source | Coupled to Quartus release? |
|---|---|---|
| U-Boot + SPL | upstream `u-boot/u-boot` or `altera-opensource/u-boot-socfpga`, tag `v2026.07` | **No.** `make ARCH=arm socfpga_de10_nano_defconfig && make ARCH=arm CROSS_COMPILE=arm-none-eabi-`. HPS clock config comes from devicetree/`socfpga.dtsi`, not from per-release handoff |
| Linux kernel | `altera-opensource/linux-socfpga` branch or **mainstream** linux (defconfig `socfpga_defconfig` + options) | **No** — FPGA manager/bridge drivers for Cyclone V have been mainline for years |
| Device tree | linux-socfpga `socfpga.dtsi` + board dts/overlays | Only if using the `socfpga.dtsi` HPS node matching the Platform Designer export (addreses/IRQs); the core HPS nodes are stable |
| FPGA fabric image | `.sof` → `.rbf` via `quartus_cpf` | **Yes** — always from the matching Quartus compile |
| Platform Designer system | `qsys-script`/`qsys-generate` from Tcl in `platform/` | **Yes** — and its interface naming is what RTL must match |
| IP simulation libs | `quartus/eda/sim_lib` compiled by Questa | **Yes** — recompile per Quartus version |
| HPS userspace tooling (Rust) | `hps`, Cargo cross-build via static ARMv7 musl | **No** |

Conclusion: the *only* things pinned to a Quartus release are the generated
Platform Designer RTL/handoff, the fabric bitstream, and vendor sim libs.
U-Boot, kernel, device tree, rootfs and userspace tooling upgrade
independently.

## Kernel config needed for runtime FPGA reconfiguration

On top of `socfpga_defconfig`:

```
CONFIG_FPGA=y
CONFIG_FPGA_MGR_SOCFPGA=y        # Cyclone V FPGA manager
CONFIG_FPGA_BRIDGE=y
CONFIG_ALTERA_FREEZE_BRIDGE=y    # freezes fabric during reconfig
CONFIG_FPGA_REGION=y
CONFIG_OF_OVERLAY=y              # device tree overlay support
CONFIG_CONFIGFS_FS=y             # configfs for overlays
```
(plus `CONFIG_UIO=y` and `CONFIG_UIO_PDRV_GENIRQ=y` for userspace MMIO/IRQ).

The zangman guide additionally stresses: MSEL switches all ON, and overlayfs
+ configfs enabled in the kernel; that guide's `socfpga-5.12` branch reference
is dated — any modern kernel works with the options above.

## Runtime FPGA programming flow (from Linux, no reboot)

1. Compile design → `.sof` (headless: `uv run ingrid build soc`).
2. Convert: `quartus_cpf -c design.sof design.rbf` (the `rbf` ninja target,
   wired into `ingrid build soc`).
3. Device tree overlay `design.dtso` targeting `/soc/base_fpga_region` with
   `firmware-name = "design.rbf";` (+ `#address-cells/#size-cells = <1>`).
   Compile: `dtc -O dtb -o design.dtbo -b 0 -@ design.dtso`.
4. Copy `.rbf` + `.dtbo` to `/lib/firmware` on the board.
5. Apply via configfs:
   ```bash
   mount -t configfs none /config
   mkdir /config/device-tree/overlays/ingrid
   echo -n design.dtbo > /config/device-tree/overlays/ingrid/path
   cat /config/device-tree/overlays/ingrid/status   # -> applied
   ```
6. Re-programming: `rmdir` the overlay dir, update files, repeat.

Note: mainline Linux 6.18.68 in this project enables `CONFIG_OF_OVERLAY` but
does not expose the `/sys/kernel/config/device-tree/overlays` endpoint. The
GHRD BRAM node is therefore in the base board DTB (see `hps/README.md`), not a
runtime configfs overlay; a runtime overlay path would need additional kernel
support.

Alternative at boot time: U-Boot `fpga load` from a `u-boot.scr` boot script
(preferred over editing `config_distro_bootcmd.h` per zangman's example —
the script survives kernel/U-Boot upgrades).

## MMIO + interrupts from userspace

- The first pass exposes the confirmed GHRD shared BRAM
  (`onchip_memory2_0.s1`, HPS physical `0xff220000–0xff23ffff`) through
  `uio_pdrv_genirq` with no interrupt. The DT node is in
  `image/kernel-de10-nano-uio-bram.patch`; because the built-in driver's
  compatible match table is empty by default, `BootConfig.extra_bootargs`
  sets `uio_pdrv_genirq.of_id=uio_pdrv_genirq` and the node uses
  `linux,uio-name = "ghrd-bram"`.
- The HPS boot milestone (docs/19-hps-boot-handoff.md) adds the
  `ingrid_mailbox` doorbell at lightweight offset `0x8000` (HPS physical
  `0xff208000`, register span `0x100`, one page claimed in the DT) as a
  second `uio_pdrv_genirq` node named `ingrid-mbox`, also without an
  interrupt. Its DT node is in `image/kernel-de10-nano-uio-mbox.patch`
  (kept separate from the BRAM patch so an existing BRAM-patched kernel
  tree updates cleanly). The Rust `ingrid-hps` library owns the reusable boot
  boundary (staging/readback verification, mailbox request/status, timeouts,
  handoff/result readers) behind one public API; `ingrid-hps mbox ...` and
  `ingrid-hps boot run --payload FILE` are thin CLI clients built on it. Both
  devices are discovered by sysfs name; no `/dev/uioN` index is assumed.
- The Rust library's composable primitives provide discovery,
  sysfs-offset-aware map planning, bounds/alignment checks, `/dev/uioN`
  mapping, explicit volatile 8/16/32/64-bit MMIO with ordered 32-bit 64-bit
  helpers and ARM `DMB SY` barriers. `ingrid-hps bram info/read/write/fill`
  exercises it against `ghrd-bram`.
- The pinned kernel's `uio_mmap_physical` applies `pgprot_noncached` for
  `UIO_MEM_PHYS` mappings (`build/src/linux/drivers/uio/uio.c`), which both
  nodes use; the Rust library additionally orders MMIO with explicit memory
  barriers.
- Interrupt wait/source-clear/rearm (`read()`/epoll on the UIO fd) is not
  implemented yet; it needs a confirmed fabric-to-HPS IRQ assignment and DT
  binding. The mailbox → `hps_0.f2h_irq0` wiring and the DT `interrupts`
  property are the documented extension point (docs/19 section 11); the
  milestone polling path does not need them. The GHRD map confirmation and
  exact board steps are in `hps/README.md`; the binding has not yet been
  verified on the board.

## Boot medium layout (implemented — see docs/06)

The source-built image implements the Cyclone V BootROM requirements
(verified against Intel SoC EDS 20.1 `alt-boot-disk-util`, not just the
guide): MBR with one partition of type 0xa2 carrying `u-boot-with-spl.sfp`
raw at its start, a FAT32 partition with `zImage`/DTB/`boot.scr`, and an
ext4 rootfs.  U-Boot env sits at card offset 0x4400 (defconfig
`CONFIG_ENV_OFFSET`), in the MBR gap.  Layout constants live in
`build.py`; the build is
`uv run ingrid build sd-image` (docs/06).

## Rust Cortex-A9 cross-compilation (validated)

Rust 1.96 stable cross-builds the HPS workspace to
`armv7-unknown-linux-musleabihf` (Cortex-A9, statically linked ARM EABI5)
using the target's self-contained musl CRT/libc and `rust-lld`; no external
ARM sysroot is required (`uv run ingrid build hps`). Zig 0.17.1 remains the
FPGA soft-core firmware toolchain (`sw/`), not HPS userspace tooling. See
`docs/25-hps-firmware-migration-baseline.md` for the agreed supersession of
the legacy Zig-HPS tooling.

## HPS command-line tool (implemented, host-tested)

The Rust `hps/cli` binary is built by Cargo through the typed Python/Ninja
build system and links the reusable `hps/ingrid-hps` library. The tool
provides UIO discovery, dry-run planning, BRAM and mailbox inspection/boot
commands using `/dev/uioN`; it does not program an FPGA or handle interrupts.
It discovers UIO devices through sysfs instead of assuming `/dev/uio0`.
`--dev-root` / `INGRID_DEV_ROOT` adds a fixture override alongside
`--sysfs-root`.

Commands (see `hps/README.md` for the library API and board steps):

```console
$ ingrid-hps uio list
UIO devices:
  [0] test-device (1 map)

$ ingrid-hps uio show --device test-device
Device: test-device
  Index:    0
  DevNode:  253:0
  DevPath:  /dev/uio0
  Maps:     1

  Map 0:
    Name:   ctrl
    Addr:   0xff200000 (4280287232)
    Size:   0x10000 (65536 bytes)
    Offset: 0x0 (0 bytes)

$ ingrid-hps uio plan --device test-device --map 0
=== Access Plan (DRY RUN) ===
Device:      test-device
Device file: /dev/uio0
Map index:   0
Map name:    ctrl

Physical map base: 0xff200000
Device physical:   0xff200000..0xff20ffff
Size:              65536 bytes (64 KiB)
Page size:         4096 bytes
mmap file offset:  0x0 (map index 0 x page size 4096)
Sysfs map offset:  0x0 (device-memory offset within its page; not the mmap file offset)
...
```

The `plan` mmap recipe is derived from the kernel's UIO implementation:
`uio_mmap()` selects the map by the mmap file offset (in pages), so the
offset for map N is `N * host page size` (`uio_find_mem_index()` in
`drivers/uio/uio.c`; "userspace uses offset = N*PAGE_SIZE to use mem[N]").
The sysfs `offset` attribute is a different value — the offset of the
device memory *within its page* (`struct uio_mem.offs`), usually 0 — and
must not be passed as the mmap file offset; for map 1 and up that would
silently target map 0. `mmap()` rounds the mapping length up to whole
pages; accesses must stay inside the region's `size`.

Behavior:

- `list` enumerates `class/uio/uioN` and reports each device's sysfs name and
  map count. `show` prints the full identity: index, major:minor, and every
  map's addr/size/offset/name. `plan` prints the dry-run mmap recipe for one
  map (device file, mmap file offset = map index x host page size, region
  size) without touching any device; it also reports the sysfs map `offset`
  separately, clearly labeled as the device-memory offset within its page.
- Devices are matched by sysfs name. A name that matches no device exits 1;
  a name matching several devices is rejected as ambiguous instead of
  guessing. Missing sysfs, unreadable metadata, and malformed (non-hex) map
  values are explicit errors, not silent skips.
- `--sysfs-root PATH` or `INGRID_SYSFS_ROOT` overrides the sysfs root
  (default `/sys`). The tool never assumes a physical address, IRQ number, or
  board-specific device name; everything shown is read from sysfs.

Build and test commands (`toolchain/install-rust.sh` installs Rust and the
ARM musl target first):

```console
$ uv run ingrid test hps               # Rust workspace check + behavioral tests
$ uv run ingrid build hps              # ARM Cortex-A9 static cross-build
$ build/hps/ingrid-hps --help
$ cargo check --workspace --locked     # native clean-checkout check
$ cargo test --workspace --locked      # native behavioral tests
```

The Rust tests build sysfs-shaped fixture trees (including missing `name`
files, malformed hex, ambiguous duplicate names, and non-`uioN` noise entries)
in temporary directories and exercise discovery, map planning, MMIO
bounds/alignment/ordering, a temp-file mmap path, BRAM staging/handoff/result,
mailbox sequencing/errors, boot ordering, and GHRD helpers. The library
`build.rs` renders the authoritative platform constants from `build.py` into
Cargo's `OUT_DIR`, so native Cargo works from a clean checkout; the
Python/Ninja flow still generates the same view under `build/generated/`. The
same source builds both natively and for the ARM HPS target.

Remaining work: hardware verification of the UIO DT binding and BRAM
read/write values, interrupt wait/source-clear/rearm (`read()`/epoll on the
UIO fd) once a confirmed IRQ is assigned, and the board inventory facts in
item D.1 before any `ghrd` hardware run.


## Board inventory: current SD-card image (identified 2026-12-19)

The card currently flashed is the **Terasic factory image** (the stock SD
image that ships with the DE10-Nano):

| Property | Value |
|---|---|
| Login | `root`, **empty password** (any password is accepted) |
| Hostname | `de10-nano` |
| Kernel | `4.1.33-ltsi-altera` (build 2017-03-30), armv7l |
| Userland | BusyBox 1.24.1 Yocto console image, ~1.9 GB rootfs |
| FPGA programming | legacy `/dev/fpga0` (`dd`-based GSRD flow) — **no** FPGA-manager/configfs overlay support |
| Network | DHCP (`eth0`), MAC randomized per boot → IP changes on reboot |

Current address: **192.168.1.226** (find it after a reboot by re-scanning
the /24 for an OpenSSH 7.x banner, or pin it via a router DHCP reservation).

```bash
ssh root@192.168.1.226   # any password
```

Default-credentials cheat sheet for the common DE10-Nano SD images:

| Image | Login |
|---|---|
| Terasic factory / Intel GSRD Yocto (this card) | `root`, no password |
| zangman Debian v5.12 / Arch v5.13 releases | `root` / `root` |
| zangman Debian v5.8 (older release) | `root` / `hey` |
| Generic Arch Linux ARM | `alarm` / `alarm` |

Upgrade path for our architecture (FPGA-manager overlays, modern kernel,
configfs, Rust HPS userspace) is the zangman Debian/Arch image or our own
build — see the kernel/FPGA-manager sections above.
