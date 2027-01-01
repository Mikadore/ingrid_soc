# DDR3 Main Memory & Unified L1 Cache (`ingrid_cache_l1_v0`)

**Sources:** `src/cache_l1_v0.spade`, `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`, `platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv`, `sim/test/test_spade_cache_l1_v0.py`, `build.py`

This guide documents Ingrid's **64 MiB DDR3 main-memory path** and the
**platform-agnostic Spade unified L1 cache (`ingrid_cache_l1_v0`)** sitting
behind the stable core/DDR boundary so cache microarchitecture upgrades never
require changes to the RV64IM core, platform wrapper address translation, QSys
wiring, Cyclone V SDRAM bank ordering, or HPS/core maintenance registers.

> [!NOTE]
> **Current implementation (`ingrid_cache_l1_v0`):** `src/cache_l1_v0.spade`
> implements a **16 KiB direct-mapped, write-through, no-write-allocate unified
> L1 cache** (`512 sets × 32-byte lines`) using portable Spade simple dual-port
> BRAMs (`std::mem::simple_dual_port_ram` → 17 Cyclone V M10Ks: 1× `512×12` tag
> RAM + 4× `512×64` data lane RAMs) and a 512-bit valid FF bitmask for 1-cycle
> reset/invalidation, with **zero posted write buffer**.
> `ingrid_cache_ctrl.CAPS` explicitly reports `HAS_CACHE_STORAGE = 1`,
> `UNIFIED_I_D = 1`, `HAS_DRAIN = 1`, `HAS_INVAL_ALL = 1`, `HAS_WRITEBACK = 0`,
> `LINE_LOG2 = 5` (32 B), `SIZE_KIB = 16`, `WAYS = 1`, and
> `DDR_WINDOW_LOG2 = 26` (`0x1A01_0010_050F_0001`).

---

## 1. Split Memory Architecture & Path to DDR3

Ingrid separates **uncached shared BRAM** (32 KiB) from **cached DDR3 main
memory** (64 MiB carved out of Cyclone V HPS SDRAM):

```mermaid
flowchart LR
    CORE["ingrid_spade_core<br/>64-bit Avalon-MM · 32-bit addr"]
    SPLIT["ingrid_spade_core_wrapper<br/>Address Router & Isolation"]
    LOW["avm (64-bit)<br/>mm_interconnect_0<br/>BRAM 0x0..0x7FFF · MMIO 0x20000..0x206FF<br/>HDMI RAM 0x24000/0x28000 · PLIC 0x0C00_0000"]
    TRAP["Local Unmapped Sink<br/>read=0 · write drop · ERR_UNMAPPED"]
    L1["ingrid_cache_l1_v0 (Spade)<br/>16 KiB DM WT/NWA · 64b <-> 256b"]
    ORDER["Wrapper DDR Master<br/>{6'b001100, addr[25:5]} · burst=1<br/>dirty_bank_mask[7:0] drain"]
    SDRAM["hps_0.f2h_sdram0_data<br/>256-bit WORDS · core_pll<br/>Phys 0x3000_0000..0x33FF_FFFF"]
    CTRL["ingrid_cache_ctrl<br/>Core 0x20300 · HPS LW 0x9000"]

    CORE --> SPLIT
    SPLIT -->|"0x0000_0000..0x0000_7FFF<br/>0x0002_0000..0x0002_06FF<br/>HDMI RAM · PLIC"| LOW
    SPLIT -->|"other 32-bit addr"| TRAP
    SPLIT -->|"0x8000_0000..0x83FF_FFFF"| L1
    L1 --> ORDER
    ORDER --> SDRAM
    CTRL <-->|"maint conduit (clk_core)"| ORDER
    L1 -. "drain_req/ack · inval_req/ack<br/>inval_line_req/addr/ack · busy · err_protocol" .- ORDER
```

- **Shared BRAM (`0x0000_0000..0x0000_7FFF`, 32 KiB):** Resident bootloader
  (`0x0000..0x3FFF`), handoff/result records (`0x4000..0x407F`), `m2s_events`
  (`0x4800..0x4FFF`), and bidirectional IPC v2 rings (`0x5000..0x7FFF`). Stays
  **uncached** and bypasses `ingrid_cache_l1_v0` completely.
- **DDR3 main memory (core `0x8000_0000..0x83FF_FFFF` ↔ HPS physical
  `0x3000_0000..0x33FF_FFFF`, 64 MiB):** Carries staged payloads, the Zig
  RV64IMAC+`Zbb` S-mode kernel image, ~63.9 MiB kernel heap, stack guard, and
  stack. All DDR instruction fetches and data accesses pass through
  `ingrid_cache_l1_v0`.
- **Out-of-window isolation:**
  - Physical addresses with nonzero upper 32 bits (`addr >> 32 != 0`) trap
    inside `src/main.spade` before reaching `avm`.
  - Any other 32-bit address outside BRAM (`0x0..0x7FFF`), core MMIO / HDMI
    (`0x20000..0x206FF`, `0x24000..0x24FFF`, `0x28000..0x2FFFF`), PLIC
    (`0x0C00_0000..0x0C3F_FFFF`), and DDR (`0x8000_0000..0x83FF_FFFF`) is
    intercepted inside `ingrid_spade_core_wrapper`: reads return `64'd0`
    immediately, writes are dropped, `err_unmapped_pulse` latches sticky
    `CACHE_CTRL.STATUS.ERR_UNMAPPED`, and **zero** transactions reach `avm` or
    `avm_ddr`.

---

## 2. Exact `ingrid_cache_l1_v0` Entity Contract (`src/cache_l1_v0.spade`)

The entity is exported with `#[no_mangle(all)]` in the `core_pll` clock domain:

```spade
#[no_mangle(all)]
entity ingrid_cache_l1_v0(
    clk: clock,
    rst: bool,
    // Core-facing Avalon-MM slave (64-bit, 26-bit byte offset in 64 MiB DDR).
    core_address: uint<26>,
    core_read: bool,
    core_write: bool,
    core_writedata: uint<64>,
    core_byteenable: uint<8>,
    core_uncached: bool,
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
    inval_line_req: bool,
    inval_line_addr: uint<26>,
    inval_line_ack: inv bool,
    busy: inv bool,
    err_protocol: inv bool,
)
```

### Geometry & Storage Organization

| Property | Value | Details |
|---|---|---|
| Total capacity | **16 KiB** | Unified instruction + data cache covering core DDR `0x8000_0000..0x83FF_FFFF` |
| Geometry | **Direct-mapped** (`WAYS = 1`), **512 sets**, **32-byte lines** | Matches the 256-bit `hps_0.f2h_sdram0_data` single-beat width 1:1 |
| Address split (`core_address[25:0]`) | `[25:14]` 12-bit tag \| `[13:5]` 9-bit set index \| `[4:3]` 64-bit lane \| `[2:0]` ignored | Sub-64-bit lane selection comes from `core_byteenable[7:0]` |
| Write policy | **Synchronous write-through, no-write-allocate** | Write hits byte-merge into the matching lane RAM during `Lookup` and then write through to DDR (keeping cached `PMA` aliases coherent even for `Svpbmt` `NC`/`IO` uncached writes); write misses bypass cache allocation. Zero posted write buffer (`core_waitrequest` only drops in `WriteAck` after DDR accepts) |
| `Svpbmt` uncached bypass (`core_uncached`) | `core_avm_pbmt != 2'b00` (`NC` or `IO`) | Latched into `req_uncached` on acceptance. Uncached reads force L1 miss (`cache_hit && !req_uncached`) to always fetch fresh 256-bit lines from `avm_ddr` and suppress L1 refill/allocation (`do_refill = ddr_read_arrived && !req_uncached`). Uncached writes stay synchronous write-through (updating any matching cached alias without allocating) |
| Data & Tag storage | `4 × [uint<64>; 512]` lane RAMs + `1 × [uint<12>; 512]` tag RAM | Portable `std::mem::simple_dual_port_ram` (1-cycle synchronous read, no byte enables → clean Cyclone V M10K `altsyncram` inference: `17` M10Ks total) |
| Valid tracking | `512`-bit FF bitmask (`valid: uint<512>`) | Hard `rst` and `InvalAck` clear all 512 sets in **1 cycle** with zero DDR traffic |

### Internal RTL Datapath (`src/cache_l1_v0.spade`)

```mermaid
flowchart LR
    subgraph COREIN["Core Slave & Maintenance Priority"]
        CADDR["core_address[25:0]\ntag[25:14] 12b | index[13:5] 9b | lane[4:3] 2b"]
        PRIO["Priority Arbiter (Idle / Ack)\ndrain_req > inval_req > inval_line_req > core cmd"]
        CAP["Registered Request FFs\nreq_tag, req_index, req_lane\nreq_is_write, req_wdata, req_be"]
    end

    subgraph STORAGE["17-M10K Portable Storage + 512b Valid FFs"]
        TAG["tag_ram (1 M10K)\nsimple_dual_port_ram (512 x 12-bit)\n1-cycle sync read, refill write only"]
        DATA["d0..d3 lane RAMs (4 x 4 = 16 M10Ks)\n4 x simple_dual_port_ram (512 x 64-bit)\nno byte enables (Cyclone V M10K safe)"]
        VALID["valid[511:0] FFs\n1-cycle clear on rst / InvalAck\n1-bit clear on InvalLineLookup tag_match"]
    end

    subgraph HITPATH["Lookup, Byte-Merge & Refill"]
        CMP["Hit Check (Lookup)\ntag_match = (tag_rdata == req_tag)\ncache_hit = valid[req_index] && tag_match"]
        MERGE["Write-Hit Lane Merge\nmerge_u64(lookup_word, req_wdata, req_be)\nwrites target lane RAM only"]
        RDATA["saved_rdata[63:0] FF\nReadAckRespond (latency-0 to core)\ncore_waitrequest=0 only in Ack states"]
    end

    subgraph DDROUT["DDR Master & Wrapper Bank Tracker"]
        DDRM["AvalonMasterMM (256b data, 26b addr, FF-driven)\nddr_address = {req_tag, req_index, 5'b0}\nexpand_writedata/byteenable | unpack_line"]
        BANK["Wrapper dirty_bank_mask[7:0]\nsets bit ddr_address[14:12] on write\nclears on 256b bank readback barrier"]
    end

    CADDR --> PRIO
    PRIO --> CAP
    CAP -->|"rd_idx (Option::Some)"| TAG
    CAP -->|"rd_idx (Option::Some)"| DATA
    CAP -->|"req_index_mask"| VALID

    TAG --> CMP
    VALID --> CMP
    DATA -->|"select_lane -> lookup_word"| RDATA
    DATA -->|"lookup_word"| MERGE
    CMP -->|"do_write_hit"| MERGE
    MERGE -->|"target lane wr"| DATA
    CMP -->|"do_read_hit"| RDATA
    CMP -->|"read miss or write"| DDRM
    DDRM -->|"ddr_read_arrived (4 lanes + tag + valid)"| DATA
    DDRM -->|"tag_wr"| TAG
    DDRM -->|"set valid[req_index]"| VALID
    DDRM -->|"extract_lane"| RDATA
    DDRM --> BANK
```

### `CacheState` Finite State Machine (11 States)

