# DDR3 Main Memory & Spade Cache Seam Developer Guide

**Sources:** `src/cache_seam.spade`, `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`, `platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv`, `sim/test/test_spade_cache_seam.py`, `build.py`

This guide documents Ingrid's **64 MiB DDR3 main-memory path** and the
**platform-agnostic Spade cache seam (`ingrid_cache_seam`)** designed so a
future unified L1 cache can be dropped into `src/cache_seam.spade` without
changing the RV64IM core, platform wrapper address translation, QSys wiring,
Cyclone V SDRAM bank ordering, or HPS/core maintenance registers.

> [!NOTE]
> **Current implementation status:** `src/cache_seam.spade` is an **honest
> pass-through + 64-bit ↔ 256-bit little-endian lane adapter** with **zero
> cache storage, zero tag array, and zero hidden posted write buffer**.
> `ingrid_cache_ctrl.CAPS` explicitly reports `HAS_CACHE_STORAGE = 0`,
> `SIZE_KIB = 0`, `WAYS = 0`, and `HAS_WRITEBACK = 0` (`0x1A00_0000_050E_0001`).
> This document defines the interface contract and verification workflow for
> building a real cache behind the seam — it intentionally does not include a
> cache implementation.

---

## 1. Split Memory Architecture & Path to DDR3

Ingrid separates **uncached shared BRAM** (32 KiB) from **DDR3 main memory**
(64 MiB carved out of Cyclone V HPS SDRAM):

```mermaid
flowchart LR
    CORE["ingrid_spade_core<br/>64-bit Avalon-MM · 32-bit addr"]
    SPLIT["ingrid_spade_core_wrapper<br/>Address Router & Isolation"]
    LOW["avm (64-bit)<br/>mm_interconnect_0<br/>BRAM 0x0..0x7FFF · MMIO 0x20000..0x203FF"]
    TRAP["Local Unmapped Sink<br/>read=0 · write drop · ERR_UNMAPPED"]
    SEAM["ingrid_cache_seam (Spade)<br/>64b <-> 256b · 26b DDR offset"]
    ORDER["Wrapper DDR Master<br/>{6'b001100, addr[25:5]} · burst=1<br/>dirty_bank_mask[7:0] drain"]
    SDRAM["hps_0.f2h_sdram0_data<br/>256-bit WORDS · core_pll<br/>Phys 0x3000_0000..0x33FF_FFFF"]
    CTRL["ingrid_cache_ctrl<br/>Core 0x20300 · HPS LW 0x9000"]

    CORE --> SPLIT
    SPLIT -->|"0x0000_0000..0x0000_7FFF<br/>0x0002_0000..0x0002_03FF"| LOW
    SPLIT -->|"other 32-bit addr"| TRAP
    SPLIT -->|"0x8000_0000..0x83FF_FFFF"| SEAM
    SEAM --> ORDER
    ORDER --> SDRAM
    CTRL <-->|"maint conduit (clk_core)"| ORDER
    SEAM -. "drain_req/ack · inval_req/ack<br/>busy · err_protocol" .- ORDER
```

- **Shared BRAM (`0x0000_0000..0x0000_7FFF`, 32 KiB):** Resident bootloader
  (`0x0000..0x3FFF`), handoff/result records (`0x4000..0x407F`), and
  bidirectional IPC v2 rings (`0x5000..0x7FFF`). Stays **uncached** and bypasses
  `ingrid_cache_seam` completely.
- **DDR3 main memory (core `0x8000_0000..0x83FF_FFFF` ↔ HPS physical
  `0x3000_0000..0x33FF_FFFF`, 64 MiB):** Carries staged payloads, the Zig
  RV64IM kernel image, ~63.9 MiB kernel heap, stack guard, and stack.
  All DDR accesses pass through `ingrid_cache_seam`.
