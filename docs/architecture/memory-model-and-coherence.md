# Unified Memory Model, PMAs, Ordering & Coherence

**Sources:** `src/main.spade`, `src/memory_unit.spade`, `src/avalon_mm.spade`,
`src/pmp.spade`, `src/csr.spade`, `src/decode.spade`, `src/cache_l1_v0.spade`,
`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`,
`platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv`,
`platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv`, `build.py`

This document is the single authoritative living reference for how physical
memory attributes (PMAs), fault precedence, unified L1 caching, ISA ordering
and atomic instructions, Cyclone V SDRAM inter-bank ordering, and HPS↔core
coherence work together on Ingrid's current `master` RTL.

> [!NOTE]
> **Integrated Virtual Memory (Bare + Sv39 + `Svpbmt` on `ingrid_spade_core`):**
> `ingrid_spade_core` integrates `src/mmu.spade` (**Bare** `MODE=0` and
> **Sv39** `MODE=8`, read-only `Svade`, ratified **`Svpbmt` v1.0** page-based
> memory types `PMA`/`NC`/`IO` via `menvcfg.PBMTE`, 16-entry unified FF TLB,
> `SFENCE.VMA`, `mstatus.{MPRV,MXR,SUM,TVM}`, and delegated page faults
> `12`/`13`/`15`).
> - **Baseline Bare + Sv39** is verified on live DE10-Nano silicon with
>   OpenSBI v1.6, the S-mode Zig kernel, and Buildroot Linux 6.12 LTS (`c44bfc2`
>   at 50 MHz, [Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md)
>   and [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md))
>   plus live 80 MHz CoreMark and custom S/M-mode benchmarks (`1ddc25e`,
>   [Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md)).
> - **`Svpbmt` v1.0 + `Sstc` v1.0** are verified via Verilator cocotb,
>   Verilator ↔ Rust `hps-sim` E2E (live OpenSBI v1.6 → Sv39 Zig kernel),
>   `10/10` QSys restart torture, and 4-corner 80 MHz Cyclone V Quartus STA
>   (**`82.39 / 83.09 MHz`**, `TNS = 0.000 ns`); live DE10-Nano silicon
>   bring-up for `Svpbmt` + `Sstc` remains an explicit operator step. See
>   [Sv39 MMU](../core-overview/mmu-sv39.md) and
>   [ADR-35: Sv39 MMU Architecture & Contract](../history/decisions/35-sv39-mmu-architecture-and-contract.md).

---

## 1. Physical Memory Attributes (PMAs) & Region Semantics

All physical base addresses, spans, and peripheral register offsets are
declared once in `build.py` (`PlatformMapConfig`) and rendered into the
[Generated Platform Map Reference](./generated-platform-map.md). From the soft
core's 64-bit architectural view (`XLEN = 64`, `ADDR_WIDTH = 32`), physical
space partitions into five distinct PMA classes enforced jointly by
`src/main.spade`, `src/memory_unit.spade`, and `ingrid_spade_core_wrapper.sv`:

| Physical Region | Core Address Range | Cacheability | Write Policy | Read Latency & Clock Domain | `amo_allowed` (RV64A) | `Zicbom` (`cbo.*`) | Alignment Contract | Out-of-Bounds / Error Behavior |
|---|---|---|---|---|---|---|---|---|
| **Shared BRAM** (`onchip_memory2_0.s2`) | `0x0000_0000`–`0x0000_7FFF` (32 KiB) | **Uncached** (bypasses L1) | Direct to `avm`; auto-drains dirty DDR banks first | `readLatency = 1` + QSys `core_pll`↔`clk_0` (50 MHz) handshake crosser | **Allowed** (`is_bram = 1`, single-hart core-local) | `cbo.inval`: L1 no-op; `cbo.clean`/`flush`: 7 low-bus readbacks + DDR drain; `cbo.zero`: 4×64b `SD 0` | Fetch: 2 B (`IALIGN=16`); Data/Atomic: natural 1/2/4/8 B; CBO: any byte in 32 B block | Natural-alignment, PMP, or `>32b` trap pre-bus |
| **Core MMIO — Mailbox** (`ingrid_mailbox.s0`) | `0x0002_0000`–`0x0002_00FF` (256 B) | **Uncached**, side-effecting | Direct to `avm`; auto-drains dirty DDR banks first | `readLatency = 1` + QSys `core_pll`↔`clk_0` (50 MHz) handshake crosser | **Denied** (`amo_allowed = 0`, pre-bus cause 5/7) | **Denied** (`!amo_allowed`, pre-bus cause 7, `tval = rs1`) | 8 B register grid; natural 1/2/4/8 B Avalon lane steering | Pre-bus trap for atomics/CBO; PMP enforced pre-bus |
| **Core MMIO — Native Peripherals** (`ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl.s0`, `ingrid_hdmi`, `ingrid_plic.s0`) | `0x0002_0100`–`0x0002_05FF`, `0x0002_4000`–`0x0002_4FFF`, `0x0002_8000`–`0x0002_FFFF` & `0x0C00_0000`–`0x0C3F_FFFF` (4 MiB PLIC) | **Uncached**, side-effecting | Direct to `avm` (no auto-drain; not HPS-visible BRAM/mailbox) | **Latency 0** (CSRs) / **Latency 1** (HDMI Font/Cell RAM), native `core_pll` (80 MHz default; `hdmi_pll_reconfig` at `0x20600` via QSys `clk_0` crosser) | **Denied** (`amo_allowed = 0`, pre-bus cause 5/7) | **Denied** (`!amo_allowed`, pre-bus cause 7, `tval = rs1`) | 8 B register grid (32-bit aligned words inside 64-bit lanes for PLIC); UART lane 0, CLINT/`cache_ctrl`/HDMI CSRs 64 B | Pre-bus trap for atomics/CBO; PMP enforced pre-bus |
| **DDR3 Main Memory** (`ingrid_cache_l1_v0` → `hps_0.f2h_sdram0_data`) | `0x8000_0000`–`0x83FF_FFFF` (64 MiB ↔ HPS phys `0x3000_0000`–`0x33FF_FFFF`) | **Cached** (`PMA` default) in unified 16 KiB DM L1 (32 B lines); **bypassed** (`core_uncached = 1`, no L1 hit / no refill allocation) when Sv39 `Svpbmt` sets `PBMT = NC (01)` or `IO (10)` | **Synchronous write-through, no-write-allocate**, zero posted write buffer; sets `dirty_bank_mask[addr[14:12]]` (and `ddr_dirty_q`); `PBMT = IO` auto-drains `ddr_dirty_q` before issuing | Hit: 3 `core_pll` cycles (`Idle -> Lookup -> ReadAckRespond`); Miss or `NC`/`IO` uncached read: 256-bit `f2h_sdram0` latency (hard SDRAM CDC, `core_pll`) | **Allowed** (`is_ddr = 1`, single-hart core-local) | `cbo.inval`: targeted L1 line inval (zero DDR); `cbo.clean`: DDR bank drain (keeps L1 hit); `cbo.flush`: DDR bank drain + targeted L1 line inval | Fetch: 2 B (`IALIGN=16`); Data/Atomic: natural 1/2/4/8 B; CBO: any byte in 32 B block | Hardwired `avm_ddr` prefix `6'b001100` prevents access outside 64 MiB carveout |
| **Unmapped 32-bit Addresses** | Any other `0x0000_0000`–`0xFFFF_FFFF` | **Intercepted locally** in wrapper (never reaches `avm` or `avm_ddr`) | Dropped locally with zero bus traffic | Latency 0 local read (`64'd0` immediately) | **Denied** (`amo_allowed = 0`, pre-bus cause 5/7) | **Denied** (`!amo_allowed`, pre-bus cause 7, `tval = rs1`) | Fetch/Load/Store still checked for PMP & alignment first | **No core trap** on plain fetch/load/store (Avalon-MM lacks `response` port); latches sticky `CACHE_CTRL.STATUS.ERR_UNMAPPED` (`[7]`) |
| **Upper-64-bit Addresses (`addr[63:32] != 0`)** | `0x0000_0001_0000_0000`–`0xFFFF_FFFF_FFFF_FFFF` | Never reaches bus or wrapper | Never emitted | Never emitted | **Denied** (`!data_in_range`, pre-bus cause 5/7) | **Denied** (`!data_in_range`, pre-bus cause 7, `tval = rs1`) | Checked before alignment (`!data_in_range` > alignment) | **Synchronous Access Fault** pre-bus: cause `1` (fetch), `5` (load/`LR`), `7` (store/`SC`/`AMO`/`cbo.*`), `tval = full 64-bit addr` |

