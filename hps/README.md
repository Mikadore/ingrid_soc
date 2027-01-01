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
    backend (`sim`), composable protocols (`Mailbox`, `Bram`, `Ddr`,
    `CacheCtrl`, `boot::execute`), and the `IngridHps` facade.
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
  - `src/protocol/bram.rs` — 32 KiB shared BRAM handoff record, RESULT
    evidence area, and bounded handoff wait (`0x4000..0x7FFF` alongside
    `m2s_events` and IPC v2).
  - `src/protocol/m2s.rs` — resident M-mode monitor -> S-mode kernel event
    queue (`0x4800..0x4FFF`, `INGRM2S1` header + 16 × 64 B SPSC slots +
    896 B uncached `USB_TX_BUF` + FNV-1a 64-bit checksum verification).
  - `src/protocol/ddr.rs` — 64 MiB DDR3 main-memory staging/readback
    verification (`0x8000_0000..0x83FF_FFFF` <-> HPS phys
    `0x3000_0000..0x33FF_FFFF`) supporting UIO `ingrid-ddr` (`UIO_MEM_PHYS`
    noncached mmap) and explicit `/dev/mem` (`O_SYNC` multi-page mmap + ARM
    `dmb sy`) fallback.
  - `src/protocol/cache_ctrl.rs` — `ingrid_cache_ctrl` (`0xFF20_9000`, UIO
    `ingrid-cache`) identity/capabilities (`HAS_CACHE_STORAGE=1`, 16 KiB
    direct-mapped write-through L1), live status/dirty-bank observation, `DRAIN`/`DRAIN_FORCE`/`INVAL_ALL`
    maintenance commands, and sticky `ERR_CLEAR` recovery.
  - `src/protocol/boot.rs` — docs/19 §6.5 ordering + DDR3 active-payload
    ownership guard (`execute`, `execute_with_mode`, `check_staging_ownership`,
    and low-level `send_request_without_staging` for `PAYLOAD_ACTIVE` tests).
  - `src/ghrd.rs` — `GhrdHardware` bridge/LED/SYSID helpers plus
    `BringupControl<B>` for `ingrid_bringup` (`0xFF20_7000..0xFF20_703F`)
    core release, warm restart (`AUTO_RESUME=0/1`), 4-bit Gray-coded
    `DrainStage` decoding (`0..10`, including `BarrierCacheCtrl`, `DrainDdr`,
    `InvalCache`, `HoldReset`), watchdog timeout configuration, and sticky
    error recovery (`ERR_TIMEOUT`/`ERR_OVERLAP`).
  - `src/linux/` — private Linux adapters: UIO discovery/mmap and interrupt
    control/wait, `/dev/mem` single-page GHRD bridge/reset primitives and
    multi-page `O_SYNC` non-cached DDR3 fallback (`DevMem::map_region`), and
    read-only FPGA manager/configfs overlay detection. They are not exposed
    directly to CLI callers.
  - `src/irq.rs` — `IrqWaiter` event-source trait and typed UIO IRQ results.
  - `tests/verilator_e2e.rs` — library end-to-end tests spawning
    `INGRID_SIM_BIN` (cleanly skipped when unset). With
    `INGRID_SIM_COSIM=1`/`INGRID_SIM_EXTRA_ARGS=--cosim` the same suite asserts
    through `OP_GET_COSIM_STATS` that the Spike addon verified a non-zero number
    of retired instructions with zero architectural mismatches; it also runs the
    `--cosim-inject-mismatch` negative self-test.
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
- `Mmio` explicit volatile 8/16/32/64-bit and bulk byte accesses with
  bounds/alignment checks and `dmb sy`/compiler barriers; 64-bit helpers are
  two ordered 32-bit transactions (little-endian low/high), never assumed
  atomic. Views obtained from a library mapping share ownership of the live
  mapping, so cloning one (including moving it out of `Bram`/`Ddr`/`Mailbox`/
  `CacheCtrl`) cannot outlive the mapping; the only raw-pointer constructor
  (`Mmio::from_raw`) is `unsafe` and documents its caller-owned-lifetime
  invariant;