- **Out-of-window isolation:**
  - Physical addresses with nonzero upper 32 bits (`addr >> 32 != 0`) trap
    inside `src/main.spade` before reaching `avm`.
  - Any other 32-bit address outside BRAM (`0x0..0x7FFF`), core MMIO
    (`0x20000..0x203FF`), and DDR (`0x8000_0000..0x83FF_FFFF`) is intercepted
    inside `ingrid_spade_core_wrapper`: reads return `64'd0` immediately,
    writes are dropped, `err_unmapped_pulse` latches sticky
    `CACHE_CTRL.STATUS.ERR_UNMAPPED`, and **zero** transactions reach `avm` or
    `avm_ddr`.

---

## 2. Exact `ingrid_cache_seam` Entity Contract (`src/cache_seam.spade`)

The entity is exported with `#[no_mangle(all)]` in the `core_pll` clock domain:

```spade
#[no_mangle(all)]
entity ingrid_cache_seam(
    clk: clock,
    rst: bool,
    // Core-facing Avalon-MM slave (64-bit, 26-bit byte offset in 64 MiB DDR).
    core_address: uint<26>,
    core_read: bool,
    core_write: bool,
    core_writedata: uint<64>,
    core_byteenable: uint<8>,
    core_waitrequest: inv bool,
    core_readdata: inv uint<64>,
    core_readdatavalid: inv bool,
    // DDR-facing Avalon-MM master (256-bit, 26-bit byte offset, 32-byte aligned).
    ddr_waitrequest: bool,
    ddr_readdata: uint<256>,
    ddr_readdatavalid: bool,
    ddr_address: inv uint<26>,
    ddr_read: inv bool,
    ddr_write: inv bool,
    ddr_writedata: inv uint<256>,
    ddr_byteenable: inv uint<32>,
    // Explicit cache maintenance and status.
    drain_req: bool,
    drain_ack: inv bool,
    inval_req: bool,
    inval_ack: inv bool,
    busy: inv bool,
    err_protocol: inv bool,
)
```

### Signal Specification

| Group | Signal | Dir | Width | Contract |
|---|---|---|---:|---|
| Clock / Reset | `clk` | In | 1 | `core_pll.outclk0` (50 MHz default via `build.py`). |
| Clock / Reset | `rst` | In | 1 | Synchronous active-high **hard** reset only (`core_reset_controller.reset_out`). **Never** pulsed during warm core restart so in-flight DDR transactions cannot violate Avalon-MM stability. |
| Core Slave (`AvalonSlaveMM<64, 26>`) | `core_address` | In | 26 | Byte offset inside 64 MiB DDR (`0x000_0000..0x3FF_FFFF`). `[25:5]` = 32-byte line index; `[4:3]` = little-endian 64-bit lane (`0..3`); `[2:0]` ignored (sub-word bytes come from `core_byteenable`). |
| Core Slave | `core_read`, `core_write` | In | 1 | Single-beat read/write command (`waitrequestAllowance = 0`). Simultaneous `core_read && core_write` is illegal: rejected locally, no DDR op issued, pulses `err_protocol`. |
| Core Slave | `core_writedata`, `core_byteenable` | In | 64 / 8 | Little-endian 64-bit payload and byte enables. A write with `core_byteenable == 0` completes locally with zero DDR write. |
| Core Slave | `core_waitrequest` | Out | 1 | High while idle, busy, or in maintenance; deasserts for one registered cycle (`WriteAck` or `ReadAckRespond`) so there is **no combinational path** from `ddr_waitrequest` to `core_waitrequest`. |
| Core Slave | `core_readdata`, `core_readdatavalid` | Out | 64 / 1 | Driven synchronously during `ReadAckRespond` on the same cycle `core_waitrequest == 0` (latency-0 read response matching `ingrid_spade_memory`). |
| DDR Master (`AvalonMasterMM<256, 26>`) | `ddr_address` | Out | 26 | Always 32-byte aligned (`ddr_address[4:0] == 5'b0`). Driven strictly from FFs (gated by `!rst`). |
| DDR Master | `ddr_read`, `ddr_write` | Out | 1 | Single-beat commands (`waitrequestAllowance = 0`). Held bit-stable across arbitrary `ddr_waitrequest` stalls. |
| DDR Master | `ddr_writedata`, `ddr_byteenable` | Out | 256 / 32 | Writes place `core_writedata` at `[lane*64 +: 64]` and `core_byteenable` at `[lane*8 +: 8]` (zeros elsewhere). Reads always drive `ddr_byteenable = 32'hFFFF_FFFF`. |
| DDR Master | `ddr_waitrequest`, `ddr_readdata`, `ddr_readdatavalid` | In | 1 / 256 / 1 | Accepts same-edge (latency 0) or delayed (latency ≥ 1) `ddr_readdatavalid`. Unexpected `ddr_readdatavalid` pulses `err_protocol`. |
| Maintenance | `drain_req` / `drain_ack` | In / Out | 1 | Level-sensitive 4-phase handshake. Completes any in-flight DDR op (and flushes any future dirty lines) before raising `drain_ack`. Higher priority than `inval_req`. |
| Maintenance | `inval_req` / `inval_ack` | In / Out | 1 | Level-sensitive 4-phase handshake. Completes any in-flight DDR op and invalidates all tag entries before raising `inval_ack`. |
| Status | `busy`, `err_protocol` | Out | 1 | `busy = !rst && (state != Idle)`; `err_protocol` pulses on simultaneous `core_read && core_write` or spurious `ddr_readdatavalid`. |

