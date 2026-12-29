# Avalon-MM Memory Unit and Bus Contract

**Sources:** `src/memory_unit.spade`, `src/main.spade`, `src/common.spade`

`ingrid_spade_memory` adapts the core's internal instruction-fetch and data-access ready/valid (`std::rv::Rv`) channels onto a single 64-bit, byte-addressed **Avalon-MM** master (`AvalonMasterMM<64, 32>`). It serializes all bus traffic to one outstanding transaction at a time, steers little-endian byte lanes, extracts and extends sub-word loads, and detects natural-alignment faults locally without emitting a bus command.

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
| **Instruction Fetch** | 4 | `(addr & 3) == 0` | `0x0F` | `0` (`be=0x0F`), `4` (`be=0xF0`) | Low (`[31:0]`) or high (`[63:32]`) 32-bit word (`trunc(readdata >> shift)`) |
| `LB` / `LBU` / `SB` | 1 | Always aligned | `0x01` | `0, 1, 2, 3, 4, 5, 6, 7` | `LB`: `sext(byte)`; `LBU`: `zext(byte)` |
| `LH` / `LHU` / `SH` | 2 | `(addr & 1) == 0` | `0x03` | `0, 2, 4, 6` | `LH`: `sext(half)`; `LHU`: `zext(half)` |
| `LW` / `LWU` / `SW` | 4 | `(addr & 3) == 0` | `0x0F` | `0, 4` | `LW`: `sext(word)`; `LWU`: `zext(word)` |
| `LD` / `SD` | 8 | `(addr & 7) == 0` | `0xFF` | `0` | `LD`: full 64-bit `readdata` |
| `MemoryOp::None` | 0 | Invalid (`aligned` returns `false`) | `0x00` | None | Local fault, no bus command |

For reads, `load_result` shifts `avm_readdata` right by `offset * 8`, truncates to 8/16/32/64 bits, and applies signed (`sext`) or unsigned (`zext`) extension to 64 bits before latching `saved_data`.

---

## 3. Fault Detection Split (Out-of-Range vs. Misaligned)

Memory faults are split cleanly across `src/main.spade` and `src/memory_unit.spade` so **no illegal or misaligned access ever asserts `avm_read` or `avm_write`**:

| Condition | Where Checked | Bus Command Emitted? | Resulting Core Trap |
|---|---|---|---|
| Effective data address `alu.result >> 32 != 0` | `src/main.spade` (`DataRequest`) | **No** — `data_req` stays `None`; adapter stays `Idle` | Cause `5` (Load access fault) or `7` (Store access fault), `mtval = alu.result` |
| In-range data address violates natural alignment (or `MemoryOp::None`) | `src/memory_unit.spade` (`Issue`) | **No** — `avm_read = false`, `avm_write = false`; adapter enters `Respond` with `fault = true` | Core consumes local fault in `DataResponse` → Cause `4` (Load misaligned) or `6` (Store misaligned), `mtval = alu.result` |
| Fetch PC `pc >> 32 != 0` or `(pc & 3) != 0` | `src/main.spade` (`FetchRequest`) | **No** — `fetch_allowed = false` | Cause `0` (misaligned) or `1` (access fault), `mtval = pc` |
| Defensive adapter fetch fault (`FetchResponse.fault`) | `src/memory_unit.spade` (`Issue`) → `FetchResponse` | **No** | Consumed in `FetchResponse` → Cause `1`, `mepc = pc`, `mtval = pc` |

> [!WARNING]
> **No Avalon bus-error detection:** `AvalonMasterMM` does not include an Avalon `response` (error/decode-error) input. Accessing an unmapped 32-bit physical address (for instance, an unmapped hole above `0x0002_02FF`) will not trap inside the core; behavior is governed by the Platform Designer interconnect.

---

## 4. Avalon-MM Protocol Contract and Reset Guarantees

1. **`waitrequestAllowance = 0`:** a command transfers on the exact rising edge where `(avm_read || avm_write) && !avm_waitrequest && !rst`. While `avm_waitrequest == 1`, `avm_address`, `avm_read`, `avm_write`, `avm_writedata`, and `avm_byteenable` remain constant because they are driven from the registered `pending` struct and `state`.
2. **Latency-0 and multi-cycle reads:** `read_arrived = (waiting || (issue_accepted && !store)) && avm_readdatavalid && !rst`. Both latency-0 slaves (`ingrid_uart`, `ingrid_clint`, which drive `s_readdatavalid = s_read && !rst` on the acceptance edge) and multi-cycle or clock-crossed slaves (`onchip_memory2_0`, `ingrid_mailbox`, `readLatency = 1` + QSys handshake crosser) are supported seamlessly.
3. **Stores complete locally on acceptance:** Avalon-MM writes have no write-response channel; when `issue_accepted && store` fires, the adapter moves immediately to `Respond` with `DataResponse { data: 0, fault: false }` so the core observes an explicit completion handshake before advancing `pc`.
4. **Reset responsibility:** synchronous `rst` deasserts `avm_read`/`avm_write` immediately and returns `state` to `Idle`. Because Avalon-MM has no transaction IDs or cancel signal, every connected slave and interconnect bridge must reset together with the core so no stale `avm_readdatavalid` pulse arrives after reset deasserts.

### Standalone Verification Top

`ingrid_spade_memory_dut` (`src/memory_unit.spade`) flattens `fetch_req`, `data_req`, `fetch_response`, `data_response`, and the Avalon master ports for `sim/test/test_spade_memory.py` (testing arbitration, lane shifting, waitrequest stalls, latency-0 vs delayed reads, backpressured response buffering, local misalignment faults, and reset).

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md)
- [Avalon-MM Verification](../subsystems/rtl/avalon-verification.md)
