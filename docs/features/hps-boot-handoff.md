# 19 — HPS-controlled boot: interface and memory-layout contract

Status: **living contract**, updated for split 32 KiB shared BRAM + 64 MiB
DDR3 main memory (`0x8000_0000..0x83FF_FFFF` ↔ HPS `0x3000_0000..0x33FF_FFFF`),
dual-clock `ingrid_cache_ctrl` (`0x0002_0300` / LW `0x9000`), core-to-HPS UIO
interrupts (`HPS_NOTIFY` / `hps_0.f2h_irq0[3]`), and HPS-requested repeatable
warm core restart (`ingrid_bringup`, 4-bit drain stages). Every dependent
workstream (soft-core firmware in Zig, RTL, HPS Rust library/CLI, simulation)
consumes the constants generated from `build.py`; this document explains the
rules those constants implement.
The HPS library migration is recorded in
[25-hps-firmware-migration-baseline](../history/decisions/25-hps-firmware-migration-baseline.md).

Base revision: `3ea3e55` (`master`, M-mode trap/interrupt MVP). All statements
about the existing system were re-verified against that revision, the staged
GHRD under `build/ghrd/` and the generated Platform Designer metadata under
`build/ghrd/soc_system/`.

## 1. Scope

In scope: first HPS-controlled boot milestone.

1. The GHRD on-chip RAM (`onchip_memory2_0`, 32 KiB, dual port, uncached) is
   initialized through the FPGA configuration image with the linked
   bootloader; the core fetches it from address 0 after the existing HPS
   `CORE_RELEASE` sticky release.
2. Genuine `WFI` in the Spade core (decode, wait state, wake rules).
3. A modular `ingrid_mailbox` Avalon-MM peripheral with two slave views
   (core 64-bit, HPS 32-bit), a shadow-latching doorbell, sticky pending,
   IRQ level, and a seq-checked acknowledgement, paired with a 64 MiB DDR3
   payload carveout (`0x8000_0000..0x83FF_FFFF` ↔ HPS `0x3000_0000..0x33FF_FFFF`)
   and `ingrid_cache_ctrl` (`0x0002_0300` / LW `0x9000`).
4. A freestanding RV64 bootloader that publishes READY, waits in WFI, traps
   on the doorbell, validates a zero-extended DDR BOOT request, issues
   `CACHE_CTRL.CMD.INVAL_ALL` and waits for `STATUS.BUSY == 0`, publishes an
   accepted/rejected result, writes a handoff record in BRAM, and jumps via
   64-bit `jr` to the DDR payload entry.
5. A reusable HPS Rust boundary library plus thin CLI examples that stage a
   raw payload into DDR3 (`ingrid-ddr`, guarded against overwriting an active
   payload), submit BOOT, wait via UIO interrupt (`f2h_irq0[3]`, with
   automatic fallback to polling on legacy bitstreams/DTBs), inspect/ack/wait
   on core-to-HPS notifications, manage `ingrid-cache`, and perform repeatable
   warm core restarts.
6. Payload and result conventions that make execution observable from HPS.

Out of scope (must stay explicit): write-back / set-associative caches
(`ingrid_cache_l1_v0` is a 16 KiB direct-mapped write-through unified L1 cache
with `HAS_CACHE_STORAGE = 1`, `HAS_WRITEBACK = 0`; see
[DDR3 & L1 Cache](ddr3-and-l1-cache.md)),
virtual memory / MMU, DMA / hardware copy engines, SD-card or
board programming as a build side effect, and Rust-controlled FPGA programming
(live board runs configure the FPGA explicitly over JTAG or U-Boot `boot.scr`;
warm core restart resets only the soft-core subsystem inside an
already-configured FPGA image). Live DE10-Nano hardware verification of Linux
`uio_pdrv_genirq` SPI `43` interrupt delivery, legacy IRQ-less DTB polling
fallback, and repeatable warm core restart (`--hold` and `--auto-resume`) is
recorded in
[31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md).

## 2. Authoritative source of constants

`build.py` (`ProjectConfig.platform_map`, type
`pybuild.config.platform_map.PlatformMapConfig`) is the single authoritative
description of the BRAM layout, the mailbox register map, the HPS physical
window, and the protocol constants. `pybuild.mapgen` renders it into:

| Generated file | Consumed by |
|---|---|
| `build/generated/ingrid_platform.h` | C/C++ platform constants (firmware and standalone Verilator harness `sim/verilator/ingrid_fabric_sim.cpp`) |
| `build/generated/ingrid_platform.ld` | bootloader/payload linker scripts (`INCLUDE`) |
| `build/generated/ingrid_platform.rs` | HPS Rust boundary library constants view (the crate's Cargo `build.rs` also renders this same authoritative view into `OUT_DIR` via `pybuild.mapgen --rust-out`, so clean-checkout `cargo check`/`cargo test` need no pre-generated `build/` artifacts) |
| `build/generated/ingrid_platform.zig` | Zig soft-core firmware constants module |
| `build/generated/ingrid_mbox_map_pkg.sv` | `ingrid_mailbox.sv` register offsets |
| `build/generated/ingrid_bringup_map_pkg.sv` | `ingrid_bringup.sv` & core wrapper 4-bit drain stages and barriers |
| `build/generated/ingrid_cache_ctrl_map_pkg.sv` | `ingrid_cache_ctrl.sv` & core wrapper BRAM/DDR/MMIO windows and `f2h_sdram0` prefix |
| `build/generated/ingrid_platform.json` | host tests / tooling that prefer data over parsing |

The Ninja edge `register-map` is renamed/extended to produce all of them;
`uv run ingrid build register-map` (or any target depending on it) rewrites
them. Generated files are never edited by hand. A Python test cross-checks the
rendered values (regions disjoint and ordered, register offsets 8-byte
aligned, the RAM size matching the Qsys `memorySize`) so drift fails CI.

Hardware-side duplicates that cannot consume the generated header (the Qsys
`memorySize`, the Qsys connection base addresses, the SD-image device-tree
node) are verified against the generated values by tests/queries, not by
copying values into prose:
- Qsys `onchip_memory2_0.memorySize` must equal `ram_size`;
- Qsys connection base addresses must equal `mailbox_core_base` (core view)
  and `mailbox_hps_page` (HPS view, byte offset in the lightweight bridge);
- the kernel device-tree node must use `mailbox_hps_page` and the same span.

## 3. Split BRAM (32 KiB) & DDR3 (64 MiB) layout (core byte addresses)

```text
Shared BRAM (32 KiB, uncached; core `avm` s2 <-> HPS LW 0xFF22_0000 `ghrd-bram`):
0x0000_0000  +-------------------------------+  BRAM base
             |  BOOT region  (16 KiB)        |  bootloader .text/.rodata/.bss
             |  stack grows down from 0x4000 |  SP = BOOT_STACK_TOP
0x0000_4000  +-------------------------------+  BOOT_STACK_TOP / end of boot
             |  RESERVED     (16 KiB)        |
             |   0x04000 HANDOFF record      |  64-byte bootloader->HPS record
             |   0x04040 RESULT area         |  64-byte convention for payload evidence
             |   0x05000..0x07FFF IPC v2     |  12 KiB uncached 4-ring IPC channel
0x0000_8000  +-------------------------------+  end of BRAM

DDR3 Main Memory (64 MiB; core `avm_ddr` <-> HPS phys 0x3000_0000 `ingrid-ddr`):
0x8000_0000  +-------------------------------+  DDR_CORE_BASE / PAYLOAD_BASE
             |  PAYLOAD / KERNEL (64 MiB)    |  HPS stages DDR payloads & kernel here
             |  (-mcmodel=medium, zero-ext)  |  (kernel heap ~63.9 MiB + 8 KiB stack)
0x8400_0000  +-------------------------------+  DDR_CORE_END / PAYLOAD_END
```

Rules:

- The bootloader image must fit in `[0x00000, 0x04000)`. The published
  `build/sw/bootloader/bootloader.map` records the actual end; a build check
  fails if the linked image exceeds the region.
- `SP` on handoff is `BOOT_STACK_TOP = 0x04000` (stacks grow down; the
  bootloader does not use memory below `SP` after the jump). Payloads may keep
  the inherited boot stack or switch to a DDR-private stack inside
  `[0x8000_0000, 0x8400_0000]` (as the kernel and `ddr-proof` do).
- The HANDOFF record is written by the bootloader in uncached BRAM before it
  publishes the mailbox result; the HPS treats it as coherent only after a
  magic+seq match. The RESULT area is an example-payload convention, not
  hardware.
- HPS software stages images strictly inside the 64 MiB DDR payload window
  `[0x8000_0000, 0x8400_0000)` (translated linearly to HPS physical
  `[0x3000_0000, 0x3400_0000)`); the Rust library enforces bounds and an
  active-payload ownership guard (requiring warm core restart before staging
  over a running payload), and the bootloader independently validates full
  64-bit unsigned DDR bounds and rejects any nonzero upper-32-bit address
  (`addr >> 32 != 0`). The mailbox and cache control blocks are not in BRAM.
- The upper 12 KiB of `RESERVED` (`0x5000..0x7FFF`, generated as `IPC_BASE` /
  `IPC_SIZE`) is the kernel-managed bidirectional IPC v2 window: a 128-byte
  `INGRIPC1` / version-2 header followed by four 8 × 256-byte rings
  (`h2f_req`, `f2h_rsp`, `f2h_req`, `h2f_rsp`, 32-byte slot headers, 224-byte
  payloads, 32-bit atomic `owner` handoff). The Rust transport validates this
  header and explicitly reports a legacy v1 kernel (`version = 1`, two rings)
  rather than misinterpreting it; see §9 for the HPS transport/client.

HANDOFF record (little-endian u64 fields, at `HANDOFF_BASE`, 64 bytes):

| Offset | Field | Value |
|---:|---|---|
| `+0x00` | magic | `HANDOFF_MAGIC` (`0x494E47524944484F`, "INGRIDHO") |
| `+0x08` | seq | sequence identifier of the request |
| `+0x10` | state | 1 = accepted, 2 = rejected |
| `+0x18` | reason | reject reason code (0 when accepted) |
| `+0x20` | entry_pc | entry address passed to the payload |
| `+0x28` | img_base | validated image base |
| `+0x30` | img_len | validated image length |
| `+0x38` | mailbox_base | core view mailbox base (for payload self-reporting) |

## 4. Mailbox peripheral (`ingrid_mailbox`)

### 4.1 Instance and bus placement (verified against the Qsys system)

| Property | Value |
|---|---|
| Qsys instance | `ingrid_mailbox` |
| Component clock/reset | `clk_0` 50 MHz / `clk_0.clk_reset` (single domain) |
| Core view `s0` | 64-bit data, word-addressed, 16 words, base `0x20000` in the core byte space, shared with `onchip_memory2_0.s2` on the core's single Avalon master |
| HPS view `s1` | 32-bit data, byte-addressed (`SYMBOLS`), span 0x100, lightweight bridge offset `0x8000` → HPS physical `0xFF208000` |
| IRQ | level output `irq` = pending, exposed as an Avalon interrupt sender in `clk_0` and connected to the core component's 2-bit `irq_external` receiver vector through `mailbox_irq_crosser` (`altera_irq_clock_crosser`, the single 50→40 MHz CDC owner; bit 0). The UART sender shares this vector on bit 1 in the 40 MHz core domain; the wrapper reduces the vector to scalar `irq_external` (machine external, cause 11). The separate `irq_timer` conduit is unconnected (no PLIC) |
| HPS IRQ | active-high level output `irq_hps` = `HPS_NOTIFY[0]` (direct FF output in `clk_0`), wired in `soc_system.qsys` to `hps_0.f2h_irq0` slot `3` (`FPGA_IRQ3`, Cyclone V GIC SPI `43`, GIC ID `75`, DT `<0 43 IRQ_TYPE_LEVEL_HIGH>` via `image/kernel-de10-nano-uio-mbox-irq.patch`, exposed on `ingrid-mbox` UIO device). Independent of HPS→core `irq` |
| Warm-restart reset | synchronous active-high `soft_reset` from `ingrid_bringup.mbox_soft_rst`: clears all protocol registers (including `HPS_NOTIFY`/`irq_hps`) and suppresses writes while keeping HPS `s1` reads live (`ID`/`CAPS` stay valid) |

The core's 64-bit view crosses the existing 40 MHz→50 MHz handshake crossing
that Platform Designer inserts for the RAM `s2` path; the mailbox must
tolerate arbitrary `waitrequest` stalls and held commands like any fixed
latency Avalon slave. The HPS view is in the same 50 MHz domain as
`mm_bridge_0` (no crossing; `interconnect_2` routes it 1:1).

### 4.2 Register map (byte offsets; one 64-bit register each)

Byte lanes: HPS accesses low word at offset and high word at offset+4; the
pair is **not** atomic. The core accesses whole 64-bit registers with
byte enables. Reads have one-cycle latency; writes take effect on the write
edge. Unmapped offsets read 0 and ignore writes.

| Off | Name | HPS | Core | Semantics |
|---:|---|---|---|---|
| `0x00` | `ID` | RO | RO | `INGRID_MBOX_ID` = `0x494E47524D424F58` ("INGRMBOX") |
| `0x08` | `CAPS` | RO | RO | [15:0] version = `0x0001`; bit16 STAGE_SHADOW; bit17 SEQ_ACK; bit18 OVERRUN flag; bit19 ACK_ERROR flag; bit20 DOORBELL_COUNT; bit21 HPS_NOTIFY |
| `0x10` | `ENTRY_PC` | RW staging | RO shadow | requested entry byte address |
| `0x18` | `IMG_BASE` | RW staging | RO shadow | image base byte address |
| `0x20` | `IMG_LEN` | RW staging | RO shadow | image length in bytes |
| `0x28` | `REQ_META` | RW staging | RO shadow | [63:32] seq, [7:0] cmd (`MBOX_CMD_BOOT = 1`, `MBOX_CMD_IPC = 2`) |
| `0x30` | `DOORBELL` | WO | RO 0 | writing (any byte enable) latches staging→shadow and sets PENDING when clear |
| `0x38` | `IRQ_STATUS` | RO/W1C | RO | bit0 PENDING; bit1 OVERRUN (W1C by HPS); bit2 ACK_ERROR (W1C by HPS); [63:32] PENDING_SEQ = seq latched by the last accepted doorbell |
| `0x40` | `ACK` | RO 0 | WO | core writes data[63:32] = seq; clears PENDING iff it matches PENDING_SEQ |
| `0x48` | `CORE_STATUS` | RO | RW | core-owned full replace: bit0 CORE_READY, bit1 CORE_BUSY, [5:4] LAST_RESULT (0 none, 1 accepted, 2 rejected), [15:8] LAST_REASON, [63:32] LAST_SEQ |
| `0x50` | `DOORBELL_COUNT` | RO | RO | count of accepted doorbells since reset |
| `0x58` | `HPS_NOTIFY` | RO/W1C (lo) / RO (hi) | W1S (lo) / RO (hi) | bit0 `PENDING` (level driving `irq_hps`; core W1S byte 0, HPS W1C low-word byte 0, core set wins on same clock edge); [63:32] 32-bit wrapping monotonic `NOTIFY_COUNT` (RO) incremented on each accepted core W1S |

### 4.3 Ownership and ordering (hardware-enforced)

- HPS owns the four staging registers and the doorbell; the core never writes
  them. The core reads shadow copies, latched atomically at doorbell accept,
  so the HPS may speculatively stage the next request while one is pending
  without corrupting the in-flight one.
- Core owns `CORE_STATUS` and the `ACK` write; the HPS never writes either.
- **Doorbell accept**: `PENDING == 0` → shadow ← staging (all four fields
  together), `PENDING_SEQ` ← staged seq, `PENDING` ← 1, `DOORBELL_COUNT`++.
  `PENDING == 1` → the doorbell is ignored (shadow unchanged) and the sticky
  `OVERRUN` diagnostic sets. A second request may be issued only after the
  core clears PENDING or after FPGA reconfiguration.
- **ACK**: with `PENDING == 1` and `seq == PENDING_SEQ` → `PENDING` ← 0;
  otherwise sticky `ACK_ERROR` sets and nothing changes. This makes the
  "new request and acknowledgement close together" race safe: an ack can
  never clear a newer request, and a doorbell that arrives while an old
  request is pending is reported instead of silently replacing it.
- `OVERRUN` and `ACK_ERROR` are W1C from the HPS and reset with the block.
- **Core→HPS notification (`HPS_NOTIFY`, `0x58`):** Core writes bit 0 (`s0_byteenable[0] && s0_writedata[0]`) to set `hps_pending` (`irq_hps = 1`) and increment `NOTIFY_COUNT` (`[63:32]`). Multiple core notifications before HPS clears coalesce into `hps_pending = 1`, while `NOTIFY_COUNT` records every notification. HPS clears `hps_pending` by writing bit 0 to the low word (`!s1_high && s1_byteenable[0] && s1_writedata[0]`). On a simultaneous same-edge core set and HPS clear, **core set wins** (`hps_pending` stays `1`, `NOTIFY_COUNT` increments, and HPS readback sees `1`), guaranteeing no notification can be lost. Writes with `writedata[0] == 0`, `byteenable[0] == 0`, or to the high word (`0x5C`) are ignored.
- Reset (FPGA configuration, `clk_0` reset, or `ingrid_bringup` warm-restart `soft_reset`) clears all state, both IRQs (`irq` and `irq_hps`), and both counters (`DOORBELL_COUNT` and `NOTIFY_COUNT`). During `soft_reset == 1`, writes are ignored while `s1` reads remain live (`ID`/`CAPS` stay valid and cleared registers read `0`).

### 4.4 Core-side IRQ behavior (`irq`, HPS → core)

`irq = PENDING` level in the 50 MHz domain. It is an Avalon interrupt sender
feeding the Platform Designer `altera_irq_clock_crosser` instance
`mailbox_irq_crosser` (the single CDC owner into the 40 MHz core domain, so
the core wrapper has no second mailbox synchronizer). The crosser output and
the 40 MHz UART interrupt sender share the core component's 2-bit
`irq_external` receiver vector, which the wrapper reduces to the core's level
`irq_external` input; the core samples it only at `FetchRequest`. Firmware
identifies the source(s) from mailbox `IRQ_STATUS.PENDING` and UART
`IRQ_PENDING`/`IRQ_ENABLE`. The bootloader processes boot requests before
handoff; the Rust UART demo rejects a later mailbox request as
`PAYLOAD_ACTIVE`, publishes its result and handoff record, then writes `ACK`.
The ACK write crosses to the mailbox and `PENDING` drops, while the crosser
output level drops a few core cycles later. Software must tolerate a
spurious/second entry if it re-enables interrupts (MIE via MRET) before the
synchronized level has dropped; because the handler's subsequent register
read is ordered after its own ACK write through the same crossing, the read
observes `PENDING == 0` and the handler returns without re-processing. This is
tested (§10 and `sim/test/test_ingrid_uart_irq.py`).

### 4.5 HPS-side IRQ behavior (`irq_hps`, core → HPS via `uio_pdrv_genirq`)

`irq_hps = hps_pending` is a glitch-free registered active-high level output in
`clk_0`, wired to `hps_0.f2h_irq0[3]` (GIC SPI `43`, GIC ID `75`). The
incremental DT patch `image/kernel-de10-nano-uio-mbox-irq.patch` attaches
`interrupts = <0 43 IRQ_TYPE_LEVEL_HIGH>` to `mbox@8000` (`ingrid-mbox`).

Because `IRQ_TYPE_LEVEL_HIGH` (`4`) triggers `IRQ_DISABLE_UNLAZY` in Linux's
`uio_pdrv_genirq` driver, the kernel handler masks SPI 43 immediately in the
GIC on delivery and increments `/dev/uioN`'s event counter until userspace
re-arms it by writing `1u32`. To guarantee **zero lost wakeups** and **zero
premature GIC re-triggers**, HPS userspace follows two strict protocols
implemented in `hps/ingrid-hps`:

1. **Condition wait (`Mailbox::wait_result_irq`, `wait_ready_irq`):**
   1. Open `/dev/uioN` *before* ringing the doorbell so the listener's kernel
      event counter snapshots prior to any core response.
   2. On each iteration, W1C `HPS_NOTIFY` (`write32(0x58, 1)` + `dmb sy`) and
      perform a **mandatory MMIO readback** (`read32(0x58)` + `dmb sy`). The
      readback drains the posted write through the bridge so `irq_hps` has
      deasserted well before any kernel unmask syscall, and returns whether a
      simultaneous/immediate new core event already re-asserted `hps_pending`.
   3. Read and validate authoritative state (`CORE_STATUS` with torn-read
      double-read confirmation, `IRQ_STATUS` diagnostics). Because core
      firmware writes `HANDOFF` → `CORE_STATUS` → `ACK` **before**
      `HPS_NOTIFY`, any event cleared in step 2 is already visible here.
   4. If unsatisfied and step 2 readback was `true`, loop immediately (bounded
      by deadline) without sleeping.
   5. Otherwise re-arm UIO (`write(fd, 1u32)`) and block in `poll`+`read` for
      the remaining deadline. If a core notification arrived anywhere after
      step 2, `hps_pending == 1` is held level-high, so unmasking immediately
      fires SPI 43 and wakes `wait_irq`. Stale kernel `idev->event` counts
      simply cause one benign loop iteration.
2. **Generic event wait (`Mailbox::wait_hps_notify`, `mbox notify-wait`):**
   Optionally clears a stale pending flag (`--clear-first`), checks
   `HPS_NOTIFY.PENDING`, and if clear re-arms UIO and loops on `wait_irq`
   until `HPS_NOTIFY.PENDING == 1` (filtering any stale kernel counter when
   `PENDING == 0`), optionally acknowledging with readback on return.
3. **Polling fallback (`WaitMode::{Auto, Irq, Poll}`):** `WaitMode::Auto`
   (default for `boot run`) uses `wait_result_irq` when `CAPS.hps_notify` and
   `/dev/uioN` IRQ delivery are available and transparently falls back to
   `wait_result` polling (`WaitStrategyUsed::PolledFallback`) on legacy
   bitstreams (`!CAPS.hps_notify`) or IRQ-less DTBs (`UIO_IRQ_NONE` / `EIO` /
   `POLLERR` / `ENOSYS`). `WaitMode::Irq` fails explicitly without silently
   polling; `WaitMode::Poll` preserves the original polling contract.

## 5. Core WFI behavior (implemented contract)

`WFI` (encoding `0x10500073`) decodes to a new `SystemOp::Wfi` variant
appended after the existing variants (declaration-order indices 0..9 are
unchanged). Implemented behavior, following the RISC-V privileged
specification's "Wait for Interrupt" rules:

- Executing WFI when `(mie & mip) != 0` completes immediately: with
  `mstatus.MIE=1` the interrupt is taken at the next instruction boundary
  (already the case before WFI executes, because interrupts are sampled in
  `FetchRequest`); with `mstatus.MIE=0` execution continues at `pc+4` and the
  pending interrupt stays pending.
- Otherwise the core enters a new `Wait` state: **no Avalon command is
  issued** and the adapter stays idle. The core resumes when a locally
  enabled interrupt is pending: `(mie & mip) != 0`, evaluated every cycle.
  Global `mstatus.MIE` does **not** gate the wake-up.
- On wake with `mstatus.MIE=1` and `(mie & mip) != 0`, the interrupt is
  taken on that edge with the normal trap-entry updates, `mepc = pc_of_wfi +
  4`, `mcause = 0x8000... | code`, `mtval = 0`. `mepc` is the instruction
  after WFI: WFI has completed; the interrupt is taken at the following
  boundary, exactly like an interrupt arriving after any other retired
  instruction.
- On wake with `mstatus.MIE=0` (or with pending interrupts not locally
  enabled) the core resumes at `pc+4` with no trap.
- An interrupt arriving before, during the WFI execute cycle, or during
  `Wait` is handled by the same level check, so there is no
  check-then-sleep lost-wakeup window.
- Reset during `Wait` returns to `FetchRequest` with all other reset
  semantics unchanged. `WFI` with an out-of-range `pc+4` traps like other
  instructions (cause 1, `mtval=pc+4`).
- Spec limitation to document in the core docs: the wait is a plain stall
  (no clock gating, no power management); `mip` has no edge captures, so a
  pulse that is not locally enabled at any sampled cycle can be missed, as
  documented in docs/18 §6 — integration must hold levels (the mailbox
  does).

## 6. Bootloader and handoff contract

### 6.1 Bootloader sequence

1. `_start` in `.text.entry` zeroes `[__bss_start, __bss_end)` in 8-byte stores
   (warm-restart safety), initializes `sp` ← `BOOT_STACK_TOP` and `mtvec` ←
   `trap_handler`, and calls `bootMain`. Link script + ELF audit
   (`sw/tools/check_rv64i.py --kind bootloader`) enforce `SIZEOF(.data) == 0`
   and `SIZEOF(.sdata) == 0` because the bootloader executes in-place from
   writable BRAM with no ROM backing store.
2. `bootMain` zeroes shared BRAM `HANDOFF` (`0x4000..0x403F`) and `RESULT`
   (`0x4040..0x407F`), then publishes `CORE_STATUS = CORE_READY` (LAST_RESULT =
   none) and calls `mailbox.notifyHps()` to assert `irq_hps`.
3. `mie.MEIE` ← 1 (machine external).
4. Wait loop: `mstatus.MIE` ← 1; `wfi`; `j wait_loop` (the loop re-enables
   MIE each pass so the reject/MRET path and the accept path share it).

Ordering & warm-restart note: the core starts held in reset until HPS writes
`CONTROL.CORE_RELEASE = 1`, and can be cleanly restarted mid-run via
`ingrid_bringup`'s `RESTART_CTRL` (`AUTO_RESUME=1` or `AUTO_RESUME=0`
restart-and-hold) without reconfiguring the FPGA. Shared BRAM is preserved
across warm restarts; the bootloader image in `[0x0000, _bootloader_end)` must
remain intact (HPS can inspect or restore it while the core is parked with
`AUTO_RESUME=0`). Zeroing `HANDOFF`/`RESULT` before `publishReady()` ensures
HPS cannot mistake a previous run's records for the restarted run when
`DOORBELL_COUNT` resets to `0` and `seq=1` is reused.

