# HPS userspace component (Rust boundary library + CLI)

`hps/` is the Rust userspace library and CLI for the DE10-Nano HPS Linux
side. The root `Cargo.toml` workspace owns `hps/ingrid-hps` (library) and
`hps/cli` (thin CLI); Python remains the typed project description and the
generated Ninja graph builds/runs it. Zig is used only for software on the
FPGA soft core (`sw/`) and is not forced into Cargo.

Files:

- `hps/ingrid-hps/` — reusable library crate `ingrid-hps`.
  - `src/lib.rs` — one coherent public API: generated `platform` constants,
    hardware primitives (`Mmio`, map planning), composable protocols
    (`Mailbox`, `Bram`, `boot::execute`), and the `IngridHps` facade.
  - `src/hps.rs` — high-level `IngridHps` facade. Linux mechanisms stay
    behind typed operations; CLI prints returned data.
  - `src/protocol/mailbox.rs` — modular mailbox protocol (docs/19 §4).
    Behaviour preserved: shadow-latched staging, seq-checked ACK, sticky
    diagnostics, bounded sequence-checked result wait, never `/dev/uioN` by
    index. The implementation is isolated so it can be revisited later.
  - `src/protocol/bram.rs` — BRAM staging/readback verification, handoff
    record, RESULT evidence area, bounded handoff wait. Composable with the
    mailbox but not coupled to it.
  - `src/protocol/boot.rs` — docs/19 §6.5 ordering as one reusable call.
  - `src/linux/` — private Linux adapters: UIO discovery/mmap, temporary
    `/dev/mem` GHRD bridge/reset primitives, and read-only FPGA manager/configfs
    overlay detection. They are not exposed directly to CLI callers.
- `hps/cli/src/main.rs` — thin `ingrid-hps` client using `clap` for arguments
  and `tracing` for diagnostics.
- Built executable: `build/hps/ingrid-hps` (ARM Cortex-A9, static ARM EABI5).

## Public API shape

The library owns the Ingrid HPS/FPGA boundary API:
- generated platform constants (`ingrid_hps::platform`), never hand-copied
  register offsets or region limits;
- `Mmio` explicit volatile 8/16/32/64-bit accesses with bounds/alignment
  checks and `dmb sy`/compiler barriers; 64-bit helpers are two ordered 32-bit
  transactions (little-endian low/high), never assumed atomic. Views obtained
  from a library mapping share ownership of the live mapping, so cloning one
  (including moving it out of `Bram`/`Mailbox`) cannot outlive the mapping;
  the only raw-pointer constructor (`Mmio::from_raw`) is `unsafe` and
  documents its caller-owned-lifetime invariant;
- `UioDevice`/`UioMap`/`MapPlan` metadata and planning primitives;
- `GhrdHardware` bridge/reset/core-control primitives (GHRD-only bring-up
  facts from repository evidence);
- composable protocols `Mailbox`, `Bram`, `BootOptions`, `boot_execute`;
- `IngridHps` facade returning typed results for UIO, BRAM playground,
  mailbox status/info, boot run, GHRD bridge/LED/core controls, and FPGA
  manager/overlay inspection.

Linux UIO, `/dev/mem`, FPGA manager/configfs overlay, bridge controls and
resets are implemented behind these APIs. The CLI is the first thin client:
it parses options, calls the library and prints typed results.

## CLI commands

