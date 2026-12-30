# Ingrid RV64IM Zig Kernel (Minimal Baseline)

`kernel/` is a standalone freestanding **Zig `0.17.1`** RV64IM kernel project
built and audited through Ingrid's typed Python + Ninja build graph
(`ingrid-kernel` / `test-kernel-host`). It is staged into the 96 KiB payload
window `[0x8000, 0x20000)` by `ingrid-hps boot run` and launched by the
resident bootloader in `[0x0000, 0x4000)`.

## Capabilities (Milestones 1–6)

| Milestone | Scope | Module(s) |
|---|---|---|
| **M1 — Boot & Console** | Bootloader handoff validation, dedicated payload stack, `.bss` clear, polled fabric UART TX, `RESULT` BRAM publication | `main.zig`, `arch.zig`, `mmio.zig`, `uart.zig`, `handoff.zig`, `fmt.zig` |
| **M2 — Memory Ownership** | Top-of-payload 8 KiB stack, 64 B canary stack guard, `FixedBufferAllocator` heap, single-init handles (`HandoffView`, `ResultWriter`, volatile-only `SharedRegion` with exclusive `split()`) | `link.ld`, `mem.zig` |
| **M3 — Panic & Logging** | 50 MHz CLINT `MTIME` timestamps, `std.log` backend (`std_options.logFn`), custom `std.debug.FullPanic` handler with re-entrancy guard + headless `RESULT` BRAM crash evidence (`INGRIDER` + `ra` + `flags`/`sp`) + UART report | `clint.zig`, `log.zig`, `panic.zig` |
| **M4 — Traps & Interrupts** | Full 288 B 31-GPR + CSR `TrapFrame`, 4 B-aligned Direct-mode `trapEntry`, static handler table (`on_timer`, `on_software`, `on_uart`, `on_mailbox`, `on_ecall`), simultaneous `MEI` UART+mailbox demuxing with storm masking, ISR-to-main-loop UART RX ring | `trap.zig`, `arch.zig`, `clint.zig`, `uart.zig` |
| **M5 — Timer Queue & `WFI` Idle** | 16-slot generation-checked tickless CLINT `TimerQueue` (one-shot, periodic with catch-up clamp, safe cancel, `MTIMECMP` sync) and race-free `disableGlobalInterrupts -> check -> wfi -> enableGlobalInterrupts` idle loop | `timer.zig`, `arch.zig`, `main.zig` |
| **M6 — Ordered Mailbox IPC & Bidirectional IPC v2** | Exclusive `SharedRegion.split()` carving of `0x5000..0x7FFF` into 128 B `INGRIPC1` v2 header + four `8 × 256 B` SPSC rings (`h2f_req`, `f2h_rsp`, `f2h_req`, `h2f_rsp`) with atomic 32-bit `owner` (`FREE`/`READY`), strict per-ring `ring_seq` + `corr_id`, `CMD_IPC (2)` doorbell + `HPS_NOTIFY` (SPI 43), Flow 1 (`PING`/`ECHO`/`GET_STATS`/`TEST_CALL_HPS`), Flow 2 (`EVT_BOOT_READY`/`EVT_HEARTBEAT`/`EVT_HOST_CALL_DONE` with 2-slot request reservation), Flow 3 (`HOST_ECHO`/`HOST_GET_TIME` with 4-slot static pending table + CLINT `TimerQueue` timeouts + late-reply drop), Option A error recovery, and `CMD_BOOT` → `PAYLOAD_ACTIVE` protection | `mailbox.zig`, `ipc_v2.zig`, `ipc.zig`, `main.zig` |

## 128 KiB Dual-Port BRAM Ownership Map

All platform addresses come from `build.py` (`PlatformMapConfig`) via the
generated `build/generated/ingrid_platform.zig` and `ingrid_platform.ld` files:

| Range | Size | Owner / Access | Purpose |
|---|---:|---|---|
| `0x0000_0000` – `0x0000_3FFF` | 16 KiB | Resident bootloader (no kernel handle) | Preserved untouched for repeatable warm core restarts |
| `0x0000_4000` – `0x0000_403F` | 64 B | `HandoffView` (volatile read-only) | Bootloader `INGRIDHO` handoff record |
| `0x0000_4040` – `0x0000_407F` | 64 B | `ResultWriter` (volatile write) | `INGRIDOK`/`INGRIDER` magic, heartbeat counter, panic `ra`/`flags` |
| `0x0000_5000` – `0x0000_507F` | 128 B | `ipc_v2.Channel.hdr` (`SharedRegion`) | `INGRIPC1` v2 header, 4 ring offsets, rx/tx/err/dropped/late counters |
| `0x0000_5080` – `0x0000_587F` | 2 KiB | `ipc_v2.Channel.h2f_req` (`SharedRegion`) | HPS → Kernel request ring (`8 × 256 B`, 32 B header + 224 B payload) |
| `0x0000_5880` – `0x0000_607F` | 2 KiB | `ipc_v2.Channel.f2h_rsp` (`SharedRegion`) | Kernel → HPS reply ring (`8 × 256 B`, replies to `h2f_req`) |
| `0x0000_6080` – `0x0000_687F` | 2 KiB | `ipc_v2.Channel.f2h_req` (`SharedRegion`) | Kernel → HPS request + event ring (`8 × 256 B`, 2 slots reserved for requests) |
| `0x0000_6880` – `0x0000_707F` | 2 KiB | `ipc_v2.Channel.h2f_rsp` (`SharedRegion`) | HPS → Kernel reply ring (`8 × 256 B`, replies to `f2h_req`) |
| `0x0000_7080` – `0x0000_7FFF` | 3,968 B | Unallocated `handles.ipc` tail | Reserved for future bulk/DMA/console shared buffers |
| `0x0000_8000` – `__bss_end` | ~22.5 KiB | Kernel image | `.text.entry`, `.text`, `.rodata`, `.data`, `.bss` |
| `_kernel_heap_start` – `0x1DFC0` | ~67 KiB | `KernelHeap` (`FixedBufferAllocator`) | Kernel-private heap (`std.mem.Allocator`) |
| `0x0001_DFC0` – `0x0001_DFFF` | 64 B | `StackGuard` (8 sentinel `u64`s) | Software stack-overflow canary band |
| `0x0001_E000` – `0x0001_FFFF` | 8 KiB | Kernel stack (`_kernel_stack_top = 0x20000`) | 16-byte-aligned M-mode kernel stack |

## Build, Test & Hardware Commands

```bash
# Build all firmware including build/kernel/kernel.bin + strict RV64IM ISA audit
uv run ingrid build firmware

# Run Zig host unit tests (clint, handoff, mem, fmt, log, panic, trap, timer, ipc, ipc_v2)
ninja -f build/build.ninja test-kernel-host

# Run fast Verilator boot + timer/WFI + UART RX IRQ + IPC v2 + @panic sim
# (uses UART_BAUD_DIVISOR=1 via SimConfig.test_params and HDL fingerprint cache)
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_boot_slice_sim --test-module test_ingrid_kernel_boot

# Run full Rust Tokio async IPC v2 <-> Zig kernel Verilator SoC E2E suite
uv run ingrid test hps-sim

# Boot on live DE10-Nano (after explicit JTAG SOF load + ghrd bridge enable)
scp build/kernel/kernel.bin de10nano:/tmp/kernel.bin
ssh de10nano 'sudo /tmp/ingrid-hps core restart --auto-resume && sudo /tmp/ingrid-hps boot run --payload /tmp/kernel.bin --timeout 5'
```

## Extension Seams & Concrete Next Tasks

The baseline leaves clean, decoupled seams for independent follow-on tasks:

1. **HPS Rust CLI IPC subcommands & Tokio daemon routing (`hps/cli/`):** expose the implemented `ingrid-hps` bidirectional IPC v2 transport (`protocol/ipc.rs`) and Tokio async driver (`async_ipc.rs`) as CLI commands and daemon services.
2. **Richer kernel allocators:** layer a coalescing free-list or fixed-size object pool allocator on top of `handles.heap` (`FixedBufferAllocator`).
3. **Interactive UART console / debug shell:** feed the ISR-driven `uart_rx_ring` into a line editor and command table (`mem`, `timers`, `uptime`, `ipc`, `panic-test`).
4. **Protected U-mode task launch + PMP confinement:** build on the core's M/U privilege modes and 8-entry PMP (`pmpcfg0`/`pmpaddr0..7`) + `trap.setEcallHandler(...)` (cause 8) to launch isolated user code and dispatch syscalls.