> [!NOTE]
> **No `ERR_UNMAPPED` on Faulting Atomics or `Zicbom`:** Because `amo_allowed`
> and PMP are evaluated strictly **pre-bus** inside `ingrid_spade_core`,
> targeting an unmapped 32-bit address with `LR`, `SC`, `AMO`, or `cbo.*`
> raises an architectural Access Fault (cause 5 or 7) and **never** reaches
> the wrapper's unmapped sink or sets `CACHE_CTRL.STATUS.ERR_UNMAPPED`.

### Page-Based Memory Types (`Svpbmt` v1.0) & Hardware Enforcement

When `menvcfg.PBMTE == 1` (`menvcfg[62]`) and Sv39 translation is active, leaf
PTE bits `[62:61]` override the region's default cacheability and ordering
attributes via the registered 2-bit sideband `avm_pbmt[1:0]` exported by
`ingrid_spade_core` (`PendingCmd.avm_pbmt` in `src/memory_unit.spade`, fed from
`pa_pbmt_r` in `src/main.spade` — zero combinational critical path):

| `avm_pbmt[1:0]` | `Svpbmt` Type | Applies To | L1 Cache (`ingrid_cache_l1_v0`) Behavior | Cyclone V Ordering (`ingrid_spade_core_wrapper`) |
|---|---|---|---|---|
| `2'b00` | **`PMA`** (default) | Bare/M-mode bypass, Sv39 PTW PTE reads, and `PBMT = 00` leaves | Normal cached DDR3 reads/writes (hit/allocate); uncached low-bus | Normal (`dirty_bank_mask` auto-drain only on BRAM/mailbox writes and explicit fences) — **0 extra cycles** |
| `2'b01` | **`NC`** (non-cacheable, weakly ordered) | `PBMT = 01` leaves (fetch beat 1/2, load/store, LR/SC/AMO, `cbo.zero`) | `core_uncached = 1`: **reads bypass L1 hit** (always fetch fresh 256-bit line from `avm_ddr`) and **do not allocate into L1** (`do_refill = ddr_read_arrived && !req_uncached`); **writes** write synchronously through to `avm_ddr` (no-write-allocate) while updating any matching cached `PMA` alias via `do_write_hit` | Weakly ordered like `PMA` (records `dirty_bank_mask` on DDR writes) — **0 extra ordering cycles** |
| `2'b10` | **`IO`** (non-cacheable, strongly ordered) | `PBMT = 10` leaves (fetch beat 1/2, load/store, LR/SC/AMO, `cbo.zero`) | Same `core_uncached = 1` L1 read bypass, no-allocate, and alias-coherent write-through as `NC` | **Strongly ordered:** if `ddr_dirty_q && !cache_busy` (`ddr_dirty_q` is the registered shadow of `|dirty_bank_mask_q`), `auto_drain_needed` gates both low-bus and `ingrid_cache_l1_v0` and drains all dirty DDR banks (`OWNER_AUTO`) **before** issuing the `IO` read or write; accepted `IO` DDR writes set `dirty_bank_mask_q[bank]`/`ddr_dirty_q` so subsequent `IO` accesses, BRAM/mailbox writes, or `FENCE` strictly order after them |
| `2'b11` | Reserved | Never emitted on `avm_pbmt` | N/A | Always traps **`PageFault`** (`12`/`13`/`15`) inside `ingrid_spade_mmu` (priority over `PA >= 4 GiB` `AccessFault`) |

---

## 2. Exact Fault Precedence Pipeline

Every memory-touching path in `ingrid_spade_core` enforces a strict,
deterministic check order so **no faulting fetch, load, store, atomic, or CBO
instruction can emit a bus transaction or cause an MMIO/memory side effect**.

```mermaid
flowchart TD
    S1["1. Decode, Privilege & CSR Gating (Execute/Compute: illegal, TVM/TSR/TW, menvcfg/senvcfg)"]
    S2["2. Canonical VA & Sv39 Translation (src/mmu.spade: Bare bypass or Sv39 PTW + 16-entry TLB)"]
    S3["3. Physical 32-Bit Range Check (addr[63:32] == 0: pc_in_range, pc_plus_2_in_range_r, data_in_range)"]
    S4["4. Shared 29-Bit PMP Granule Span (FetchRequest 2B / FetchResponse pc+2 2B / DataRequest + DataMisalignPmp / CboCheck 4x8B)"]
    S5["5. RAM-Only PMA Check (amo_allowed = is_bram || is_ddr on registered data_addr_r for RV64A & Zicbom)"]
    S6["6. Natural Alignment Check (Fetch pc[0]==0 in FetchRequest; RV64A in DataRequest; Load/Store in ingrid_spade_memory)"]
    S7["7. Bus / Maintenance Emission (avm_read, avm_write, order_req, cbo_req — guaranteed fault-free)"]
    TRAP["TrapEntry (1-cycle latch: suppresses writeback, bus cmds, CSR commit & minstret; clears Zalrsc reservation)"]

    S1 -->|"OK"| S2
    S1 -->|"Illegal (cause 2) / seq_ok (1)"| TRAP
    S2 -->|"OK (PA)"| S3
    S2 -->|"Page/Access Fault (12 / 13 / 15 or 1 / 5 / 7)"| TRAP
    S3 -->|"OK"| S4
    S3 -->|"Access Fault (1 / 5 / 7)"| TRAP
    S4 -->|"OK"| S5
    S4 -->|"Access Fault (1 / 5 / 7)"| TRAP
    S5 -->|"OK"| S6
    S5 -->|"Access Fault (5 / 7)"| TRAP
    S6 -->|"OK"| S7
    S6 -->|"Misaligned (0 / 4 / 6)"| TRAP
```