```text
ingrid-hps [--sysfs-root PATH] [--dev-root PATH] uio list
ingrid-hps ... uio show --device NAME
ingrid-hps ... uio plan --device NAME --map INDEX
ingrid-hps ... bram info [--device NAME] [--map INDEX]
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

`--sysfs-root` / `INGRID_SYSFS_ROOT` and `--dev-root` / `INGRID_DEV_ROOT`
select fixture roots for host checks. `INGRID_DEV_MEM` selects the physical
memory node for the temporary `ghrd`/`core` commands (default `/dev/mem`).
UIO devices are discovered by sysfs name (`ghrd-bram`, `ingrid-mbox`) and
never guessed by `/dev/uioN` index. `bram` defaults to `ghrd-bram` map 0;
`mbox` defaults to `ingrid-mbox`. BRAM commands verify the reviewed GHRD
window (`0xff220000..0xff23ffff`, 128 KiB) before mapping.

Mailbox-preserved ordering rules (docs/19 §6.5): stage/verify image readback
through the same UIO mapping; write staging fields (two ordered 32-bit stores
each) and verify readback; ring doorbell last (one 32-bit store); wait with a
real mandatory deadline and sequence match; surface sticky OVERRUN/ACK_ERROR.
All accesses go through bounded volatile MMIO; mapping is `MAP_SHARED`,
device memory is non-cached via the kernel UIO `pgprot_noncached` path, and
the library adds explicit memory barriers.

## Build and verification

Install Rust + ARM Cortex-A9 musl target once:

```bash
toolchain/install-rust.sh   # rustup + armv7-unknown-linux-musleabihf target
uv run ingrid build hps     # Cargo cross-build -> build/hps/ingrid-hps
uv run ingrid test hps      # cargo check --all-targets + cargo test (test-hps-rust)
cargo check --workspace --locked   # native clean-checkout check (no pre-build)
cargo test --workspace --locked    # native library behavioral tests
```

`toolchain/install-zig.sh` remains the Zig firmware toolchain. Cargo build
outputs stay under `build/` (`.cargo/config.toml`; the Ninja HPS edge writes
`build/hps/cargo` and copies the CLI to `build/hps/ingrid-hps`). The cross
target uses the Rust toolchain's self-contained static musl CRT/libc and
`rust-lld`; the target CPU is Cortex-A9 armv7-A. No RISC-V GCC or Linux-image
cross compiler is used for HPS userspace.

The library's `build.rs` renders the authoritative `build.py` platform map
through `pybuild.mapgen --rust-out` into Cargo's `OUT_DIR`; thus a clean
checkout needs no pre-generated `build/generated/ingrid_platform.rs`, while
the Python/Ninja `register-map` edge still emits the same view under
`build/generated/`. Python 3 (`INGRID_PYTHON`/`PYTHON` may override the
interpreter) is required for that build-script step, matching the repository's
Python-first build policy.

## Board installation and verification steps (explicit, manual)

These steps require a board session and were not executed by this migration:

1. Update the board's boot artifacts with newly built DTB/boot files, or
   flash the newly built image manually, then reboot. A build never writes an
   SD card or programs the FPGA.
2. Verify the kernel command line includes `uio_pdrv_genirq.of_id=uio_pdrv_genirq`
   and the UIO bindings exist (`/sys/class/uio/` names `ghrd-bram`,
   `ingrid-mbox`).
3. Copy the ARM Cortex-A9 binary manually (`scp build/hps/ingrid-hps`), load
   the reviewed matching GHRD bitstream explicitly over JTAG, then enable the
   lightweight bridge and check SYSID (`ghrd bridge enable`, `ghrd status`).
   The build never programs the FPGA.
4. Confirm UIO maps and exercise BRAM as root (`uio list/show`, `bram info`,
   `bram write/read/fill`). Do not touch BRAM until the GHRD is loaded and
   bridge enabled.
5. Core/boot trial remains explicit manual: `core release`, `mbox status`,
   `boot run --payload FILE` and read RESULT area. Hardware boot is not
   claimed without this session.

## GHRD `/dev/mem` bring-up commands (temporary)

`ghrd` and `core` commands access fixed SoCFPGA/GHRD registers through
`/dev/mem` (root required) and only work with the matching reviewed GHRD
loaded. `bridge enable` applies the SoCFPGA lightweight bridge reset and
L3-remap sequence, refuses to overwrite write-only L3 remap if another bridge
is out of reset, verifies reset readback and SYSID. LED commands verify SYSID
before reading/writing the seven-bit PIO. `core release/status` drive the
`ingrid_bringup` CONTROL/STATUS registers (`0xff207000`/`0xff207004`);
`release` is sticky-idempotent and verifies synchronized `CORE_RELEASED`;
`HALTED` is inactive under the trap core.

## FPGA manager behind the API

`IngridHps::fpga_managers()` reads Linux `/sys/class/fpga_manager/fpgaN`
(`name`, `state`) and `overlay_endpoint_available()` reports whether
`/sys/kernel/config/device-tree/overlays` exists. docs/05 records the pinned
kernel's configfs overlay limitation. This is a library primitive; no CLI
command, SSH, networking, or hardware load is added in this migration.

## Verification limits and scope

- Automated coverage: `cargo test --workspace --locked` runs the library's
  hardware-independent behavioral tests (UIO fixtures, temp-file mmap, MMIO
  bounds/ordering, BRAM staging/handoff/result, mailbox sequencing/errors,
  boot ordering, GHRD helpers, FPGA-manager reporting). Fixture tests are not
  hardware.
- Not verified: live `/sys/class/uio` bindings, real `/dev/mem` bridge/LED
  transactions, mailbox doorbell IRQ delivery, core boot/result/handoff on
  the DE10-Nano. Those remain explicit manual board steps.
- Interrupt waits/source rearm (F2H IRQ + DT) remain extension points; the
  mailbox polling contract and protocol are preserved.
- No SD-card writes, FPGA programming, SSH, or networking were added.
