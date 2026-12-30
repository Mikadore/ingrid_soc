# HPS userspace component (Rust boundary library + CLI)

`hps/` is the Rust userspace library and CLI for the DE10-Nano HPS Linux
side. The root `Cargo.toml` workspace owns `hps/ingrid-hps` (library) and
`hps/cli` (thin CLI); Python remains the typed project description and the
generated Ninja graph builds/runs it. Zig is used only for software on the
FPGA soft core (`sw/`) and is not forced into Cargo.

Files:

- `hps/ingrid-hps/` — reusable library crate `ingrid-hps`.
  - `src/lib.rs` — one coherent public API: generated `platform` constants,
    hardware primitives (`Mmio`, `MmioBackend`, map planning), HAL traits
    (`HardwareBackend`, `WaitClock`, `LinuxBackend`), pure-Rust Verilator IPC
    backend (`sim`), composable protocols (`Mailbox`, `Bram`, `boot::execute`),
    and the `IngridHps` facade.
  - `src/backend.rs` — `HardwareBackend` + `WaitClock` HAL traits and
    `LinuxBackend` / `RealWaitClock` production implementations.
  - `src/sim/` — pure-Rust Verilator simulation backend (`SimBackend`,
    `SimClient`, `SimControl`, `SimClockConfig`, `SimWaitClock`, `SimIrqWaiter`)
    speaking the shared binary IPC protocol over `AF_UNIX` `SOCK_STREAM` with
    zero additional Cargo crate dependencies.
  - `src/hps.rs` — high-level `IngridHps` facade injecting `HardwareBackend`
    (`IngridHps::new` defaults to `LinuxBackend`; `IngridHps::connect_sim` /
    `with_sim_backend` / `with_backend` select `SimBackend` or custom backends).
    Linux mechanisms stay behind typed operations; CLI prints returned data.
  - `src/protocol/mailbox.rs` — modular mailbox protocol (docs/19 §4).
    Behaviour preserved: shadow-latched staging, seq-checked ACK, sticky
    diagnostics, bounded sequence-checked result wait (`WaitMode::{Auto, Irq,
    Poll}`), core-to-HPS notification status/ack (`HPS_NOTIFY`, `CAPS` bit 21),
    race-free UIO interrupt waiting with polling fallback, never `/dev/uioN` by
    index. The implementation is isolated so it can be revisited later.
  - `src/protocol/bram.rs` — BRAM staging/readback verification, handoff
    record, RESULT evidence area, bounded handoff wait. Composable with the
    mailbox but not coupled to it.
  - `src/protocol/boot.rs` — docs/19 §6.5 ordering as one reusable call
    (`execute` and `execute_with_mode`).
  - `src/ghrd.rs` — `GhrdHardware` bridge/LED/SYSID helpers plus
    `BringupControl<B>` for `ingrid_bringup` (`0xFF20_7000..0xFF20_703F`)
    core release, warm restart (`AUTO_RESUME=0/1`), watchdog timeout
    configuration, and sticky error recovery (`ERR_TIMEOUT`/`ERR_OVERLAP`).
  - `src/linux/` — private Linux adapters: UIO discovery/mmap and interrupt
    control/wait, temporary
    `/dev/mem` GHRD bridge/reset primitives, and read-only FPGA manager/configfs
    overlay detection. They are not exposed directly to CLI callers.
  - `src/irq.rs` — `IrqWaiter` event-source trait and typed UIO IRQ results.
  - `tests/verilator_e2e.rs` — library end-to-end tests spawning
    `INGRID_SIM_BIN` (cleanly skipped when unset).
- `hps/cli/src/main.rs` — thin `ingrid-hps` client using `clap` for arguments
  and `tracing` for diagnostics, supporting `--sim-socket <PATH>` /
  `INGRID_SIM_SOCKET` to run unmodified CLI commands against the Verilator
  fabric simulator.
