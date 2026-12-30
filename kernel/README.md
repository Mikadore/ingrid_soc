# Ingrid S-Mode (`satp=Bare`) Zig Kernel

`kernel/` is a standalone freestanding **Zig `0.17.1`** **RV64IMAC + `Zbb` +
`Zicntr`** Supervisor-mode (`satp=Bare`, no MMU) kernel built with
`.code_model = .medium` (`medany` zero-extended addressing) and audited through
Ingrid's typed Python + Ninja build graph (`ingrid-kernel` / `test-kernel-host`,
statically enforcing `--privilege s`: zero `mret`, zero M-mode CSRs outside
the 8 B `.text.smode_neg_test` probe section). It is staged into the **64 MiB
DDR3 payload window** `[0x8000_0000, 0x8400_0000)` (HPS physical
`0x3000_0000..0x33FF_FFFF` via UIO `ingrid-ddr`) by
`ingrid-hps boot run --mode s` and launched in S-mode by the resident M-mode
monitor in uncached BRAM `[0x0000_0000, 0x0000_4000)` after
`CACHE_CTRL.CMD.INVAL_ALL`.

See [Supervisor Mode (`satp=Bare`), Resident M-Monitor & M→S Event Queue](../docs/features/s-mode-and-monitor.md)
for the full privilege, PMP, SBI, and `m2s_events` contract.

## Capabilities (S-Mode `satp=Bare` + `Zicntr`/`C`/`Zbb`/`A`)

| Subsystem | Scope | Module(s) |
|---|---|---|
| **S-Mode Boot & `satp=Bare` Verification** | Validates `a0`/`a1`/`a2` (`HANDOFF`/`MAILBOX`/`M2S_EVENTS`), verifies `satp == 0` and non-Bare writes ignored, clears `.bss`, runs boot self-tests (`SBI_FID_PING`, delegated U-mode `ECALL` cause 8 + `sscratch` swap + `sret`, negative M-CSR `mhartid` cause 2, negative PMP-denied `boot`/`mbox`/`clint` cause 5, negative MMIO `LR.D`/`AMOADD.D` cause 5/7, `Zicntr` `cycle`/`instret`/`time`, `C`, `Zbb`, and DDR3 `LR`/`SC`/`AMO`) | `main.zig`, `arch.zig`, `sbi.zig`, `handoff.zig`, `fmt.zig` |
| **Memory Ownership** | Top-of-DDR 8 KiB stack, 64 B canary stack guard, ~63.9 MiB `FixedBufferAllocator` DDR heap, single-init volatile handles (`HandoffView`, `ResultWriter`, `m2s_events`, `SharedRegion` with exclusive `split()`) | `link.ld`, `mem.zig` |
| **Panic & Logging** | 50 MHz CLINT `MTIME` (via SBI) timestamps, `std.log` backend (`std_options.logFn`), custom `std.debug.FullPanic` handler with re-entrancy guard + headless `RESULT` BRAM crash evidence (`INGRIDER` + `ra` + `flags`/`sp`) + UART report | `clint.zig`, `log.zig`, `panic.zig` |
| **S-Mode Traps & SBI Mediation** | Full 288 B 31-GPR + S-CSR `TrapFrame`, 4 B-aligned Direct-mode `stvec` (`trapEntry` with U↔S `sscratch` swap and `sret`), static handler table (`on_timer`, `on_software`, `on_external`, `on_ecall`, `on_exception`), S→M `ecall` SBI (`PING`, `GET_TIME`, `SET_TIMER`, `NOTIFY_HPS`, `GET_MONITOR_STATS`) | `trap.zig`, `sbi.zig`, `arch.zig`, `clint.zig`, `mailbox.zig` |
| **M→S Event Queue (`m2s_events`)** | Exclusive `SharedRegion` attachment to `0x4800..0x4FFF` (128 B `INGRM2S1` header, 16×64 B SPSC slots, 896 B `USB_TX_BUF`), coalesced `IPC_DOORBELL_EPOCH` wakeups, `EVENT_USB_TX_DATA (2)` defensive validation + FNV-1a 64-bit checksum → `OP_EVT_USB_TX_DONE (0x8003)`, and `EVENT_UART_RX (3)` ring forwarding | `m2s_events.zig`, `ipc_v2.zig`, `main.zig` |
| **Tickless S-Timer & Bidirectional IPC v2** | 16-slot `TimerQueue` backed by `SBI_FID_SET_TIMER` (`STIP`) + race-free `SIE=0 -> check -> wfi -> SIE=1` idle loop; exclusive HPS↔S-kernel `0x5000..0x7FFF` 4-ring `INGRIPC1` v2 channel (`PING`/`ECHO`/`GET_STATS`/`TEST_CALL_HPS`, `EVT_BOOT_READY`/`EVT_HEARTBEAT`/`EVT_HOST_CALL_DONE`/`EVT_USB_TX_DONE`, `HOST_ECHO`/`HOST_GET_TIME`) | `timer.zig`, `ipc_v2.zig`, `main.zig` |

## Split 32 KiB Uncached BRAM + 64 MiB DDR3 Ownership Map

All platform addresses come from `build.py` (`PlatformMapConfig`) via the
generated `build/generated/ingrid_platform.zig` and `ingrid_platform.ld` files.

### Uncached Dual-Port BRAM (`0x0000_0000` – `0x0000_7FFF`, 32 KiB)