### 6.2 Trap handling

On any trap, the handler distinguishes by `mcause`:

- Machine external interrupt (`0x8000...0B`): read `IRQ_STATUS`; if PENDING
  is clear (spurious/re-entry), `mret`. Otherwise read the shadow request
  fields and validate (§6.3).
- Any other cause/interrupt: record `LAST_RESULT=rejected`,
  `LAST_REASON=UNEXPECTED`, call `mailbox.notifyHps()`, then `mret` (no
  mailbox request state is consumed).

Validation result is published strictly in order: `HANDOFF` record in BRAM →
`CORE_STATUS` (READY kept, BUSY set during handling, then
LAST_RESULT/LAST_REASON/LAST_SEQ) → `ACK` with the request seq →
`mailbox.notifyHps()` (`HPS_NOTIFY = 1`). Future payloads may also call
`mailbox.notifyHps()` directly at any time without relying on an HPS-generated
core interrupt (on the current cacheless core, BRAM instruction fetches
serialize prior RAM writes behind `onchip_memory2_0.s2`; payloads on a future
cached core should read back their last RAM write before `notifyHps()`).

- Rejected: `HANDOFF` → `CORE_STATUS` → `ACK` → `HPS_NOTIFY` → `mret` back to
  the wait loop.
- Accepted: `CACHE_CTRL.CMD.INVAL_ALL` (`0x0002_0310`) + poll `STATUS.BUSY == 0`
  (`0x0002_0318`) → `HANDOFF` → `CORE_STATUS` → `ACK` → `HPS_NOTIFY` → 64-bit
  `jr` to validated zero-extended DDR `ENTRY_PC`.