### Per-Operation End-to-End Ordering

1. **Instruction Fetch (RV64C `IALIGN=16` + 2-Beat Straddles):**
   - **`FetchRequest` (Beat 1):**
     1. Eligible pending interrupt (`csr.interrupt_pending`) wins over all fetch
        faults (`epc = pc`, `tval = 0`).
     2. Alignment: `(pc & 1) != 0` → Instruction Address Misaligned (cause `0`,
        `tval = pc`).
     3. 32-bit range: `(pc >> 32) != 0` → Instruction Access Fault (cause `1`,
        `tval = pc`).
     4. Shared 30-bit PMP check for 2 bytes `[pc, pc + 2)` with
        `PmpAccess::Fetch` (`X`) → cause `1`, `tval = pc`.
     5. Only if all pass (`fetch_allowed == true`) does `ingrid_spade_memory`
        accept `FetchRequest { address: trunc(pc) }`. In parallel,
        `FetchRequest` latches `pc_plus_2_r <= pc + 2` and
        `pc_plus_2_in_range_r <= ((pc + 2) >> 32) == 0`.
   - **`FetchResponse` (Beat 1 return & Beat-2 continuation check):**
     - `ingrid_spade_memory` fetches 4 bytes (`be = 0x0F / 0x3C / 0xF0`) at
       offsets `0, 2, 4` and 2 bytes (`be = 0xC0`) at offset `6`.
     - If `half0[1:0] != 2'b11` (16-bit compressed `RV64C`), no continuation
       check occurs and the core enters `Execute` directly (`length_bytes = 2`).
     - If `half0[1:0] == 2'b11` (32-bit instruction), `FetchResponse` checks
       `pc_plus_2_in_range_r` and runs the shared 30-bit PMP checker for 2 bytes
       at registered `pc_plus_2_r` (`PmpAccess::Fetch`). Any failure traps cause
       `1` with **`tval = pc_plus_2_r`** and emits **zero Beat-2 bus read**.
     - If `(pc & 7) == 6` (8-byte Avalon word straddle) and the continuation
       check passes, the core saves `fetch_lo_half_r <= half0` and issues Beat 2
       at `pc_plus_2_r` (`FetchHiRequest` → `FetchHiResponse`), merging
       `{beat2_half1, fetch_lo_half_r}` before `Execute` (`length_bytes = 4`).
       Interrupts are never sampled between Beat 1 and Beat 2.
2. **Data Loads & Stores (`LB/LBU/LH/LHU/LW/LWU/LD`, `SB/SH/SW/SD`):**
   - `Compute` verifies sequential next-PC range (`seq_ok = ((pc + len) >> 32) == 0`,
     cause `1` if violated) and registers `data_addr_r <= alu.result`.
   - `DataRequest` checks `!data_in_range || !data_pmp_ok` using the shared
     30-bit PMP checker (`PmpAccess::Load` for loads, `PmpAccess::Store` for
     stores, span = `1/2/4/8` bytes across up to 3 granules `g0`, `g0+1`,
     `g0+2` with exact 64-bit carry wrap) → cause `5` (load) or `7` (store),
     `tval = data_addr_r`, **before** handing the request to
     `ingrid_spade_memory`.
   - `ingrid_spade_memory` (`Issue`) validates natural alignment (`1/2/4/8` B).
     A misaligned in-range PMP-allowed load/store faults **locally** inside the
     adapter (`avm_read = false`, `avm_write = false`) and returns
     `DataResponse { fault: true }` → cause `4` (load) or `6` (store),
     `tval = data_addr_r`.
3. **RV64A Atomics (`LR.W/D`, `SC.W/D`, `AMO*.W/D`):**
   - `Execute` rejects illegal encodings (`LR` with `rs2 != 0`, `Zabha`/`Zacas`)
     with cause `2`.
   - `Compute` checks `seq_ok` (cause `1`) and registers `data_addr_r <= rs1`.
   - `DataRequest` checks (all strictly **before** `AtomicOrderBefore` or any
     bus command):
     1. Access faults: `!data_in_range || !data_pmp_ok || !amo_allowed` → cause
        `5` (`LR`) or cause `7` (`SC`/`AMO`), `tval = data_addr_r`. (Note: `AMO`
        uses `PmpAccess::Store`, which requires `W && R` since PMP WARL forbids
        `R = 0, W = 1`.)
     2. Alignment: `!atomic_aligned` (4 B for `.W`, 8 B for `.D`) → cause `4`
        (`LR`) or cause `6` (`SC`/`AMO`), `tval = data_addr_r`.
     3. Only after all checks pass does the core enter `AtomicOrderBefore`
        (`order_req`), then return to `DataRequest` (`atomic_order_ready = true`)
        to either latch `sc_failed_r` and enter `AtomicOrderAfter` (failed `SC`)
        or issue the memory operation.
4. **`Zicbom` & `Zicboz` Cache-Block Operations (`cbo.inval`, `cbo.clean`, `cbo.flush`, `cbo.zero`):**
   - `Execute` rejects reserved `imm12` values outside `{0x000, 0x001, 0x002,
     0x004}` and any `cbo.*` with `rd != 0` with Illegal Instruction (cause
     `2`, `tval = raw_instruction`).
   - `Compute` checks privilege gating (`menvcfg`/`senvcfg` `CBZE`/`CBIE`/
     `CBCFE`) first → Illegal Instruction (cause `2`, `tval = raw_instruction`,
     taking priority over address/PMP/PMA faults), then `!seq_ok` → cause `1`.
     Permitted CBOs translate through Sv39 (`CboTranslate`, checking Store
     `W+A+D` for `cbo.zero` and Load `R+A` for `cbo.{inval,clean,flush}`) when
     paging is enabled, then enter `CboCheck`.
   - `CboCheck` runs 4 cycles (`cbo_chunk_r = 0..3`), scanning all **4 × 8-byte
     chunks = all 8 × 4-byte PMP granules** covering `[pa & ~31, (pa & ~31) + 32)`
     through the shared precomputed PMP checker (`PmpAccess::Store` for `cbo.zero`,
     `PmpAccess::Load`, i.e., `R == R || W`, for `Zicbom` per CMO v1.0 §2.5.2)
     alongside `data_in_range` and `amo_allowed`. Any failure on any granule
     traps Store/AMO Access Fault (cause `7`) with **exact unmasked `rs1`**
     (`prepared.a`) in `mtval`/`stval` and zero `cbo_req` or bus traffic.
   - Only after all 4 chunks pass does `CboCheck` enter `CboExecute` (`Zicbom`)
     or `CboZeroRequest`/`CboZeroResponse` (`cbo.zero`: 4 aligned 64-bit `SD 0`
     stores).

