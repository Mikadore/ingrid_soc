# HPS Linux Integration Notes (DE10-Nano)

> [!NOTE]
> **Hardware verification status:** The Rust `ingrid-hps` UIO library/CLI,
> `ghrd-bram` and `ingrid-mbox` device-tree bindings (including
> `image/kernel-de10-nano-uio-mbox-irq.patch` wiring `hps_0.f2h_irq0[3]` →
> GIC SPI `43` / ID `75` with race-free `uio_pdrv_genirq` wait/ack/rearm and
> legacy IRQ-less DTB polling fallback), HPS-requested repeatable **warm core
> restart** (`ingrid-hps core restart --hold|--auto-resume`, resetting only
> the soft-core subsystem inside an already-configured FPGA image), and
> end-to-end boot handoff with Zig UART payload TX have been verified on live
> DE10-Nano hardware (see
> [2026-12-26 board evidence](../../history/bringup-log/28-hps-uart-board-evidence.md),
> [2026-12-30 50 MHz bring-up](../../history/bringup-log/30-50mhz-single-source-clock-bringup.md),
> and [2026-12-30 UIO IRQ & warm-restart bring-up](../../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md)).
> The split **32 KiB BRAM / 64 MiB DDR3 main-memory** architecture adds
> `image/kernel-de10-nano-ddr-cache.patch` (`/reserved-memory` `no-map` at
> `0x3000_0000..0x33FF_FFFF`, `ingrid-ddr` and `ingrid-cache` UIO nodes,
> shrunk 32 KiB `ghrd-bram`, and `&fpga_bridge3`), compressed `.rbf`
> generation (`-o bitstream_compression=on` for `MSEL=0x0A`), and U-Boot
> `boot.scr` boot-time `fpga load` + `bridge enable 2` (`BIT(1)` = LWHPS2FPGA
> only while unconditionally applying `fpgaport_rst = 0x1FF` and
> `staticcfg.applycfg` safely from U-Boot I-cache before Linux boots);
> live DE10-Nano board validation of this DDR3/F2SDRAM/compressed-RBF boot
> flow, Rust-controlled runtime configfs FPGA overlays, fabric UART RX board
> validation, and dedicated live-board RV64M/CLINT runs remain pending.

Sources: zangman DE10-Nano guide (referencing 2026-era tags such as U-Boot
`v2026.07`), plus Intel/Altera SoC FPGA conventions and verified DE10-Nano
board runs.

## HPS Linux, UIO, Bridges & SD Boot Architecture

### ARM HPS Linux ↔ Cyclone V Bridges ↔ FPGA Fabric

