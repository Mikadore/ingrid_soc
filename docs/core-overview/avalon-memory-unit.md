# Avalon-MM Memory Unit and Bus Contract

**Sources:** `src/avalon_mm.spade`, `src/memory_unit.spade`, `src/main.spade`, `src/common.spade`

`ingrid_spade_core` instantiates `ingrid_spade_memory_core` (while the standalone `ingrid_spade_memory` / `ingrid_spade_memory_dut` wrapper preserves the original external testbench interface), adapting the core's internal instruction-fetch and data-access ready/valid (`std::rv::Rv`) channels onto a single 64-bit, byte-addressed **Avalon-MM** master. PMP permission checks happen in the core before these channels accept a fetch/load/store request, so a PMP-denied access never reaches the adapter or drives `avm_read`/`avm_write`. For `80+ MHz` Cyclone V timing closure, `ingrid_spade_memory_core` pre-decodes and registers `avm_address`, `avm_byteenable`, `avm_writedata`, `avm_read_r`, `avm_write_r`, and the 2-bit `Svpbmt` sideband `avm_pbmt` into `pending` (`PendingCmd`) on acceptance (`Idle → Issue`), captures raw 64-bit `avm.readdata` directly into `saved_data_raw` (zero combinational shift on latency-0 peripheral reads), exposes un-gated `saved_fetch.instruction` for fast `Execute` register-index extraction, and applies a 2-stage byte-lane shift/extension mux (`load_result`) on the `Respond` output side.

## 0. Shared Avalon-MM Subset and Helpers (`src/avalon_mm.spade`)

### What the types represent

`AvalonMasterMM<DWIDTH, AWIDTH>` and its reversed view `AvalonSlaveMM<DWIDTH, AWIDTH>` describe only the project's current Avalon-MM subset:

- **Single-beat, byte-enabled transfers** with explicit `readdatavalid`.
- **`waitrequestAllowance = 0`**: with no waitrequest allowance cycles, a command transfers on the rising edge where its command signal is asserted, `waitrequest` is low, and reset is deasserted.
- The eight signals `address`, `read`, `write`, `writedata`, `byteenable`, `waitrequest`, `readdata`, and `readdatavalid` for the current widths.

The types **do not** model every Avalon-MM configuration. Burst signals, response codes, multiple outstanding transactions, and optional extension signals are outside this subset. Matching bundle widths and directions also does **not** prove two endpoints are compatible: address units, reset behavior, read/write latency, pending-transaction limits, byte-lane semantics, and register-grid conventions remain explicit endpoint and interconnect contracts.

### Directions and reversed view

- `AvalonMasterMM` is the master-facing bundle. From an endpoint receiving it (`ingrid_spade_memory`, the core wrapper seam, and the standalone adapter test top), `waitrequest`, `readdata`, and `readdatavalid` are inputs, while `address`, `read`, `write`, `writedata`, and `byteenable` are inverted outputs.
- `AvalonSlaveMM` is the reversed view `inv AvalonMasterMM`. From a slave endpoint receiving it (`UART`, `CLINT`, and the core-facing port of `ingrid_cache_l1_v0`), `address`, `read`, `write`, `writedata`, and `byteenable` are inputs, while `waitrequest`, `readdata`, and `readdatavalid` are inverted outputs. The pinned compiler supports this alias cleanly; UART, CLINT, and `ingrid_cache_l1_v0` construct their reversed/master bundles locally from their flat exported ports (`AvalonSlaveMM<64, 26>` and `AvalonMasterMM<256, 26>` for `ingrid_cache_l1_v0`; see [DDR3 & L1 Cache](../features/ddr3-and-l1-cache.md)). Those generated HDL ports remain unchanged, including `s_*` / `core_*` / `ddr_*` names, widths, and directions.

### Width and byte-lane relationship