- `hps/cli/tests/verilator_cli_e2e.rs` — subprocess CLI end-to-end tests
  driving sequential `ingrid-hps` invocations against one persistent simulator
  (cleanly skipped when `INGRID_SIM_BIN` is unset).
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
- `GhrdHardware` bridge/reset primitives and `BringupControl<B>`
  core-release/warm-restart/watchdog primitives (`RestartStatus`,
  `CoreRestartOptions`, `CoreRestartOutcome`, `RestartClearOutcome`) for the
  reviewed GHRD bring-up window;
- composable protocols `Mailbox` (`HpsNotifyStatus`, `HpsNotifyEvent`,
  `WaitMode`, `WaitStrategyUsed`), `Bram`, `BootOptions`, `boot_execute`,
  `boot_execute_with_mode`;
- `IngridHps` facade returning typed results for UIO, BRAM playground,
  mailbox status/info/notify-wait/ack, boot run (IRQ-assisted or polled), GHRD
  bridge/LED/core release & warm-restart controls, FPGA manager/overlay
  inspection, and UIO interrupt control/wait.

Linux UIO, `/dev/mem`, FPGA manager/configfs overlay, bridge controls and
resets are implemented behind these APIs. The CLI is the first thin client:
it parses options, calls the library and prints typed results.

## CLI commands

```text
ingrid-hps [--sysfs-root PATH] [--dev-root PATH] [--sim-socket PATH] uio list
ingrid-hps ... uio show --device NAME
ingrid-hps ... uio plan --device NAME --map INDEX
ingrid-hps ... uio irq-info --device NAME
ingrid-hps ... uio irq-wait --device NAME [--timeout MS] [--rearm]
ingrid-hps ... uio irq-enable --device NAME
ingrid-hps ... uio irq-disable --device NAME
ingrid-hps ... bram info [--device NAME] [--map INDEX]
ingrid-hps ... bram read --offset OFFSET [--width 8|16|32|64] [--count N]
ingrid-hps ... bram write --offset OFFSET --value VALUE [--width 8|16|32|64]
ingrid-hps ... bram fill --offset OFFSET --count N --value VALUE [--width 8|16|32|64]
ingrid-hps ... mbox info [--device NAME]
ingrid-hps ... mbox status [--device NAME]
ingrid-hps ... mbox notify-status [--device NAME]
ingrid-hps ... mbox notify-ack [--device NAME]
ingrid-hps ... mbox notify-wait [--device NAME] [--timeout MS] [--clear-first] [--no-ack]
ingrid-hps ... boot run --payload FILE [--base BASE] [--entry ENTRY] [--seq N] [--timeout MS] [--wait-mode auto|irq|poll] [--force-restage]
ingrid-hps ghrd status
ingrid-hps ghrd bridge enable
ingrid-hps ghrd sysid
ingrid-hps ghrd led get
ingrid-hps ghrd led set --value 0..127
ingrid-hps core release
ingrid-hps core status
ingrid-hps core restart [--hold|--auto-resume] [--timeout-ms MS] [--hw-timeout-cycles N]
ingrid-hps core restart-clear [--timeout] [--overlap]
ingrid-hps core restart-timeout [--cycles N]
```

`--sysfs-root` / `INGRID_SYSFS_ROOT` and `--dev-root` / `INGRID_DEV_ROOT`
select fixture roots for host checks. `--sim-socket <PATH>` /
`INGRID_SIM_SOCKET` connects the CLI to a running Verilator fabric simulator
(`build/sim/verilator-hps/ingrid_fabric_sim`) through `SimBackend` instead of
Linux UIO/`/dev/mem`. `INGRID_DEV_MEM` selects the physical memory node for the
temporary `ghrd`/`core` commands (default `/dev/mem`).
UIO devices are discovered by sysfs name (`ghrd-bram`, `ingrid-mbox`) and
never guessed by `/dev/uioN` index. `bram` defaults to `ghrd-bram` map 0;
`mbox` defaults to `ingrid-mbox`. BRAM commands verify the reviewed GHRD
window (`0xff220000..0xff23ffff`, 128 KiB) before mapping.