---

## 3. Platform Wrapper Responsibilities (Outside the Seam)

`ingrid_spade_core_wrapper.sv` deliberately owns all **Cyclone V-specific**
translation and ordering so `src/cache_seam.spade` stays portable:

1. **Direct 1:1 `f2h_sdram0` WORDS translation:**
   `avm_ddr` connects directly to `hps_0.f2h_sdram0_data` (256-bit, `WORDS`
   addressing, `core_pll` clock, `avm_ddr_burstcount = 8'd1`). The wrapper
   hardwires the upper 6 address bits from `ingrid_cache_ctrl_map_pkg`:
   ```systemverilog
   avm_ddr_address[26:0] = { INGRID_DDR_F2SDRAM_WORD_PREFIX[5:0], seam_ddr_address[25:5] };
   // INGRID_DDR_F2SDRAM_WORD_PREFIX = 6'b001100 (0x0C)
   // Word range: 27'h180_0000 .. 27'h19F_FFFF -> Physical bytes 0x3000_0000 .. 0x33FF_FFFF
   ```
   Hardware makes it impossible for the core or cache seam to address HPS SDRAM
   outside the 64 MiB carveout.
2. **Cyclone V `dirty_bank_mask[7:0]` inter-bank ordering:**
   On live DE10-Nano hardware, Cyclone V's SDRAM controller runs with
   `ADDRORDER = 0` (`CHIP-ROW-BANK-COL`) and `REORDEREN = 1`, which allows
   writes to different SDRAM banks (`ddr_offset[14:12]`, 4 KiB bank stride) to
   commit out of order relative to lightweight-bridge writes (`mm_bridge_0`).
   The wrapper therefore tracks every accepted `seam_ddr_write` in
   `dirty_bank_mask_q[seam_ddr_address[14:12]] <= 1'b1`.
   A **Platform DDR Drain** runs:
   1. 4-phase `seam.drain_req` → `seam.drain_ack`, then
   2. One 256-bit readback barrier per dirty bank `b` (or all 8 banks on
      `CMD.DRAIN_FORCE`) at `{6'b001100, 11'b0, b[2:0], 7'b0}` (physical
      `0x3000_0000 + (b << 12)`), clearing bit `b` on `avm_ddr_readdatavalid`.
      During wrapper-owned bank readbacks (`ddr_wrapper_own_q == 1`), the
      wrapper drives `seam_ddr_waitrequest_in = 1` and
      `seam_ddr_readdatavalid_in = 0` so `seam.err_protocol` never triggers.