### 6.3 Validation rules (overflow-free, all 64-bit unsigned)

Reject, in order, with the first applicable reason:

| Reason | Code | Rule |
|---|---:|---|
| `NONE` | 0 | — |
| `BAD_COMMAND` | 1 | `REQ_META.cmd != 1` |
| `BAD_IMAGE` | 2 | `IMG_LEN == 0`, `(IMG_BASE >> 32) != 0`, `IMG_BASE < PAYLOAD_BASE` (`0x8000_0000`), `IMG_LEN > PAYLOAD_SIZE` (`0x0400_0000`), `IMG_BASE >= PAYLOAD_END`, or `IMG_LEN > PAYLOAD_END - IMG_BASE` |
| `BAD_ENTRY` | 3 | `(ENTRY_PC >> 32) != 0`, `ENTRY_PC & 3 != 0`, `ENTRY_PC < IMG_BASE`, or `ENTRY_PC - IMG_BASE >= IMG_LEN` |
| `UNEXPECTED` | 4 | non-mailbox trap (not a request rejection) |
| `ACK_MISMATCH` | 5 | hardware `ACK_ERROR` observed (reserved for software/diagnostics) |
| `PAYLOAD_ACTIVE` | 6 | a new mailbox boot request arrives after the Rust demo has replaced the bootloader trap handler; reject and ACK without jumping |
| `INTERNAL` | 255 | any future internal error |