- `UioDevice`/`UioMap`/`MapPlan` metadata and planning primitives;
- `GhrdHardware` bridge/reset primitives and `BringupControl<B>`
  core-release/warm-restart/watchdog primitives (`RestartStatus`,
  `DrainStage`, `CoreRestartOptions`, `CoreRestartOutcome`,
  `RestartClearOutcome`) for the reviewed GHRD bring-up window;
- composable protocols `Mailbox` (`HpsNotifyStatus`, `HpsNotifyEvent`,
  `WaitMode`, `WaitStrategyUsed`), `Bram` (32 KiB handoff/result/IPC v2),
  `Ddr` (`DdrAccessMode`, `DdrSelector`, `DdrTransport`, strict core<->HPS
  translation and uncached staging/verification), `CacheCtrl` (`CacheCaps`,
  `CacheStatus`, `CacheWindowInfo`, `CacheErrorMask`, `CacheMaintOutcome`),
  `BootOptions`, `check_staging_ownership`, `boot_execute`,
  `boot_execute_with_mode`, and `boot_send_request_without_staging`;
- `IngridHps` facade returning typed results for UIO, 32 KiB BRAM playground,
  64 MiB DDR3 inspection/read/write/verify, `ingrid_cache_ctrl`
  info/status/drain/invalidate/error-clear, mailbox status/info/notify-wait/ack,
  DDR-staged boot run (IRQ-assisted or polled, guarded against overwriting an
  active payload), GHRD bridge/LED/core release & warm-restart controls, FPGA
  manager/overlay inspection, and UIO interrupt control/wait.

Linux UIO, `/dev/mem`, FPGA manager/configfs overlay, bridge controls and
resets are implemented behind these APIs. The CLI is the first thin client:
it parses options, calls the library and prints typed results.

## Architecture & UML Diagrams

### `ingrid-hps` Crate Class Structure

```mermaid
classDiagram
    class IngridHps {
        +new() IngridHps
        +connect_sim(socket) IngridHps
        +with_backend(backend) IngridHps
        +boot_run(opts) BootRunOutcome
        +core_reboot(opts) CoreRebootReport
        +core_restart(opts) CoreRestartOutcome
        +cache_drain(force) CacheMaintOutcome
        +cache_invalidate() CacheMaintOutcome
        +open_ipc() IpcTransport
    }

    class HardwareBackend {
        <<trait>>
        +open_bram() Mmio
        +open_ddr() Ddr
        +open_mailbox() Mailbox
        +open_cache_ctrl() CacheCtrl
        +open_bringup() BringupControl
        +open_uio_irq(name) IrqWaiter
        +clock() WaitClock
    }

    class LinuxBackend {
        -sysfs_root PathBuf
        -dev_root PathBuf
        -dev_mem PathBuf
    }

    class SimBackend {
        -client SimClient
        -clock_cfg SimClockConfig
    }

    class WaitClock {
        <<trait>>
        +now_ns() u64
        +sleep_ms(ms) void
    }

    class Mmio {
        +read32(off) u32
        +write32(off, val) void
        +read64(off) u64
        +write64(off, val) void
    }

    class BringupControl~B~ {
        +status() RestartStatus
        +release() void
        +restart(opts) CoreRestartOutcome
        +clear_errors(mask) RestartClearOutcome
    }

    class Mailbox {
        +info() MboxInfo
        +status() MboxStatus
        +ring_doorbell(staging) void
        +wait_result_with_mode(seq, mode) CoreStatus
        +acknowledge_hps_notify() HpsNotifyStatus
    }

    class Ddr {
        +stage_bytes(core_addr, data) void
        +verify_bytes(core_addr, data) DdrVerifyResult
        +stage_opensbi_segments(segs) void
    }

    class CacheCtrl {
        +caps() CacheCaps
        +status() CacheStatus
        +drain(force) CacheMaintOutcome
        +invalidate_all() CacheMaintOutcome
        +clear_errors(mask) void
    }

    class BootMode {
        <<enumeration>>
        Machine
        Supervisor
        OpenSbi
    }

    class IpcTransport {
        +send_request(msg) void
        +poll_response() Option~IpcMessage~
        +poll_event() Option~IpcMessage~
    }

    class AsyncIpc {
        +spawn(transport, irq_waiter, handler) AsyncIpcClient
    }

    IngridHps --> HardwareBackend
    HardwareBackend <|.. LinuxBackend
    HardwareBackend <|.. SimBackend
    HardwareBackend ..> WaitClock
    IngridHps ..> BringupControl~B~
    IngridHps ..> Mailbox
    IngridHps ..> Ddr
    IngridHps ..> CacheCtrl
    IngridHps ..> BootMode
    IngridHps ..> IpcTransport
    BringupControl~B~ --> Mmio
    Mailbox --> Mmio
    Ddr --> Mmio
    CacheCtrl --> Mmio
    IpcTransport --> Mmio
    IpcTransport --> Mailbox
    AsyncIpc --> IpcTransport
```