3. **Automatic ordering triggers:**
   - **ISA ordering:** `FENCE` and both sides of every atomic request a full
     platform barrier. The wrapper completes the five low-bus readbacks and
     drains each dirty DDR bank before acknowledging the core. Atomics are
     conservatively ordered even when their `aq`/`rl` bits are clear.
   - **Core writes to HPS-visible BRAM (`0x0..0x7FFF`) or mailbox
     (`0x20000..0x200FF`):** whenever `dirty_bank_mask_q != 0`, the wrapper
     holds `core_avm_waitrequest = 1`, runs Platform DDR Drain, and then
     forwards the low-bus write so HPS always sees committed DDR data once the
     BRAM flag or `HPS_NOTIFY` IRQ arrives.
   - **Warm core restart (`ingrid_bringup`):** after quiescing the core and
     running the 5 low-bus barrier reads (`BRAM`, `MBOX`, `UART`, `CLINT`,
     `CACHE_CTRL`), the wrapper runs Platform DDR Drain (`DRAIN_DDR = 8`) and
     `seam.inval` (`INVAL_CACHE = 9`) before asserting `core_soft_rst`
     (`HOLD_RESET = 10`).
   - **Explicit maintenance (`ingrid_cache_ctrl`):** services `CMD.DRAIN`,
     `CMD.DRAIN_FORCE`, and `CMD.INVAL_ALL` from either core `s0` (`0x20300`)
     or HPS `s1` (`0xFF20_9000`) in both `C_HELD` and `C_RUN`.

---

## 4. Transaction Timelines

### A. Core Read (Latency-0 and Latency-N) with `ddr_waitrequest` Backpressure

```mermaid
sequenceDiagram
    participant Core as Core Wrapper (64-bit)
    participant Seam as ingrid_cache_seam
    participant DDR as avm_ddr (256-bit)

    Note over Core,DDR: 1. Delayed Read (ddr_waitrequest stall + latency >= 1)
    Core->>Seam: core_read=1, core_address=0x000_0048 (line 0x40, lane 1)
    Note right of Seam: Idle -> IssueRead (core_waitrequest=1)
    Seam->>DDR: ddr_read=1, ddr_address=0x000_0040, ddr_byteenable=32'hFFFF_FFFF
    DDR-->>Seam: ddr_waitrequest=1 (stall, Seam holds ddr_* bit-stable)
    DDR-->>Seam: ddr_waitrequest=0, ddr_readdatavalid=0 (IssueRead -> WaitRead)
    Seam->>DDR: ddr_read=0
    DDR-->>Seam: ddr_readdatavalid=1, ddr_readdata=line256 (WaitRead -> ReadAckRespond)
    Seam-->>Core: core_waitrequest=0, core_readdatavalid=1, core_readdata=line256[127:64]

    Note over Core,DDR: 2. Same-Cycle Latency-0 Read
    Core->>Seam: core_read=1, core_address=0x000_0058 (line 0x40, lane 3)
    Seam->>DDR: ddr_read=1, ddr_address=0x000_0040, ddr_byteenable=32'hFFFF_FFFF
    DDR-->>Seam: ddr_waitrequest=0, ddr_readdatavalid=1 (IssueRead -> ReadAckRespond)
    Seam-->>Core: core_waitrequest=0, core_readdatavalid=1, core_readdata=line256[255:192]
```

### B. Core Write (Lane/BE Mapping & `core_byteenable == 0` No-Op)

```mermaid
sequenceDiagram
    participant Core as Core Wrapper (64-bit)
    participant Seam as ingrid_cache_seam
    participant DDR as avm_ddr (256-bit)

    Note over Core,DDR: 1. Normal Write (lane 2, partial BE = 8'h0F -> DDR BE = 32'h000F_0000)
    Core->>Seam: core_write=1, core_address=0x000_0110, core_byteenable=8'h0F
    Note right of Seam: Idle -> IssueWrite (core_waitrequest=1, zero posted buffer)
    Seam->>DDR: ddr_write=1, ddr_address=0x000_0100, ddr_byteenable=32'h000F_0000
    DDR-->>Seam: ddr_waitrequest=1 (Seam holds ddr_* stable, core_waitrequest=1)
    DDR-->>Seam: ddr_waitrequest=0 (accepted -> WriteAck on next edge)
    Seam->>DDR: ddr_write=0
    Seam-->>Core: core_waitrequest=0 (1 registered cycle, WriteAck -> Idle)

    Note over Core,DDR: 2. Zero-Byte-Enable Write (local no-op, zero DDR traffic)
    Core->>Seam: core_write=1, core_byteenable=8'h00
    Note right of Seam: Idle -> WriteAck directly (ddr_write stays 0)
    Seam-->>Core: core_waitrequest=0 (1 cycle)
```