The arithmetic never wraps: `IMG_LEN > PAYLOAD_SIZE` is checked before
`IMG_LEN > PAYLOAD_END - IMG_BASE`, and the latter subtraction is only
evaluated when `IMG_BASE < PAYLOAD_END`.

### 6.4 Handoff state

When jumping to the payload entry:

- `pc` = validated `ENTRY_PC` (4-byte aligned, inside the accepted image).
- `sp` = `BOOT_STACK_TOP`.
- `a0` = `HANDOFF_BASE` (address of the handoff record).
- `a1` = mailbox core base (`MAILBOX_CORE_BASE`).
- `mtvec`: bootloader handler address (unchanged).
- `mstatus.MIE = 0` (cleared by trap entry); `mie.MEIE = 1` persists.
- `mepc`/`mcause`/`mtval`: trap-entry values (not a return frame).
- Other integer registers: unspecified.

**Payloads cannot return to the bootloader.** There is no implemented,
tested re-entry path: the bootloader's trap handler does not preserve a
resume context for an arbitrary payload, and nothing restores `sp`/CSRs on a
"return". A payload that needs more work should re-enter Wait itself or set
up its own trap path; the demo payload spins after writing its result. The
Rust UART demo handles a later mailbox doorbell in its payload-owned trap
handler by publishing a rejected `PAYLOAD_ACTIVE` result (including the
request sequence and handoff record) before ACK. It never jumps to a new
entry or claims that the bootloader resumed. Other payloads must either
service the combined external IRQ sources themselves or keep `mie.MEIE`
disabled.

### 6.5 Visibility/ordering contract (DDR3 + uncached BRAM + `FENCE.I`)

- The core implements `Zifencei` (`FENCE.I`, executing the 6 low-bus barriers,
  DDR dirty-bank drain, and 1-cycle `ingrid_cache_l1_v0` invalidation);
  `ingrid_cache_l1_v0` is a 16 KiB direct-mapped write-through unified L1 cache
  (`HAS_CACHE_STORAGE = 1`, `HAS_WRITEBACK = 0`).
