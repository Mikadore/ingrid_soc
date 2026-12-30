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
| **M6 — Ordered Mailbox IPC** | Exclusive `SharedRegion.split()` carving of `0x5000..0x7FFF` into `INGRIPC1` header + dual `8 × 256 B` SPSC request/reply rings with per-slot ownership (`FREE`/`READY`), strict monotonic `seq`, `CMD_IPC (2)` doorbell + `HPS_NOTIFY` (SPI 43), `PING`/`ECHO`/`GET_STATS`, backpressure, and `CMD_BOOT` → `PAYLOAD_ACTIVE` protection | `mailbox.zig`, `ipc.zig`, `main.zig` |

## 128 KiB Dual-Port BRAM Ownership Map

All platform addresses come from `build.py` (`PlatformMapConfig`) via the
generated `build/generated/ingrid_platform.zig` and `ingrid_platform.ld` files:

| Range | Size | Owner / Access | Purpose |
|---|---:|---|---|
| `0x0000_0000` – `0x0000_3FFF` | 16 KiB | Resident bootloader (no kernel handle) | Preserved untouched for repeatable warm core restarts |
| `0x0000_4000` – `0x0000_403F` | 64 B | `HandoffView` (volatile read-only) | Bootloader `INGRIDHO` handoff record |
| `0x0000_4040` – `0x0000_407F` | 64 B | `ResultWriter` (volatile write) | `INGRIDOK`/`INGRIDER` magic, heartbeat counter, panic `ra`/`flags` |
| `0x0000_5000` – `0x0000_503F` | 64 B | `ipc.Channel.hdr` (`SharedRegion`) | `INGRIPC1` header, ring offsets, rx/tx/err counters |
| `0x0000_5040` – `0x0000_583F` | 2 KiB | `ipc.Channel.req_ring` (`SharedRegion`) | HPS → Kernel request ring (`8 × 256 B`, 32 B header + 224 B payload) |
| `0x0000_5840` – `0x0000_603F` | 2 KiB | `ipc.Channel.rsp_ring` (`SharedRegion`) | Kernel → HPS reply ring (`8 × 256 B`, 32 B header + 224 B payload) |
| `0x0000_6040` – `0x0000_7FFF` | ~8 KiB | Unallocated `handles.ipc` tail | Reserved for future bulk/DMA/console shared buffers |
| `0x0000_8000` – `__bss_end` | ~18 KiB | Kernel image | `.text.entry`, `.text`, `.rodata`, `.data` (0 B), `.bss` |
| `_kernel_heap_start` – `0x1DFC0` | ~70 KiB | `KernelHeap` (`FixedBufferAllocator`) | Kernel-private heap (`std.mem.Allocator`) |
| `0x0001_DFC0` – `0x0001_DFFF` | 64 B | `StackGuard` (8 sentinel `u64`s) | Software stack-overflow canary band |
| `0x0001_E000` – `0x0001_FFFF` | 8 KiB | Kernel stack (`_kernel_stack_top = 0x20000`) | 16-byte-aligned M-mode kernel stack |

> [!IMPORTANT]
> **"Payload region is kernel-private after boot" is a software convention that
> the HPS must honour.** The RISC-V core's PMP only filters core-side accesses
> (`onchip_memory2_0.s2`) and cannot block writes arriving over the HPS
> Avalon-MM port (`onchip_memory2_0.s1`). `ingrid-hps boot run` enforces this
> boundary by checking `CORE_STATUS` and refusing to stage into BRAM while a
> payload is active (`BootError::PayloadActive`, directing the user to run
> `ingrid-hps core restart` first unless `--force-restage` is explicitly
> passed). Keeping mutable kernel runtime state (such as `TimerQueue`)
> zero-initializable in `NOLOAD` `.bss` keeps it out of the raw `kernel.bin`
> image bytes and narrows the blast radius of an accidental identical-image
> restage, but it does **not** protect `.text`/`.rodata` or defend against
> writing a different image and therefore does not replace the HPS guard.

## Build, Test & Hardware Commands

```bash
# Build all firmware including build/kernel/kernel.bin + strict RV64IM ISA audit
uv run ingrid build firmware

# Run Zig host unit tests (clint, handoff, mem, fmt, log, panic, trap, timer, ipc)
ninja -f build/build.ninja test-kernel-host

# Run fast Verilator M1-M6 boot + timer/WFI + UART RX IRQ + IPC + @panic sim
# (uses UART_BAUD_DIVISOR=1 via SimConfig.test_params and HDL fingerprint cache)
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_boot_slice_sim --test-module test_ingrid_kernel_boot

# Boot on live DE10-Nano (after explicit JTAG SOF load + ghrd bridge enable)
scp build/kernel/kernel.bin de10nano:/tmp/kernel.bin
ssh de10nano 'sudo /tmp/ingrid-hps core restart --auto-resume && sudo /tmp/ingrid-hps boot run --payload /tmp/kernel.bin --timeout 5'
```

## Extension Seams & Concrete Next Tasks

The baseline leaves clean, decoupled seams for independent follow-on tasks:

1. **HPS Rust IPC client (`hps/ingrid-hps/`):** add `ingrid-hps ipc ping/echo/stats` over `ghrd-bram` (`IPC_BASE = 0x5000`) + `ingrid-mbox` UIO SPI 43 (`CMD_IPC = 2`).
2. **Richer kernel allocators:** layer a coalescing free-list or fixed-size object pool allocator on top of `handles.heap` (`FixedBufferAllocator`).
3. **Interactive UART console / debug shell:** feed the ISR-driven `uart_rx_ring` into a line editor and command table (`mem`, `timers`, `uptime`, `ipc`, `panic-test`).
4. **Protected U-mode task launch + PMP confinement:** build on the core's M/U privilege modes and 8-entry PMP (`pmpcfg0`/`pmpaddr0..7`) + `trap.setEcallHandler(...)` (cause 8) to launch isolated user code and dispatch syscalls.
