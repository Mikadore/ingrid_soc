# ingrid_dpram — true dual-port RAM and the shared Avalon-MM wrapper

This document records the `rtl/ingrid/` reference RAM and its experiments. It
does not prescribe the new core's platform memory implementation. The new
core keeps an Avalon-MM boundary; either inferred RAM or Quartus On-Chip
Memory IP may sit behind it after the required behavior is defined and tested.

`ingrid_dpram` (`rtl/ingrid/ingrid_dpram.sv`) is the shared memory
building block: two symmetric read/write ports (A and B), one shared
rising-edge clock, byte write enables, registered synchronous reads, no
reset. In the shared RAM wrapper **port A faces Ingrid and port B faces the HPS**.
This implementation is portable inferred SystemVerilog with a flat port
interface; it is retained as a reference.

Functional tests: `sim/test_ingrid_dpram.py` (cocotb, Verilator and Questa).
The unsupported collision condition is exercised separately by
`sim/test_ingrid_dpram_collision.py` as explicit expected-failure Ninja
edges. Synthesis-inference experiment: `experiments/dpram-synth/`.

## Port contract (identical for A and B)

| Signal | Direction | Meaning |
|---|---|---|
| `*_en` | in | port enable: the port samples a read at the rising edge; `*_rdata` holds its value while the port is disabled |
| `*_addr` | in | word address (byte lane `i` maps to `[8*i +: 8]`) |
| `*_wen` | in | write enable: a write occurs only when `*_en && *_wen` |
| `*_byte_en` | in | per-byte write enables; unselected lanes are preserved; a `*_wen` with an all-zero mask is still a write for the collision rule — do not drive it |
| `*_wdata` | in | write data (lane-aligned) |
| `*_rdata` | out | registered read data, valid in the cycle after an enabled read; holds while disabled |

- Read latency: **1 cycle** from an enabled read presentation to `*_rdata`.
- Read-during-write, own port: **read-first** — the port's own same-edge
  write returns the pre-write contents of the read word.
- Parameters: `WORDS` (power of two, >= 2), `DATA_WIDTH` (multiple of 8),
  `BYTE_LANES` (8·`BYTE_LANES` = `DATA_WIDTH`); `ADDR_W` is derived from
  `WORDS` and is checked at elaboration together with the others. Note for
  Quartus: `ADDR_W` must stay a plain `parameter` and the elaboration
  checks an `initial` block — Quartus's SV front end rejects both a
  `localparam` port-list entry and `$fatal` inside a generate item.

## Collision rule and reset policy

### Dual-Port RAM Architecture & `OLD_DATA` / Collision Boundaries

Both the GHRD production 32 KiB shared BRAM (`onchip_memory2_0`, Cyclone V
M10K `readDuringWriteMode = OLD_DATA`) and the portable reference wrapper
(`ingrid_shared_ram` + `ingrid_dpram`) expose two ports — one to HPS and one
to the soft core — with strict rules for same-word concurrent accesses:

```mermaid
flowchart LR
    subgraph GHRD["Production GHRD Shared BRAM (onchip_memory2_0, 32 KiB M10K)"]
        HPS1["HPS LW Bridge (mm_bridge_0)\n32-bit -> 64-bit adapted, 50 MHz clk_0\nLW 0x20000..0x27FFF (ghrd-bram)"]
        CORE2["ingrid_spade_core.avm\n64-bit via core_pll <-> clk_0\nhandshake clock crosser\nCore 0x0000..0x7FFF"]
        M10K["onchip_memory2_0 (dualPort=true)\nsingleClockOperation (clk_0)\ns1Latency=1, s2Latency=1\nreadDuringWriteMode = OLD_DATA\n(never reset on warm core restart)"]
        HPS1 -->|"s1"| M10K
        CORE2 -->|"s2"| M10K
    end

    subgraph REF["Reference RTL (rtl/ingrid/ingrid_shared_ram.sv + ingrid_dpram.sv)"]
        REFA["Core Agent (64-bit Avalon-MM)\nPort A (a_en, a_addr, a_wen, a_byte_en)"]
        REFB["HPS Agent (32-bit Avalon-MM)\nPort B (b_en, b_addr, b_wen, b_byte_en)"]
        ARB["Collision Arbiter (ingrid_shared_ram)\ndifferent word / dual read -> both proceed\nHPS wr vs Core r/w -> HPS wins (Core stalls)\nCore wr vs HPS rd -> Core wins (HPS stalls)"]
        DPRAM["ingrid_dpram (inferred SV)\n1-cycle sync read-first (OLD_DATA)\nsim-only $error INGRID_DPRAM_COLLISION\nif a_en & b_en & same word & (a_wen || b_wen)"]
        REFA --> ARB
        REFB --> ARB
        ARB -->|"a_*"| DPRAM
        ARB -->|"b_*"| DPRAM
    end
```