### Proof of Pre-Bus Zero Side Effects

In `src/main.spade`:
- `fetch_req_valid` is gated by `fetch_allowed` (which requires `pc_aligned &&
  pc_in_range && fetch_pmp_ok && !csr.interrupt_pending`), and `FetchHiRequest`
  is unreachable if `beat1_cont_fault` fires.
- `data_req_valid` is gated by `!data_request_trap && !sc_fail_enter` (and
  `ingrid_spade_memory` gates `avm.read`/`avm.write` on `valid_request`).
- `order_req` for atomics is gated on passing `DataRequest` without
  `data_request_trap`; `cbo_req` asserts only in `CboExecute` after all 4
  `CboCheck` chunks pass.
- Whenever any `enter_trap` condition fires, `CoreState` transitions to
  `TrapEntry` (`trap_cause_r`/`trap_tval_r`/`trap_epc_r` latched), `writeback`
  is `None`, `csr_direct_write_valid` is `false`, `instret_retire` is `false`,
  and `TrapEntry` clears any `Zalrsc` reservation before redirecting `pc` to
  `csr.trap_target`.

---

## 3. Unified L1 Cache Semantics (`ingrid_cache_l1_v0`)

`src/cache_l1_v0.spade` sits inside `ingrid_spade_core_wrapper` between the
core's 64-bit DDR slice (`AvalonSlaveMM<64, 26>`) and the wrapper's 256-bit
DDR master (`AvalonMasterMM<256, 26>` → `hps_0.f2h_sdram0_data`).

| Attribute | Exact Implementation (`src/cache_l1_v0.spade`) |
|---|---|
| **Organization** | **16 KiB** direct-mapped unified I + D cache (`512 sets × 32-byte lines`, `WAYS = 1`). Address split (`core_address[25:0]`): `[25:14]` 12-bit tag \| `[13:5]` 9-bit set index \| `[4:3]` 64-bit lane (`0..3`) \| `[2:0]` ignored (byte lanes come from `core_byteenable[7:0]`). |
| **Storage (17 M10Ks)** | Portable `std::mem::simple_dual_port_ram` (no vendor IP, no byte enables): `1 × [uint<12>; 512]` tag RAM + `4 × [uint<64>; 512]` lane RAMs → **17 Cyclone V M10Ks** (`1 + 4 × 4`). Valid state is a **512-bit FF bitmask** (`valid: uint<512>`) for 1-cycle reset and global invalidation. |
| **Write Policy** | **Synchronous write-through, no-write-allocate, zero posted write buffer.** On a write hit (`Lookup`), `merge_u64` byte-merges `req_wdata` into the matching lane RAM before `IssueWrite`; write misses do not allocate or evict. `core_waitrequest` stays `1` throughout `IssueWrite` and deasserts for one registered cycle in `WriteAck` only **after** DDR accepts `ddr_write` (zero combinational path from `ddr_waitrequest` to `core_waitrequest`). Writes with `core_byteenable == 0` complete locally in `WriteAck` with zero DDR traffic. |
| **Read Policy** | Read hit (`cache_hit && !req_uncached`) serves `saved_rdata` in `ReadAckRespond` (3 cycles from presenting `core_read`: `Idle -> Lookup -> ReadAckRespond`, zero DDR traffic). Cached read misses fetch a full 256-bit line (`ddr_byteenable = 32'hFFFF_FFFF`, 32-byte aligned `ddr_address[4:0] == 0`), fill tag + all 4 lane RAMs + `valid[index]`, and return the requested lane (latency-0 or delayed `ddr_readdatavalid`). **Uncached (`Svpbmt` `NC`/`IO`, `core_uncached == 1`) reads** bypass L1 hit to always fetch fresh data from `avm_ddr` and suppress L1 refill allocation (`do_refill = ddr_read_arrived && !req_uncached`). |
| **Global vs. Targeted Invalidation** | **Global (`inval_req/ack`):** clears all 512 valid FFs in 1 cycle (`InvalAck`), zero DDR traffic. **Targeted single-line (`inval_line_req/addr/ack`):** captures `{inval_line_addr[25:14], inval_line_addr[13:5]}` (ignoring `[4:0]`), performs a 1-cycle synchronous tag-RAM read in `InvalLineLookup`, and clears `valid[index]` **only when `tag_rdata == req_tag`** — preserving unrelated tags mapped to the same set and all other sets, with **zero DDR traffic**. |
| **Maintenance Priority & Mid-Flight Behavior** | Strict priority: **`drain_req > inval_req > inval_line_req > core bus commands`**. If asserted mid-transaction, the active DDR read or write completes and retires cleanly (`WriteAck` or `ReadAckRespond`) first, then transitions directly into the maintenance state, blocking any back-to-back core command without breaking Avalon command stability. |
| **Reset Contract** | Receives **hard `rst` only** (`core_reset_controller.reset_out`). **Never** pulsed during warm core restart; warm restart drains and invalidates the cache via `drain_req` and `inval_req`. |
| **`ingrid_cache_ctrl.CAPS`** | `0x1A01_0010_050F_0001`: version `1`, `HAS_CACHE_STORAGE = 1`, `UNIFIED_I_D = 1`, `HAS_DRAIN = 1`, `HAS_INVAL_ALL = 1`, `HAS_WRITEBACK = 0`, `LINE_LOG2 = 5` (32 B), `SIZE_KIB = 16`, `WAYS = 1`, `DDR_WINDOW_LOG2 = 26` (64 MiB). |

---

## 4. ISA Memory Ordering, Atomics, Hints & CBO Matrix