### C. 4-Phase Maintenance (`drain_req/ack` & `inval_req/ack`) Idle and Mid-Transaction

```mermaid
sequenceDiagram
    participant Wrap as Core Wrapper
    participant Core as Core Slave Port
    participant Seam as ingrid_cache_seam
    participant DDR as avm_ddr

    Note over Wrap,DDR: 1. Idle (simultaneous drain_req + inval_req -> drain wins first)
    Wrap->>Seam: drain_req=1, inval_req=1
    Seam-->>Wrap: drain_ack=1, inval_ack=0, busy=1 (core_waitrequest=1)
    Wrap->>Seam: drain_req=0 (inval_req still 1)
    Seam-->>Wrap: drain_ack=0 (1-cycle Idle gap), then inval_ack=1
    Wrap->>Seam: inval_req=0
    Seam-->>Wrap: inval_ack=0, busy=0

    Note over Wrap,DDR: 2. Mid-Flight Write (active DDR op retires before ack rises)
    Core->>Seam: core_write=1 (IssueWrite, stalled on ddr_waitrequest=1)
    Wrap->>Seam: drain_req=1
    Note right of Seam: drain_ack stays 0, ddr_write stays stable!
    DDR-->>Seam: ddr_waitrequest=0 (accepted -> WriteAck)
    Seam-->>Core: core_waitrequest=0 (write retires to core)
    Note right of Seam: WriteAck -> DrainAck (blocks any new core cmd!)
    Seam-->>Wrap: drain_ack=1 (core_waitrequest=1, ddr_read/write=0)
    Wrap->>Seam: drain_req=0
    Seam-->>Wrap: drain_ack=0 (DrainAck -> Idle, waiting core cmd proceeds)
```

---

## 5. Rules for Implementing a Future Spade L1 Cache Behind This Seam

When replacing the pass-through internals of `src/cache_seam.spade` with a real
unified L1 cache (recommended first step: **direct-mapped or 2-way
write-through, no-write-allocate** using M10K line RAM + tag/valid RAM):

1. **Preserve the exact entity signature & timing guarantees:**
   - Keep `#[no_mangle(all)] entity ingrid_cache_seam(...)` ports unchanged.
   - Never introduce a combinational path from `ddr_waitrequest` to
     `core_waitrequest` or drop an asserted `ddr_read`/`ddr_write` while
     `ddr_waitrequest == 1`.
   - Never depend on warm restart pulsing `rst`; only hard `rst` resets the
     seam, while warm restart uses `drain_req` followed by `inval_req`.
2. **Write-through & visibility/ordering policy:**
   - **Write-through without an escaping posted write buffer** is the intended
     first cache policy: every core write updates any matching cached line AND
     completes on `ddr_write` before `core_waitrequest` deasserts (`WriteAck`).
     That keeps `dirty_bank_mask[7:0]` in the wrapper completely accurate with
     zero wrapper changes.
   - If you later add a write-back cache (`HAS_WRITEBACK = 1`), `drain_req`
     **must** write back every dirty line over `ddr_write` (wait for every
     `ddr_waitrequest == 0`) before raising `drain_ack`, so the wrapper's
     subsequent bank readbacks observe all evicted lines.