```mermaid
stateDiagram-v2
    [*] --> Idle : rst = 1 (hard reset only, clears valid[511:0])

    Idle --> DrainAck : drain_req (highest priority)
    Idle --> InvalAck : !drain_req & inval_req
    Idle --> InvalLineLookup : !drain_req & !inval_req & inval_line_req
    Idle --> WriteAck : core_write & !core_read & byteenable == 0 (local no-op)
    Idle --> Lookup : valid core_read or non-zero-BE core_write (starts M10K read)

    Lookup --> ReadAckRespond : !req_is_write & cache_hit & !req_uncached (latches lookup_word, 0 DDR ops)
    Lookup --> IssueRead : !req_is_write & (!cache_hit | req_uncached)
    Lookup --> IssueWrite : req_is_write (if cache_hit: byte-merges lane RAM; always WT)

    IssueWrite --> IssueWrite : ddr_waitrequest == 1 (holds ddr_* bit-stable)
    IssueWrite --> WriteAck : ddr_write_done (zero posted write buffer)

    IssueRead --> IssueRead : ddr_waitrequest == 1 (holds ddr_* bit-stable)
    IssueRead --> ReadAckRespond : ddr_read_done & ddr_readdatavalid (latency-0 refill)
    IssueRead --> WaitRead : ddr_read_done & !ddr_readdatavalid (latency >= 1)

    WaitRead --> WaitRead : !ddr_readdatavalid
    WaitRead --> ReadAckRespond : ddr_readdatavalid (if !req_uncached: refills tag + 4 lanes + valid[idx])

    WriteAck --> DrainAck : drain_req
    WriteAck --> InvalAck : !drain_req & inval_req
    WriteAck --> InvalLineLookup : !drain_req & !inval_req & inval_line_req
    WriteAck --> Idle : no maintenance pending

    ReadAckRespond --> DrainAck : drain_req
    ReadAckRespond --> InvalAck : !drain_req & inval_req
    ReadAckRespond --> InvalLineLookup : !drain_req & !inval_req & inval_line_req
    ReadAckRespond --> Idle : no maintenance pending

    DrainAck --> DrainAck : drain_req
    DrainAck --> Idle : !drain_req

    InvalAck --> InvalAck : inval_req (clears valid[511:0] <= 0)
    InvalAck --> Idle : !inval_req

    InvalLineLookup --> InvalLineAck : clears valid[idx] iff tag_rdata == req_tag (0 DDR ops)
    InvalLineAck --> InvalLineAck : inval_line_req
    InvalLineAck --> Idle : !inval_line_req
```

### Signal Specification

| Group | Signal | Dir | Width | Contract |
|---|---|---|---:|---|
| Clock / Reset | `clk` | In | 1 | `core_pll.outclk0` (80 MHz default via `build.py`). |
| Clock / Reset | `rst` | In | 1 | Synchronous active-high **hard** reset only (`core_reset_controller.reset_out`). **Never** pulsed during warm core restart so in-flight DDR transactions cannot violate Avalon-MM stability. |
| Core Slave (`AvalonSlaveMM<64, 26>`) | `core_address` | In | 26 | Byte offset inside 64 MiB DDR (`0x000_0000..0x3FF_FFFF`). `[25:14]` = tag; `[13:5]` = set index; `[4:3]` = little-endian 64-bit lane (`0..3`); `[2:0]` ignored. |
| Core Slave | `core_read`, `core_write` | In | 1 | Single-beat read/write command (`waitrequestAllowance = 0`). Simultaneous `core_read && core_write` is illegal: rejected locally, no DDR op issued, pulses `err_protocol`. |
| Core Slave | `core_writedata`, `core_byteenable` | In | 64 / 8 | Little-endian 64-bit payload and byte enables. A write with `core_byteenable == 0` completes locally (`WriteAck`) with zero DDR write. |
| Core Slave | `core_uncached` | In | 1 | `Svpbmt` uncached indicator driven by `ingrid_spade_core_wrapper` (`core_avm_pbmt != 2'b00`, i.e., `NC` or `IO`). Latched into `req_uncached` on acceptance: reads bypass L1 hit and skip line refill/allocation; writes stay write-through and update any matching cached `PMA` alias without allocating. |
| Core Slave | `core_waitrequest` | Out | 1 | High while idle, busy, or in maintenance; deasserts for one registered cycle (`WriteAck` or `ReadAckRespond`) so there is **no combinational path** from `ddr_waitrequest` to `core_waitrequest`. |
| Core Slave | `core_readdata`, `core_readdatavalid` | Out | 64 / 1 | Driven synchronously from `saved_rdata` during `ReadAckRespond` on the same cycle `core_waitrequest == 0` (latency-0 read response matching `ingrid_spade_memory`, zero combinational path from M10K or `ddr_readdata`). |
| DDR Master (`AvalonMasterMM<256, 26>`) | `ddr_address` | Out | 26 | Always 32-byte aligned (`ddr_address[4:0] == 5'b0`). Driven strictly from FFs (gated by `!rst`). |
| DDR Master | `ddr_read`, `ddr_write` | Out | 1 | Single-beat commands (`waitrequestAllowance = 0`). Held bit-stable across arbitrary `ddr_waitrequest` stalls. |
| DDR Master | `ddr_writedata`, `ddr_byteenable` | Out | 256 / 32 | Writes place `core_writedata` at `[lane*64 +: 64]` and `core_byteenable` at `[lane*8 +: 8]` (zeros elsewhere). Reads always drive `ddr_byteenable = 32'hFFFF_FFFF`. |
| DDR Master | `ddr_waitrequest`, `ddr_readdata`, `ddr_readdatavalid` | In | 1 / 256 / 1 | Accepts same-edge (latency 0) or delayed (latency ≥ 1) `ddr_readdatavalid`. Unexpected `ddr_readdatavalid` pulses `err_protocol`. |
| Maintenance | `drain_req` / `drain_ack` | In / Out | 1 | Level-sensitive 4-phase handshake. Completes any in-flight DDR op (and flushes any future dirty lines) before raising `drain_ack`. Highest maintenance priority (`drain_req > inval_req > inval_line_req`). |
| Maintenance | `inval_req` / `inval_ack` | In / Out | 1 | Level-sensitive 4-phase handshake. Completes any in-flight DDR op and clears all 512 valid bits in `InvalAck` before raising `inval_ack`. |
| Maintenance | `inval_line_req`, `inval_line_addr` / `inval_line_ack` | In / In / Out | 1 / 26 / 1 | Level-sensitive 4-phase targeted single-line invalidation for `Zicbom` (`cbo.inval`/`cbo.flush`). Completes any in-flight DDR op, reads `tag_ram[inval_line_addr[13:5]]`, clears `valid[index]` **only** if `tag_rdata == inval_line_addr[25:14]` (preserving unrelated tags at the same set and all other sets), with **zero** DDR traffic. |
| Status | `busy`, `err_protocol` | Out | 1 | `busy = !rst && (state != Idle)`; `err_protocol` pulses on simultaneous `core_read && core_write` or spurious `ddr_readdatavalid`. |