Mailbox-preserved ordering rules (docs/19 §6.5): verify mailbox identity;
guard against re-staging while a payload is already active (refusing before
any BRAM write when `CORE_STATUS.LAST_RESULT == accepted` or
`CORE_STATUS.LAST_REASON == PAYLOAD_ACTIVE`, unless `--force-restage` is
passed); stage/verify image readback through the same UIO mapping; write
staging fields (two ordered 32-bit stores each) and verify readback; ring
doorbell last (one 32-bit store); wait with a real mandatory deadline and
sequence match; surface sticky OVERRUN/ACK_ERROR.
All accesses go through bounded volatile MMIO; mapping is `MAP_SHARED`,
device memory is non-cached via the kernel UIO `pgprot_noncached` path, and
the library adds explicit memory barriers.

### Active-payload restage guard (`boot run`)

Because the shared BRAM payload region `[0x8000, 0x20000)` is kernel/payload-private
after handoff and the core's PMP cannot block writes from the HPS Avalon-MM
port, `boot::execute_with_mode` and `ingrid-hps boot run` inspect `CORE_STATUS`
before writing a single byte to BRAM:

- **Guard rule (mailbox state only, no new hardware):** a payload is treated as
  active when `CORE_STATUS.LAST_RESULT == accepted` (the bootloader jumped to a
  payload and has no return path) **or** `CORE_STATUS.LAST_REASON ==
  PAYLOAD_ACTIVE` (a running payload rejected a later `CMD_BOOT`, which
  rewrites `CORE_STATUS.LAST_RESULT` and BRAM `HANDOFF.state` to `rejected`).
- When active, `boot_run` returns `BootError::PayloadActive` with **zero** BRAM
  writes and **no** doorbell, instructing the caller to run
  `ingrid-hps core restart` first.
- Cold boot, `ingrid-hps core restart` (`CORE_READY` with `LAST_RESULT == none`),
  and bootloader-side validation rejections (`BAD_COMMAND`, `BAD_IMAGE`,
  `BAD_ENTRY`, `UNEXPECTED`) leave the bootloader waiting and proceed normally.
- `--force-restage` (`BootOptions::force_restage` / `BootRunOptions::force_restage`)
  explicitly bypasses this guard for deliberate overwrite testing; overwriting
  BRAM while a payload or kernel is executing can corrupt its live code and
  data.

## UIO interrupts behind the API

The library implements the Linux UIO (`uio_pdrv_genirq`) userspace interrupt
contract privately in `src/linux/uio.rs`:

- `IngridHps::uio_irq_enable(device)` / `uio_irq_disable(device)` write a
  host-endian 4-byte `1u32` / `0u32` to `/dev/uioN` (`irqcontrol`).
  `uio_pdrv_genirq` masks the line in its handler, so userspace re-enables
  it after each event.
- `IngridHps::uio_irq_wait(device, timeout, rearm_before_wait)` opens the
  node, optionally re-arms on the same file, then `poll(POLLIN)`s with a
  monotonic deadline (`EINTR` does not extend it; `Some(Duration::ZERO)` is a
  non-blocking check; `None` waits indefinitely) and reads exactly 4 bytes:
  the native-endian cumulative interrupt count. It returns
  `UioIrqWaitResult { device_name, index, dev_path, count, rearmed }`. A
  freshly opened node only reports events after the open, so use
  `--rearm` (or a held handle) for one-shot waits.
- `IngridHps::uio_irq_info(device)` reports optional sysfs metadata
  (`/sys/class/uio/uioN/event`, and whether `device/of_node` declares
  `interrupts`), never failing on IRQ-less devices.
- `IngridHps::open_uio_irq(device)` returns a boxed [`IrqWaiter`] handle
  (`UioIrq` on Linux, `SimIrqWaiter` on `SimBackend`); `UioIrq::from_file(File)`
  wraps any stream for tests/composition. No raw file descriptor leaves the
  library.