3. **Instruction synchronization & explicit ISA limitations:**
   - `FENCE` waits for the platform barrier; **`FENCE.I` (`Zifencei`) is NOT implemented**
     and traps as Illegal Instruction (`cause 2`). Do not claim `FENCE.I` or
     self-modifying code support without separately adding core decode and a
     dedicated `inval_req` hook.
   - **DMA / HPS staging coherence protocol:** HPS stages new DDR binaries only
     while the core is idle/held (enforced by the HPS ownership guard and warm
     restart). Before jumping to a newly staged DDR payload, the resident
     bootloader (`sw/bootloader/bootloader.zig`) issues
     `CACHE_CTRL.CMD.INVAL_ALL` (`0x0002_0310`) and polls `STATUS.BUSY == 0`
     (`0x0002_0318`). Warm restart also issues `seam.drain` + dirty-bank
     readbacks + `seam.inval` automatically before resetting the core.
4. **Honest `ingrid_cache_ctrl.CAPS` reporting:**
   - Today `PlatformMapConfig` in `build.py` sets `cache_ctrl_has_cache_storage
     = False`, `cache_ctrl_size_kib = 0`, `cache_ctrl_ways = 0`, and
     `cache_ctrl_has_writeback = False` (enforced by `validate_platform_map` in
     `pybuild/config/platform_map.py`).
   - Only flip `cache_ctrl_has_cache_storage = True` (and set actual
     `cache_ctrl_size_kib` / `cache_ctrl_ways`) in `build.py` once real cache
     storage is implemented and verified; `pybuild.mapgen` will automatically
     update `INGRID_CACHE_CTRL_CAPS_VALUE` across RTL, Rust, Zig, C, and docs.

---

## 6. Running the Seam Contract Tests

The standalone cocotb suite `sim/test/test_spade_cache_seam.py` tests
`ingrid_cache_seam` directly against a strict 256-bit Avalon-MM slave BFM
(`Ddr256SlaveBfm`) with live stability, alignment, and protocol monitors:

```bash
# Build generated Spade HDL and run the standalone seam suite (Verilator)
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_cache_seam --test-module test_spade_cache_seam

# Same suite under licensed Questa
uv run python -m pybuild.sim.runner --root . --sim questa \
    --dut ingrid_cache_seam --test-module test_spade_cache_seam
```

### Contract Tests Included Today (Pass for Pass-Through AND Any Future Cache)

1. `test_reset_defaults_and_reset_recovery` — reset defaults with hostile inputs + mid-stall synchronous reset recovery.
2. `test_all_lanes_byteenables_boundaries_and_zero_be` — all 4 64-bit lanes, RV64 `SB`/`SH`/`SW`/`SD`, 64 MiB boundaries (`0x000_0000`..`0x3FF_FFE0`), `addr[2:0]` masking, and `core_byteenable == 0` local no-op.
3. `test_read_latency_zero_and_delayed_responses` — same-edge (latency 0) and delayed (latency 1..10) `ddr_readdatavalid`.
4. `test_backpressure_and_zero_posted_write_buffer` — 12-cycle `ddr_waitrequest` stability, zero combinational feed-through, zero early write retirement.
5. `test_drain_and_inval_idle_priority_and_mid_transaction` — idle 4-phase handshakes, `drain` priority over `inval`, and mid-write/mid-read maintenance blocking back-to-back commands.
6. `test_protocol_error_detection` — `err_protocol` on `core_read && core_write` and spurious `ddr_readdatavalid` across Idle/IssueWrite/IssueRead/DrainAck.
7. `test_randomized_scoreboard_with_backpressure_and_maintenance` — 250 randomized back-to-back ops with variable stalls, latencies, and concurrent maintenance against a reference DDR model.

### Future Cache-Storage-Only Tests (Gated Until `HAS_CACHE_STORAGE == 1`)

The following tests are intentionally deferred while the seam is pass-through
(`HAS_CACHE_STORAGE == 0`) and should be enabled once real cache storage is
added:
- **Read hit without DDR traffic:** second read to any lane in a previously
  fetched 32-byte line completes without incrementing `bfm.read_count`.
- **Invalidate-all forces refill:** asserting `inval_req`→`inval_ack` after a
  cached read causes the next read to miss and observe externally modified DDR
  contents (simulating HPS staging).
- **Write-through hit update / write-back eviction on drain:** verifies line
  coherence on partial-BE write hits and (if `HAS_WRITEBACK == 1`) dirty
  eviction during `drain_req`→`drain_ack`.

---