---

## 3. Platform Wrapper Responsibilities (Outside the Cache)

`ingrid_spade_core_wrapper.sv` deliberately owns all **Cyclone V-specific**
translation and ordering so `src/cache_l1_v0.spade` stays portable:

1. **Direct 1:1 `f2h_sdram0` WORDS translation:**
   `avm_ddr` connects directly to `hps_0.f2h_sdram0_data` (256-bit, `WORDS`
   addressing, `core_pll` clock, `avm_ddr_burstcount = 8'd1`). The wrapper
   hardwires the upper 6 address bits from `ingrid_cache_ctrl_map_pkg`:
   ```systemverilog
   avm_ddr_address[26:0] = { INGRID_DDR_F2SDRAM_WORD_PREFIX[5:0], cache_ddr_address[25:5] };
   // INGRID_DDR_F2SDRAM_WORD_PREFIX = 6'b001100 (0x0C)
   // Word range: 27'h180_0000 .. 27'h19F_FFFF -> Physical bytes 0x3000_0000 .. 0x33FF_FFFF
   ```
   Hardware makes it impossible for the core or L1 cache to address HPS SDRAM
   outside the 64 MiB carveout.
2. **Cyclone V `dirty_bank_mask[7:0]` inter-bank ordering:**
   On live DE10-Nano hardware, Cyclone V's SDRAM controller runs with
   `ADDRORDER = 0` (`CHIP-ROW-BANK-COL`) and `REORDEREN = 1`, which allows
   writes to different SDRAM banks (`ddr_offset[14:12]`, 4 KiB bank stride) to
   commit out of order relative to lightweight-bridge writes (`mm_bridge_0`).
   The wrapper therefore tracks every accepted `cache_ddr_write` in
   `dirty_bank_mask_q[cache_ddr_address[14:12]] <= 1'b1`.
   A **Platform DDR Drain** runs:
   1. 4-phase `cache.drain_req` → `cache.drain_ack`, then
   2. One 256-bit readback barrier per dirty bank `b` (or all 8 banks on
      `CMD.DRAIN_FORCE`) at `{6'b001100, 11'b0, b[2:0], 7'b0}` (physical
      `0x3000_0000 + (b << 12)`), clearing bit `b` on `avm_ddr_readdatavalid`.
      During wrapper-owned bank readbacks (`ddr_wrapper_own_q == 1`), the
      wrapper drives `cache_ddr_waitrequest_in = 1` and
      `cache_ddr_readdatavalid_in = 0` so `cache_err_protocol` never triggers.
3. **Automatic ordering triggers:**
   - **ISA ordering (`FENCE`, `FENCE.I`, atomics) & `Zicbom` v1.0:** `FENCE`
     and both sides of every atomic request a full platform barrier
     (`order_req`): six low-bus readbacks + dirty-bank DDR drains (atomics are
     conservatively ordered even when `aq`/`rl` are clear). `FENCE.I`
     (`Zifencei`, asserting both `order_req` and `fence_i_req`) additionally
     runs 1-cycle `ingrid_cache_l1_v0` `inval_req`/`inval_ack` before raising
     `order_ack`, guaranteeing instruction coherence for self-modifying code
     across both uncached BRAM and cached/multi-bank DDR3. `Zicbom`
     `cbo.{inval,clean,flush}` target the 32-byte block `rs1 & ~31`: on DDR3,
     `cbo.inval` runs targeted single-line L1 invalidation with zero DDR
     traffic, `cbo.clean` runs Platform DDR Drain while keeping L1 hits valid,
     and `cbo.flush` (plus S/U `cbo.inval` when `CBIE = 01`) runs Platform DDR
     Drain followed by targeted single-line L1 invalidation; on uncached BRAM,
     `cbo.inval` is a no-op while `cbo.clean`/`cbo.flush` run the full low-bus
     + DDR barrier; MMIO and unmapped addresses trap pre-bus (Store/AMO Access
     Fault cause 7) with zero bus side effects.
   - **Core writes to HPS-visible BRAM (`0x0..0x7FFF`) or mailbox
     (`0x20000..0x200FF`), and `Svpbmt` `PBMT == IO (2'b10)` accesses:**
     the wrapper tracks `ddr_dirty_q` (1-bit registered shadow of
     `|dirty_bank_mask_q`). Whenever the core presents a write to BRAM or
     mailbox, OR any read or write with `avm_pbmt == 2'b10` (`IO`) targeting
     DDR3 or the low bus, while `ddr_dirty_q && !cache_busy`, the wrapper holds
     `core_avm_waitrequest = 1` (gating both low-bus and `ingrid_cache_l1_v0`),
     runs Platform DDR Drain (`OWNER_AUTO`), and only then forwards the access.
     Accepted `IO` DDR writes also set `dirty_bank_mask_q[bank]`/`ddr_dirty_q`
     so subsequent `IO` accesses, BRAM/mailbox writes, or `FENCE` strictly
     order after them (zero extra cycles on `PMA` or `NC`).
   - **Warm core restart (`ingrid_bringup`):** after quiescing the core and
     running the 7 low-bus barrier reads (`BRAM`, `MBOX`, `UART`, `CLINT`,
     `CACHE_CTRL`, `PLIC`, `HDMI`), the wrapper runs Platform DDR Drain (`DRAIN_DDR = 8`) and
     `cache.inval` (`INVAL_CACHE = 9`) before asserting `core_soft_rst`
     (`HOLD_RESET = 10`).
   - **Explicit maintenance (`ingrid_cache_ctrl`):** services `CMD.DRAIN`,
     `CMD.DRAIN_FORCE`, and `CMD.INVAL_ALL` from either core `s0` (`0x20300`)
     or HPS `s1` (`0xFF20_9000`) in both `C_HELD` and `C_RUN`.