### Triple-Stage OpenSBI Boot & Warm-Reboot Sequence

```mermaid
sequenceDiagram
    participant CLI as ingrid-hps CLI
    participant BU as BringupControl (ingrid_bringup)
    participant DDR as Ddr (ingrid-ddr 64 MiB)
    participant MBOX as Mailbox (ingrid-mbox + UIO IRQ)
    participant BL as BRAM Bootloader (0x0000)
    participant SBI as OpenSBI fw_jump (0x8000_0000)
    participant K as Zig S-Mode Kernel (0x8020_0000)

    CLI->>CLI: validate_ddr_segments (bounds, 4 KiB align, zero overlap)
    CLI->>BU: core restart --hold (quiesce, barriers, DDR drain, L1 inval, hold reset)
    BU-->>CLI: CORE_HELD = 1, RESTART_EPOCH++
    CLI->>DDR: Stage fw_jump.bin @ 0x8000_0000 + readback verify
    CLI->>DDR: Stage ingrid.dtb @ 0x801F_0000 + readback verify
    CLI->>DDR: Stage kernel-opensbi.bin @ 0x8020_0000 + readback verify
    CLI->>BU: core release (CONTROL.CORE_RELEASE = 1)
    CLI->>MBOX: open_uio_irq(ingrid-mbox) and wait CORE_READY
    CLI->>MBOX: Stage ENTRY_PC=0x8000_0000, REQ_META(CMD_BOOT, BOOT_FLAG_OPENSBI, seq)
    CLI->>MBOX: Ring DOORBELL (32-bit write last)
    MBOX->>BL: irq_external (MEIP via PLIC / crosser)
    BL->>BL: CACHE_CTRL.CMD.INVAL_ALL, disarm CLINT, clear PMP/CSRs
    BL->>MBOX: Publish HANDOFF, CORE_STATUS=ACCEPTED, ACK(seq), HPS_NOTIFY
    MBOX-->>CLI: GIC SPI 43 UIO wake (W1C + readback + dmb sy)
    BL->>SBI: fence.i + M-mode jump (a0=0, a1=0x801F_0000, a2=0)
    SBI->>SBI: Parse FDT, init Ingrid UART/CLINT/IPI/Reset/PLIC, lock 5/8 PMP
    SBI->>K: MRET to S-mode @ 0x8020_0000 (a0=0, a1=0x801F_0000)
    K->>K: DBCN banner, FDT parse, PLIC Context 1 SEIP, IPC v2 ready
```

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
ingrid-hps ... ddr info [--device NAME] [--map INDEX] [--dev-mem]
ingrid-hps ... ddr read --offset OFFSET [--width 8|16|32|64] [--count N] [--dev-mem]
ingrid-hps ... ddr write --offset OFFSET --value VALUE [--width 8|16|32|64] [--dev-mem]
ingrid-hps ... ddr verify --payload FILE [--base 0x80000000] [--dev-mem]
ingrid-hps ... cache info [--device NAME]
ingrid-hps ... cache status [--device NAME]
ingrid-hps ... cache drain [--device NAME] [--force] [--timeout MS]
ingrid-hps ... cache invalidate [--device NAME] [--timeout MS]
ingrid-hps ... cache clear-errors [--device NAME] [--overlap] [--timeout] [--protocol] [--unmapped]
ingrid-hps ... mbox info [--device NAME]
ingrid-hps ... mbox status [--device NAME]
ingrid-hps ... mbox notify-status [--device NAME]
ingrid-hps ... mbox notify-ack [--device NAME]
ingrid-hps ... mbox notify-wait [--device NAME] [--timeout MS] [--clear-first] [--no-ack]
ingrid-hps ... mbox send-event [--event-id ID|usb-tx-data] [--usb-tx-data TEXT] [--buf-offset OFF] [--len N] [--cookie N]
ingrid-hps ... ipc status [--bram-device NAME] [--mbox-device NAME]
ingrid-hps ... ipc usb-tx --data TEXT [--buf-offset OFF] [--cookie N] [--timeout MS]
ingrid-hps ... ipc smoke [--echo TEXT] [--usb-tx-data TEXT] [--buf-offset OFF] [--cookie N] [--timeout MS]
ingrid-hps ... boot run --payload FILE [--base BASE] [--entry ENTRY] [--seq N] [--timeout MS] [--wait-mode auto|irq|poll] [--mode m|s]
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
ingrid-hps core reboot (--payload FILE | --no-stage --img-len BYTES) [--base ADDR] [--entry-pc ADDR] [--mode m|s] [--wait-mode auto|irq|poll] [--timeout-ms MS] [--hw-timeout-cycles N] [--dev-mem]
ingrid-hps core reboot --mode opensbi --opensbi FW.bin --dtb INGRID.dtb --payload KERNEL.bin [--opensbi-addr ADDR] [--dtb-addr ADDR] [--kernel-addr ADDR] [--wait-mode auto|irq|poll] [--timeout-ms MS] [--hw-timeout-cycles N] [--dev-mem]
```

`--sysfs-root` / `INGRID_SYSFS_ROOT` and `--dev-root` / `INGRID_DEV_ROOT`
select fixture roots for host checks. `--sim-socket <PATH>` /
`INGRID_SIM_SOCKET` connects the CLI to a running Verilator fabric simulator
(`build/sim/verilator-hps/ingrid_fabric_sim`) through `SimBackend` instead of
Linux UIO/`/dev/mem`. `INGRID_DEV_MEM` selects the physical memory node for the
temporary `ghrd`/`core` commands (default `/dev/mem`).
UIO devices are discovered by sysfs name (`ghrd-bram`, `ingrid-mbox`,
`ingrid-cache`, `ingrid-ddr`) and never guessed by `/dev/uioN` index. `bram`
defaults to `ghrd-bram` map 0; `mbox` defaults to `ingrid-mbox`; `cache`
defaults to `ingrid-cache`; `ddr` defaults to `ingrid-ddr` (auto-falling back
to `/dev/mem` `O_SYNC` if the UIO node is absent, or explicitly forced via
`--dev-mem`). BRAM commands verify the reviewed GHRD 32 KiB window
(`0xff220000..0xff227fff`, 32 KiB) before mapping, and DDR commands verify the
64 MiB carveout (`0x30000000..0x33ffffff`).

Mailbox-preserved ordering rules (docs/19 §6.5) and DDR3 ownership guard:
- Before staging into DDR3, `boot::check_staging_ownership` / `IngridHps::boot_run`
  inspects `ingrid_bringup` (`core_held`, `released`, `restart_busy`, pending
  restart errors) and `ingrid_mailbox` (`core.ready`, `core.busy`,
  `irq.pending`, `core.result == Accepted`) and refuses with a typed
  `BootError::StagingRefused(StagingGuardReason)` instructing `core restart`
  whenever DDR3 is owned by a running payload or the bootloader is not idle.
  Low-level `boot::send_request_without_staging` /
  `IngridHps::boot_send_doorbell_only` preserves the explicit doorbell-only
  test path for `BOOT_REASON_PAYLOAD_ACTIVE` without touching DDR3.
- Ordered staging sequence: verify mailbox `ID` -> ownership guard -> stage
  payload into DDR3 (`0x8000_0000..0x83FF_FFFF` <-> HPS phys
  `0x3000_0000..0x33FF_FFFF`) and verify byte-for-byte readback through the
  same uncached mapping -> write mailbox staging fields (two ordered 32-bit
  stores each) and verify readback -> ring doorbell last (one 32-bit store) ->
  wait with a real mandatory deadline and sequence match -> read bootloader
  `HANDOFF` (`0x4000`) and `RESULT` (`0x4040`) in uncached 32 KiB BRAM.
- All accesses go through bounded volatile MMIO; UIO mappings are `MAP_SHARED`
  non-cached via Linux `UIO_MEM_PHYS` (`pgprot_noncached`), the `/dev/mem` DDR3
  fallback opens with `O_SYNC`, and `Mmio` adds explicit ARM `dmb sy` memory
  barriers.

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
uv run ingrid build hps-sim-cosim  # + opt-in Spike tandem lockstep addon (toolchain/install-spike.sh)
uv run ingrid test hps-sim-cosim   # same E2E suites with --cosim and cosim-stats assertions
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
  --bootloader build/sw/bootloader/bootloader.bin \
  --ddr-wait-cycles 2 --ddr-read-latency 3 &

export INGRID_SIM_SOCKET=/tmp/ingrid.sock
cargo run --locked --bin ingrid-hps -- cache info
cargo run --locked --bin ingrid-hps -- ddr info
cargo run --locked --bin ingrid-hps -- core status
cargo run --locked --bin ingrid-hps -- core release
cargo run --locked --bin ingrid-hps -- mbox status
cargo run --locked --bin ingrid-hps -- boot run --payload build/sw/ddr-proof/ddr-proof.bin --wait-mode irq
cargo run --locked --bin ingrid-hps -- cache drain --force
cargo run --locked --bin ingrid-hps -- core restart --auto-resume
cargo run --locked --bin ingrid-hps -- boot run --payload build/sw/uart-payload/uart-payload.bin --wait-mode irq
```