| Range | Size | Owner / Access | Purpose |
|---|---:|---|---|
| `0x0000_0000` – `0x0000_3FFF` | 16 KiB | Resident bootloader & M-mode monitor (PMP M-only) | Preserved untouched for S-mode SBI/IRQ mediation & warm restarts |
| `0x0000_4000` – `0x0000_403F` | 64 B | `HandoffView` (volatile read-only) | Bootloader `INGRIDHO` handoff record |
| `0x0000_4040` – `0x0000_407F` | 64 B | `ResultWriter` (volatile write) | `INGRIDOK`/`INGRIDER` magic, heartbeat counter, panic `ra`/`flags`, plus `RESULT+0x20..0x38` DDR3 evidence (PC, SP, >128 KiB heap proof, `ddr_size`) |
| `0x0000_4800` – `0x0000_4FFF` | 2 KiB | `m2s_events.Consumer` (`SharedRegion`) | M-monitor → S-mode SPSC event queue (`INGRM2S1` 128 B header + `16 × 64 B` slots + 896 B `USB_TX_BUF` at `0x4C80`) |
| `0x0000_5000` – `0x0000_507F` | 128 B | `ipc_v2.Channel.hdr` (`SharedRegion`) | `INGRIPC1` v2 header, 4 ring offsets, rx/tx/err/dropped/late counters |
| `0x0000_5080` – `0x0000_587F` | 2 KiB | `ipc_v2.Channel.h2f_req` (`SharedRegion`) | HPS → Kernel request ring (`8 × 256 B`, 32 B header + 224 B payload) |
| `0x0000_5880` – `0x0000_607F` | 2 KiB | `ipc_v2.Channel.f2h_rsp` (`SharedRegion`) | Kernel → HPS reply ring (`8 × 256 B`, replies to `h2f_req`) |
| `0x0000_6080` – `0x0000_687F` | 2 KiB | `ipc_v2.Channel.f2h_req` (`SharedRegion`) | Kernel → HPS request + event ring (`8 × 256 B`, 2 slots reserved for requests) |
| `0x0000_6880` – `0x0000_707F` | 2 KiB | `ipc_v2.Channel.h2f_rsp` (`SharedRegion`) | HPS → Kernel reply ring (`8 × 256 B`, replies to `f2h_req`) |
| `0x0000_7080` – `0x0000_7FFF` | 3,968 B | Unallocated `handles.ipc` tail | Reserved for future bulk/DMA/console shared buffers |

### DDR3 Main Memory (`0x8000_0000` – `0x83FF_FFFF`, 64 MiB Core Alias ↔ HPS `0x3000_0000` – `0x33FF_FFFF`)

| Range | Size | Owner / Access | Purpose |
|---|---:|---|---|
| `0x8000_0000` – `__bss_end` | ~24 KiB | Kernel image (`-mcmodel=medium`) | `.text.entry`, `.text`, `.rodata`, `.data`, `.bss` |
| `_kernel_heap_start` – `0x83FF_DFC0` | ~63.96 MiB | `KernelHeap` (`FixedBufferAllocator`) | Kernel-private DDR3 heap (`std.mem.Allocator`, including >128 KiB boot self-test) |
| `0x83FF_DFC0` – `0x83FF_DFFF` | 64 B | `StackGuard` (8 sentinel `u64`s) | Software stack-overflow canary band |
| `0x83FF_E000` – `0x83FF_FFFF` | 8 KiB | Kernel stack (`_kernel_stack_top = 0x8400_0000`) | 16-byte-aligned S-mode kernel stack |

## Build, Test & Hardware Commands

```bash
# Build all firmware including build/kernel/kernel.bin + strict S-mode RV64IMAC+Zbb audit
uv run ingrid build firmware

# Run Zig host unit tests (clint, handoff, mem, fmt, log, panic, trap, timer, m2s_events, ipc, ipc_v2)
ninja -f build/build.ninja test-kernel-host

# Run fast Verilator S-mode boot + timer/WFI + USB_TX_DATA + IPC v2 + @panic sim
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_boot_slice_sim --test-module test_ingrid_kernel_boot

# Run full Rust Tokio async IPC v2 + m2s_events USB_TX_DATA <-> S-mode Zig kernel E2E suite
uv run ingrid test hps-sim

# Boot in S-mode on live DE10-Nano (after explicit JTAG SOF load + ghrd bridge enable)
scp build/kernel/kernel.bin de10nano:/tmp/kernel.bin
ssh de10nano 'sudo /tmp/ingrid-hps core restart --auto-resume && sudo /tmp/ingrid-hps boot run --mode s --payload /tmp/kernel.bin --timeout 5'
```

## Extension Seams & Concrete Next Tasks

The baseline leaves clean, decoupled seams for independent follow-on tasks:

1. **HPS Rust CLI IPC subcommands & Tokio daemon routing (`hps/cli/`):** expose the implemented `ingrid-hps` bidirectional IPC v2 transport (`protocol/ipc.rs`) and Tokio async driver (`async_ipc.rs`) as CLI commands and daemon services.
2. **Physical-frame allocator (`kernel/src/frame_alloc.zig`):** implement the stubbed 4 KiB page-frame allocator over DDR3 (`platformDdrRange()`) against the host contract suite (`zig build test-frame-alloc`, `zig build check-frame-alloc-freestanding`); see [Physical-Frame Allocator Exercise](../docs/features/frame-allocator-exercise.md).
3. **Interactive UART console / debug shell:** feed the ISR-driven `uart_rx_ring` into a line editor and command table (`mem`, `timers`, `uptime`, `ipc`, `panic-test`).
4. **Protected U-mode task launch + PMP confinement:** build on the core's M/U privilege modes and 8-entry PMP (`pmpcfg0`/`pmpaddr0..7`) + `trap.setEcallHandler(...)` (cause 8) to launch isolated user code and dispatch syscalls.
