# Ingrid S-Mode Zig Kernel (OpenSBI + Live Sv39 & Legacy M-Monitor)

`kernel/` is a standalone freestanding **Zig `0.17.1`** **RV64IMAC + `Zbb` +
`Zicntr`** Supervisor-mode kernel built with `.code_model = .medium` (`medany`
zero-extended addressing) and audited through Ingrid's typed Python + Ninja
build graph (`ingrid-kernel` / `test-kernel-host`, statically enforcing
`--privilege s`: zero `mret`, zero M-mode CSRs outside the legacy 8 B
`.text.smode_neg_test` probe section). It builds two DDR3-linked images:

- **`build/kernel/kernel-opensbi.bin` (`0x8020_0000`, primary):** Booted via
  triple-stage OpenSBI v1.6 (`ingrid-hps boot run --mode opensbi` /
  `core reboot --mode opensbi`) with SBI v2.0 `DBCN`/`TIME`/`SRST`, dynamic FDT
  discovery, live `frame_alloc` + hardware Sv39 `mmu` activation
  (`satp = 0x8000000000080040`), direct S-mode SiFive PLIC Context 1 `SEIP`
  interrupts (mailbox + UART RX), and bidirectional `INGRIPC1` v2 IPC. Verified
  on live DE10-Nano silicon (see
  [Bring-Up Log 37](../docs/history/bringup-log/37-sv39-plic-opensbi-board-bringup.md)).
- **`build/kernel/kernel.bin` (`0x8000_0000`, legacy `--mode s`):** Staged into
  the 64 MiB DDR3 payload window (`[0x8000_0000, 0x8400_0000)`) and launched in
  `satp=Bare` S-mode behind the resident BRAM M-mode monitor (`0x0000..0x3FFF`).

See [OpenSBI Board Runbook](../docs/getting-started/opensbi-board-runbook.md),
[PLIC](../docs/features/plic.md), and
[Supervisor Mode, Legacy M-Monitor & M→S Event Queue](../docs/features/s-mode-and-monitor.md)
for the full privilege, Sv39, PLIC, SBI, and `m2s_events` contracts.

## Architecture, UML Class Diagram & Runtime Flows

### Zig Kernel Module Structure (including OpenSBI + PLIC + Sv39 Interfaces)

