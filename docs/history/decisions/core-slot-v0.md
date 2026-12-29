# Core slot v0 — flat valid/ready contract

This document records the historical `rtl/ingrid/ingrid_core_slot` reference
contract. It is not the active core interface. The new core has no existing
implementation to plug into this slot; its intended boundary is one Avalon-MM
master as described in [docs/12-spade-workspace.md](../../subsystems/spade-core/workspace-and-sim.md).

`ingrid_core_slot` (`rtl/ingrid/ingrid_core_slot.sv`) is a historical
valid/ready boundary around a reference endpoint. Its v0 instance uses a 2 KiB
RAM as a stand-in; it does not define the new Avalon-MM core interface.

Functional tests: `sim/test_ingrid_core_slot.py` (cocotb; Verilator and Questa
paths in the existing smoke flow).

Implementation note: the reference endpoint drives only port A of the shared
dual-port RAM (`rtl/ingrid/ingrid_dpram.sv`, docs/11-dpram.md); port B is
disabled with tied-off write inputs and remains the future HPS load path.
`a_en` follows the endpoint's accepted-request behavior, so reads are sampled
on acceptance edges and hold otherwise.

## Port list

All ports are plain packed logic; directions are given from the *core's* point
of view (the reference endpoint sees them mirrored). `ADDR_WIDTH` is a
parameter (default 32, allowed 12–64, checked at elaboration). It is
independent of `XLEN=64`; instruction width is fixed at 32 bits.

| Signal | W | Dir | Meaning |
|---|---|---|---|
| `clk` | 1 | in | clock, all transfers on rising edges |
| `rst` | 1 | in | synchronous, active-high |
| `imem_req_valid` | 1 | out | fetch request present |
| `imem_req_ready` | 1 | in | endpoint accepts the fetch this cycle |
| `imem_req_addr` | ADDR_WIDTH | out | 4-byte-aligned instruction byte address |
| `imem_rsp_valid` | 1 | in | fetch completion present |
| `imem_rsp_ready` | 1 | out | core accepts the completion this cycle |
| `imem_rsp_rdata` | 32 | in | instruction word (`addr[2]` half of the 64-bit RAM word) |
| `imem_rsp_fault` | 1 | in | fetch faulted (rdata is zero) |
| `dmem_req_valid` | 1 | out | load/store request present |
| `dmem_req_ready` | 1 | in | endpoint accepts the request this cycle |
| `dmem_req_addr` | ADDR_WIDTH | out | load/store byte address |
| `dmem_req_write` | 1 | out | 1 = store, 0 = load |
| `dmem_req_size` | 2 | out | log2 of byte count: 0/1/2/3 = 1/2/4/8 bytes |
| `dmem_req_wdata` | 64 | out | store data, full 8-byte lane view (below) |
| `dmem_req_wstrb` | 8 | out | store byte lanes, must equal the contiguous mask (below) |
| `dmem_rsp_valid` | 1 | in | load/store completion present |
| `dmem_rsp_ready` | 1 | out | core accepts the completion this cycle |
| `dmem_rsp_rdata` | 64 | in | load data (lane view) or zero (stores/faults) |
| `dmem_rsp_fault` | 1 | in | access faulted (rdata is zero) |
| `fabric_irq_software` | 1 | in | fabric IRQ level in (software) |
| `fabric_irq_timer` | 1 | in | fabric IRQ level in (timer) |
| `fabric_irq_external` | 1 | in | fabric IRQ level in (external) |
| `irq_software` | 1 | out | to the core, 1:1 with `fabric_irq_software` |
| `irq_timer` | 1 | out | to the core, 1:1 with `fabric_irq_timer` |
| `irq_external` | 1 | out | to the core, 1:1 with `fabric_irq_external` |

## Transaction (cycle) semantics

- A transfer happens on the rising edge where `valid && ready && !rst`:
  a request edge consumes the request; a response edge consumes the response.
- A sender holds its payload stable while stalled (`valid` high, `ready` low),
  and drops `valid` in the cycle after acceptance.
- One outstanding request per channel: after a request is accepted, the
  channel presents no new request until its response has transferred.