`DWIDTH` is the total data width in **bits**: `readdata`/`writedata` are `uint<DWIDTH>` and `byteenable` is `uint<DWIDTH / 8>`, with one byteenable bit per eight-bit byte lane. `DWIDTH` must be positive and divisible by eight. The pinned compiler does not support `where` clauses on struct declarations, so the shared `require_avalon_width<DWIDTH, BYTE_LANES>` guard uses quotient and product constraints (`BYTE_LANES = DWIDTH / 8` and `DWIDTH = BYTE_LANES * 8`, plus `DWIDTH > 0`) at each bundle-using endpoint to reject invalid widths at compile time.

### Shared helpers and local responsibilities

- `read_accepted` and `write_accepted` implement the reset-gated, `waitrequestAllowance = 0` command-acceptance predicates. Reset suppresses acceptance even if `waitrequest` is low. Command acceptance and read response arrival are separate events: `readdatavalid` may arrive on the acceptance edge or later, and a delayed response remains valid on its arrival edge even if a new command is stalled.
- `register_grid_word` rounds a byte address to its containing 8-byte register-grid word. This is the convention used by the UART and CLINT register windows; it is not a universal Avalon-MM alignment rule for every endpoint or address unit.
- UART keeps FIFO backpressure, read/write side effects, lane-0 behavior, register decode, and interrupts local. CLINT keeps timer update priority, byte-enabled writes, register decode, interrupts, and its local `merge_bytes` helper local (the byte merge has one consumer). The memory adapter keeps fetch/data arbitration, captured request stability, local alignment/fault checks, one-outstanding-command policy, response tagging, same-edge/delayed read handling, and response buffering local.

---

## 1. Architecture and FSM (`src/memory_unit.spade`)

### Channels and Arbitration

`ingrid_spade_memory` accepts two `Rv` input streams and produces two `Rv` response streams:

- **`fetch_req: Rv<FetchRequest<32>>`** → **`Rv<FetchResponse>`** (`{ instruction: uint<32>, fault: bool }`)
- **`data_req: Rv<DataRequest<64, 32>>`** → **`Rv<DataResponse>`** (`{ data: uint<64>, fault: bool }`)

When idle (`state == MemoryState::Idle && !rst`), both request channels merge via `append_lower_priority` into a single tagged `BusRequest` (`Data` has higher priority than `Fetch` if both assert simultaneously; inside `ingrid_spade_core`, fetch and data states are mutually exclusive). On handshake acceptance, `pending: Option<BusRequest>` latches the full request—including its fetch-vs-data tag, 32-bit byte address, `MemoryOp`, and 64-bit `write_data`—and holds it unchanged until the response is consumed.

### `MemoryState` State Machine

```mermaid
stateDiagram-v2
    [*] --> Idle : rst = 1
    Idle --> Idle : no request accepted
    Idle --> Issue : request accepted (latch pending)

    Issue --> Issue : valid_request & avm_waitrequest (hold bus signals)
    Issue --> Respond : !valid_request (local misalignment fault, no bus cmd)
    Issue --> Respond : issue_accepted & store (write committed)
    Issue --> Respond : issue_accepted & !store & avm_readdatavalid (latency-0 read)
    Issue --> WaitRead : issue_accepted & !store & !avm_readdatavalid (latency >= 1 read)

    WaitRead --> WaitRead : !avm_readdatavalid
    WaitRead --> Respond : avm_readdatavalid (latch saved_fetch / saved_data)

    Respond --> Respond : !response_taken (hold buffered response)
    Respond --> Idle : response_taken (consumer ready)
```

Because Avalon-MM has no response-side backpressure signal, `ingrid_spade_memory` captures every completed read, store acknowledgment, or local fault into registered buffers (`saved_fetch` / `saved_data`) in `Respond` and refuses new requests until the consumer asserts readiness.

### End-to-End Core Memory Path & Wrapper Address Decode (`ingrid_spade_memory` + `ingrid_spade_core_wrapper`)