Hardware validation boundary:
- **Verified by `SimBackend` + `verilator_e2e` / `verilator_cli_e2e`:** the real
  Rust HAL, `Mmio`, `Bram`, `Ddr`, `CacheCtrl`, `Mailbox`, `BringupControl`,
  `boot::execute_with_mode`, Tokio `AsyncIpc`, and `ingrid-hps` CLI talking to
  real RTL (Spade RV64IM core + `ingrid_cache_l1_v0`, `ingrid_spade_core_wrapper`,
  `ingrid_bringup` 4-bit `drain_stage`, `ingrid_cache_ctrl`, `ingrid_mailbox`,
  `ingrid_uart`, `ingrid_clint`, 32 KiB dual-port shared BRAM) plus the shared
  64 MiB behavioral `DdrMemoryModel` and real linked Zig firmware
  (`bootloader.bin`, `payload.bin`, `uart-payload.bin`, >128 KiB
  `ddr-proof.bin`, and DDR-linked `kernel.bin` with bidirectional BRAM IPC v2),
  including `uio_pdrv_genirq` level-IRQ / `UIO_IRQ_NONE` fallback semantics,
  ownership-guard refusal, reject recovery, warm restart (`--hold` &
  `--auto-resume`) with BRAM+DDR persistence under stalled DDR, and UART TX
  serial output.