| Extension / Instruction | Encoding | Privilege / CSR Gate | Bus / Wrapper Action | L1 Cache Action | Clears `Zalrsc` Reservation? | Traps / Notes |
|---|---|---|---|---|---|---|
| **`FENCE`** (non-`PAUSE`) | `MISC-MEM` (`0x0F`), `funct3=000`, `raw != 0x0100000F` | M, S, U (always legal) | Asserts `order_req` in `Compute`: **7 low-bus barrier reads** (BRAM, MBOX, UART, CLINT, `cache_ctrl`, PLIC, HDMI) + **Platform DDR Drain** (all dirty banks) | `cache.drain_req/ack` (no invalidation) | No | `!seq_ok` → cause `1` |
| **`PAUSE`** (`Zihintpause`) | Exact `0x0100000F` | M, S, U (always legal) | **None** — decodes as non-ordering ALU NOP (`AluOp::ADD`, `rd = x0`); does **not** assert `order_req` | None (`dirty_bank_mask` untouched) | No | Spinlocks never stall on DDR bank barriers |
| **`FENCE.I`** (`Zifencei` v2.0) | `MISC-MEM` (`0x0F`), `funct3=001` (`imm12`/`rs1`/`rd` ignored) | M, S, U (always legal) | Asserts `order_req` + `fence_i_req`: 7 low-bus barrier reads + Platform DDR Drain + global L1 inval | **1-cycle `inval_req/ack`** (clears all 512 valid bits) | **Yes** (`fence_i_commit`) | Coherent SMC in both BRAM & DDR3 (incl. external DDR patch) |
| **`cbo.inval (rs1)`** (`Zicbom` v1.0) | `MISC-MEM`, `funct3=010`, `rd=0`, `imm12=0x000` | M: always; S: `menvcfg.CBIE != 00`; U: `menvcfg.CBIE != 00 && senvcfg.CBIE != 00` | DDR (`CBIE=11`/M): targeted L1 inval only (zero DDR); DDR (`CBIE=01`): upgraded to `cbo.flush`; BRAM (`CBIE=11`/M): no-op; BRAM (`CBIE=01`): 7 low-bus + DDR drain | Targeted `inval_line_req` on DDR (tag-checked, zero DDR traffic) | **Yes** (`cbo_commit`) | Disallowed S/U → cause `2`; `>32b`/PMP/MMIO → cause `7` (`tval = rs1`) |
| **`cbo.clean (rs1)`** (`Zicbom` v1.0) | `MISC-MEM`, `funct3=010`, `rd=0`, `imm12=0x001` | M: always; S: `menvcfg.CBCFE=1`; U: `menvcfg.CBCFE && senvcfg.CBCFE` | DDR: Platform DDR Drain; BRAM: 7 low-bus barrier reads + Platform DDR Drain | `cache.drain_req/ack` only (**keeps L1 line valid / hit**) | **Yes** (`cbo_commit`) | Same fault & unmasked `rs1` `tval` rules |
| **`cbo.flush (rs1)`** (`Zicbom` v1.0) | `MISC-MEM`, `funct3=010`, `rd=0`, `imm12=0x002` | Same as `cbo.clean` (`CBCFE`) | DDR: Platform DDR Drain + targeted L1 line inval; BRAM: 7 low-bus barrier reads + Platform DDR Drain | `cache.drain_req/ack` + targeted `inval_line_req` on DDR | **Yes** (`cbo_commit`) | Same fault & unmasked `rs1` `tval` rules |
| **`cbo.zero (rs1)`** (`Zicboz` v1.0) | `MISC-MEM`, `funct3=010`, `rd=0`, `imm12=0x004` | M: always; S: `menvcfg.CBZE=1`; U: `menvcfg.CBZE && senvcfg.CBZE` | Pre-bus Sv39 Store (`W+A+D`) + 8 × 4 B PMP `W` scan + `amo_allowed` RAM check, then 4 sequential 64-bit aligned `SD 0` (`byteenable = 0xFF`) writes to `[pa & ~31, (pa & ~31) + 32)` (BRAM auto-drains dirty DDR banks; DDR marks `dirty_bank_mask`) | Write-through on DDR: updates all 4 L1 lanes on hit, no-write-allocate on miss (preserves conflicting set tags) | **Yes** (`cbo_zero_commit`) | Disallowed S/U → cause `2`; Sv39 R-only/`D=0`/U-violation/non-canonical → cause `15`; `>32b`/PMP-W/MMIO → cause `7` (`tval = exact unmasked rs1`, zero bytes modified) |
| **`Zihintntl`** (`ntl.*`, `c.ntl.*`) | `ADD x0, x0, x2..x5` / `C.ADD x0, x2..x5` | M, S, U (always legal) | **None** (pure ALU NOP, zero bus traffic) | None | No | Non-faulting |
| **`Zicbop`** (`prefetch.{i,r,w}`) | `ORI x0, rs1, (off[11:5] << 5) \| {0,1,3}` | M, S, U (always legal) | **None** (pure ALU NOP, zero bus traffic) | None | No | Never faults even on `>32b`, unmapped, MMIO, or PMP-denied `rs1` |
| **`LR.W` / `LR.D`** (`Zalrsc`) | `AMO` (`0x2F`), `funct5=00010`, `rs2=0` | M, S, U (RAM-only `amo_allowed`) | `AtomicOrderBefore` (`order_req`) → 64-bit Avalon read → `AtomicOrderAfter` (`order_req`) | Normal L1 read (DDR) / uncached read (BRAM) | **Sets** `(res_valid=1, res_addr, res_is_d)` on commit | Pre-bus access/PMP/`!amo_allowed` (5) > misalign (4) |
| **`SC.W` / `SC.D`** (`Zalrsc`) | `AMO` (`0x2F`), `funct5=00011` | M, S, U (RAM-only `amo_allowed`) | `AtomicOrderBefore` → if reservation matches: Avalon write → `AtomicOrderAfter` (`rd = 0`); if miss: **zero bus write**, latches `sc_failed_r` → `AtomicOrderAfter` (`rd = 1` on `order_ack`) | Normal write-through (if succeeded); none if failed | **Yes** (both success and fail) | Pre-bus access/PMP/`!amo_allowed` (7) > misalign (6) |
| **`AMO*.W` / `AMO*.D`** (`Zaamo`) | `AMO` (`0x2F`), all 18 ops (`SWAP/ADD/XOR/AND/OR/MIN/MAX/MINU/MAXU`) | M, S, U (RAM-only `amo_allowed`) | `AtomicOrderBefore` → non-interruptible Avalon read (`AmoReadResponse`) → compute → Avalon write (`AmoWriteRequest`/`AmoWriteResponse`) → `AtomicOrderAfter` | Normal L1 read + write-through (DDR) / uncached (BRAM) | **Yes** (`amo_commit`) | Pre-bus access/PMP/`!amo_allowed` (7) > misalign (6); `rd=x0` still performs full RMW |

### Single-Hart RV64A Key Implementation Details