Inside the SoC, `ingrid_spade_memory` drives `ingrid_spade_core`'s single
64-bit `avm` master into `ingrid_spade_core_wrapper`, which performs
pre-interconnect address isolation, tracks Cyclone V DDR3 dirty SDRAM banks
(`dirty_bank_mask[7:0]` on `cache_ddr_address[14:12]`), and serializes ordering
and warm-restart barriers:

```mermaid
flowchart TD
    CORE["ingrid_spade_core\nfetch_req (Rv 32b) & data_req (Rv 64b/32b)\npre-bus PMP + range + amo_allowed checks"]
    MEMU["ingrid_spade_memory (src/memory_unit.spade)\nData > Fetch arbitration, pending FF\n8B word align, lane shift, local alignment fault"]
    DEC["ingrid_spade_core_wrapper Address Decode\n(strict pre-interconnect isolation)"]

    LOW["Low-Bus avm (64-bit -> mm_interconnect_0)\nBRAM 0x0000_0000..0x0000_7FFF\nMailbox/UART/CLINT/CacheCtrl 0x0002_0000..0x0002_03FF\nHDMI ctrl/PLL 0x0002_0400..0x0002_06FF / Font 0x0002_4000..0x0002_4FFF / Cell FB 0x0002_8000..0x0002_FFFF\nPLIC 0x0C00_0000..0x0C3F_FFFF (PR #81)"]
    L1["ingrid_cache_l1_v0 (src/cache_l1_v0.spade)\n16 KiB DM WT/NWA unified L1\n64-bit core <-> 256-bit DDR (0x8000_0000..0x83FF_FFFF)"]
    UNMAP["Local Unmapped Sink\nread=0, write dropped, zero bus traffic\nerr_unmapped_pulse -> CACHE_CTRL.STATUS"]
    BANK["Cyclone V dirty_bank_mask[7:0]\nsets bit addr[14:12] on ddr_write\nauto-drain before BRAM/Mailbox write"]
    DDR["avm_ddr (256-bit WORDS, burst=1)\n{6'b001100, addr[25:5]} -> hps_0.f2h_sdram0\nPhys 0x3000_0000..0x33FF_FFFF"]

    CORE --> MEMU
    MEMU -->|"64-bit AvalonMasterMM"| DEC
    DEC -->|"BRAM / MMIO / PLIC"| LOW
    DEC -->|"64 MiB DDR3"| L1
    DEC -->|"other 32-bit addr"| UNMAP
    L1 --> BANK
    BANK --> DDR
    BANK -. "auto_drain_needed holds core_avm_waitrequest" .-> LOW
```

### Wrapper Ordering, Maintenance & Warm-Restart Barrier FSM (`shim_state`)

`ingrid_spade_core_wrapper.sv` coordinates five operation owners
(`OWNER_AUTO`, `OWNER_MAINT`, `OWNER_RESTART`, `OWNER_CORE`, `OWNER_CBO`)
through a single registered sequencer (`shim_state`), keeping `avm` and
`avm_ddr` command-stable across every stall:

```mermaid
stateDiagram-v2
    [*] --> C_HELD : rst = 1 (core_soft_rst=1, bus_gated=1)

    C_HELD --> C_RUN : release_sync
    C_HELD --> C_BARRIER_ISSUE : restart_req_sync
    C_HELD --> C_DDR_DRAIN_CACHE : maint_drain_req
    C_HELD --> C_INVAL_CACHE : maint_inval_req

    C_RUN --> C_QUIESCE_CMD : (restart or maint) & any_cmd_stalled
    C_RUN --> C_WAIT_CORE_RD : (restart or maint) & outstanding_low_read
    C_RUN --> C_BARRIER_ISSUE : restart_req, core_order_req, or BRAM cbo.clean/flush
    C_RUN --> C_DDR_DRAIN_CACHE : auto_drain_needed, maint_drain, or DDR cbo.clean/flush
    C_RUN --> C_INVAL_CACHE : maint_inval_req
    C_RUN --> C_INVAL_LINE_CACHE : DDR cbo.inval
    C_RUN --> C_CORE_CBO_ACK : BRAM cbo.inval (no-op)

    C_QUIESCE_CMD --> C_WAIT_CORE_RD : !any_cmd_stalled & outstanding_low_read
    C_QUIESCE_CMD --> C_BARRIER_ISSUE : !any_cmd_stalled & OWNER_RESTART
    C_QUIESCE_CMD --> C_DDR_DRAIN_CACHE : !any_cmd_stalled & maint_drain
    C_QUIESCE_CMD --> C_INVAL_CACHE : !any_cmd_stalled & maint_inval

    C_WAIT_CORE_RD --> C_BARRIER_ISSUE : avm_readdatavalid & OWNER_RESTART
    C_WAIT_CORE_RD --> C_DDR_DRAIN_CACHE : avm_readdatavalid & maint_drain
    C_WAIT_CORE_RD --> C_INVAL_CACHE : avm_readdatavalid & maint_inval

    C_BARRIER_ISSUE --> C_BARRIER_WAIT : !avm_waitrequest & !avm_readdatavalid
    C_BARRIER_WAIT --> C_BARRIER_ISSUE : avm_readdatavalid & more low-bus slaves
    C_BARRIER_ISSUE --> C_DDR_DRAIN_CACHE : last slave barrier done
    C_BARRIER_WAIT --> C_DDR_DRAIN_CACHE : last slave barrier done

    C_DDR_DRAIN_CACHE --> C_DDR_DRAIN_DROP : cache_drain_ack
    C_DDR_DRAIN_DROP --> C_DDR_BANK_ISSUE : !cache_drain_ack & bank_todo != 0
    C_DDR_BANK_ISSUE --> C_DDR_BANK_WAIT : !avm_ddr_waitrequest & !avm_ddr_readdatavalid
    C_DDR_BANK_WAIT --> C_DDR_BANK_ISSUE : avm_ddr_readdatavalid & more dirty banks

    C_DDR_DRAIN_DROP --> C_INVAL_CACHE : no dirty banks & (RESTART or FENCE.I)
    C_DDR_BANK_WAIT --> C_INVAL_CACHE : last bank done & (RESTART or FENCE.I)
    C_DDR_DRAIN_DROP --> C_INVAL_LINE_CACHE : no dirty banks & DDR cbo.flush
    C_DDR_BANK_WAIT --> C_INVAL_LINE_CACHE : last bank done & DDR cbo.flush
    C_DDR_DRAIN_DROP --> C_CORE_ORDER_ACK : no dirty banks & FENCE/atomic
    C_DDR_BANK_WAIT --> C_CORE_ORDER_ACK : last bank done & FENCE/atomic
    C_DDR_DRAIN_DROP --> C_CORE_CBO_ACK : no dirty banks & cbo.clean
    C_DDR_BANK_WAIT --> C_CORE_CBO_ACK : last bank done & cbo.clean
    C_DDR_DRAIN_DROP --> C_MAINT_ACK : no dirty banks & OWNER_MAINT
    C_DDR_BANK_WAIT --> C_MAINT_ACK : last bank done & OWNER_MAINT
    C_DDR_DRAIN_DROP --> C_RUN : no dirty banks & OWNER_AUTO
    C_DDR_BANK_WAIT --> C_RUN : last bank done & OWNER_AUTO

    C_INVAL_CACHE --> C_INVAL_DROP : cache_inval_ack
    C_INVAL_DROP --> C_HOLD_RESET : !cache_inval_ack & OWNER_RESTART
    C_INVAL_DROP --> C_CORE_ORDER_ACK : !cache_inval_ack & FENCE.I
    C_INVAL_DROP --> C_MAINT_ACK : !cache_inval_ack & OWNER_MAINT

    C_INVAL_LINE_CACHE --> C_INVAL_LINE_DROP : cache_inval_line_ack
    C_INVAL_LINE_DROP --> C_CORE_CBO_ACK : !cache_inval_line_ack

    C_CORE_ORDER_ACK --> C_RUN : !core_order_req
    C_CORE_CBO_ACK --> C_RUN : !core_cbo_req
    C_MAINT_ACK --> C_RUN : !maint_req & !maint_from_held
    C_MAINT_ACK --> C_HELD : !maint_req & maint_from_held

    C_HOLD_RESET --> C_WAIT_COMPLETE : reset_phase_sync & flush_cnt == 2
    C_WAIT_COMPLETE --> C_RUN : !restart_req & !reset_phase & release_sync
    C_WAIT_COMPLETE --> C_HELD : !restart_req & !reset_phase & !release_sync
```