## 7. Single-Hart RV64A (`Zaamo` + `Zalrsc`) Atomicity & Bus Boundary

The core implements **single-hart RV64A** (`LR.W/D`, `SC.W/D`, and all 18
`AMOSWAP`/`ADD`/`XOR`/`AND`/`OR`/`MIN`/`MAX`/`MINU`/`MAXU.{W,D}` operations;
no `Zabha`/`Zacas`/`Zawrs`/`Zalasr`) **strictly inside `ingrid_spade_core`**
over the existing 64-bit Avalon-MM master, with **zero changes to
`ingrid_cache_seam` or `avm_ddr`**.

### Single-Hart Semantics & Core-Local Reservation Policy

- **Core-local reservation (`Zalrsc`):** `LR.W/D` issues a normal read on the
  core's Avalon-MM master and sets `(res_valid, res_addr, res_width)` only
  after the read succeeds (`LR.W` sign-extends to 64 bits; `rs2 != 0` traps
  Illegal Instruction cause 2). `SC.W/D` succeeds (`rd = 0`) and issues a
  normal bus write iff `res_valid` holds and `(addr, width)` match; otherwise
  `SC` emits **no bus write** and writes `rd = 1`. The reservation clears on
  **every** `SC` (success or fail), every retired core store (`SB`/`SH`/`SW`/`SD`/
  `AMO`), every trap or interrupt entry, `MRET`/`SRET`, and reset.
- **Non-interruptible read-modify-write (`Zaamo`):** every `AMO*.{W,D}`
  executes as one architectural instruction (`read -> compute -> write`) with
  interrupt entry suppressed between read and write. Both `rd = old_val`
  (sign-extended for `.W`) and `minstret` commit only after the write
  completes; `rd = x0` still performs the full memory read-modify-write.
- **Natural alignment:** `LR` misaligned traps Load Address Misaligned
  (cause 4); `SC`/`AMO` misaligned traps Store/AMO Address Misaligned (cause 6),
  pre-bus with zero bus traffic.

### RAM-Only (`amo_allowed`) Restriction vs. Peripheral MMIO

Atomic instructions are permitted **only on RAM regions** (32 KiB shared BRAM
`0x0000_0000..0x0000_7FFF` and 64 MiB DDR3 `0x8000_0000..0x83FF_FFFF`).
`ingrid_spade_core_wrapper` drives a 1-bit combinational `amo_allowed` input
(`is_bram || is_ddr`) purely from the core's registered `data_addr_r` in
`DataRequest`. Targeting peripheral MMIO (`ingrid_mailbox`, `ingrid_uart`,
`ingrid_clint`, `ingrid_cache_ctrl`) or any unmapped address with `!amo_allowed`
traps **pre-bus** with **Load Access Fault (cause 5)** for `LR` and
**Store/AMO Access Fault (cause 7)** for `SC`/`AMO` — guaranteeing zero MMIO
side effects.

### HPS / DMA Ownership Boundary & Future Multi-Hart Note

> [!IMPORTANT]
> **No Cross-Master Hardware Atomicity With HPS / DMA:**
> Cyclone V `hps_0.f2h_sdram0_data` and dual-port `onchip_memory2_0` do **not**
> provide hardware cache coherence or cross-master exclusive/atomic monitors
> between the ARM Cortex-A9 HPS (or DMA engines) and the soft core. RV64A
> atomics are strictly **single-hart** (atomic across interrupts, traps, and
> software contexts on this core). Coordination with HPS continues to use
> uncached SPSC BRAM rings (`m2s_events`, `IPC v2`) with atomic 32-bit `owner`
> handoffs and automatic wrapper `dirty_bank_mask[7:0]` DDR drain barriers on
> BRAM/mailbox writes.
>
> **Future Multi-Hart Path:** Supporting multiple FPGA soft-core harts sharing
> BRAM/DDR will require an FPGA-side coherent interconnect or atomic arbiter
> providing reservation snooping/invalidation across harts and serialized AMO
> RMW execution in front of `ingrid_cache_seam` / `onchip_memory2_0`.
