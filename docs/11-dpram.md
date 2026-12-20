# ingrid_dpram — true dual-port RAM contract and the future HPS wrapper

`ingrid_dpram` (`src/rtl/ingrid/ingrid_dpram.sv`) is the shared memory
building block: two symmetric read/write ports (A and B), one shared
rising-edge clock, byte write enables, registered synchronous reads, no
reset. In the initial system design **port A faces Ingrid and port B faces
the future HPS-to-FPGA bridge adapter**. The module is deliberately
portable inferred SystemVerilog — no vendor primitives, no technology
packages, not an Avalon agent.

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
  the future wrapper must suppress disallowed core-side writes while the
  core is held in reset and keep the memory quiescent during loads.

## Keep-both-users-working notes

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

Decision: **no dependency**; the RAM stays a small, self-contained inferred
implementation behind the existing replaceable interface. If a vendor or
third-party cell later satisfies the contract on Cyclone V, it can replace
`ingrid_dpram` behind the same ports.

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

Consequences: FPGA RAM implementation is **not verified** here, and no
M10K mapping is claimed. A production path to the fabric must make an
explicit RDW-mode/byte-enable decision (vendor wrapper, template changes,
or IP) and re-verify; it must not silently differ from the simulation
contract above. As always, a synthesis result is not functional
verification.

## Future HPS wrapper contract (planned, not implemented)

The second physical RAM port is a memory-side interface for a future
HPS-facing Avalon adapter. The RAM is not an Avalon agent; Platform
Designer can arbitrate multiple Avalon hosts against one Avalon agent, but
it does not resolve collisions between independently exposed RAM ports —
the system wrapper owns that policy, and a same-word write collision
between the core side and the HPS side must be prevented by that wrapper,
not defined away here.

The user has chosen an initial **load while the core is held in reset**
integration policy. The eventual wrapper must enforce, in hardware:

1. **Core reset suppresses memory writes**: new and in-flight core-side
   writes must be suppressed while the core is held in reset (the RAM
   itself cannot do this — it has no reset).
2. **HPS loads only while quiescent**: load requests through the HPS-side
   port may only be accepted while the core is held quiescent.
3. **Release waits for completion**: core release must wait until every
   accepted load transaction has completed.
4. **Observable acknowledgment**: the wrapper provides an observable
   hold/idle indication. A control bit by itself is not proof of
   quiescence.

The B-then-A byte-load demonstration in
`sim/test_ingrid_dpram.py::test_b_load_bytes_then_a_readback` (plus its
converse and a suppressed-write check) is the testbench-level stand-in for
that policy until the wrapper exists. This PR does not implement the
wrapper, an HPS memory path, or an Avalon peripheral; `qsys-hps-revision-1`
remains blocked pending confirmed platform facts. Any future asynchronous
HPS clock requires an explicit, tested clock-domain crossing outside this
RAM contract — both ports stay in one clock domain here.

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
- Not verified: Quartus M10K inference (blocked, see above), any DE10-Nano
  hardware boot, the Avalon/HPS path, and the legacy single-cycle core's
  synchronous-RAM latency gap.