- **Not verified by simulation (DE10-Nano hardware required):** hard ARM Cortex-A9
  HPS peripherals, real Cyclone V SDRAM controller (`f2h_sdram0`) and U-Boot
  `applycfg` lifecycle, SoCFPGA lightweight bridge / L3 remap / SYSID / LED PIO
  (`ghrd *`), explicit Linux `/dev/mem` `O_SYNC` DDR mapping (`ddr --dev-mem`),
  Linux `fpga_manager` / configfs overlays, real kernel `uio_pdrv_genirq`
  / GIC SPI 43 / DTB bindings, Quartus QSys interconnect timing closure, and
  board I/O pins. `SimBackend` explicitly rejects `ghrd *`, `ddr --dev-mem`,
  `fpga_managers`, and `overlay_endpoint_available` with
  `BackendError::HardwareRequired` instead of faking SoCFPGA bridge registers.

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

1. Update the board's boot artifacts (`soc_system.rbf`, DTB with
   `kernel-de10-nano-ddr-cache.patch`, and `boot.scr` running `fpga load` +
   `bridge enable 2` so U-Boot releases LWHPS2FPGA only while unconditionally
   executing `fpgaport_rst = 0x1FF` and `f2sdram` `applycfg` before Linux), or
   flash the newly built image manually, then reboot. A build never writes an
   SD card or programs the FPGA.