---

## 4. Transaction Timelines

### A. Core Read (Hit, Delayed Miss Refill, and Latency-0 Miss Refill)

```mermaid
sequenceDiagram
    participant Core as Core Wrapper (64-bit)
    participant L1 as ingrid_cache_l1_v0
    participant DDR as avm_ddr (256-bit)

    Note over Core,DDR: 1. Read Hit (zero DDR traffic, 3 cycles from core_read: Idle -> Lookup -> ReadAckRespond)
    Core->>L1: core_read=1, core_address=0x000_0048 (line 0x40, lane 1)
    Note right of L1: Idle -> Lookup (reads tag + 4 lane M10Ks synchronously)
    Note right of L1: Lookup -> ReadAckRespond (valid & tag match, latches lookup_word)
    L1-->>Core: core_waitrequest=0, core_readdatavalid=1, core_readdata=lane1

    Note over Core,DDR: 2. Delayed Read Miss + Full-Line Refill
    Core->>L1: core_read=1, core_address=0x000_0048 (line 0x40, lane 1)
    Note right of L1: Idle -> Lookup (tag miss) -> IssueRead (core_waitrequest=1)
    L1->>DDR: ddr_read=1, ddr_address=0x000_0040, ddr_byteenable=32'hFFFF_FFFF
    DDR-->>L1: ddr_waitrequest=1 (stall, L1 holds ddr_* bit-stable)
    DDR-->>L1: ddr_waitrequest=0, ddr_readdatavalid=0 (IssueRead -> WaitRead)
    L1->>DDR: ddr_read=0
    DDR-->>L1: ddr_readdatavalid=1, ddr_readdata=line256 (fills tag + 4 lanes + valid[idx])
    L1-->>Core: core_waitrequest=0, core_readdatavalid=1, core_readdata=line256[127:64]

    Note over Core,DDR: 3. Same-Cycle Latency-0 Read Miss
    Core->>L1: core_read=1, core_address=0x000_0058 (line 0x40, lane 3)
    Note right of L1: Idle -> Lookup (miss) -> IssueRead
    L1->>DDR: ddr_read=1, ddr_address=0x000_0040, ddr_byteenable=32'hFFFF_FFFF
    DDR-->>L1: ddr_waitrequest=0, ddr_readdatavalid=1 (IssueRead -> ReadAckRespond)
    L1-->>Core: core_waitrequest=0, core_readdatavalid=1, core_readdata=line256[255:192]
```

### B. Core Write (Write-Through Hit Merge, Write-Miss NWA, & Zero-BE No-Op)

```mermaid
sequenceDiagram
    participant Core as Core Wrapper (64-bit)
    participant L1 as ingrid_cache_l1_v0
    participant DDR as avm_ddr (256-bit)

    Note over Core,DDR: 1. Write Hit or Miss (lane 2, partial BE = 8'h0F -> DDR BE = 32'h000F_0000)
    Core->>L1: core_write=1, core_address=0x000_0110, core_byteenable=8'h0F
    Note right of L1: Idle -> Lookup (hit: byte-merge lane 2 into M10K, miss: no-write-allocate)
    Note right of L1: Lookup -> IssueWrite (core_waitrequest=1, zero posted buffer)
    L1->>DDR: ddr_write=1, ddr_address=0x000_0100, ddr_byteenable=32'h000F_0000
    DDR-->>L1: ddr_waitrequest=1 (L1 holds ddr_* stable, core_waitrequest=1)
    DDR-->>L1: ddr_waitrequest=0 (accepted -> WriteAck on next edge)
    L1->>DDR: ddr_write=0
    L1-->>Core: core_waitrequest=0 (1 registered cycle, WriteAck -> Idle)

    Note over Core,DDR: 2. Zero-Byte-Enable Write (local no-op, zero DDR traffic)
    Core->>L1: core_write=1, core_byteenable=8'h00
    Note right of L1: Idle -> WriteAck directly (ddr_write stays 0)
    L1-->>Core: core_waitrequest=0 (1 cycle)
```

### C. 4-Phase Maintenance (`drain_req/ack` & `inval_req/ack`) Idle and Mid-Transaction