---

## 2. Sub-Word Alignment, Byte Enables, and Lane Steering

All Avalon-MM transfers address the containing 8-byte word and select active bytes through little-endian lane shifting:

```text
avm_address    = address & 0xFFFF_FFF8     // bits [2:0] always cleared
offset         = address[2:0]              // byte lane 0..7 within the 64-bit word
shift          = {offset, 3'b000}          // offset * 8 bits (0, 8, ..., 56)
avm_byteenable = mask << offset
avm_writedata  = write_data << shift       // least-significant bytes placed in target lanes
```

### Alignment, Mask, and Load-Extension Table

| Access Type | Width (`bytes`) | Natural Alignment Rule | Base `mask` | Valid `offset` (`addr[2:0]`) | Load Extension (`load_result`) |
|---|---:|---|---|---|---|
| **Instruction Fetch** (`RV64C` `IALIGN=16`) | 4 (`offset` 0/2/4) or 2 (`offset` 6) | `(addr & 1) == 0` | `0x0F` (0/2/4) or `0x03` (6) | `0` (`be=0x0F`), `2` (`be=0x3C`), `4` (`be=0xF0`), `6` (`be=0xC0`) | Offsets 0/2/4 extract 32 bits (`{half1, half0}`); offset 6 extracts `{16'b0, half0}` (core issues Beat 2 at `pc + 2` only if `half0[1:0] == 2'b11` and `pc + 2` passes range + PMP) |
| `LB` / `LBU` / `SB` | 1 | Always aligned | `0x01` | `0, 1, 2, 3, 4, 5, 6, 7` | `LB`: `sext(byte)`; `LBU`: `zext(byte)` |
| `LH` / `LHU` / `SH` | 2 | `(addr & 1) == 0` | `0x03` | `0, 2, 4, 6` | `LH`: `sext(half)`; `LHU`: `zext(half)` |
| `LW` / `LWU` / `SW` | 4 | `(addr & 3) == 0` | `0x0F` | `0, 4` | `LW`: `sext(word)`; `LWU`: `zext(word)` |
| `LD` / `SD` | 8 | `(addr & 7) == 0` | `0xFF` | `0` | `LD`: full 64-bit `readdata` |
| `MemoryOp::None` | 0 | Invalid (`aligned` returns `false`) | `0x00` | None | Local fault, no bus command |

For reads, `ingrid_spade_memory_core` captures raw 64-bit `avm_readdata` into `saved_data_raw` with zero combinational delay on latency-0 peripherals, and `load_result` applies a balanced 2-stage byte-lane shift (`s4` 0/32-bit + `s10` 0/8/16/24-bit) plus signed (`sext`) or unsigned (`zext`) extension on the `Respond` output path into `regfile_sync_scalar`.

---

## 3. Fault Detection Split (PMP, Out-of-Range, and Misaligned)

Memory faults are split cleanly across `src/main.spade`, `src/pmp.spade`, and
`src/memory_unit.spade` so **no PMP-denied, out-of-range, or misaligned access
ever asserts `avm_read` or `avm_write`** and no slave side effect can occur:

| Condition | Where Checked | Bus Command Emitted? | Resulting Core Trap (via `TrapEntry`) |
|---|---|---|---|
| PMP-denied Beat-1 fetch (2-byte span at `pc`, current privilege) | `src/main.spade` (`FetchRequest`) + shared `src/pmp.spade` matcher | **No** — `fetch_allowed = false`; adapter stays `Idle` | Cause `1` (Instruction access fault), `epc = pc`, `tval = pc` |
| PMP-denied or out-of-range Beat-2 fetch (`pc + 2` for 32-bit instruction with `half0[1:0] == 2'b11`) | `src/main.spade` (`FetchResponse`) on registered `pc_plus_2_r` | **No** — Beat 2 (`FetchHiRequest`) is never issued | Cause `1` (Instruction access fault), `epc = pc`, `tval = pc + 2` |
| PMP-denied load/store/atomic (full 1/2/4/8-byte span, current privilege) | `src/main.spade` (`DataRequest`) + shared `src/pmp.spade` matcher on registered `data_addr_r` | **No** — `avm_read = false`, `avm_write = false` | Cause `5` (Load/`LR` access fault) or `7` (Store/`SC`/`AMO` access fault), `tval = data_addr_r` |
| `Zicbom` `cbo.*` out-of-range, PMP `R \|\| W` denial on any of the 8 × 4-byte block granules, or `!amo_allowed` | `src/main.spade` (`CboCheck`, 4 × 8-byte scan) | **No** — `cbo_req` never asserts; zero bus traffic | Cause `7` (Store/AMO access fault), `tval = rs1` (exact unmasked `prepared.a`) |
| Peripheral MMIO / unmapped atomic (`!amo_allowed`) | `src/main.spade` (`DataRequest`) via wrapper `amo_allowed` | **No** — `avm_read = false`, `avm_write = false` | Cause `5` (`LR`) or `7` (`SC`/`AMO`), `tval = data_addr_r` |
| Effective data address `data_addr_r >> 32 != 0` (PMP-allowed) | `src/main.spade` (`DataRequest`) | **No** — `data_req` stays `None`; adapter stays `Idle` | Cause `5` (Load/`LR` access fault) or `7` (Store/`SC`/`AMO` access fault), `tval = data_addr_r` |
| In-range, PMP-allowed data address violates natural alignment (or `MemoryOp::None`) | `src/memory_unit.spade` (`Issue`) / `DataRequest` (atomics) | **No** — `avm_read = false`, `avm_write = false`; adapter enters `Respond` with `fault = true` | Cause `4` (Load/`LR` misaligned) or `6` (Store/`SC`/`AMO` misaligned), `tval = data_addr_r` |
| Fetch PC `pc >> 32 != 0` or `(pc & 1) != 0` (IALIGN=16) | `src/main.spade` (`FetchRequest`) | **No** — `fetch_allowed = false` | Cause `0` (misaligned) or `1` (access fault), `tval = pc` |
| Defensive adapter fetch fault (`FetchResponse.fault`) | `src/memory_unit.spade` (`Issue`) → `FetchResponse` / `FetchHiResponse` | **No** | Consumed in `FetchResponse` / `FetchHiResponse` → Cause `1`, `epc = pc`, `tval = pc` (or `pc + 2`) |

### PMP Gating Contract