```mermaid
flowchart TB
    subgraph HPS["ARM Cortex-A9 HPS (Debian 13 Linux 6.18.68)"]
        CLI["ingrid-hps Userspace CLI & Library"]
        UIO_BRAM["UIO ghrd-bram (0xFF22_0000, 32 KiB)"]
        UIO_MBOX["UIO ingrid-mbox (0xFF20_8000, GIC SPI 43 / ID 75)"]
        UIO_CACHE["UIO ingrid-cache (0xFF20_9000, 4 KiB)"]
        UIO_DDR["UIO ingrid-ddr (0x3000_0000, 64 MiB no-map)"]
        DEVMEM["/dev/mem O_SYNC (ingrid_bringup 0xFF20_7000, GHRD)"]
        GIC["ARM GIC-400 (f2h_irq0 bit 3 -> SPI 43)"]
        CLI --> UIO_BRAM
        CLI --> UIO_MBOX
        CLI --> UIO_CACHE
        CLI --> UIO_DDR
        CLI --> DEVMEM
        GIC --> UIO_MBOX
    end

    subgraph BRIDGES["Cyclone V HPS-FPGA Bridges & SDRAM"]
        LW["h2f_lw_axi_master -> mm_bridge_0 (0xFF20_0000, 50 MHz clk_0)"]
        SDRAM["HPS DDR3 Carveout (0x3000_0000..0x33FF_FFFF) / f2h_sdram0"]
    end

    subgraph FABRIC["Cyclone V FPGA Fabric (soc_system.qsys)"]
        BRAM["onchip_memory2_0 (32 KiB Dual-Port BRAM)"]
        MBOX["ingrid_mailbox (s1 HPS 32b / s0 Core 64b)"]
        BRINGUP["ingrid_bringup (Warm-Restart & Release)"]
        CCTRL["ingrid_cache_ctrl (s1 clk_0 / s0 core_pll)"]
        CORE["ingrid_spade_core_wrapper + ingrid_cache_l1_v0 (core_pll)"]
    end

    UIO_BRAM --> LW
    UIO_MBOX --> LW
    UIO_CACHE --> LW
    DEVMEM --> LW
    UIO_DDR --> SDRAM

    LW --> BRAM
    LW --> MBOX
    LW --> BRINGUP
    LW --> CCTRL
    MBOX -->|"irq_hps (level high)"| GIC
    BRINGUP -->|"control / status CDC"| CORE
    CCTRL <-->|"maint conduit"| CORE
    CORE -->|"avm (64-bit)"| BRAM
    CORE -->|"avm (64-bit)"| MBOX
    CORE -->|"avm_ddr (256-bit WORDS)"| SDRAM
```

### SD-Card Partition Layout & Cyclone V Boot Chain

```mermaid
flowchart LR
    subgraph SD["SD Card MBR Layout (build/image/ingrid-de10-nano-sd.img)"]
        MBR["MBR + Env @ 0x4400"]
        P1["p1 Type 0xA2 (4 MiB): u-boot-with-spl.sfp"]
        P2["p2 FAT32 (128 MiB): soc_system.rbf, boot.scr, zImage, DTB"]
        P3["p3 ext4 (4 GiB -> auto-grow): Debian 13 armhf Rootfs"]
    end

    ROM["Cyclone V BootROM (scans MBR for type 0xA2)"]
    SPL["U-Boot SPL (LBA 2048 -> loads U-Boot @ +512 sectors)"]
    UBOOT["U-Boot Proper + boot.scr (fpga load + bridge enable 2 + applycfg)"]
    LINUX["Linux 6.18.68 (zImage @ 0x0100_0000, uio_pdrv_genirq)"]
    USER["Debian 13 Userspace (SSH, growpart, ingrid-hps)"]

    P1 --> ROM
    ROM --> SPL
    SPL --> UBOOT
    P2 --> UBOOT
    UBOOT --> LINUX
    P3 --> LINUX
    LINUX --> USER
```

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

## Boot-time vs. runtime FPGA programming & F2SDRAM lifecycle

1. Compile design → `.sof` (headless: `ninja -f build/build.ninja ghrd-bitstream`).
2. Convert to compressed `.rbf`: `quartus_cpf -c -o bitstream_compression=on design.sof design.rbf`
   (the `ghrd-rbf` / `rbf` Ninja targets). Cyclone V `MSEL=0x0A` (DE10-Nano
   default for HPS passive-parallel configuration) **requires** bitstream
   compression; uncompressed `.rbf` fails `fpga load`.