1. **Reservation Set & Clear Rules:** `ingrid_spade_core` maintains a single
   core-local reservation `(res_valid_r, res_addr_r[31:0], res_is_d_r)`. `LR`
   sets it only upon successful read commit (`lr_commit`). `SC` matches iff
   `res_valid_r && (res_addr_r == data_addr32) && (res_is_d_r == atomic_is_d)`.
   The reservation clears on:
   - any `SC` commit (both `sc_success_commit` and `sc_fail_commit`),
   - any retired core store (`SB`/`SH`/`SW`/`SD` via `store_commit`) or `AMO`
     (`amo_commit`),
   - any retired `Zicbom` or `Zicboz` instruction (`cbo_commit` /
     `cbo_zero_commit`) or `FENCE.I` (`fence_i_commit`),
   - any trap or interrupt entry (`trap_commit` in `TrapEntry`), `MRET`
     (`mret_valid`), `SRET` (`sret_valid`), or synchronous `rst`.
2. **Failed `SC` Registered Commit Path (`sc_failed_r`, commit `1065b31`):**
   On a reservation mismatch in `DataRequest` (after passing range, PMP,
   `amo_allowed`, alignment, and `AtomicOrderBefore`), `sc_fail_enter` latches
   `sc_failed_r <= true` and transitions `DataRequest -> AtomicOrderAfter` with
   **zero bus write**. When `order_ack` arrives in `AtomicOrderAfter`,
   `sc_fail_commit` writes `rd = 1`, advances `pc <= pc + length_bytes`, pulses
   `instret_retire`, and clears the reservation — adding **zero extra cycles**
   while completely severing the ~6 ns `shared_pmp_ok -> writeback -> regfile`
   50 MHz timing path.
3. **Conservative Ordering & Non-Interruptibility:** Every atomic executes both
   `AtomicOrderBefore` and `AtomicOrderAfter` regardless of `aq`/`rl` bits,
   covering full sequential consistency with respect to low-bus peripherals and
   Cyclone V DDR banks. Interrupts are sampled only in `FetchRequest` and
   `Wait`, so `AMO` read-modify-write and `CboExecute` are strictly
   non-interruptible.
4. **No Cross-Master Hardware Atomicity:** Neither `hps_0.f2h_sdram0_data` nor
   `onchip_memory2_0` provides exclusive monitors or hardware cache snooping
   against the ARM Cortex-A9 HPS or DMA engines. RV64A atomics synchronize
   strictly within the single soft-core hart (across interrupts, traps, and
   S/U contexts). Cross-master HPS↔core synchronization must use the uncached
   BRAM SPSC protocols below.

---

## 5. Cyclone V SDRAM Inter-Bank Ordering & HPS↔Core Coherence Protocol

### Cyclone V Inter-Bank Reordering Hazard & `dirty_bank_mask[7:0]`

On Cyclone V SoC hardware (`5CSEBA6U23I7`), the hard HPS SDRAM controller runs
with `ADDRORDER = 0` (`CHIP-ROW-BANK-COL`) and `sdr.ctrlcfg.REORDEREN = 1`
(`INTER_BANK`). Under `ADDRORDER = 0`, bits `[14:12]` of the byte offset inside
the 64 MiB DDR window select one of the **8 SDRAM banks** (4 KiB stride).
Because `f2h_sdram0` writes are posted into per-bank command queues while HPS
lightweight-bridge (`mm_bridge_0`) accesses follow an independent fabric path,
a core DDR write to bank `b` followed immediately by a core BRAM or mailbox
write can become visible to HPS in reverse order unless bank `b` is explicitly
drained first.

`ingrid_spade_core_wrapper.sv` closes this hazard in hardware:

1. **Per-Bank Dirty Tracking:** Every accepted 256-bit DDR write sets
   `dirty_bank_mask_q[cache_ddr_address[14:12]] <= 1'b1` (visible live to both
   core and HPS via `CACHE_CTRL.STATUS[15:8]` and `STATUS.DDR_DIRTY[3]`).
2. **Platform DDR Drain Sequence:**
   1. Runs 4-phase `cache.drain_req -> cache.drain_ack` (draining any in-flight
      cache transfer).
   2. Takes ownership of `avm_ddr` (`ddr_wrapper_own_q <= 1`, forcing
      `cache_ddr_waitrequest_in = 1` and `cache_ddr_readdatavalid_in = 0` so
      `cache_err_protocol` never fires).
   3. For each set bit `b` in `dirty_bank_mask_q` (or all 8 bits `0xFF` on
      `CACHE_CTRL.CMD.DRAIN_FORCE`), issues one 256-bit readback barrier at
      word address `{6'b001100, 11'b0, b[2:0], 7'b0}` (HPS physical byte
      address `0x3000_0000 + (b << 12)`), clearing `dirty_bank_mask_q[b]` when
      `avm_ddr_readdatavalid` returns.
3. **Automatic Drain Before HPS-Visible Low-Bus Writes & `Svpbmt` `IO` Accesses:**
   Whenever the core presents a write to **BRAM (`0x0000_0000..0x0000_7FFF`)** or
   **`ingrid_mailbox` (`0x0002_0000..0x0002_00FF`)**, OR **any read or write
   with `avm_pbmt == 2'b10` (`IO`)** targeting DDR3 or the low bus, while
   `ddr_dirty_q` (`|dirty_bank_mask_q`) is set (and `!cache_busy`), the wrapper
   asserts `auto_drain_needed`, holds `core_avm_waitrequest = 1`, completes
   Platform DDR Drain (`OWNER_AUTO`) for every dirty bank, and only **then**
   forwards the access. Core firmware publishing a DDR buffer and then writing
   a BRAM flag, IPC slot, `HPS_NOTIFY`, or strongly-ordered `IO` page is
   therefore guaranteed strict visibility across Cyclone V SDRAM banks.

### Dual-Port BRAM & SPSC Handoff Protocols

`onchip_memory2_0` (32 KiB) is configured as a **single-clock (`clk_0`, 50 MHz)
true dual-port M10K RAM** with `readDuringWriteMode = OLD_DATA` and is
**uncached** on the core side. All shared memory structures in BRAM use strict
single-producer / single-consumer (SPSC) publish-last ownership without relying
on hardware cross-master atomics:

| Shared Structure | Core BRAM Range | Producer → Consumer | Ordering / Publication Contract |
|---|---|---|---|
| **`HANDOFF`** | `0x4000`–`0x403F` (64 B) | Bootloader → HPS & payload | Metadata written first; `MAGIC = "INGRIDHO"` written last before mailbox `ACK` / `HPS_NOTIFY` |
| **`RESULT`** | `0x4040`–`0x407F` (64 B) | Payload → HPS | Evidence fields written first (auto-draining any dirty DDR banks); `MAGIC = "INGRIDOK"` written last |
| **`m2s_events` + `USB_TX_BUF`** | `0x4800`–`0x4FFF` (2 KiB) | M-monitor → S-kernel (slots); HPS → S-kernel (`USB_TX_BUF`) | 16 × 64 B SPSC slots; atomic 32-bit `owner` (`0 = FREE`, `1 = READY`) written last by M and cleared last by S; M raises `mip.SSIP = 1` after publish |
| **`IPC v2`** | `0x5000`–`0x7FFF` (12 KiB) | Bidirectional 4 SPSC rings (`h2f_req`, `f2h_rsp`, `f2h_req`, `h2f_rsp`) | 8 × 256 B slots per ring; 32-bit `owner` written last / cleared last; strict `ring_seq` check; HPS wakes core via coalesced mailbox `CMD_IPC = 2`; core wakes HPS via `HPS_NOTIFY` (GIC SPI 43, auto-drained) |

### HPS DDR Staging & Boot Coherence Protocol

Because `ingrid_cache_l1_v0` does **not** snoop HPS writes into SDRAM, HPS and
core software follow a strict non-overlapping ownership protocol:

1. **Quiesce / Hold:** HPS stages binaries into the 64 MiB `/reserved-memory`
   `no-map` carveout (`UIO ingrid-ddr`, physical `0x3000_0000..0x33FF_FFFF`)
   only while the core is held or idle in the bootloader (enforced by the
   mailbox `PAYLOAD_ACTIVE` ownership guard and repeatable warm restart).
2. **Stage & Verify:** HPS writes the image to `ingrid-ddr` (mapped uncached /
   device-ordered via UIO mmap) and reads back / completes memory barriers
   before staging `ingrid_mailbox` (`ENTRY_PC`, `IMG_BASE`, `IMG_LEN`,
   `REQ_META`) and ringing `DOORBELL`.
3. **Invalidate L1 Before Jump:** Before jumping to `ENTRY_PC`, the resident
   bootloader (`sw/bootloader/bootloader.zig`) writes
   `CACHE_CTRL.CMD.INVAL_ALL` (`0x0002_0310`) and polls
   `CACHE_CTRL.STATUS.BUSY == 0` (`0x0002_0318`), guaranteeing zero stale L1
   lines from any prior run. During active execution, HPS and core can also
   coordinate explicit buffer transfers using `Zicbom` (`cbo.inval` before
   reading HPS-written DDR buffers; `cbo.clean`/`cbo.flush` or BRAM auto-drain
   before handing DDR buffers back to HPS) or `ingrid_cache_ctrl` (`s0`/`s1`).

### Repeatable Warm-Restart Sequence & Unreset Boundary

```mermaid
sequenceDiagram
    participant HPS as ingrid-hps / ingrid_bringup (clk_0)
    participant Wrap as ingrid_spade_core_wrapper (core_pll)
    participant L1 as ingrid_cache_l1_v0 (hard rst only)
    participant Bus as mm_interconnect_0 & avm_ddr (unreset)

    HPS->>Wrap: restart_req = 1 (S_DRAIN, watchdog armed)
    Wrap->>Bus: C_QUIESCE_CMD / C_WAIT_CORE_RD (finish active core cmd, hold Avalon stability)
    Wrap->>Bus: C_BARRIER_ISSUE/WAIT (7 low-bus reads: BRAM, MBOX, UART, CLINT, CACHE_CTRL, PLIC, HDMI)
    Wrap->>L1: C_DDR_DRAIN_CACHE (cache.drain_req -> drain_ack)
    Wrap->>Bus: C_DDR_BANK_ISSUE/WAIT (256-bit readback per dirty bank -> DRAIN_DDR)
    Wrap->>L1: C_INVAL_CACHE (1-cycle valid[511:0] clear -> INVAL_CACHE)
    Note over Wrap: C_HOLD_RESET: core_soft_rst <= 1, periph_soft_rst <= 1 (core, UART, CLINT, cache_ctrl, PLIC)
    Wrap-->>HPS: drain_ack = 1
    Note over HPS: S_MBOX_RESET: mbox_soft_rst <= 1 (>= 2 clk_0 cycles), RESTART_EPOCH++
    HPS->>Wrap: reset_phase_go = 1 (S_CORE_FLUSH, 3-FF sync + 2-cycle IRQ-crosser flush)
    Note over Wrap: Drop periph_soft_rst <= 0, raise reset_ack = 1
    Wrap-->>HPS: reset_ack = 1
    HPS->>Wrap: Drop mbox_soft_rst, reset_phase_go, restart_req (S_WAIT_CLOSE -> S_IDLE)
    Note over Wrap: Enter C_RUN (AUTO_RESUME=1) or C_HELD (AUTO_RESUME=0)
```

> [!WARNING]
> **Why `mm_interconnect_0`, `onchip_memory2_0`, `ingrid_cache_l1_v0`, and
> `f2h_sdram0` Stay Continuously Out of Reset:**
> 1. QSys `altera_avalon_st_handshake_clock_crosser` instances inside
>    `mm_interconnect_0` corrupt their toggle state and emit phantom tokens if
>    only one clock domain is reset (proven in
>    `sim/test/test_ghrd_clock_crosser_reset.py`).
> 2. Avalon-MM has no transaction cancellation; pulsing reset on
>    `ingrid_cache_l1_v0` or `f2h_sdram0` mid-transfer would violate command
>    stability and corrupt downstream SDRAM controller state.
> 3. Keeping `onchip_memory2_0` and `f2h_sdram0` out of reset preserves BRAM
>    bootloader/data and DDR contents across restarts while the wrapper's
>    quiesce + 7-slave barriers + Platform DDR Drain + `cache.inval` establish a
>    clean architectural boundary before asserting `core_soft_rst`,
>    `periph_soft_rst`, and `mbox_soft_rst`.

---

## 6. Future Evolution Contract

1. **Sv39 MMU & Page-Table Walker (Integrated):**
   - `ingrid_spade_mmu` (`src/mmu.spade`) is integrated into `ingrid_spade_core`:
     PTW PTE reads arbitrate over the 64-bit `ingrid_spade_memory` path
     (benefiting transparently from `ingrid_cache_l1_v0` when page tables
     reside in DDR3) and share the core's single precomputed PMP checker
     (`pmp_access_allowed_pa32`, always an 8-byte non-M `Load`).
   - `SFENCE.VMA` invalidates the 16-entry FF TLB in 1 cycle without requiring
     L1 cache invalidation or altering the `avm`/`avm_ddr` coherence contract.
     Full details live in [Sv39 MMU](../core-overview/mmu-sv39.md) and
     [ADR-35](../history/decisions/35-sv39-mmu-architecture-and-contract.md).
