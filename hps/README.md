# HPS userspace component

`hps/` contains the standalone Zig command-line program for future Linux
interaction with the FPGA fabric. Python remains the typed project
description; the existing Ninja graph builds this component without adding a
second top-level build system.

The single executable is `build/hps/ingrid-hps`. Its current command tree is:

```text
ingrid-hps [--sysfs-root PATH] uio list
ingrid-hps [--sysfs-root PATH] uio show --device NAME
ingrid-hps [--sysfs-root PATH] uio plan --device NAME --map INDEX
ingrid-hps ghrd status
ingrid-hps ghrd bridge enable
ingrid-hps ghrd sysid
ingrid-hps ghrd led get
ingrid-hps ghrd led set --value 0..127
```

The UIO commands discover devices through Linux sysfs. `show` reports the
maps associated with one unique device name. `plan` reports the corresponding
device path, physical region, map index, and page-aligned `mmap` file offset
without opening the device. `--sysfs-root` and `INGRID_SYSFS_ROOT` support
local fixture tests.

The `ghrd` commands are a temporary DE10-Nano bring-up path for the reviewed
GHRD only. They access fixed SoCFPGA and GHRD registers through `/dev/mem`, so
they require root and must only be used while the matching GHRD is loaded.
`bridge enable` applies the SoCFPGA lightweight bridge reset and L3-remap
sequence, then verifies the reset state and reads the GHRD system ID. The L3
remap register is write-only on Cyclone V, so the command refuses to overwrite
its value if either other HPS/FPGA bridge is already out of reset. `sysid`
checks the loaded design ID. The LED commands verify that ID before reading
or writing the seven-bit LED PIO. They do not load an FPGA image; load the
matching GHRD explicitly through JTAG first. The bridge state is volatile
across reset or power cycle.

For example, after programming the GHRD with Quartus Programmer, copy the
cross-built ARM executable to the board and run it over SSH as root:

```bash
scp build/hps/ingrid-hps de10nano:/tmp/ingrid-hps
ssh de10nano chmod 0755 /tmp/ingrid-hps
ssh de10nano /tmp/ingrid-hps ghrd bridge enable
ssh de10nano /tmp/ingrid-hps ghrd status
ssh de10nano /tmp/ingrid-hps ghrd led get
ssh de10nano /tmp/ingrid-hps ghrd led set --value 1
ssh de10nano /tmp/ingrid-hps ghrd led set --value 127
```

The GHRD register commands are not the planned long-lived runtime manager.
The future Zig daemon will own FPGA and bridge lifecycle; this CLI gives us a
working userspace-to-fabric check while the Ingrid platform and core are being
built.

Install Zig once, then build the ARM Cortex-A9 HPS executable and run the
native fixture tests with:

```bash
toolchain/install-zig.sh
uv run ingrid build hps
uv run ingrid test hps
```

The component does not yet use UIO mappings, handle UIO interrupts, or flash
an FPGA image. Those features need the final Ingrid Platform Designer address,
interrupt, and programming contracts.