3. **Boot-time U-Boot path (required for F2SDRAM0 / DDR3 main memory):**
   Cyclone V's `sdr.ctrlcfg.staticcfg.applycfg` bit latches `fpgaportrst` and
   F2SDRAM0 port configuration into the SDRAM controller and **must execute
   while DDR3 traffic is idle** (from U-Boot I-cache before Linux boots —
   never from live Linux userspace or a running kernel). The generated
   `boot.scr` (`BootConfig.render_boot_cmd()` in `pybuild/config/image.py`,
   standalone Ninja target `boot-script`) handles both SD-card and JTAG flows:
   - If `soc_system.rbf` is present on the FAT boot partition (`mmc 0:2`),
     U-Boot loads it to `0x0220_0000` (clear of `zImage` at `0x0100_0000`,
     `boot.scr` at `0x0210_0000`, the DTB, and the `0x3000_0000..0x33FF_FFFF`
     DDR carveout), runs `fpga load 0 ${fpga_addr_r} ${filesize}`, and calls
     `bridge enable 2` (`BIT(1)` releases only the LWHPS2FPGA bridge,
     keeping unused `hps2fpga`/`fpga2hps` in reset with `brgmodrst=0x5` /
     `l3remap=0x11` while unconditionally writing `fpgaport_rst = 0x1FF` and
     executing `staticcfg.applycfg` before `bootz`).
   - If `soc_system.rbf` is absent (for example, a JTAG-loaded FPGA across a
     warm HPS reboot), `boot.scr` checks `fpgamgr.stat` (`0xFF70_6000`) `& 7 == 4`
     (User Mode) and `fpgamgr.gpio_ext_porta` (`0xFF70_6850`) `& 0x802 == 0x802`
     (`fpga_power_on` + `conf_done`) before running `bridge enable 2`.
4. **Runtime configfs overlay note:** Mainline Linux 6.18.68 in this project
   enables `CONFIG_OF_OVERLAY` but does not expose
   `/sys/kernel/config/device-tree/overlays`. All Ingrid UIO nodes (`ghrd-bram`,
   `ingrid-mbox`, `ingrid-cache`, `ingrid-ddr`) therefore live in the base
   board DTB via incremental patches under `image/`, not a runtime configfs
   overlay.

## MMIO + interrupts from userspace

- **Shared BRAM (`ghrd-bram`):** `onchip_memory2_0.s1` is exposed at HPS
  physical `0xFF22_0000–0xFF22_7FFF` (**32 KiB**; originally 128 KiB in
  `image/kernel-de10-nano-uio-bram.patch`, shrunk to `0x8000` by the
  incremental `image/kernel-de10-nano-ddr-cache.patch`) through
  `uio_pdrv_genirq` with no interrupt. Because the built-in driver's
  compatible match table is empty by default, `BootConfig.extra_bootargs`
  sets `uio_pdrv_genirq.of_id=uio_pdrv_genirq` and the node uses
  `linux,uio-name = "ghrd-bram"`.
- **Mailbox (`ingrid-mbox`):** `ingrid_mailbox` at lightweight offset
  `0x8000` (HPS physical `0xFF20_8000`, register span `0x100`, one 4 KiB page
  claimed in the DT) is exposed as `ingrid-mbox`. Its base DT node lives in
  `image/kernel-de10-nano-uio-mbox.patch`, and
  `image/kernel-de10-nano-uio-mbox-irq.patch` attaches
  `interrupt-parent = <&intc>;` and `interrupts = <0 43 IRQ_TYPE_LEVEL_HIGH>;`
  matching `ingrid_mailbox.irq_hps -> hps_0.f2h_irq0[3]` (`FPGA_IRQ3`, GIC ID
  `75`, GIC SPI `43`, active-high level `4`).
- **Cache/DDR control (`ingrid-cache`):** `image/kernel-de10-nano-ddr-cache.patch`
  exposes `ingrid_cache_ctrl` at lightweight offset `0x9000` (HPS physical
  `0xFF20_9000`, 4 KiB page, no interrupt) as `uio_pdrv_genirq` node
  `ingrid-cache` (register map in [Cache Control IP](../platform-designer/cache-ctrl-ip.md)
  and [DDR3 & L1 Cache](../../features/ddr3-and-l1-cache.md)).