```mermaid
sequenceDiagram
    participant PortA as "Port A (Core)"
    participant Arb as "Shared Wrapper / Arbiter"
    participant RAM as "Dual-Port RAM (OLD_DATA)"
    participant PortB as "Port B (HPS)"

    Note over PortA,PortB: 1. Own-Port Same-Edge Read-During-Write (read-first / OLD_DATA)
    PortA->>RAM: a_en=1, a_wen=1, a_addr=W, a_wdata=NEW (old word = OLD)
    RAM-->>PortA: next cycle a_rdata = OLD (mem[W] now holds NEW)

    Note over PortA,PortB: 2. Cross-Port Same-Word Write Collision (ingrid_shared_ram priority)
    PortB->>Arb: HPS write word W (b_wen=1)
    PortA->>Arb: Core read/write word W (same edge)
    Arb->>RAM: Forward HPS write only (Port A waitrequest=1, a_en=0)
    Note right of RAM: Zero cross-port collision on ingrid_dpram
    Arb->>RAM: Next cycle forward stalled Core op (sees committed HPS data)
```

- **Same-word cross-port write collision**: when both ports are enabled on
  the same word on the same edge with a write on either port (including
  disjoint byte writes), the result is **undefined** — an unsupported input
  condition. The contract does not define which port wins and never relies
  on simulator or port ordering. A simulation-only boundary check (guarded
  `ifndef SYNTHESIS` + `pragma translate_off`; a plain procedural `$error`
  prefixed `INGRID_DPRAM_COLLISION`) flags the condition: Verilator stops
  the simulation, Questa logs the error. This is a checked contract, **not
  hardware arbitration**; a production wrapper must prevent the condition
  in hardware. Simultaneous same-word reads are always allowed.
- **No reset, no content initialization.** The RAM has no knowledge of any
  core reset, and nothing resets its contents (a committed store survives
  reset, as the core-slot endpoint already relies on). At the integration
  boundary: write enables during reset are the wrapper's responsibility —
  the shared wrapper suppresses core-side commands during core reset and
  prevents cross-port collisions.

## Reference RTL consumers

- `ingrid_core_slot` (`rtl/ingrid/`) instantiates the RAM behind port A:
  `a_en` is the accepted-non-faulted-request flag, so reads are sampled
  exactly on acceptance edges and hold otherwise; port B is fully disabled
  with tied-off write inputs. The slot handshake, reset behavior, and the
  data-priority tie break (data channel wins a free-RAM tie; a held fetch
  can starve under a long data-request stream) are unchanged —
  docs/core-slot-v0.md documents the externally visible protocol, and the
  documented fetch-starvation limitation stands.
- `ingrid_memory` (`rtl/ingrid/`) uses A for data (enabled whenever
  `mem_op != MEM_NOP`) and B for the continuous instruction fetch
  (`b_en = 1'b1`, write inputs tied off). This does **not** close the
  documented single-cycle-core vs synchronous-RAM latency gap
  (rtl/ingrid/README.md blocker 1).

## Common-cell evaluation (why there is no dependency)

The PULP candidates were inspected against this contract:

- `pulp-platform/common_cells` has **no RAM primitive at all** — only
  stream-to-memory bank adapters (`cc_mem_to_banks`, `cc_stream_to_mem`,
  and their deprecated `mem_to_banks` forms).