The core checks PMP in `FetchRequest` (2-byte Beat 1 at `pc`), `FetchResponse`
(2-byte continuation at registered `pc_plus_2_r` for any 32-bit instruction),
**`DataRequest`** (loads, stores, and atomics on registered `data_addr_r`), and
**`CboCheck`** (4 × 8-byte = 8 × 4-byte granule scan over the 32-byte cache
block) before the memory adapter receives a request. A single shared 30-bit
matcher in `src/pmp.spade` (using NAPOT high masks pre-registered inside
`ingrid_machine_csr` and a balanced 3-level priority tree) supports `OFF`,
`TOR`, `NA4`, and `NAPOT` with lowest-number-entry priority, M-mode default
allow / S-mode and U-mode default deny (`!is_m_mode`), unlocked M-mode bypass,
locked-entry M/X/R/W enforcement, and full multi-byte span checks across 4-byte
PMP granules. The memory adapter itself remains privilege-agnostic; it simply
never sees a PMP-denied or `!amo_allowed` request, so accepted Avalon commands
are strictly allowed transfers. PMP constrains only this core Avalon-MM master
(not HPS accesses) and does not isolate S-mode from U-mode. Full detail is in
[Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
and [Machine/Supervisor/User CSR Unit, Exceptions, PMP, and Interrupts](./csr-and-traps.md).

> [!WARNING]
> **No Avalon bus-error detection inside the core:** `AvalonMasterMM` does not include an Avalon `response` (error/decode-error) input, so accessing an unmapped 32-bit physical address (outside BRAM `0x0..0x7FFF`, low MMIO `0x20000..0x203FF`, PLIC `0x0C00_0000..0x0C3F_FFFF`, and DDR `0x8000_0000..0x83FF_FFFF`) does not raise a RISC-V synchronous trap. Instead, `ingrid_spade_core_wrapper` intercepts every unmapped 32-bit access locally before `mm_interconnect_0` and `avm_ddr`: reads return `0`, writes are dropped with zero bus traffic, and sticky `CACHE_CTRL.STATUS.ERR_UNMAPPED` is latched. Nonzero upper-32-bit addresses (`addr >> 32 != 0`) trap pre-bus inside `src/main.spade` (causes 1/5/7).

---

## 4. Avalon-MM Protocol Contract and Reset Guarantees

1. **`waitrequestAllowance = 0`:** a command transfers on the exact rising edge where its command signal is asserted, `avm_waitrequest` is low, and `rst` is deasserted. The shared `read_accepted`/`write_accepted` predicates express this contract, and reset suppresses acceptance even if `avm_waitrequest` is low. While `avm_waitrequest == 1`, `avm_address`, `avm_read`, `avm_write`, `avm_writedata`, and `avm_byteenable` remain constant because they are driven from the registered `pending` struct and `state`.
2. **Latency-0 and multi-cycle reads:** `read_arrived = (waiting || (issue_accepted && !store)) && avm_readdatavalid && !rst`. Read command acceptance is not read-response validity: both latency-0 slaves (`ingrid_uart`, `ingrid_clint`, which drive `s_readdatavalid` on the acceptance edge) and multi-cycle or clock-crossed slaves (`onchip_memory2_0`, `ingrid_mailbox`, `readLatency = 1` + QSys handshake crosser) are supported. A delayed response remains valid on its arrival edge even if a new command is stalled.
3. **Stores complete locally on acceptance:** Avalon-MM writes have no write-response channel; when a store's acceptance predicate fires, the adapter moves immediately to `Respond` with `DataResponse { data: 0, fault: false }` so the core observes an explicit completion handshake before advancing `pc`.
4. **Reset responsibility:** synchronous `rst` deasserts `avm_read`/`avm_write` immediately and returns `state` to `Idle`. Because Avalon-MM has no transaction IDs or cancel signal, every connected slave and interconnect bridge must reset together with the core so no stale `avm_readdatavalid` pulse arrives after reset deasserts.
5. **Flat exported HDL ports:** the shared bundle is internal to Spade. The generated `ingrid_spade_core`, `ingrid_spade_memory_dut`, `ingrid_uart`, and `ingrid_clint` module port lists keep their original flat port names, widths, and directions (`avm_*` or `s_*`); Platform Designer wrappers and their 8-bit-local-address zero-extension conventions are unchanged.

### Standalone Verification Top

`ingrid_spade_memory_dut` (`src/memory_unit.spade`) flattens `fetch_req`, `data_req`, `fetch_response`, `data_response`, and the Avalon master ports for `sim/test/test_spade_memory.py` (testing arbitration, lane shifting, waitrequest stalls, latency-0 vs delayed reads, backpressured response buffering, local misalignment faults, and reset).

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Sv39 Memory Management Unit](./mmu-sv39.md)
- [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md)
- [Avalon-MM Verification](../subsystems/rtl/avalon-verification.md)