- **Shared 64 MiB DDR3 main memory (`ingrid-ddr`) & F2SDRAM bridge:**
  `image/kernel-de10-nano-ddr-cache.patch` carves out HPS physical
  `0x3000_0000–0x33FF_FFFF` (64 MiB at the start of ARMv7 HighMem, preserving
  all 768 MiB of LowMem and staying 127.5 MiB below U-Boot's relocated
  runtime/SMBIOS footprint at `0x3BF7_D000`) under `/reserved-memory` with
  `no-map` so Linux never creates cacheable page-table mappings for it. A
  dedicated `/soc/ingrid-ddr@30000000` `uio_pdrv_genirq` node (`linux,uio-name
  = "ingrid-ddr"`, referencing `memory-region = <&ingrid_ddr_reserved>`) maps
  the 64 MiB window into userspace via `UIO_MEM_PHYS` (`pgprot_noncached`),
  since Linux `drivers/of/platform.c` does not auto-populate platform devices
  for `/reserved-memory` children. The same patch enables `&fpga_bridge3`
  (`altr,socfpga-fpga2sdram-bridge` at `0xFFC2_5080`) and lists both
  `< &fpga_bridge0 >` and `< &fpga_bridge3 >` on `base_fpga_region`.
- The Rust `ingrid-hps` library owns the reusable boot boundary (DDR3 payload
  staging/readback verification, BRAM handoff/result/IPC access,
  `ingrid_cache_ctrl` maintenance/diagnostics, mailbox request/status/notification,
  race-free UIO interrupt waiting with polling fallback, timeouts, and
  payload-active staging guard) behind one public API; `ingrid-hps mbox ...`,
  `ingrid-hps boot run --payload FILE`, etc. are thin CLI clients built on it.
  All four UIO devices (`ghrd-bram`, `ingrid-mbox`, `ingrid-cache`,
  `ingrid-ddr`) are discovered by sysfs name; no `/dev/uioN` index is assumed.
- The Rust library's composable primitives provide discovery,
  sysfs-offset-aware map planning, bounds/alignment checks, `/dev/uioN`
  mapping, explicit volatile 8/16/32/64-bit MMIO with ordered 32-bit 64-bit
  helpers and ARM `DMB SY` barriers. `ingrid-hps bram info/read/write/fill`
  exercises it against `ghrd-bram`.
- The pinned kernel's `uio_mmap_physical` applies `pgprot_noncached` for
  `UIO_MEM_PHYS` mappings (`build/src/linux/drivers/uio/uio.c`), which both
  nodes use; the Rust library additionally orders MMIO with explicit memory
  barriers.