- `pulp-platform/tech_cells_generic` `tc_sram` (Solderpad SHL-0.51, Bender
  integration available) fails the contract in three specific ways:
  1. Under `SYNTHESIS`/`TARGET_SYNTHESIS` it becomes an **empty
     parameterized blackbox** — inference relies entirely on an external
     technology implementation, and the repository ships one only for
     **Xilinx** (`src/fpga/tc_sram_xilinx.sv`, XPM-based). There is no
     Cyclone V / Quartus implementation, so `tc_sram` would synthesize to
     nothing on the DE10-Nano toolchain.
  2. Its simulation model defines same-address cross-port writes by **port
     ordering** ("each port will overwrite the changes made by the
     previous ports") — exactly the arbitration-by-ordering this contract
     forbids.
  3. Its read-during-write behavior is **output-stable on writes**, not the
     read-first return this contract defines.

The earlier decision was **no dependency**: this reference RAM stayed a small,
self-contained inferred implementation. That decision applies to this
reference component; it does not prohibit a vendor memory IP in the new
Platform Designer system.

## Quartus inference result (not verified for FPGA)

The synthesis experiment (`experiments/dpram-synth/`) found that this
contract **does not infer M10K** on Quartus Prime Lite 25.1std / Cyclone V
`5CSEBA6U23I7`: the production shape maps to registers (16512 registers,
0 block memory bits), read-first same-port TDP shapes are rejected with
Info 276009 ("unsupported read-during-write behavior" — M10K's same-port
read-during-write is new-data, as the inferred `altsyncram` settings show),
and byte-enable inference did not occur in any tested shape (TDP/SDP,
32/64-bit, including the documented template shape). Write-first TDP
*does* infer `BIDIR_DUAL_PORT`, but that is a different read-during-write
contract. Full matrix and reproduction: `experiments/dpram-synth/README.md`.

This experiment shows that this exact inferred shape does not map to M10K
under the tested Quartus version and configuration. It does not rule out
Quartus On-Chip Memory IP. For a new platform implementation, compare the IP
settings with the selected Avalon-MM and shared-access contract, then verify
the generated synthesis and functional behavior. A synthesis result alone is
not functional verification.

## Reference shared Avalon-MM RAM

`rtl/ingrid/ingrid_shared_ram.sv` connects two Avalon-MM agents to a
single `ingrid_dpram`. The core agent has a 64-bit data bus and the HPS
agent has a 32-bit data bus. Both use local byte offsets in the same RAM.
A Platform Designer system can connect the Spade host to the core agent
and adapt the HPS-to-FPGA AXI host to the HPS agent. Assign the system base
addresses in Platform Designer. The local window is `WORDS * 8` bytes
(default 2 KiB).

The wrapper handles conflicts before forwarding commands to the RAM:

| Simultaneous commands | Acceptance |
|---|---|
| Different 64-bit RAM words | Both commands proceed |
| Two reads of the same word | Both reads proceed |
| HPS write and core read or write of the same word | HPS proceeds, core waits |
| Core write and HPS read of the same word | Core proceeds, HPS waits |

A host that sees `waitrequest=1` holds its command and payload. The wrapper
only enables a RAM port when its command is accepted. A stalled store can
commit later when accepted, and a stalled read sees the contents at its
own acceptance edge. Subword writes to the same 64-bit word are subject to
the same rules, even across different byte lanes or 32-bit halves.

Both agents share the RAM clock. Active-high `rst` resets both interfaces,
and active-high `core_rst` resets just the core interface. Hold Ingrid in
reset for the initial image load and release it after writes have reached
the RAM. The HPS interface remains accessible during core reset. An HPS and
a core that exchange data at runtime need their own buffer ownership or
handoff protocol. Platform Designer generation and board wiring remain
under `qsys-hps-revision-1`.

## Avalon-MM adapter

`rtl/ingrid/ingrid_dpram_avalon.sv` contains the reusable
`ingrid_dpram_avalon_adapter`. The same adapter is instantiated for both
widths in the shared wrapper, and the standalone 32-bit test top
`ingrid_dpram_avalon` exposes the other RAM port directly for testing.

- Single beat with `waitrequestAllowance=0`. At each rising edge a command
  transfers when `read` or `write` is high and `waitrequest` is low.
  Reset or an arbitration stall blocks command acceptance.
- A write commits at acceptance and has no separate response. A read
  returns `readdata` with `readdatavalid` at the next rising edge.
  Back-to-back accepted reads return in order, even while a later
  command stalls. Reset clears a pending response.
- Addresses align to the bus width in bytes. Both agents use
  `address[ADDR_W+2:3]` as the RAM word index. On the 32-bit agent,
  `address[2]` selects the low or high half and shifts the byte enables
  accordingly. The 64-bit agent uses all eight byte lanes directly.
  Byte enables affect writes. Reads return the full addressed bus word.
- The standalone adapter exposes `load_active` while a read response is
  pending. The simulation assertion rejects simultaneous `read` and
  `write` on the same host interface.

See the [Avalon transfer specification](https://docs.altera.com/r/docs/683091/22.3/avalon-interface-specifications/typical-read-and-write-transfers)
and [pipelined reads](https://docs.altera.com/r/docs/683091/22.3/avalon-interface-specifications/pipelined-read-transfer-with-variable-latency).

## Verification state

- `sim/test_ingrid_dpram.py` (7 tests): port writes/synchronous reads both
  ports, byte-enable preservation, no-write cases, own-port read-first,
  simultaneous same-word reads, independent different-word accesses
  (write/read both directions, concurrent writes), output hold, B-load →
  A-readback demonstration (and converse). Passing under Verilator 5.032
  and Questa 2025.2 (4-state-safe: checked words are fully initialized
  through the ports first; 2-state and 4-state simulators agree).
- `sim/test_ingrid_dpram_collision.py`: expected-failure run through the
  `test-xfail-verilator` / `test-xfail-questa` Ninja aliases — the edge
  stamps only when the run failed with `INGRID_DPRAM_COLLISION` in the sim
  log; not part of `test smoke` by design.
- Core-slot regression (`sim/test_ingrid_core_slot.py`, 5 tests) and both
  Bender source sets that depend on the RAM (`rv64_core`, `rv64_memory`)
  pass on both simulators after the port change.
- `sim/test/test_ingrid_dpram_avalon.py` covers the 32-bit adapter's byte
  mapping, read timing, and reset. `sim/test/test_ingrid_shared_ram.py`
  covers collision priority, concurrent access, read timing after stalls,
  and HPS loading during core reset.
- These tests cover the reference RTL interfaces. The DE10-Nano GHRD HPS
  smoke is recorded in [docs/14-ghrd-build.md](../platform-designer/ghrd-baseline.md); it does not
  verify a new core or either candidate RAM implementation in a new core
  platform.