```mermaid
classDiagram
    class main_opensbi {
        +_start(a0_hartid, a1_dtb_addr) void
        +kmain(boot_cfg) noreturn
        +onExternalIrq(tf) void
        +onTimerIrq(tf) void
    }

    class opensbi {
        +getSpecVersion() SpecVersion
        +probeExtension(eid) bool
        +dbcnWriteBytes(bytes) void
        +setTimer(stime_val) void
        +systemReset(reset_type, reason) void
    }

    class fdt_BootConfig {
        +dtb_phys u64
        +mem_base u64
        +mem_size u64
        +timebase_hz u64
        +plic DeviceInfo
        +uart DeviceInfo
        +mailbox DeviceInfo
        +cache_ctrl DeviceInfo
        +shared_bram DeviceInfo
        +sliceFromAddr(dtb_addr) ByteSlice
        +parseBootConfig(bytes, phys) BootConfig
    }

    class fdt_DeviceInfo {
        +base u64
        +size u64
        +irq u32
        +present bool
    }

    class plic_Plic {
        +base u64
        +context u32
        +max_irq u32
        +init(base, ctx, max_irq) Plic
        +setPriority(id, prio) void
        +enable(id) void
        +setThreshold(thresh) void
        +claim() u32
        +complete(id) void
    }

    class frame_alloc_Allocator {
        +managed PhysRange
        +init(managed, reserved, metadata) Allocator
        +allocRun(count, align_pages) PageRun
        +freeRun(run) void
        +stats() Stats
    }

    class mmu_AddressSpace {
        +root_phys u64
        +frames FrameSource
        +phys_map PhysMap
        +init(frames, phys_map) AddressSpace
        +map(va, pa, level, flags) void
        +unmap(va) void
        +translate(va) Translation
        +satp(mode) Satp
    }

    class mmu_Types {
        +VirtAddr vpn2_vpn1_vpn0_offset
        +Pte V_R_W_X_U_G_A_D_ppn
        +PhysMap physToVirt_virtToPhys
        +FrameSource allocFrame_freeFrame
    }

    class trap_TrapFrame {
        +regs Array31~u64~
        +sepc u64
        +sstatus u64
        +scause u64
        +stval u64
    }

    class timer_TimerQueue {
        +schedule(deadline, cb) Handle
        +cancel(handle) void
        +dispatch(now) void
        +nextDeadline() Option~u64~
    }

    class ipc_v2_Channel {
        +init(shared_region) Channel
        +pollRequest() Option~Message~
        +sendReply(msg) void
        +sendEvent(opcode, payload) void
    }

    class mem_SharedRegion {
        +base usize
        +len usize
        +split(at) Pair
        +readU32(off) u32
        +writeU32(off, val) void
    }

    class uart {
        +initPolled() void
        +writeBytes(bytes) void
        +readByteNonBlocking() Option~u8~
    }

    main_opensbi --> opensbi
    main_opensbi --> fdt_BootConfig
    fdt_BootConfig --> fdt_DeviceInfo
    main_opensbi --> plic_Plic
    main_opensbi --> trap_TrapFrame
    main_opensbi --> timer_TimerQueue
    main_opensbi --> ipc_v2_Channel
    main_opensbi --> uart
    ipc_v2_Channel --> mem_SharedRegion
    mmu_AddressSpace --> mmu_Types
    mmu_AddressSpace ..> frame_alloc_Allocator
```

### S-Mode OpenSBI (`DBCN` / `TIME` / `SRST`) & PLIC `SEIP` IRQ Flow

```mermaid
sequenceDiagram
    participant SBI as OpenSBI fw_jump (M-mode)
    participant K as Zig S-Mode Kernel (main_opensbi)
    participant PLIC as ingrid_plic (0x0C00_0000)
    participant DEV as ingrid_mailbox / ingrid_uart
    participant CLINT as ingrid_clint (M-only)

    SBI->>K: MRET to S-mode @ 0x8020_0000 (a0=0, a1=0x801F_0000)
    K->>SBI: ECALL DBCN (0x4442434E) early boot banner
    SBI-->>K: Banner written to ingrid_uart
    K->>K: fdt.sliceFromAddr + fdt.parseBootConfig (discover PLIC, UART, MBOX, BRAM)
    K->>PLIC: Context 1 init (setPriority, enable src 1 & 2, threshold = 0)
    K->>SBI: ECALL TIME (0x54494D45) setTimer(deadline)
    SBI->>CLINT: Write MTIMECMP, clear STIP, arm MTIE
    K->>K: Idle loop (SIE=0 -> check -> WFI -> SIE=1)

    DEV->>PLIC: Assert irq_in (src 1 mailbox or src 2 uart)
    PLIC->>K: Assert irq_s_external -> mip.SEIP -> trapEntry
    K->>PLIC: id = Plic.claim() (Context 1 offset 0x20_1004)
    K->>DEV: Service mailbox IPC / drain UART RX FIFO
    K->>PLIC: Plic.complete(id) (re-arms gateway if level still high)
    K->>K: sret back to idle loop

    CLINT->>SBI: MTIP (M-mode timer interrupt)
    SBI->>K: Inject mip.STIP -> trapEntry -> TimerQueue.dispatch()
    K->>SBI: Optional ECALL SRST (0x53525354) systemReset(shutdown/reboot)
```

### DDR3, Sv39 Page Tables & Two-Bitmap Frame Allocator Layout