- **HPS → Core staging visibility:** HPS writes the payload into the 64 MiB
  DDR3 carveout (`ingrid-ddr`, `UIO_MEM_PHYS` noncached mapping + `dmb sy`),
  reads it back to verify SDRAM commitment, writes the mailbox staging fields
  and reads them back, and rings the doorbell. Before jumping to `ENTRY_PC`,
  the bootloader issues `CACHE_CTRL.CMD.INVAL_ALL` so `ingrid_cache_l1_v0`
  clears all valid bits and starts coherent on every boot.
- **Core → HPS DDR visibility:** Because Cyclone V's SDRAM controller can
  reorder writes across SDRAM banks (`REORDEREN=1`), `ingrid_spade_core_wrapper`
  tracks every DDR write by bank (`dirty_bank_mask[7:0]` on `offset[14:12]`)
  and automatically runs `cache.drain` + per-dirty-bank 256-bit readbacks before
  forwarding any core write to HPS-visible BRAM (`0x0..0x7FFF`) or
  `ingrid_mailbox` (`0x20000..0x200FF`). HPS reading `HANDOFF`, `RESULT`, or
  IPC v2 in BRAM after `HPS_NOTIFY` therefore observes all preceding core DDR
  writes committed to SDRAM.
- **Uncached BRAM (`0x0..0x7FFF`):** Both ports address the same M10K cells
  without caching; cross-port simultaneous same-word writes remain forbidden.
- **Ownership guard:** The HPS library refuses to stage into DDR while a
  payload is active unless the core has been returned to a clean bootloader
  state via warm core restart (`ingrid-hps core restart`), preventing silent
  corruption of running code/data.

## 7. Build integration contract (firmware → FPGA image)

- The bootloader is built from `sw/bootloader/` (freestanding, `rv64i_zicsr`,
  `-nostdlib`, linked at 0 with the generated `ingrid_platform.ld` fragment)
  into `build/sw/bootloader/bootloader.{elf,bin,dis,map}`.