- Interrupt wait, source acknowledgement, and UIO rearm are implemented in
  `hps/ingrid-hps` (`UioIrq`, `Mailbox::wait_result_irq`,
  `Mailbox::wait_ready_irq`, `Mailbox::wait_hps_notify`,
  `Mailbox::wait_result_with_mode`) and exposed via `ingrid-hps uio irq-*`,
  `ingrid-hps mbox notify-{status,ack,wait}`, and
  `ingrid-hps boot run --wait-mode auto|irq|poll`. Because Linux
  `uio_pdrv_genirq` configures `IRQ_DISABLE_UNLAZY` for level-triggered
  interrupts and masks SPI `43` in the GIC immediately upon delivery, the
  condition-wait loop opens `/dev/uioN` before ringing the doorbell, clears
  `HPS_NOTIFY` (W1C) with a mandatory MMIO readback and `dmb sy`, checks the
  authoritative `CORE_STATUS`/`IRQ_STATUS` condition, and only then re-enables
  the UIO IRQ and blocks in `poll(POLLIN)` + 4-byte `read()` (see
  [HPS Boot Handoff §4.5](../../features/hps-boot-handoff.md)). `WaitMode::Auto`
  falls back cleanly to bounded polling when `CAPS.hps_notify == 0` or the
  kernel reports no IRQ (`UIO_IRQ_NONE` / `EIO` / `POLLERR` / `ENOSYS`). Both
  live DE10-Nano GIC/`uio_pdrv_genirq` SPI `43` delivery (patched DTB) and
  legacy IRQ-less DTB polling fallback have been verified on hardware in
  [31-hps-uio-irq-and-warm-restart-bringup.md](../../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md).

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
provides UIO discovery, dry-run planning, UIO interrupt control/wait, BRAM and
mailbox inspection/notification/boot commands using `/dev/uioN`, and temporary
`/dev/mem` GHRD/core bring-up and warm-restart commands; it does not program an
FPGA. It discovers UIO devices through sysfs instead of assuming `/dev/uio0`.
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
$ uv run ingrid build hps-sim          # standalone Verilator fabric simulator binary
$ uv run ingrid test hps-sim           # full Rust HPS <-> Verilator E2E tests
$ build/hps/ingrid-hps --help
$ cargo check --workspace --locked     # native clean-checkout check
$ cargo test --workspace --locked      # native behavioral tests (skips verilator E2E when INGRID_SIM_BIN is unset)
```

### Verilator simulation backend (`--sim-socket`)

`hps/ingrid-hps` abstracts hardware access behind a shared HAL (`LinuxBackend`
for `/dev/uioN`, sysfs, and `/dev/mem` on DE10-Nano Linux; `SimBackend` for a
Unix domain socket connection to `build/sim/verilator-hps/ingrid_fabric_sim`).
Passing `--sim-socket PATH` (or setting `INGRID_SIM_SOCKET=PATH`) runs the real
`ingrid-hps` CLI commands (`core`, `bram`, `mbox`, `boot`, `uio`) directly
against the Verilator fabric simulator carrying the Spade core,
`ingrid_cache_l1_v0`, `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart`,
`ingrid_clint`, `ingrid_cache_ctrl`, a portable 32 KiB dual-port BRAM, a
shared 64 MiB behavioral DDR3 model (with configurable latency/wait states),
and a `uio_pdrv_genirq`-style level IRQ model.

Scope boundary: `SimBackend` verifies the Rust protocol/CLI stack, Zig
bootloader/payload execution, level-IRQ waiting and polling fallback, warm core
restart, fabric UART TX/RX, and (with a v2 kernel image) the Tokio async IPC
v2 flows (`PING`/`ECHO`/`GET_STATS`, boot/heartbeat events, and
`TEST_CALL_HPS` → `HOST_ECHO` → `EVT_HOST_CALL_DONE`) in simulation. Hard HPS operations
(`ghrd` bridge/SysID/LED access and Linux `fpga-manager`/configfs checks) are
deliberately not faked and return an explicit hardware-only error on
`SimBackend`. Passing `ingrid test hps-sim` does not substitute for live
DE10-Nano Linux/GIC/DTB/pin/timing verification.

The Rust tests build sysfs-shaped fixture trees (including missing `name`
files, malformed hex, ambiguous duplicate names, and non-`uioN` noise entries)
in temporary directories and exercise discovery, map planning, MMIO
bounds/alignment/ordering, a temp-file mmap path, BRAM staging/handoff/result,
mailbox sequencing/errors, boot ordering, GHRD helpers, IPC v2 wire
encoding/owner-ordering/strict sequencing/coalesced `CMD_IPC` doorbells, and
the single-owner Tokio driver (mock MMIO/IRQ flows including out-of-order
replies, requester timeouts, late-response discard, bounded event channels,
and Option A recovery). The library
`build.rs` renders the authoritative platform constants from `build.py` into
Cargo's `OUT_DIR`, so native Cargo works from a clean checkout; the
Python/Ninja flow still generates the same view under `build/generated/`. The
same source builds both natively and for the ARM HPS target.

Remaining work: Rust-controlled FPGA programming (and runtime configfs
overlays — FPGA reconfiguration currently uses manual host JTAG), fabric UART
RX board validation, dedicated live-board RV64M and CLINT payload runs, and
the board inventory facts for `qsys-hps-revision-1`.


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