```mermaid
sequenceDiagram
    participant Wrap as Core Wrapper
    participant Core as Core Slave Port
    participant L1 as ingrid_cache_l1_v0
    participant DDR as avm_ddr

    Note over Wrap,DDR: 1. Idle (simultaneous drain_req + inval_req -> drain wins first)
    Wrap->>L1: drain_req=1, inval_req=1
    L1-->>Wrap: drain_ack=1, inval_ack=0, busy=1 (core_waitrequest=1)
    Wrap->>L1: drain_req=0 (inval_req still 1)
    L1-->>Wrap: drain_ack=0 (1-cycle Idle gap), then inval_ack=1 (clears valid[511:0])
    Wrap->>L1: inval_req=0
    L1-->>Wrap: inval_ack=0, busy=0

    Note over Wrap,DDR: 2. Mid-Flight Write (active DDR op retires before ack rises)
    Core->>L1: core_write=1 (IssueWrite, stalled on ddr_waitrequest=1)
    Wrap->>L1: drain_req=1
    Note right of L1: drain_ack stays 0, ddr_write stays stable!
    DDR-->>L1: ddr_waitrequest=0 (accepted -> WriteAck)
    L1-->>Core: core_waitrequest=0 (write retires to core)
    Note right of L1: WriteAck -> DrainAck (blocks any new core cmd!)
    L1-->>Wrap: drain_ack=1 (core_waitrequest=1, ddr_read/write=0)
    Wrap->>L1: drain_req=0
    L1-->>Wrap: drain_ack=0 (DrainAck -> Idle, waiting core cmd proceeds)
```

---

## 5. Coherence Rules & Evolution Path (Future Cache Iterations)

`ingrid_cache_l1_v0` establishes the baseline contract that any future cache
revision (`v1`: e.g., 2-way set-associative, split I$/D$, write-back, or
non-blocking refill) must preserve:

1. **Preserve the exact entity port contract & timing guarantees:**
   - Keep the exact `#[no_mangle(all)]` port list (`core_*`, `ddr_*`,
     `drain_*`, `inval_*`, `inval_line_*`, `busy`, `err_protocol`).
   - Never introduce a combinational path from `ddr_waitrequest` to
     `core_waitrequest` or drop an asserted `ddr_read`/`ddr_write` while
     `ddr_waitrequest == 1`.
   - Never depend on warm restart pulsing `rst`; only hard `rst` resets the
     cache, while warm restart uses `drain_req` followed by `inval_req`.
2. **Write-through vs. future write-back ordering policy:**
   - `ingrid_cache_l1_v0` uses **synchronous write-through with zero posted
     write buffer**: every core write updates any matching cached line AND
     completes on `ddr_write` before `core_waitrequest` deasserts (`WriteAck`).
     That keeps `dirty_bank_mask[7:0]` in the wrapper completely accurate with
     zero wrapper changes.
   - If a future revision adds write-back (`HAS_WRITEBACK = 1`), `drain_req`
     **must** write back every dirty line over `ddr_write` (waiting for every
     `ddr_waitrequest == 0`) before raising `drain_ack`, so the wrapper's
     subsequent bank readbacks observe all evicted lines.
3. **Instruction synchronization (`Zifencei` / `FENCE.I`) & HPS staging coherence:**
   - **`FENCE.I` (`Zifencei` v2.0):** legal in M, S, and U modes with no CSR
     gating (`imm12`/`rs1`/`rd` ignored). In `Compute`, `ingrid_spade_core`
     asserts `order_req` + `fence_i_req` until `ingrid_spade_core_wrapper`
     completes all six low-bus write-commit barrier reads, Platform DDR Drain
     (`cache.drain` + per-dirty-bank readbacks), and 1-cycle unified L1
     invalidation (`cache.inval_req/ack`). On `order_ack`, the core clears any
     `Zalrsc` reservation, advances `pc += 4`, and retires `minstret += 1`,
     ensuring self-modifying code in both BRAM and DDR3 (and externally staged
     DDR3 code) is fetched coherently on the very next instruction fetch.
   - **DMA / HPS staging coherence protocol:** HPS stages new DDR binaries only
     while the core is idle/held (enforced by the HPS ownership guard and warm
     restart). Before jumping to a newly staged DDR payload, the resident
     bootloader (`sw/bootloader/bootloader.zig`) issues
     `CACHE_CTRL.CMD.INVAL_ALL` (`0x0002_0310`) and polls `STATUS.BUSY == 0`
     (`0x0002_0318`). Warm restart also issues `cache.drain` + dirty-bank
     readbacks + `cache.inval` automatically before resetting the core.
4. **Honest `ingrid_cache_ctrl.CAPS` reporting:**
   - `PlatformMapConfig` in `build.py` sets `cache_ctrl_has_cache_storage = True`,
     `cache_ctrl_size_kib = 16`, `cache_ctrl_ways = 1`, and
     `cache_ctrl_has_writeback = False` (enforced by `validate_platform_map` in
     `pybuild/config/platform_map.py`), generating
     `INGRID_CACHE_CTRL_CAPS_VALUE = 0x1A01_0010_050F_0001` across RTL, Rust,
     Zig, C, and docs.
   - Keep `PlatformMapConfig` synchronized with the instantiated cache module
     whenever geometry or write policy changes.

---

## 6. Running the L1 Cache Contract & Storage Tests

The standalone cocotb suite `sim/test/test_spade_cache_l1_v0.py` tests
`ingrid_cache_l1_v0` directly against a strict 256-bit Avalon-MM slave BFM
(`Ddr256SlaveBfm`) with live stability, alignment, and protocol monitors:

```bash
# Build generated Spade HDL and run the standalone L1 cache suite (Verilator)
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_cache_l1_v0 --test-module test_spade_cache_l1_v0

# Same suite under licensed Questa
uv run python -m pybuild.sim.runner --root . --sim questa \
    --dut ingrid_cache_l1_v0 --test-module test_spade_cache_l1_v0
```

### Verified Test Suite (`12/12` Tests)

