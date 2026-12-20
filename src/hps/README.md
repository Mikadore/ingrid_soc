# HPS userspace component

`src/hps/` contains the standalone Zig command-line program for future Linux
interaction with the FPGA fabric. Python remains the typed project
description; the existing Ninja graph builds this component without adding a
second top-level build system.

The single executable is `build/hps/ingrid-hps`. Its current command tree is:

```text
ingrid-hps [--sysfs-root PATH] uio list
ingrid-hps [--sysfs-root PATH] uio show --device NAME
ingrid-hps [--sysfs-root PATH] uio plan --device NAME --map INDEX
```

The UIO commands discover devices through Linux sysfs. `show` reports the
maps associated with one unique device name. `plan` reports the corresponding
device path, physical region, map index, and page-aligned `mmap` file offset
without opening the device. `--sysfs-root` and `INGRID_SYSFS_ROOT` support
local fixture tests.

Install Zig once, then build the ARM Cortex-A9 HPS executable and run the
native fixture tests with:

```bash
toolchain/install-zig.sh
uv run ingrid build hps
uv run ingrid test hps
```

The component is ready to grow commands that use a confirmed UIO memory map.
It does not yet read or write MMIO registers, handle UIO interrupts, or flash
an FPGA image. Those features need the final Platform Designer address,
interrupt, and programming contracts.