```mermaid
flowchart TD
    subgraph DDR["64 MiB DDR3 Window (0x8000_0000..0x83FF_FFFF = 16,384 x 4 KiB Pages)"]
        SBI_MEM["OpenSBI fw_jump (0x8000_0000..0x8002_5000, PMP M-only RX/RW)"]
        DTB_MEM["Flattened Device Tree ingrid.dtb (0x801F_0000)"]
        KERN_IMG["Kernel Image (legacy 0x8000_0000 or OpenSBI 0x8020_0000, -mcmodel=medium)"]
        MANAGED["Managed Physical Frames (KernelHeap / frame_alloc.Allocator)"]
        GUARD["StackGuard (64 B canary @ 0x83FF_DFC0) + 8 KiB Stack (SP=0x8400_0000)"]
    end

    subgraph ALLOC["frame_alloc.Allocator (Two-Bitmap Metadata)"]
        RES_BM["Reserved Bitmap (1 bit/page: FW, DTB, Kernel, Metadata, Stack)"]
        ALLOC_BM["Allocated Bitmap (1 bit/page: first-fit aligned PageRun)"]
    end

    subgraph SV39["mmu.AddressSpace (Sv39 3-Level Radix-512)"]
        SATP["satp (MODE=8, PPN=root_phys >> 12)"]
        L2["Level 2 PageTable (1 GiB / VPN2)"]
        L1["Level 1 PageTable (2 MiB / VPN1)"]
        L0["Level 0 PageTable (4 KiB / VPN0)"]
        SATP --> L2
        L2 --> L1
        L1 --> L0
    end

    subgraph BRAM["Uncached 32 KiB Dual-Port BRAM (0x0000_0000..0x0000_7FFF)"]
        BL_MON["Bootloader / M-Monitor (0x0000..0x3FFF)"]
        HR["HANDOFF (0x4000) & RESULT (0x4040)"]
        M2S["m2s_events + USB_TX_BUF (0x4800..0x4FFF)"]
        IPC["IPC v2 Four SPSC Rings (0x5000..0x7FFF)"]
    end

    MANAGED --> ALLOC
    ALLOC -->|"FrameSource.allocFrame()"| SV39
    SV39 -->|"PhysMap translation"| DDR
    SV39 -->|"Identity / Device map"| BRAM
```

## Capabilities (OpenSBI + Live Sv39 & Legacy `satp=Bare`)

| Subsystem | Scope | Module(s) |
|---|---|---|
| **OpenSBI + Live Sv39 + PLIC (`kernel-opensbi.bin`)** | Early SBI v2.0 `DBCN` banner + extension probe (`DBCN`/`TIME`/`SRST`), dynamic FDT discovery (RAM, OpenSBI reserved regions, PLIC, UART, mailbox, `cache_ctrl`, shared BRAM), live `frame_alloc` (16,384 × 4 KiB frames) + hardware Sv39 `mmu` activation (`satp.MODE = 8`), direct S-mode PLIC Context 1 `SEIP` handling (mailbox Source 1, UART RX Source 2), OpenSBI `TIME` timer self-test, and `INGRIPC1` v2 IPC | `main_opensbi.zig`, `opensbi.zig`, `fdt.zig`, `frame_alloc.zig`, `mmu.zig`, `plic.zig` |
| **Legacy S-Mode Boot & `satp=Bare` Verification (`kernel.bin`)** | Validates `a0`/`a1`/`a2` (`HANDOFF`/`MAILBOX`/`M2S_EVENTS`), verifies `satp == 0` and unsupported Sv48 (`MODE = 9`) write ignored, clears `.bss`, runs boot self-tests (`SBI_FID_PING`, delegated U-mode `ECALL` cause 8 + `sscratch` swap + `sret`, negative M-CSR `mhartid` cause 2, negative PMP-denied `boot`/`mbox`/`clint` cause 5, negative MMIO `LR.D`/`AMOADD.D` cause 5/7, `Zicntr` `cycle`/`instret`/`time`, `C`, `Zbb`, and DDR3 `LR`/`SC`/`AMO`) | `main.zig`, `arch.zig`, `sbi.zig`, `handoff.zig`, `fmt.zig` |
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