- `sw/tools/bin2hex.py --format intel-hex --word-bytes 8` converts the raw
  binary into the Intel HEX form the Quartus `altsyncram` initialization
  consumes for this IP: one record per 64-bit word, data bytes
  most-significant first (the vendor model interprets the first record byte
  as the word's MSB), record address = word index, image zero-padded to a
  whole word. This format was verified against the vendor `altsyncram` RAM
  model (`:08<0000>00<16 hex digits>CC` records, word-index addresses, EOF
  record). The same conversion enforces
  the linked-image region limit (`--max-bytes`: `0x4000` for the bootloader
  padded to 4,096 64-bit words = 32 KiB BRAM depth, `0x0400_0000` for DDR
  payloads), so an oversized image fails the build instead of
  silently overwriting adjacent state.
- The GHRD build enables `initMemContent` on `onchip_memory2_0`. Because
  `qsys-generate` rewrites the auto-named file
  `build/ghrd/soc_system/synthesis/submodules/soc_system_onchip_memory2_0.hex`
  on every generation, the Ninja QSYS edge itself appends a step that
  overwrites that file with the converted bootloader image; the edge depends
  on the bootloader binary and the converter. A firmware change therefore
  rebuilds: firmware → hex → Qsys regeneration → Quartus compile, as one
  dependency chain. Host tests (`tests/test_platform_map.py`) pin the
  conversion format and the linked-image size limit; the Quartus compile log
  is the vendor-side confirmation that the file is parsed as the memory
  initialization content.
- Quartus resolves the init file relative to the generated module's
  directory for this flow (the qip adds the `.hex` as a HEX file); the final
  check for this claim is the full Quartus compile + timing run recorded in
  the evidence section, not an assumption.
- `sw/payload/` builds the example raw payload binary
  (`build/sw/payload/payload.bin`) with the same toolchain and linker
  fragment; the HPS CLI can load any raw binary, the example is just the
  demo default.
- The HPS `ingrid-mbox` UIO binding is added to the pinned kernel DT patch
  chain (`image/kernel-de10-nano-uio-mbox.patch` +
  `image/kernel-de10-nano-uio-mbox-irq.patch`, see
  [Linux & SD Image](../subsystems/hps/linux-and-sd-image.md)): node at
  lightweight offset `0x8000`, span `0x1000`, `linux,uio-name = "ingrid-mbox"`,
  `interrupt-parent = <&intc>;`, `interrupts = <0 43 IRQ_TYPE_LEVEL_HIGH>;`
  matching `ingrid_mailbox.irq_hps -> hps_0.f2h_irq0[3]` (`FPGA_IRQ3`, GIC ID
  `75`, GIC SPI `43`, active-high level `4`). On a board whose image lacks the
  node the Rust library reports the missing device explicitly; it never falls
  back to guessing `/dev/uioN`. If an older DTB omits `interrupts`,
  `WaitMode::Auto` falls back to bounded polling while `WaitMode::Irq` fails
  explicitly with `IrqNotAvailable`.

## 8. Verification contract

Levels are reported separately, never conflated:

1. **Host/Python**: mapgen rendering + invariants; Intel HEX conversion
   round-trip against the ELF/binary; Ninja graph checks (dependencies,
   QSYS edge contains the conversion); existing `uv run pytest`.
2. **Component simulation (Verilator + Questa)**: mailbox focused bench
   (protocol, shadowing, doorbell/ack races, diagnostics, byte enables,
   reset, IRQ level, page/word addressing); WFI directed core tests
   (wake on locally enabled pending with MIE=0, trap on wake with MIE=1 with
   `mepc=pc+4`, no bus traffic while waiting, ECall/EBreak/MRET/reset
   regressions); existing core suites stay green.
3. **Integration & torture simulation (Verilator + Questa)**:
   - `ingrid_boot_slice` (`sim/bringup/ingrid_boot_slice_sim.sv`,
     `sim/test/test_ingrid_boot_slice.py`): bootloader words loaded into a RAM
     model across independent `clk40`/`clk50` clocks, hold-release, READY +
     `irq_hps`, WFI, doorbell from a modeled HPS port, trap, validation (accept
     and each reject class), `PAYLOAD_ACTIVE` rejection + `irq_hps`,
     unsolicited payload `HPS_NOTIFY` without an HPS-to-core doorbell,
     async notify-vs-W1C ack races, and multi-run mixed `AUTO_RESUME=0/1` warm
     restarts.
   - `ingrid_restart_qsys_sim` (`sim/bringup/ingrid_restart_qsys_sim.sv`,
     `sim/test/test_ingrid_restart_torture.py`): instantiates the real
     QSys-generated `soc_system_mm_interconnect_0` (with all four
     `altera_avalon_st_handshake_clock_crosser` instances) and
     `altera_irq_clock_crosser` to torture-test posted-write draining,
     Avalon-MM stability under stalls, exact-cycle latency-0/delayed read
     acceptance alignments, all 6 `FAULT_STAGE` timeout + late-unstall
     recoveries, real Zig firmware under HPS hammering, and multi-clock-ratio
     randomized consecutive warm restarts.
   - `ingrid_fabric_sim_top` (`sim/verilator/ingrid_fabric_sim_top.sv`,
     `sim/verilator/ingrid_fabric_sim.cpp`, built via `uv run ingrid build hps-sim`
     and tested via `uv run ingrid test hps-sim`): standalone C++ Verilator
     fabric binary driven over a Unix domain socket by the real Rust
     `ingrid-hps` library (`hps/ingrid-hps/tests/verilator_e2e.rs`) and CLI
     subprocess (`hps/cli/tests/verilator_cli_e2e.rs`). Exercises BRAM R/W,
     `core status`/`release`/`restart` (`--hold` & `--auto-resume`),
     `boot run` with `WaitMode::Irq` and `WaitMode::Auto` (`UIO_IRQ_NONE`
     fallback), reject/recovery paths, and `uart-payload.bin` serial TX
     against real Zig firmware without requiring board hardware or faking
     SoCFPGA bridges.
4. **Vendor**: `qsys-generate` for the modified system (checked in CI when
   available) and the full `ninja -f build/build.ninja ghrd-bitstream` +
   timing reports; init-file resolution verified through the compile.
5. **Board**: explicitly manual and never triggered as a build/test side
   effect. Live DE10-Nano verification of SPI `43` UIO interrupt delivery,
   legacy IRQ-less DTB polling fallback, and repeatable warm core restart
   (`--hold` and 5× consecutive `--auto-resume` cycles, after explicit JTAG
   FPGA reconfiguration) is recorded in
   [31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md).
   Fabric UART RX board validation, dedicated live RV64M/CLINT payload runs,
   and Rust-controlled FPGA programming remain pending.

The GHRD clock-crossing, mailbox, and warm-restart CDC constraints are added to
the staged SDC (`platform/ghrd/DE10_NANO_SOC_GHRD.sdc`): `set_false_path` from
the 50 MHz `clk_0` domain to the Platform Designer `mailbox_irq_crosser`
synchronizer registers (the single mailbox CDC owner; `irq_timer` and
`irq_software` are synchronous `core_pll` conduits from `ingrid_clint` with no
wrapper CDC flops), `set_false_path` for `ingrid_spade_core_wrapper` control
crossings (`*release_meta*`, `*restart_req_meta*`, `*reset_phase_meta0*`) and
`ingrid_bringup` status crossings (`halt_meta`, `released_meta`,
`drain_ack_meta`, `reset_ack_meta`), plus `set_max_delay 20.000` (with
`set_false_path -hold`) on `*ingrid_bringup*|*capture*` and
`*drain_stage_gray_meta*`. Nothing relies on an unconstrained CDC.

## 9. HPS Rust boundary library contract

Module layout (all under `hps/`, root Cargo workspace, built for
`armv7-unknown-linux-musleabihf`, Cortex-A9; repository evidence is in
`docs/25-hps-firmware-migration-baseline.md`, Rust + musl pinned through
`toolchain/install-rust.sh`):

- `hps/ingrid-hps` — reusable library with one public boundary API: generated
  platform constants (rendered from the authoritative `build.py` map by the
  crate's Cargo `build.rs` into `OUT_DIR` and by `pybuild.mapgen` into
  `build/generated/ingrid_platform.rs`), shared HAL (`HardwareBackend`,
  `MmioBackend`, `WaitClock`) supporting both `LinuxBackend` (real sysfs,
  `/dev/uioN`, `/dev/mem`) and `SimBackend` (`ingrid_hps::sim`, connecting to
  the standalone Verilator harness over a Unix domain socket),
  UIO device discovery by name (`ghrd-bram`, `ingrid-mbox`), map planning
  metadata, bounds-checked volatile MMIO (mapping-backed views carry shared
  ownership of the live mapping; raw `Mmio::from_raw` construction remains
  `unsafe` with documented lifetime/alignment invariants), GHRD bridge/reset
  primitives, bounds-checked BRAM read/write/verify, modular mailbox behavior
  (request submission with readback, `wait_result(seq, timeout)`, sticky
  diagnostics), ordered boot sequencing (docs/19 §6.5), handoff/result
  readers, FPGA-manager overlay inspection and typed errors. Low-level
  primitives (`Mmio`, map plans, `GhrdHardware`) and composable protocols
  (`Mailbox`, `Bram`, `boot::execute`) stay public. Linux mechanisms (UIO,
  `/dev/mem`, FPGA manager/configfs, bridge controls/resets) remain behind
  the API. Hardware-independent behavioral tests cover these contracts via
  sysfs/temp-file fixtures and mock MMIO (`test-hps-rust`), while opt-in
  Verilator integration tests (`test-hps-sim`) run the real library and CLI
  against `build/sim/verilator-hps/ingrid_fabric_sim`.
  - **Bidirectional IPC v2**: `protocol/ipc.rs` provides `IpcTransport`
    wrapping `Bram` and `Mailbox` with v2 header validation (and clear legacy
    v1 detection), per-ring cursor/`ring_seq` state, non-blocking
    `try_push_h2f_req`/`try_push_h2f_rsp` and
    `try_pop_f2h_rsp`/`try_pop_f2h_req`, 32-bit `owner` handoff ordering,
    Option A malformed-slot recovery, and coalesced `CMD_IPC` doorbells
    (`wake_core_if_idle` never rings while `IRQ_STATUS.PENDING` is set, so the
    sticky `OVERRUN` diagnostic stays clear).
  - **Tokio single-owner driver**: `async_ipc.rs` adds an async driver task
    (Tokio features `rt`, `sync`, `time`, `net`; native and
    `armv7-unknown-linux-musleabihf`) that owns the transport, pending
    request correlation table (`corr_id` + `oneshot` with deadlines), bounded
    command/event channels, and host request dispatch. Outbound helpers cover
    `PING`, `ECHO`, `GET_STATS`, `TEST_CALL_HPS`, and generic requests; late
    responses after requester timeout are validated/advanced through
    `f2h_rsp` and discarded. Inbound kernel requests use
    `HostRequestHandler` with built-in `HOST_ECHO` and `HOST_GET_TIME`
    replies plus coalesced `CMD_IPC`. `LinuxAsyncIrqWaiter` uses
    `tokio::io::unix::AsyncFd` on the opaque `/dev/uioN` handle;
    `SimAsyncIrqWaiter` adapts the blocking `SimIrqWaiter`/`SimWaitClock`
    simulator RPCs through bounded `spawn_blocking` chunks with cancellation
    so outbound commands are not stalled behind simulator IRQ waits.
    `test-hps-rust` exercises transport wire encode/decode, owner ordering,
    strict sequencing, coalescing/backpressure, mock-backed multi-flow driver
    behavior (including out-of-order replies, timeouts, late responses, and
    Option A recovery), and the AsyncFd adapter. `test-hps-sim` boots
    `build/kernel/kernel.bin` and runs the full v2 flow
    (`EVT_BOOT_READY`, `EVT_HEARTBEAT`, `PING`/`ECHO`/`GET_STATS`,
    `TEST_CALL_HPS` → `HOST_ECHO` → `EVT_HOST_CALL_DONE`) when the kernel
    publishes IPC v2; a legacy v1 kernel is detected and reported explicitly
    as skipped rather than treated as a v2 pass.
- `hps/cli` — thin CLI using `clap` for arguments and `tracing` for
  diagnostics. It carries `--sim-socket PATH` (`INGRID_SIM_SOCKET` env
  fallback), `mbox info`, `mbox status`, `boot run --payload FILE [--base BASE]
  [--entry ENTRY] [--timeout MS] [--wait-mode auto|irq|poll]`, existing
  UIO/BRAM/GHRD/core commands, and prints returned data from the library
  rather than implementing Linux mechanisms itself.

Timeouts are mandatory for every poll (no unbounded spin). No hard-coded
`/dev/uio0`: devices are found by sysfs name. 64-bit register fields are two
ordered 32-bit accesses; image writes are read back and verified before the
doorbell. Mailbox behavior is preserved while its implementation is isolated
in `protocol/mailbox.rs` so it can be revisited later.

## 10. File ownership (parallel workstreams)

| Workstream | Owns |
|---|---|
| Orchestrator | `build.py`, `pybuild/`, `docs/`, `platform/ghrd/soc_system.qsys`, `platform/ghrd/DE10_NANO_SoC_GHRD.*`, `platform/ghrd/ip/ingrid_spade_core/*`, `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox_hw.tcl`, `sim/bringup/ingrid_boot_slice_sim.sv`, `tests/`, `Bender.yml` |
| WFI (core) | `src/common.spade`, `src/decode.spade`, `src/main.spade`, `sim/test/test_ingrid_spade_wfi.py`, plus the WFI regression updates in `sim/test/test_ingrid_spade_traps.py` and `sim/test/test_spade_decode.py` |
| Mailbox | `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv`, `platform/ghrd/ip/ingrid_mailbox/README.md`, `sim/test/test_ingrid_mailbox.py` |
| Firmware | `sw/bootloader/*`, `sw/payload/*` |
| HPS library/CLI | `hps/ingrid-hps/**`, `hps/cli/**`, root Cargo workspace, HPS tool/build integration |

Interface changes are negotiated through this document first; dependent code
is not changed until the contract is updated.

## 11. Extension points

- **Replace the mailbox state machine**: `ingrid_mailbox.sv` keeps the
  register file/doorbell/shadow logic in a small section separate from the
  Avalon decode; the software-visible contract is §4.2–§4.4. Substituting a
  more elaborate controller means keeping those registers and the `irq`
  level; the component metadata (`ingrid_mailbox_hw.tcl`) defines the same
  interfaces.
- **Timer**: add a separate Avalon-MM component (e.g. `ingrid_timer`) on
  `clk_0` with an HPS view behind `mm_bridge_0` (new connection, new LW
  offset) and a level `irq` output wired to the core component's separate
  `irq_timer` conduit (already present in the wrapper with its own
  synchronizer; currently unconnected/0; the machine timer stays separate
  from the combined external interrupt vector, no PLIC). The core supports
  machine timer interrupts (cause 7, `mie.MTIE`); the bootloader handler must
  treat non-external interrupts per §6.2. Clock/reset/address/CDC: same
  pattern as the mailbox; do not share state with the mailbox.
- **HPS IRQ (verified in RTL/QSys/DT/Rust/Zig and on live DE10-Nano hardware):**
  `ingrid_mailbox.irq_hps` is wired to `hps_0.f2h_irq0[3]` (GIC SPI 43 / GIC ID
  75, active-high level), exposed via `image/kernel-de10-nano-uio-mbox-irq.patch`,
  and consumed by `Mailbox::wait_result_irq`, `wait_ready_irq`,
  `wait_hps_notify`, `WaitMode::{Auto,Irq,Poll}`, and `ingrid-hps mbox
  notify-{status,ack,wait}` / `boot run --wait-mode`. Polling remains fully
  supported and is verified on board as the automatic fallback on legacy
  IRQ-less DTBs ([31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md)).
- **Repeatable warm core restart (verified in RTL/QSys/Rust/bootloader and on live DE10-Nano hardware):**
  `ingrid_bringup` coordinates the cross-clock quiesce + 5-slave low-bus
  barrier-read + DDR dirty-bank drain + L1 cache invalidation protocol with
  `ingrid_spade_core_wrapper`, resetting the core, `ingrid_uart`,
  `ingrid_clint`, `ingrid_mailbox`, and `ingrid_cache_ctrl` (`soft_reset`)
  while keeping `mm_interconnect_0`, `onchip_memory2_0`, `ingrid_cache_l1_v0`,
  and `f2h_sdram0` intact — distinct from FPGA reconfiguration. See
  [Platform Designer Integration, CDC, and SoC Peripherals](../core-overview/platform-wrapper-and-bus.md)
  and [31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md).

## 12. Evidence and status (filled in after implementation)

See `docs/20-hps-boot-evidence.md` for the implemented result, commands,
machine-readable values, and the exact verification levels reached.