1. `test_reset_defaults_and_reset_recovery` — reset defaults with hostile inputs + mid-stall synchronous reset recovery.
2. `test_all_lanes_byteenables_boundaries_and_zero_be` — all 4 64-bit lanes, RV64 `SB`/`SH`/`SW`/`SD`, 64 MiB boundaries (`0x000_0000`..`0x3FF_FFE0`), `addr[2:0]` masking, and `core_byteenable == 0` local no-op.
3. `test_read_latency_zero_and_delayed_responses` — same-edge (latency 0) and delayed (latency 1..10) `ddr_readdatavalid`.
4. `test_backpressure_and_zero_posted_write_buffer` — 12-cycle `ddr_waitrequest` stability, zero combinational feed-through, zero early write retirement.
5. `test_drain_and_inval_idle_priority_and_mid_transaction` — idle 4-phase handshakes, `drain` priority over `inval`, and mid-write/mid-read maintenance blocking back-to-back commands.
6. `test_protocol_error_detection` — `err_protocol` on `core_read && core_write` and spurious `ddr_readdatavalid` across Idle/IssueWrite/IssueRead/DrainAck.
7. `test_randomized_scoreboard_with_backpressure_and_maintenance` — 250 randomized back-to-back ops with variable stalls, latencies, and concurrent maintenance against a reference DDR model.
8. `test_cache_read_hit_avoids_ddr_traffic` — verifies all 4 lanes of a filled 32-byte line hit with zero DDR reads, and verifies direct-mapped same-index conflict eviction refills properly.
9. `test_cache_invalidate_forces_refill` — verifies `inval_req`→`inval_ack` clears valid bits and observes externally updated DDR (simulating HPS staging), including mid-refill invalidation.
10. `test_cache_write_through_coherence` — verifies partial-BE write hits update only the targeted lane/bytes in cache + write through to DDR, and verifies write misses do not allocate.
11. `test_cache_targeted_line_invalidate_hit_mismatch_and_zero_ddr` — verifies `inval_line_req/addr/ack` clears only the matching tag/index (ignoring `addr[4:0]`, preserving same-index tag mismatches and neighboring sets) with zero DDR traffic.
12. `test_cache_targeted_line_invalidate_mid_flight_and_priority` — verifies mid-write/mid-read deferred capture without breaking Avalon stability and strict `drain_req > inval_req > inval_line_req` priority.

---

## 7. Single-Hart RV64A (`Zaamo` + `Zalrsc`) Atomicity & Bus Boundary

The core implements **single-hart RV64A** (`LR.W/D`, `SC.W/D`, and all 18
`AMOSWAP`/`ADD`/`XOR`/`AND`/`OR`/`MIN`/`MAX`/`MINU`/`MAXU.{W,D}` operations;
no `Zabha`/`Zacas`/`Zawrs`/`Zalasr`) **strictly inside `ingrid_spade_core`**
over the existing 64-bit Avalon-MM master, with **zero changes to
`ingrid_cache_l1_v0` or `avm_ddr`**.

### Single-Hart Semantics & Core-Local Reservation Policy

- **Core-local reservation (`Zalrsc`):** `LR.W/D` issues a normal read on the
  core's Avalon-MM master and sets `(res_valid, res_addr, res_width)` only
  after the read succeeds (`LR.W` sign-extends to 64 bits; `rs2 != 0` traps
  Illegal Instruction cause 2). `SC.W/D` succeeds (`rd = 0`) and issues a
  normal bus write iff `res_valid` holds and `(addr, width)` match; otherwise
  `SC` latches `sc_failed_r` in `DataRequest` with **no bus write**, enters
  `AtomicOrderAfter`, and commits `rd = 1`, `pc + length_bytes`, `minstret`,
  and reservation clear on `order_ack` (0 extra cycles). The reservation clears
  on **every** `SC` (success or fail), every retired core store (`SB`/`SH`/
  `SW`/`SD`/`AMO`), every retired `Zicbom` / `Zicboz` instruction (`cbo.*`), `FENCE.I`,
  every trap or interrupt entry (`TrapEntry`), `MRET`/`SRET`, and reset.
- **Non-interruptible read-modify-write (`Zaamo`):** every `AMO*.{W,D}`
  executes as one architectural instruction (`read -> compute -> write`) with
  interrupt entry suppressed between read and write. Both `rd = old_val`
  (sign-extended for `.W`) and `minstret` commit only after the write
  completes; `rd = x0` still performs the full memory read-modify-write.
- **Natural alignment:** `LR` misaligned traps Load Address Misaligned
  (cause 4); `SC`/`AMO` misaligned traps Store/AMO Address Misaligned (cause 6),
  pre-bus with zero bus traffic.

### RAM-Only (`amo_allowed`) Restriction vs. Peripheral MMIO

Atomic instructions and `Zicbom`/`Zicboz` cache-block management/zero instructions
(`cbo.{inval,clean,flush,zero}`) are permitted **only on RAM regions** (32 KiB
shared BRAM `0x0000_0000..0x0000_7FFF` and 64 MiB DDR3
`0x8000_0000..0x83FF_FFFF`). `ingrid_spade_core_wrapper` drives a 1-bit
combinational `amo_allowed` input (`is_bram || is_ddr`) purely from the core's
registered `data_addr_r` in `DataRequest` / `CboCheck`. Targeting peripheral
MMIO (`ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl`) or
any unmapped address with `!amo_allowed` traps **pre-bus** with **Load Access
Fault (cause 5)** for `LR` and **Store/AMO Access Fault (cause 7)** for `SC`,
`AMO`, and `cbo.*` (recording exact unmasked `rs1` in `mtval`/`stval` for
`cbo.*`) — guaranteeing zero MMIO side effects.

---

## 8. RISC-V `Zicbom` & `Zicboz` (v1.0) Cache-Block Management and Zeroing

