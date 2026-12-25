# HPS userspace component

`hps/` contains the standalone Zig userspace library and CLI for the
DE10-Nano HPS Linux side. Python remains the typed project description and the
generated Ninja graph builds/tests this component without adding a second
build system.

Files:

- `hps/uio.zig` — reusable Linux UIO discovery, map planning, `/dev/uioN`
  mapping, bounds/alignment checking, and explicit MMIO access.
- `hps/ingrid.zig` — reusable HPS-side boot library on top of `uio.zig`:
  `ghrd-bram` image staging with readback verification, the `ingrid-mbox`
  doorbell/status protocol (request publication, ring, bounded result wait),
  and handoff/result readers. Public types and raw register offsets stay
  exposed for experimentation.
- `hps/main.zig` — the `ingrid-hps` command-line tool, including the GHRD
  BRAM playground, mailbox status, and `boot run` commands.
- Built executable: `build/hps/ingrid-hps` (ARM Cortex-A9).

## UIO library API (`hps/uio.zig`)

Discovery reads sysfs (`<sysfs>/class/uio/uioN`):

- `discoverUioDevices(allocator, io, sysfs)` returns metadata for every
  `uioN` device and its sorted maps.
- `findDeviceByName(devices, name)` matches the stable sysfs device name and
  rejects missing/ambiguous names.
- `findMapByIndex(device, index)` selects a map by its sysfs index, including
  sparse map indices.

Planning separates the two offsets that UIO userspace commonly confuses:

- `mmapFileOffsetForMap(map_index, page_size)` is `map_index * page_size`.
  The kernel's `uio_mmap()` uses the file offset in pages as the map index.
- `UioMap.offset` is the sysfs `offset` attribute (`struct uio_mem.offs`):
  the device-memory offset within its page. It is *not* the mmap file offset.
- `planMap(map, page_size)` validates non-zero page/map size, page-aligned
  `addr`, sysfs `offset < page_size` and `offset < size`, and overflow, then
  computes `MapPlan`:
  - `page_base` = sysfs `addr`
  - `sysfs_offset` = sysfs `offset`
  - `physical_start` = `page_base + sysfs_offset`
  - `mapped_length` = sysfs `size` (mmap length)
  - `mappable_length` = `size - sysfs_offset`; this may include page padding
    beyond the hardware resource because UIO sysfs can report page-rounded
    sizes
  - `mmap_file_offset` = `map_index * page_size`

Mapping and cleanup:

- `MappedMap.openPath(path, map, page_size, resource_length)` opens the file
  read/write, mmaps `mapped_length` bytes at `mmap_file_offset` with
  `MAP_SHARED`, and exposes `mmio` starting at `mapping + sysfs_offset` for
  exactly the caller-declared resource length. The length must be nonzero and
  no larger than the sysfs-reported mappable extent.
- `MappedMap.openMapIn(dev_root, device, map_index, page_size, resource_length)`
  formats `<dev_root>/uioN` (default `/dev/uioN` for `openUioMap`).
- `MappedMap.deinit()` unmaps and closes the descriptor; it is idempotent.
- `--sysfs-root` / `INGRID_SYSFS_ROOT` and `--dev-root` /
  `INGRID_DEV_ROOT` select fixture roots for host tests.

MMIO access (`Mmio`):

- Explicit volatile `read8/16/32/64` and `write8/16/32/64` methods perform
  direct bus-width loads/stores; ordinary memory copies (`memcpy`/slice
  assignment) are never used for device access.
- Every access checks bounds against the declared resource length and
  alignment relative to the mapped device base before touching memory.
  `validateRange` checks a full byte range without accessing the device, so
  callers can reject a bulk operation before making any writes. `8/16/32`-bit
  accesses require their natural alignment; `64`-bit helpers require 4-byte
  alignment because they are two 32-bit transactions.
- `read64`/`write64` are deliberately **not atomic**: they issue two ordered
  32-bit accesses (little-endian: low word at `offset`, high at `offset + 4`)
  suitable for the 32-bit lightweight HPS bridge. Do not use them as a
  lock-free primitive.