2. Verify the kernel command line includes `uio_pdrv_genirq.of_id=uio_pdrv_genirq`
   and all four UIO bindings exist (`/sys/class/uio/` names `ghrd-bram`,
   `ingrid-mbox`, `ingrid-cache`, `ingrid-ddr`) with `0x30000000..0x33ffffff`
   excluded from Linux system RAM (`/reserved-memory` `no-map`).
3. Copy the ARM Cortex-A9 binary manually (`scp build/hps/ingrid-hps`), verify
   bridge/SYSID (`ghrd status`) and `cache info` / `ddr info`.
4. Confirm UIO maps and exercise BRAM and DDR3 as root (`uio list/show`,
   `bram info`, `ddr info`, `cache info`). Do not touch fabric registers until
   the matching bitstream is configured and bridges are enabled.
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
  `ERR_TIMEOUT`, `ERR_OVERLAP`, `STALL_ACTIVE`, 4-bit `FAULT_STAGE` and
  `LIVE_STAGE` `0..10`, `FSM_STATE`), `RESTART_TIMEOUT`, and `RESTART_EPOCH`.
- `core release` writes `CONTROL.CORE_RELEASE` and verifies synchronized
  `CORE_RELEASED`; it refuses to release while `RESTART_BUSY` or sticky
  `ERR_TIMEOUT` is active.
- `core restart [--hold|--auto-resume] [--timeout-ms MS] [--hw-timeout-cycles N]`
  performs an HPS-requested warm core restart: quiesces the core's Avalon-MM
  master (including any stalled/delayed DDR transaction), executes the 5-slave
  low-bus write-commit barrier (`BRAM`, `MBOX`, `UART`, `CLINT`, `CACHE_CTRL`),
  runs platform DDR drain (`DRAIN_DDR`) and `ingrid_cache_l1_v0` invalidation
  (`INVAL_CACHE`) without resetting `mm_interconnect_0`, `onchip_memory2_0`,
  `ingrid_cache_l1_v0`, or DDR3, synchronously soft-resets the core, UART,
  CLINT, `ingrid_cache_ctrl`, and mailbox, and either holds the core in reset
  (`--hold`, `AUTO_RESUME=0`) or resumes from PC `0x0000` (`--auto-resume`,
  `AUTO_RESUME=1`, default). It verifies `RESTART_EPOCH` increments and the
  expected `CORE_HELD`/`CORE_RELEASED` state is reached within `--timeout-ms`.
- `core restart-clear [--timeout] [--overlap]` writes W1C bits in
  `RESTART_STATUS` to clear sticky `ERR_TIMEOUT` (unblocking a stalled
  sequencer once `STALL_ACTIVE` drops to `0`) and/or `ERR_OVERLAP`.
- `core restart-timeout [--cycles N]` reads or programs the 50 MHz hardware
  quiesce watchdog cycle threshold (`0` disables the watchdog; default
  `5_000_000`, 100 ms).