`ingrid_spade_core` + `ingrid_spade_core_wrapper` + `ingrid_cache_l1_v0`
implement both ratified **RISC-V `Zicbom` v1.0** (`cbo.{inval,clean,flush}`)
and **RISC-V `Zicboz` v1.0** (`cbo.zero`) extensions with a fixed **32-byte
cache-block size** matching `ingrid_cache_l1_v0` and `f2h_sdram0` (advertised
in `ingrid.dts` via `riscv,cbom-block-size = <32>` and
`riscv,cboz-block-size = <32>`).

| Instruction | Encoding (`MISC-MEM` `0x0F`, `funct3=010`, `rd=0`) | DDR3 (`0x8000_0000..0x83FF_FFFF`) | Uncached BRAM (`0x0..0x7FFF`) | MMIO / Unmapped |
|---|---|---|---|---|
| `cbo.inval (rs1)` | `imm12 = 0x000` | Targeted single-line L1 invalidate (zero DDR traffic); upgrades to `cbo.flush` in S/U when effective `CBIE = 01` | L1 no-op (or ordering barrier when upgraded to flush via `CBIE = 01`) | Store/AMO Access Fault (cause 7, pre-bus, unmasked `tval = rs1`) |
| `cbo.clean (rs1)` | `imm12 = 0x001` | Platform DDR dirty-bank drain barrier; **keeps line valid in L1** (synchronous write-through has zero dirty lines) | 7 low-bus ordering readbacks + Platform DDR dirty-bank drain | Store/AMO Access Fault (cause 7, pre-bus, unmasked `tval = rs1`) |
| `cbo.flush (rs1)` | `imm12 = 0x002` | Platform DDR dirty-bank drain barrier + targeted single-line L1 invalidate | 7 low-bus ordering readbacks + Platform DDR dirty-bank drain | Store/AMO Access Fault (cause 7, pre-bus, unmasked `tval = rs1`) |
| `cbo.zero (rs1)` | `imm12 = 0x004` | Core issues 4 sequential 64-bit aligned `SD 0` (`byteenable = 0xFF`) writes across `[pa & ~31, (pa & ~31) + 32)`: updates all 4 L1 lanes on hit, no-write-allocate on miss (preserves conflicting set tags), writes through to DDR3 and marks `dirty_bank_mask` | Auto-drains dirty DDR banks first if any, then writes 4 × 64-bit aligned zeros directly into BRAM | Store/AMO Access Fault (cause 7, pre-bus, unmasked `tval = rs1`, zero bytes modified) |

- **Environment CSR gating (`menvcfg` `0x30A`, `senvcfg` `0x10A`):** Reset `0`.
  `CBIE[5:4]` is 2-bit WARL (`00` illegal in lower priv, `01` execute
  `cbo.inval` as flush, `11` execute as inval; reserved `10` normalizes to
  `00`); `CBCFE[6]` enables `cbo.clean`/`cbo.flush` in lower priv; `CBZE[7]`
  enables `cbo.zero` in lower priv; all other bits are hardwired `0`. M-mode is
  always permitted; S-mode is gated by `menvcfg`; U-mode is gated by both
  `menvcfg` and `senvcfg` (`01` overrides `11` to flush; `CBCFE` and `CBZE`
  require both `menvcfg` and `senvcfg` bits set). Disallowed executions trap
  Illegal Instruction (cause 2).
- **Address, Sv39, PMP & reservation semantics:** `rs1` has no alignment
  restriction (any `rs1[4:0]` operates on `rs1 & ~31`). Under Sv39, `cbo.zero`
  translates as `MmuAccess::Store` (requiring `W=1`, `A=1`, `D=1`, and U/S +
  `SUM` permission; failures trap Store/AMO Page Fault cause 15 with exact
  unmasked `rs1` in `mtval`/`stval` and zero writes). `CboCheck` validates
  32-bit range, shared 30-bit PMP permission across all 8 × 4-byte PMP granules
  covering `[pa & ~31, (pa & ~31) + 32)` (`R || W` for `Zicbom`; `W` for
  `Zicboz`), and `amo_allowed`; any failure traps Store/AMO Access Fault
  (cause 7) with exact unmasked `rs1` in `mtval`/`stval` and zero writes.
  Every retiring `cbo.*` clears any core-local `Zalrsc` (`LR`/`SC`)
  reservation, is non-interruptible mid-block, and increments `minstret` once.
- **Verification:** Covered by `sim/test/test_spade_decode.py`,
  `sim/test/test_spade_csr.py` (`17/17`), `sim/test/test_spade_cache_l1_v0.py`
  (`13/13`, including `test_uncached_svpbmt_bypass_no_allocate_and_write_coherence`),
  `sim/test/test_ingrid_spade_svpbmt.py` (`2/2`, end-to-end `PMA`/`NC`/`IO`
  L1 bypass, alias coherence, reserved-PBMT faults, and `IO` dirty-DDR-bank
  drain ordering), `sim/test/test_ingrid_spade_zicbom.py` (`5/5`),
  `sim/test/test_ingrid_spade_zicboz.py` (`6/6`, including Sv39, PMP, CBZE,
  Zalrsc/IRQ, and QEMU differential), and end-to-end wrapper + L1 + DDR3
  coherence in `sim/test/test_ingrid_ddr_wrapper.py`.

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
> RMW execution in front of `ingrid_cache_l1_v0` / `onchip_memory2_0`.

---

## Related Pages

- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [Memory & Interrupt Map](../architecture/memory-and-irq-map.md)
- [Control Unit and Top-Level FSM](../core-overview/control-and-fsm.md)
- [Platform Wrapper, CDC, and Peripherals](../core-overview/platform-wrapper-and-bus.md)
- [Sv39 Memory Management Unit](../core-overview/mmu-sv39.md)
- [Experiment 34: L1 Cache v0 Board Results](../history/experiments/34-l1-cache-v0-board-results.md)
- [Experiment 36: Memory, Cache & 50 MHz Timing Lessons](../history/experiments/36-memory-cache-and-50mhz-timing-lessons.md)