- ARM/ARM64 accesses are followed by `DMB SY` (compiler barrier on other
  hosts) so bus transactions complete in program order before returning.
- No interrupt handling (`read()`/`write()`/epoll on the UIO file) is
  implemented; the BRAM binding intentionally has no IRQ.

## CLI commands

```text
ingrid-hps [--sysfs-root PATH] [--dev-root PATH] uio list
ingrid-hps [--sysfs-root PATH] uio show --device NAME
ingrid-hps [--sysfs-root PATH] uio plan --device NAME --map INDEX
ingrid-hps [--sysfs-root PATH] [--dev-root PATH] bram info [--device NAME] [--map INDEX]
ingrid-hps ... bram read --offset OFFSET [--width 8|16|32|64] [--count N]
ingrid-hps ... bram write --offset OFFSET --value VALUE [--width 8|16|32|64]
ingrid-hps ... bram fill --offset OFFSET --count N --value VALUE [--width 8|16|32|64]
ingrid-hps ... mbox info [--device NAME]
ingrid-hps ... mbox status [--device NAME]
ingrid-hps ... boot run --payload FILE [--base BASE] [--entry ENTRY] [--seq N] [--timeout MS]
ingrid-hps ghrd status
ingrid-hps ghrd bridge enable
ingrid-hps ghrd sysid
ingrid-hps ghrd led get
ingrid-hps ghrd led set --value 0..127
ingrid-hps core release
ingrid-hps core status
```

`uio list/show/plan` remain discovery/inspection commands; `plan` is still a
dry run. `bram` defaults to the stable UIO name `ghrd-bram` and map 0, verifies
that the map is exactly the reviewed GHRD BRAM window before mapping, and uses
the library's explicit MMIO accessors. `bram write` and `bram fill` read back
and verify each write. `--offset` and `--value` accept decimal or `0x` hex;
`--width` defaults to 32 bits.

## Ingrid boot library and commands (`hps/ingrid.zig`)

The HPS boot milestone (docs/19-hps-boot-handoff.md) adds a second UIO device,
`ingrid-mbox`, and the library/commands that drive it:

- `mbox info` — device mapping plus ID/CAPS sanity (version and feature bits).
- `mbox status` — decoded `IRQ_STATUS` (pending/overrun/ack_error/pending_seq),
  `CORE_STATUS` (ready/busy/result/reason/seq), and `DOORBELL_COUNT`.
- `boot run --payload FILE` — the complete ordered sequence:
  1. `Bram.loadImage` stages the file inside the payload region
     (`0x8000..0x20000` by default) with 32-bit stores, then reads every staged
     word back and compares (`ImageVerifyMismatch` on mismatch);
  2. `Mbox.writeStaging` writes ENTRY_PC / IMG_BASE / IMG_LEN / REQ_META (two
     ordered 32-bit stores each) and reads them back (`StagingMismatch`);
  3. `Mbox.ringDoorbell` writes the doorbell last;
  4. `Mbox.waitResult(seq, timeout)` polls with a real deadline and rejects a
     stale seq; on acceptance `Bram.waitHandoff(seq)` polls the handoff record
     until magic+seq match, then prints the payload's result magic/counter as
     execution evidence.

The two readbacks are the ordering mechanism (docs/19 section 6.5): an
ordinary compiler barrier, or assuming the AXI/Avalon bridges post and retire
writes in issue order, is not enough. 64-bit registers are always two ordered
32-bit accesses; every access goes through the bounded, volatile `Mmio`
accessors with `dmb sy`. All polls are bounded; no `/dev/uioN` index is
assumed (devices are discovered by sysfs name).

## GHRD shared BRAM binding

The tracked Platform Designer source `platform/ghrd/soc_system.qsys` confirms
the map: `hps_0.h2f_lw_axi_master -> mm_bridge_0.s0` at offset 0,
`mm_bridge_0.m0 -> onchip_memory2_0.s1` at `0x00020000–0x0003ffff`, and
`onchip_memory2_0` `memorySize = 131072` (128 KiB, 64-bit, one-cycle reads).
The SoCFPGA lightweight HPS-to-FPGA window starts at `0xff200000`, so the BRAM
is:

```text
HPS physical 0xff220000–0xff23ffff (0x20000 bytes)
```

Device-tree and boot configuration (tracked, but not yet board-tested):

- `image/kernel-de10-nano-uio-bram.patch` adds to the board DTS under the
  existing `fpga: bus@ff200000` simple-bus:

  ```dts
  bram@20000 {
      compatible = "uio_pdrv_genirq";
      linux,uio-name = "ghrd-bram";
      reg = <0x00020000 0x00020000>;
  };
  ```

  It has no `interrupts` property; the pinned kernel's
  `platform_get_irq_optional()` path maps the missing IRQ to `UIO_IRQ_NONE`.
- `image/kernel-de10-nano-uio-mbox.patch` adds the mailbox node behind the
  same bridge (kept separate from the BRAM patch so an existing BRAM-patched
  kernel tree updates cleanly):

  ```dts
  mbox@8000 {
      compatible = "uio_pdrv_genirq";
      linux,uio-name = "ingrid-mbox";
      reg = <0x00008000 0x00001000>;
  };
  ```

  The mailbox register file occupies 256 bytes at bridge offset `0x8000`
  (HPS physical `0xff208000`); the node claims one page so the UIO mmap has a
  page-sized resource. It also has no `interrupts` property: HPS-side
  interrupt notification is a documented extension point (docs/19 section 11),
  and this milestone polls.
- The built-in `uio_pdrv_genirq` driver has an empty compatible match table by
  default; its `of_id` module parameter must be set at boot. `build.py`
  `BootConfig.extra_bootargs` therefore contains
  `uio_pdrv_genirq.of_id=uio_pdrv_genirq`, matching the node's compatible.
- Mainline Linux 6.18 in this project has no configfs device-tree-overlay
  endpoint (only the in-kernel `CONFIG_OF_OVERLAY` API). The node therefore
  ships in the base board DTB, not a runtime configfs overlay.

## Build and host tests

Install Zig once, then build the ARM executable and run native tests:

```bash
toolchain/install-zig.sh
uv run ingrid build hps
uv run ingrid test hps
```

The graph tracks both `hps/main.zig` and imported `hps/uio.zig`. Native tests
cover discovery, malformed sysfs, ambiguous names, sparse map indices, map
offsets/mmap arithmetic, bounds/alignment, error paths, and a temp-file mmap
exercise (map index 1 plus non-zero sysfs offset, read/write/cleanup/backing
file visibility) for the mapping logic. These are host tests, not hardware
access.

To rebuild the DTB/boot files carrying the UIO node and bootarg:

```bash
uv run ingrid sources fetch linux             # if needed
uv run ingrid build linux                     # zImage + socfpga_cyclone5_de10nano.dtb
uv run ingrid build sd-image                  # also regenerates boot.scr + image
```

`build/image/image-info.txt` records the UIO patch and boot configuration. A
build never writes an SD card or programs the FPGA.

## Board installation and verification steps (explicit, manual)

These steps require a board session and were **not** executed while preparing
this change:

1. Update the board's boot artifacts with the newly built
   `socfpga_cyclone5_de10nano.dtb` and `boot.scr` (from
   `build/image/bootfiles/`) or flash the newly built image manually, then
   reboot. Check the serial/SSH console is reachable; this project does not
   reboot the board automatically.
2. Verify the kernel command line contains the driver match parameter and the
   UIO binding exists:

   ```bash
   cat /proc/cmdline | grep -o 'uio_pdrv_genirq.of_id=[^ ]*'
   ls -l /sys/class/uio/
   cat /sys/class/uio/uio0/name
   cat /sys/class/uio/uio0/maps/map0/{addr,size,offset}
   ```

   Expected: `uio_pdrv_genirq.of_id=uio_pdrv_genirq`, device name
   `ghrd-bram`, map addr `0x00000000ff220000`, size `0x20000`, offset `0x0`.