Typed errors: `UioError::IrqTimeout` (CLI exit code 2), `IrqNotAvailable`
(kernel `EIO`: node has `UIO_IRQ_NONE`), `IrqControlUnsupported` (`ENOSYS`),
`IrqPollEvent { revents }` (`POLLERR`/`POLLHUP`/`POLLNVAL`), `IrqShortRead`
(EOF before 4 bytes), and preserved OS errors in `UioError::Io`.

Hardware and mailbox IRQ integration:

- `soc_system.qsys` wires `ingrid_mailbox.irq_hps` (direct glitch-free FF for
  `HPS_NOTIFY.PENDING`, `CAPS` bit 21) to `hps_0.f2h_irq0[3]` (`FPGA_IRQ3`,
  GIC ID `75`, GIC SPI `43`, active-high level `4`). The incremental DT patch
  `image/kernel-de10-nano-uio-mbox-irq.patch` adds
  `interrupt-parent = <&intc>;` and
  `interrupts = <0 43 IRQ_TYPE_LEVEL_HIGH>;` to `ingrid-mbox`.
- `Mailbox::acknowledge_hps_notify()` writes `1` to `HPS_NOTIFY` (W1C) and
  performs a mandatory MMIO readback + `dmb sy` before returning, ensuring
  the clear reaches the fabric register before any UIO IRQ unmask.
- Race-free condition waits (`Mailbox::wait_result_irq`,
  `Mailbox::wait_ready_irq`) and `Mailbox::wait_hps_notify`:
  1. Open `/dev/uioN` (`open_uio_irq`) **before** ringing the doorbell (for
     boot runs) so no edge/level transition between doorbell and wait is lost.
  2. In each loop iteration: acknowledge `HPS_NOTIFY` (W1C + readback + `dmb
     sy`) and inspect the authoritative register (`CORE_STATUS`/`IRQ_STATUS` or
     `HPS_NOTIFY.NOTIFY_COUNT`).
  3. If the condition is met, return immediately. If the W1C readback showed
     `PENDING == 1` (core re-notified on the same edge), loop without blocking.
     Otherwise re-enable the UIO IRQ (`enable_irq()`) and block in `wait_irq`
     for the remaining deadline. Because `HPS_NOTIFY` is level-high, any event
     arriving between W1C readback and `enable_irq()` immediately fires the
     GIC upon unmask (zero lost wakeups).
- `WaitMode::{Auto, Irq, Poll}` preserves the original polling contract:
  `Poll` uses `Mailbox::wait_result` directly; `Irq` requires `CAPS.hps_notify`
  and a working UIO IRQ; `Auto` (default) uses IRQ wait and falls back to
  bounded polling (`WaitStrategyUsed::PolledFallback`) when `CAPS.hps_notify`
  is absent or the UIO node has no IRQ (`UIO_IRQ_NONE` / `EIO` / `POLLERR` /
  `ENOSYS`).
- **Hardware verification status:** live DE10-Nano GIC/`uio_pdrv_genirq`
  interrupt delivery for SPI `43` (`GIC-0 75 Level ingrid-mbox`) — including
  `mbox notify-wait`/`notify-ack`, `boot run --wait-mode irq`,
  `--wait-mode auto` (both live IRQ on the patched DTB and automatic polling
  fallback on the legacy IRQ-less DTB), and `BAD_ENTRY`/`PAYLOAD_ACTIVE`
  rejections — was verified on board on 2026-12-30 (see
  `docs/history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md`), alongside
  `qsys-generate`/`.sopcinfo`/DT patch checks, RTL simulation, and host
  pipe/socketpair/FIFO + W1C MMIO fixture tests.

## Build and verification

Install Rust + ARM Cortex-A9 musl target once:

```bash
toolchain/install-rust.sh   # rustup + armv7-unknown-linux-musleabihf target
uv run ingrid build hps     # Cargo cross-build -> build/hps/ingrid-hps
uv run ingrid test hps      # cargo check --all-targets + cargo test (test-hps-rust)
uv run ingrid build hps-sim # Verilator C++ fabric simulator -> build/sim/verilator-hps/ingrid_fabric_sim
uv run ingrid test hps-sim  # End-to-end Rust HAL + CLI tests against Verilator RTL
cargo check --workspace --locked   # native clean-checkout check (no pre-build)
cargo test --workspace --locked    # native library behavioral tests (skips verilator_e2e when INGRID_SIM_BIN unset)
```

## Shared HAL and Verilator simulation backend (`--sim-socket`)

`IngridHps` delegates hardware transport to a `HardwareBackend` trait (`LinuxBackend`
by default; `SimBackend` via `IngridHps::connect_sim`, `IngridHps::with_sim_backend`,
or `ingrid-hps --sim-socket <PATH>` / `INGRID_SIM_SOCKET`). `Mmio` stays the single
frontend for both backends, performing bounds/alignment checks, `io_barrier()`, and
non-atomic two-32-bit `read64`/`write64` splits before dispatching to either a mapped
pointer or an `MmioBackend`. Protocol polling and boot evidence sampling run against a
`WaitClock` trait (`RealWaitClock` on Linux; deterministic `SimWaitClock` stepping
simulated time via `OP_STEP_NS` and `SimClockConfig` timeout scaling on `SimBackend`).

Interactive CLI example against a live simulator:

```bash
build/sim/verilator-hps/ingrid_fabric_sim \
  --socket /tmp/ingrid.sock \
  --bootloader build/sw/bootloader/bootloader.bin &

export INGRID_SIM_SOCKET=/tmp/ingrid.sock
cargo run --locked --bin ingrid-hps -- core status
cargo run --locked --bin ingrid-hps -- core release
cargo run --locked --bin ingrid-hps -- mbox status
cargo run --locked --bin ingrid-hps -- boot run --payload build/sw/payload/payload.bin --wait-mode irq
cargo run --locked --bin ingrid-hps -- core restart --auto-resume
cargo run --locked --bin ingrid-hps -- boot run --payload build/sw/uart-payload/uart-payload.bin --wait-mode irq
```