2. **Future Write-Back L1 Cache (`HAS_WRITEBACK = 1`):**
   - Must preserve `ingrid_cache_l1_v0`'s exact port list (`core_*`, `ddr_*`,
     `drain_*`, `inval_*`, `inval_line_*`, `busy`, `err_protocol`), registered
     `core_waitrequest` isolation, and hard-reset-only invariant.
   - `drain_req` must write back every dirty line over `ddr_write` before
     raising `drain_ack` so the wrapper's subsequent Cyclone V bank readbacks
     capture all evicted writes.
   - `Zicbom` `cbo.clean` and `cbo.flush` (and S/U `cbo.inval` under
     `CBIE = 01`) must write back a targeted dirty line before clearing its
     dirty/valid state; `ingrid_cache_ctrl.CAPS` in `build.py` must be updated
     to match (`HAS_WRITEBACK = 1`).
3. **Future Multi-Hart Coherence:**
   - Adding a second FPGA soft-core hart requires an FPGA-side coherent
     interconnect or atomic arbiter ahead of `ingrid_cache_l1_v0` and
     `onchip_memory2_0` providing cross-hart `Zalrsc` reservation snooping,
     serialized `Zaamo` RMW, and cross-hart cache coherence/shootdown.

---

## 7. Verification Evidence Boundaries

| Level | Suites / Artifacts | What Is Verified | What Is **Not** Claimed |
|---|---|---|---|
| **Verilator & Questa Cocotb (Unit & Wrapper)** | `test_spade_memory.py`, `test_spade_cache_l1_v0.py` (`13/13`), `test_ingrid_cache_ctrl.py`, `test_ingrid_spade_zicbom.py` (`5/5`), `test_ingrid_spade_zicboz.py` (`6/6`), `test_ingrid_spade_hints.py`, `test_ingrid_ddr_wrapper.py` (`7/7`), `test_spade_mmu.py` (`13/13`), `test_ingrid_spade_sv39.py` (`7/7`), `test_ingrid_spade_svpbmt.py` (`2/2`), `test_ingrid_spade_sstc.py` (`6/6`), `test_ingrid_plic.py` | Exact PMA routing, pre-bus fault precedence, 2-beat RV64C fetches, 16 KiB L1 hit/miss/WT/NWA/`inval_line`/`core_uncached` (`Svpbmt` `NC`/`IO` bypass + `IO` dirty-bank drain), `dirty_bank_mask` auto-drain, `FENCE`/`PAUSE`/`FENCE.I`/`Zicbom`/`Zicboz`/`RV64A` (`sc_failed_r`), dual-clock `ingrid_cache_ctrl` CDC, stalled DDR warm restart, standalone + integrated Sv39/Svpbmt MMU, `Sstc` supervisor timer, SiFive PLIC | Not physical Cyclone V SDRAM timing |
| **Standalone Verilator ↔ Rust HPS E2E** | `uv run ingrid test hps-sim` (`sim/verilator/ingrid_fabric_sim_top.sv`) | Real Spade core + Sv39/`Svpbmt` MMU + `Sstc` + L1 + wrapper + PLIC + peripherals driven by unmodified Rust `ingrid-hps` CLI over Unix socket (BRAM, 64 MiB behavioral DDR3, `cache_ctrl`, live OpenSBI v1.6 + `sstc`/`svpbmt` DTB → Sv39 Zig kernel, PLIC `SEIP`, IPC v2, warm restart) | Not hard ARM Cortex-A9 HPS, real `f2h_sdram0` arbiter, or Linux UIO/GIC driver |
| **Quartus 4-Corner 80 MHz STA & QSys Torture** | `DE10_NANO_SoC_GHRD.sta.rpt`, `test-restart-torture-verilator` (`10/10`) | Full Cyclone V (`5CSEBA6U23I7`) 80 MHz 4-corner PVT timing closure including `Svpbmt` v1.0 + `Sstc` v1.0 (`core_pll` `82.39 MHz` Slow 100 °C / `83.09 MHz` Slow −40 °C, `TNS = 0.000 ns` Setup/Hold/Recovery/Removal/MPW, `14,898` ALMs / `36%`), `spade.quartus.sv == submodules/spade.sv`, and `10/10` generated-QSys restart torture | Not a physical DE10-Nano silicon boot of the `Svpbmt` + `Sstc` bitstream |
| **Live DE10-Nano Hardware (Pre-`Svpbmt`/`Sstc` Baselines)** | [Bring-Up Log 31](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md), [Bring-Up Log 32](../history/bringup-log/32-ddr3-smode-rv64imacsu-bringup.md), [Experiment 34](../history/experiments/34-l1-cache-v0-board-results.md), [Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md), [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md), [Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md) | 50 MHz (`c44bfc2`) live 64 MiB `f2h_sdram0` DDR3 + 16 KiB L1 cache execution, triple-stage OpenSBI v1.6 → S-mode Zig kernel with live Sv39 `satp`, **higher-half Sv39 Linux `6.12.91` LTS + U-mode BusyBox `/bin/sh` (`hvc0`, `57 MiB` free RAM)**, direct S-mode PLIC `SEIP` UART RX + Mailbox IPC v2, UIO SPI 43 interrupts, repeatable warm reboot; plus 80 MHz (`1ddc25e`) live CoreMark v1.02 and custom S/M-mode benchmarks | Live DE10-Nano silicon bring-up of **`Svpbmt` v1.0 + `Sstc` v1.0** (and 80 MHz OpenSBI/Linux re-bring-up) remains an explicit operator step; write-back L1, multi-hart coherence, and native interrupt-driven Linux UART/mailbox drivers remain future work |

---

## Related Pages

- [System Architecture Overview](./system-overview.md)
- [Memory & Interrupt Map](./memory-and-irq-map.md)
- [Generated Platform Map Reference](./generated-platform-map.md)
- [Control Unit and Top-Level FSM](../core-overview/control-and-fsm.md)
- [Avalon-MM Memory Unit and Bus Contract](../core-overview/avalon-memory-unit.md)
- [Sv39 Memory Management Unit](../core-overview/mmu-sv39.md)
- [Platform-Level Interrupt Controller (PLIC)](../features/plic.md)
- [DDR3 Main Memory & Unified L1 Cache](../features/ddr3-and-l1-cache.md)
- [Supervisor Mode, Legacy M-Monitor & M→S Event Queue](../features/s-mode-and-monitor.md)
- [ADR-35: Sv39 MMU Architecture & Contract](../history/decisions/35-sv39-mmu-architecture-and-contract.md)
- [Experiment 36: Memory, Cache & 50 MHz Timing Lessons](../history/experiments/36-memory-cache-and-50mhz-timing-lessons.md)