- A response never transfers on the acceptance edge of its own request.
  The reference endpoint completes a read two edges after acceptance
  (synchronous RAM), and a store/fault one edge after acceptance; the
  response then waits in a per-channel buffer until the core takes it.
- A stalled response on one channel never blocks the other channel's request
  acceptance or response buffer.
- At most one request is accepted per cycle across both channels. When both
  request the free RAM bank in the same cycle, the data channel wins and the
  fetch is held (with `imem_req_ready` low) and served on a later edge.

## Address and lane contract (reference endpoint)

Reference-endpoint RAM window: `0x000`–`0x7ff` (2 KiB, 256 × 64-bit words).
These are **reference-endpoint addresses**, not a system memory map; the
fabric decode is future work.

- The full zero-extended 64-bit address is checked *before* any truncation, so
  high bits can never alias into the window (e.g. `0x17FC` faults even though
  its low 11 bits point at the last word).
- Fetches must be 4-byte aligned; loads/stores must be `size`-aligned
  (`2^size` bytes). The access extent must lie within `0x800`.
- The 64-bit data bus is a full 8-byte **lane view** of the target word:
  byte lane `i` of `wdata`/`rdata` is byte `i` of the word.
  - A store at byte offset `start` with `bytes = 2^size` must present
    `wstrb == (2^bytes − 1) << start` and place its data in lanes
    `[start, start+bytes)` — anything else faults and writes nothing.
  - A load returns `word & (((1 << 8*bytes) − 1) << 8*start)`: the requested
    lanes at their natural byte offset, all other lanes zero.
  - A fetch (`addr[2]=0`/`1`) returns the low/high 32-bit half of the word.
- Every faulted access produces exactly one fault completion with zero data
  and leaves the RAM unchanged. Stores and fault completions return zero
  `rdata`.

Worked example (reference-endpoint addresses): store
`0x0123456789ABCDEF` at `0x000`, size 3, `wstrb 0xFF` — then

- fetch `0x000` → `0x89ABCDEF` (low half), fetch `0x004` → `0x01234567`,
- 2-byte load at `0x002` → `0x0000000089AB0000` (lanes 2–3 kept in place),
- byte store at `0x003`, `wstrb 0x08`, `wdata 0x000000005A000000`
  (lane 3 = `0x5A`) → the word beat becomes `0x012345675AABCDEF`.

## Reset and interrupts

- `rst` is synchronous and active-high. Nothing transfers on an edge where
  `rst` is high: `*_req_ready` and `*_rsp_valid` are low, no request is
  accepted, and no store commits — a store already committed before reset
  survives (the RAM is reset-free; the protocol state is not).
- Reset drops any pending or in-flight completion; a reset-dropped completion
  never reappears after reset.
- The three IRQ outputs are level-forwarded 1:1 from the fabric inputs — no
  latch, edge detection, mask, acknowledge, or synchronizer. The fabric is
  responsible for their timing.

## Build and test commands

```bash
uv run ingrid graph all --list                    # shows the core-slot DUT stamps
ninja -f build/build.ninja build/test/ingrid_core_slot-verilator.stamp
uv run ingrid test smoke --sim verilator          # all smoke DUTs incl. core slot
```

Questa uses the same tests via `--sim questa` when the license environment is
available (`SALT_LICENSE_SERVER`; see docs/03).

## Connecting a substitute core (or endpoint)

The reference endpoint is only one implementation of each side. To try a new
core against the RAM endpoint:

1. Write a module whose ports are the table above (directions as seen by the
   core, i.e. the same file can be checked in as the eventual top).
2. Add a Bender target in `Bender.yml` (dpram first, then the new core, then
   `ingrid_core_slot`-style top that wires core-to-endpoint), a `FileSet` in
   `build.py`, and a `SimConfig.tests` entry in
   `build.py` (see docs/06 for the mechanics).
3. Reuse `sim/test_ingrid_core_slot.py` as the testbench skeleton: the `Slot`
   driver already implements the sender discipline (drop `valid` after
   acceptance, hold payloads while stalled, count handshakes at the edge).

The latency-integration gap between the single-cycle `ingrid_core` and
synchronous RAM is unchanged: the slot contract is deliberately latency-tolerant
(responses complete on later edges), but wiring the *existing* core to it still
needs the fetch/execute staging called out in `rtl/ingrid/README.md`.