Hardware validation boundary:
- **Verified by `SimBackend` + `verilator_e2e` / `verilator_cli_e2e`:** the real
  Rust HAL, `Mmio`, `Bram`, `Mailbox`, `BringupControl`, `boot::execute_with_mode`,
  and `ingrid-hps` CLI talking to real RTL (Spade RV64IM core, `ingrid_bringup`,
  `ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, dual-port shared BRAM) and real
  linked Zig firmware (`bootloader.bin`, `payload.bin`, `uart-payload.bin`),
  including `uio_pdrv_genirq` level-IRQ / `UIO_IRQ_NONE` fallback semantics, reject
  recovery, warm restart (`--hold` & `--auto-resume`), and UART TX serial output.
- **Not verified by simulation (DE10-Nano hardware required):** hard ARM Cortex-A9
  HPS peripherals, SoCFPGA lightweight bridge / L3 remap / SYSID / LED PIO
  (`ghrd *`), Linux `fpga_manager` / configfs overlays, real kernel `uio_pdrv_genirq`
  / GIC SPI 43 / DTB bindings, Quartus QSys interconnect timing closure, and board
  I/O pins. `SimBackend` explicitly rejects `ghrd *`, `fpga_managers`, and
  `overlay_endpoint_available` with `BackendError::HardwareRequired` instead of
  faking SoCFPGA bridge registers.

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

## GHRD `/dev/mem` bring-up and warm-restart commands (temporary)

`ghrd` and `core` commands access fixed SoCFPGA/GHRD registers through
`/dev/mem` (root required) and only work with the matching reviewed GHRD
loaded. `bridge enable` applies the SoCFPGA lightweight bridge reset and
L3-remap sequence, refuses to overwrite write-only L3 remap if another bridge
is out of reset, verifies reset readback and SYSID. LED commands verify SYSID
before reading/writing the seven-bit PIO.

`core` commands drive the 64-byte `ingrid_bringup` register block
(`0xff207000..0xff20703f`):

- `core status` reports `CONTROL`/`STATUS`, halt snapshot (`HALTED` is inactive
  under the trap core), `RESTART_STATUS` (`RESTART_BUSY`, `CORE_HELD`,
  `ERR_TIMEOUT`, `ERR_OVERLAP`, `STALL_ACTIVE`, `FAULT_STAGE`, `FSM_STATE`),
  `RESTART_TIMEOUT`, and `RESTART_EPOCH`.
- `core release` writes `CONTROL.CORE_RELEASE` and verifies synchronized
  `CORE_RELEASED`; it refuses to release while `RESTART_BUSY` or sticky
  `ERR_TIMEOUT` is active.
- `core restart [--hold|--auto-resume] [--timeout-ms MS] [--hw-timeout-cycles N]`
  performs an HPS-requested warm core restart: quiesces the core's Avalon-MM
  master and executes the 4-slave write-commit barrier without resetting
  `mm_interconnect_0` or `onchip_memory2_0`, synchronously soft-resets the
  core, UART, CLINT, and mailbox, and either holds the core in reset
  (`--hold`, `AUTO_RESUME=0`) or resumes from PC `0x0000` (`--auto-resume`,
  `AUTO_RESUME=1`, default). It verifies `RESTART_EPOCH` increments and the
  expected `CORE_HELD`/`CORE_RELEASED` state is reached within `--timeout-ms`.
- `core restart-clear [--timeout] [--overlap]` writes W1C bits in
  `RESTART_STATUS` to clear sticky `ERR_TIMEOUT` (unblocking a stalled
  sequencer once `STALL_ACTIVE` drops to `0`) and/or `ERR_OVERLAP`.
- `core restart-timeout [--cycles N]` reads or programs the 50 MHz hardware
  quiesce watchdog cycle threshold (`0` disables the watchdog; default
  `5_000_000`, 100 ms).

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
  `HPS_NOTIFY` W1C readback & race-free UIO IRQ wait/fallback, boot ordering,
  GHRD helpers, `BringupControl` warm-restart/watchdog/error-recovery state
  machines, FPGA-manager reporting, and UIO interrupt enable/disable/wait/
  timeout/hangup via pipe, socketpair and FIFO stand-ins). Fixture tests are
  not hardware.
- Board-verified (2026-12-26 / 2026-12-30, with FPGA configuration performed
  manually over JTAG via `quartus_pgm`): `/sys/class/uio` `ghrd-bram` and
  `ingrid-mbox` (both legacy IRQ-less polling fallback and live Linux
  GIC/`uio_pdrv_genirq` SPI `43` interrupt delivery on the patched DTB:
  `mbox notify-wait`/`notify-ack`, `boot run --wait-mode irq|auto`), `/dev/mem`
  bridge/LED/SYSID, `core release`, repeatable warm core restart
  (`core restart --hold` with BRAM preservation, 5× consecutive
  `core restart --auto-resume` payload switches, and `core restart-timeout`
  read/write/restore — resetting only the soft-core subsystem, distinct from
  FPGA reconfiguration), and end-to-end Zig `uart-payload` TX + `payload`
  boot handoff at 50 MHz (`docs/history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md`).
- **Pending / not implemented on DE10-Nano hardware:** Rust-controlled FPGA
  programming (no SD-card writes, FPGA programming, SSH, or networking were
  added; FPGA reconfiguration remains manual over JTAG), fabric UART RX board
  validation, dedicated live-board RV64M and CLINT IRQ payload runs, and
  live-board fault injection of stalled-target watchdog recovery (`core restart-clear`).