3. Copy the cross-built binary to the board:

   ```bash
   scp build/hps/ingrid-hps de10nano:/tmp/ingrid-hps
   ssh de10nano chmod 0755 /tmp/ingrid-hps
   ```

4. Load the reviewed matching GHRD bitstream explicitly through Quartus
   Programmer/JTAG. The build does not program the FPGA. Then enable the
   lightweight bridge; this command checks the GHRD SYSID before it reports
   success:

   ```bash
   ssh -t de10nano sudo /tmp/ingrid-hps ghrd bridge enable
   ssh -t de10nano sudo /tmp/ingrid-hps ghrd status
   ```

5. Confirm the UIO map and exercise BRAM as root:

   ```bash
   ssh -t de10nano sudo /tmp/ingrid-hps uio list
   ssh -t de10nano sudo /tmp/ingrid-hps uio show --device ghrd-bram
   ssh -t de10nano sudo /tmp/ingrid-hps bram info
   ssh -t de10nano sudo /tmp/ingrid-hps bram read --offset 0x0 --width 32 --count 4
   ssh -t de10nano sudo /tmp/ingrid-hps bram write --offset 0x0 --value 0x12345678
   ssh -t de10nano sudo /tmp/ingrid-hps bram read --offset 0x0 --width 64
   ssh -t de10nano sudo /tmp/ingrid-hps bram fill --offset 0x100 --count 4 --value 0xdeadbeef
   ```

Do not touch the BRAM until the GHRD is loaded and the bridge is enabled;
the device node binds from the base DTB even when the fabric is idle.

## `ghrd` `/dev/mem` bring-up commands (temporary)

The `ghrd` commands remain a temporary DE10-Nano bring-up path for the
reviewed GHRD only. They access fixed SoCFPGA and GHRD registers through
`/dev/mem` (root required) and must only be used while the matching GHRD is
loaded. `bridge enable` applies the SoCFPGA lightweight bridge reset and
L3-remap sequence, verifies reset state and reads the GHRD system ID. The L3
remap register is write-only on Cyclone V, so the command refuses to overwrite
it if either other HPS/FPGA bridge is already out of reset. `sysid` checks the
loaded design ID; LED commands verify that ID before reading/writing the
seven-bit LED PIO. These commands do not load an FPGA image; the bridge state
is volatile across reset or power cycle.

`core release`/`core status` drive the `ingrid_bringup` CONTROL/STATUS
registers (`0xff207000`/`0xff207004`, docs/15-core-program-bringup.md):
`release` sets the sticky write-one-to-set `CORE_RELEASE` bit (idempotent; it
writes only when the bit is clear) and verifies the synchronized
`STATUS.CORE_RELEASED` bit, while `status` decodes `CORE_RELEASE`, `HALTED`,
and `CORE_RELEASED`. Under the trap core `HALTED` is an inactive compatibility
output; bootloader readiness is visible through `mbox status`
(`CORE_STATUS.CORE_READY`).

## Verification limits and scope

- Verified here: native Zig library/CLI tests, Python graph/configuration
  tests, the UIO device-tree patch content and application to a clean DTS
  fixture, the tracked Platform Designer map, and the ARM Cortex-A9 cross
  build.
- Not verified here: live `/sys/class/uio` binding, kernel command line, real
  bridge transactions, and BRAM read/write values on the DE10-Nano. Those
  require the board session above and rebuilding/flashing the image or
  updating boot files manually.
- The core now runs the Quartus-initialized bootloader and the HPS-staged
  payload (docs/19/20). Concurrent HPS/core access to the shared RAM follows
  the docs/19 section 6.5 contract: HPS stages and verifies the image before
  ringing the doorbell, and same-word cross-port accesses are not a
  synchronization primitive.
- Out of scope for this pass: UIO interrupts, new PIO blocks, runtime daemon
  lifecycle management, bitstream loading, and the Spade core/ALU.