- `core reboot (--payload FILE | --no-stage --img-len BYTES) [--mode m|s] ...`
  and `core reboot --mode opensbi --opensbi FW.bin --dtb INGRID.dtb --payload KERNEL.bin ...`
  perform a single unified, idempotent DDR-safe warm core reset and DDR boot
  from any core state (held, bootloader idle, running M-mode, or running
  S-mode): pre-validates the DDR boot range (`InvalidBootRange`) before
  touching reset registers, runs `core restart --hold` (reporting typed
  `DrainStage` timeouts on stall without releasing the core), stages &
  verifies `[base, base+len)` in DDR while the core is held in reset (or
  verifies DDR readability with zero DDR writes under `--no-stage` for
  `--mode m` / `--mode s`; `--no-stage` is intentionally rejected for
  `--mode opensbi` because upstream OpenSBI `fw_jump.bin` mutates `.data` and
  patches the DTB in place), releases the core, waits for
  `CORE_STATUS.CORE_READY` (`Mailbox::wait_ready_with_mode`), and executes the
  ordered mailbox boot handoff.

## FPGA manager behind the API

`IngridHps::fpga_managers()` reads Linux `/sys/class/fpga_manager/fpgaN`
(`name`, `state`) and `overlay_endpoint_available()` reports whether
`/sys/kernel/config/device-tree/overlays` exists. docs/05 records the pinned
kernel's configfs overlay limitation. This is a library primitive; no CLI
command, SSH, networking, or hardware load is added in this migration.

## Verification limits and scope

- Automated coverage: `cargo test --workspace --locked` runs the library's
  hardware-independent behavioral tests (UIO fixtures, temp-file mmap, MMIO
  bounds/ordering, 32 KiB BRAM handoff/result/IPC v2, 64 MiB DDR3 translation/
  staging/verification and `O_SYNC` `/dev/mem` fallback, `ingrid_cache_ctrl`
  capabilities/drain/invalidate/error-clear, mailbox sequencing/errors,
  `HPS_NOTIFY` W1C readback & race-free UIO IRQ wait/fallback, boot ordering
  and active-payload ownership guard, GHRD helpers, `BringupControl` 4-bit
  `DrainStage` warm-restart/watchdog/error-recovery state machines,
  FPGA-manager reporting, and UIO interrupt enable/disable/wait/timeout/hangup
  via pipe, socketpair and FIFO stand-ins). Fixture tests are not hardware.
- Board-verified (2026-12-26 / 2026-12-30 on the prior 128 KiB BRAM baseline,
  with FPGA configuration performed manually over JTAG via `quartus_pgm`):
  `/sys/class/uio` `ghrd-bram` and `ingrid-mbox` (both legacy IRQ-less polling
  fallback and live Linux GIC/`uio_pdrv_genirq` SPI `43` interrupt delivery on
  the patched DTB: `mbox notify-wait`/`notify-ack`, `boot run --wait-mode
  irq|auto`), `/dev/mem` bridge/LED/SYSID, `core release`, repeatable warm core
  restart (`core restart --hold` with BRAM preservation, 5× consecutive
  `core restart --auto-resume` payload switches, and `core restart-timeout`
  read/write/restore — resetting only the soft-core subsystem, distinct from
  FPGA reconfiguration), and end-to-end Zig `uart-payload` TX + `payload`
  boot handoff at 50 MHz (`docs/history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md`).
- **Pending / not yet verified on DE10-Nano hardware:** live board execution
  with the new split 32 KiB BRAM / 64 MiB DDR3 bitstream (`f2h_sdram0`,
  `ingrid-ddr`, `ingrid-cache`, U-Boot `boot.scr` compressed `.rbf` +
  `bridge enable 2` `applycfg`), Rust-controlled FPGA programming (no SD-card
  writes, FPGA programming, SSH, or networking were added), fabric UART RX
  board validation, dedicated live-board RV64M and CLINT IRQ payload runs, and
  live-board fault injection of stalled-target watchdog recovery (`core restart-clear`).
