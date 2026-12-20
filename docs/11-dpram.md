# ingrid_dpram — true dual-port RAM contract and the future HPS wrapper

`ingrid_dpram` (`rtl/ingrid/ingrid_dpram.sv`) is the shared memory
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

## Avalon-MM adapter (standalone, verified in simulation)

`rtl/ingrid/ingrid_dpram_avalon.sv` implements the HPS-facing Avalon-MM
slave adapter for one RAM port-B flat interface.  It contains two
synthesizable modules:

- `ingrid_dpram_avalon_adapter` — the standalone protocol converter: a
  32-bit Avalon-MM slave on one side, exactly the `ingrid_dpram` port-B
  flat interface (`b_en/b_addr/b_wen/b_wdata/b_byte_en/b_rdata`) on the
  other.  The RAM is **not** inside this module; the system wrapper owns
  the RAM and the port policy.
- `ingrid_dpram_avalon` — a thin wiring top that instantiates one
  `ingrid_dpram` plus one adapter and passes RAM port A straight through
  for the core side.  It is the cocotb DUT (the runner requires a top
  module named like the Bender/fileset name) and the natural RAM-side
  building block for the future wrapper.  It enforces no port policy.

### Verified bridge facts (Platform Designer output, read-only)

Read from the owner's generated system:
`/home/mikadore/Documents/ingrid/ghrd-ignore-partitions-test-2026-12-19-ingrid-working-copy/soc_system.sopcinfo`
(module `mm_bridge_0`; the same values appear in `soc_system.qsys`), on
2026-12-20:

| Parameter (module `mm_bridge_0`) | Value | Consequence for the adapter |
|---|---|---|
| `DATA_WIDTH` / `SYMBOL_WIDTH` | 32 / 8 | 32-bit `readdata`/`writedata`, `byteenable[3:0]` |
| `ADDRESS_UNITS` (`s0` and `m0`) | `SYMBOLS`, `bitsPerSymbol=8` | addresses count bytes; consecutive 32-bit words are 4 bytes apart |
| `MAX_BURST_SIZE` / `BURSTCOUNT_WIDTH` | 1 / 1 | single-beat transfers only, no burstcount signal |
| `SYSINFO_ADDR_WIDTH` = `HDL_ADDR_WIDTH`, `s0.addressSpan` | 18 / 18 / 262144 | the bridge window is 256 KiB, byte-addressed; this adapter only sees its own window (`clog2(WORDS)+3` bits, 11 = 2 KiB for the default) |
| `MAX_PENDING_RESPONSES` (`s0`) | 4 | pipelined reads with `readdatavalid`; fixed 1-cycle latency needs no response storage |
| `USE_RESPONSE` | 0 | no response signals |
| `PIPELINE_COMMAND` / `PIPELINE_RESPONSE` | 1 / 1 | bridge pipelines commands and responses |
| reset connection | `clk_0.clk_reset → mm_bridge_0.reset`, `synchronousEdges=DEASSERT` | single clock domain; the adapter takes synchronous active-high `rst` (core-slot style), polarity adaptation is the wrapper's job |

Protocol semantics were checked against the *Avalon Interface
Specifications* (Altera/Intel, chapter 3 "Avalon Memory-Mapped
Interfaces"; verified against the May 2011 revision of
`mnl_avalon_spec.pdf`): a slave "should assert waitrequest when in
reset"; with `readdatavalid`, "there must be at least one cycle of
latency between acceptance of the read and assertion of readdatavalid"
and one beat per accepted read; "new pipelined read transfers can be
started before readdata for the previous transfers is returned"; and
slaves "are free to ignore byteenables during reads".

### Adapter contract (as implemented)

- **Address mapping** (Avalon side is a byte address inside the slave's
  window): `address[ADDR_W+2:3]` = RAM word index, `address[2]` selects
  the 32-bit half (0 = RAM byte lanes `[3:0]`, 1 = `[7:4]`),
  `address[1:0]` are ignored — the master contract requires 4-byte
  alignment.  `byteenable[n]` maps to RAM byte lane `n + 4*address[2]`;
  writes commit only the enabled lanes.  Reads return the selected
  32-bit half as `readdata` (byteenable ignored on reads, per spec).
- **Timing**: writes complete at the acceptance edge (the port-B signals
  are forwarded combinationally; no `readdatavalid` for writes).  Reads
  are sampled into the RAM at the acceptance edge E and
  `readdatavalid`/`readdata` are presented at edge E+1 — fixed 1-cycle
  latency, back-to-back accepts produce consecutive in-order beats.  The
  half-select bit is registered at acceptance (the master may change the
  address on the next cycle).
- **Reset**: synchronous, active-high, core-slot style.  Port-B enables
  are gated with `!rst` (no write commits, no read sampled during
  reset); `waitrequest` is asserted exactly while `rst` is high and
  never otherwise (every single-beat transfer is accepted out of reset).
  A reset while a read response is pending discards that response — the
  wrapper policy must not reset between an accepted load and its
  delivery.
- **Quiescence**: `load_active` is high from a read's acceptance edge
  until its `readdatavalid` beat is delivered.  The adapter alone does
  **not** enforce the docs/11 load-while-quiescent policy and does **not**
  prevent the cross-port same-word write collision — both remain the
  system wrapper's job.  `read && write` asserted together is an
  unsupported input condition flagged by a simulation-only boundary
  check (`INGRID_DPRAM_AVALON_RW`, same checked-contract idiom as the
  RAM collision check).
- **Deviations from the planned contract**: none in behavior.  One
  structural note: the deliverable is the converter module; the
  dpram+adapter wiring top lives in the same file because the cocotb
  runner needs a top module named like the fileset.

### Verification (simulation only)

`sim/test/test_ingrid_dpram_avalon.py` (10 tests, cocotb; driver idiom
as `test_ingrid_dpram.py`: inputs settled 1 ns before the rising edge,
sampled after, checked locations initialized through the interface
first — 2-state and 4-state safe):

1. word/byte address mapping across the whole window, first and last
   word included, both halves,
2. byte-enable mapping: single-byte writes at all 8 byte positions of a
   word through both halves, lane preservation, disjoint two-lane write,
3. `address[2]` half selection on reads (same RAM word, both halves),
4. read latency exactly 1 (readdatavalid on the expected cycle only;
   readdata checked only on readdatavalid cycles),
5. back-to-back pipelined reads (8 in consecutive cycles) in order,
6. writes complete at acceptance, visible to the next-cycle read, no
   readdatavalid for writes,
7. waitrequest low in every non-reset cycle (asserted by the driver on
   every sampled cycle),
8. reset: waitrequest high in reset, no write commits, no read sampled,
   quiescent after reset, `load_active` across a read,
9. held-request (master backpressure) patterns: held reads produce one
   beat per presented cycle, held writes commit per presented cycle, no
   state corruption,
10. port A passthrough read-back of Avalon-loaded words (the HPS-load /
    core-read integration shape).

Results (cocotb summaries, 2026-12-20): **Verilator 5.032: 10/10 PASS;
Questa-Altera Starter 2025.2 (`SALT_LICENSE_SERVER` set): 10/10 PASS.**
Regressions: `test_ingrid_dpram` 7/7 on both simulators;
`test_ingrid_core_slot` 5/5 under Verilator; the full
`test-smoke-verilator` alias rebuilds all nine Verilator DUT stamps.
**Not verified**: Quartus synthesis/M10K inference of the adapter path,
any DE10-Nano hardware, the bridge itself, and any integrated wrapper —
this is a standalone simulation result only.  (Two pre-existing issues
unrelated to this adapter were observed while running the suite and are
reported to the coordinator: `pybuild/sim/runner.py` returns 0 even when
cocotb tests fail outside pytest — so Ninja test stamps do not detect
failures — and `sim/test/test_smoke_axil.py` crashes at import
(`load_project()` missing its required `root` argument) at the base
commit.)

### Core-slot RAM ownership (finding) and integration proposal

`ingrid_core_slot` instantiates `ingrid_dpram` **internally**
(`u_dpram`), ties port B off (`b_en=1'b0`, write inputs low), and its
v0 contract (`docs/core-slot-v0.md`) exposes **no external RAM
interface**.  The core slot therefore owns its RAM; an adapter cannot
attach to it today, and the slot was not modified in this change.

Smallest interface-change options for the owner:

- **(a) Parameter-gated port-B passthrough on `ingrid_core_slot`** (recommended):
  add a parameter (default off) that, when enabled, forwards the
  internal RAM's port B to new slot ports instead of tying it off.  The
  existing contract stays bit-identical at the default, the standalone
  converter attaches to the exposed port B, and the wrapper keeps full
  responsibility for quiescence and collision prevention.  Smallest
  diff, no new RAM instance, no duplication of the slot's
  accepted-request gating.
- **(b) New system wrapper with its own RAM**: instantiate
  `ingrid_dpram` + `ingrid_dpram_avalon_adapter` in the wrapper and
  connect the core side to a slot-like memory handshake.  This keeps the
  slot untouched but requires either a new core-side contract variant or
  duplicating the slot's request-acceptance and reset gating outside it,
  and it puts the same-word collision rule one wrapper layer further
  from the core.

Either way the docs/11 load-while-in-reset policy (suppress core-side
writes in reset, load only while quiescent, release waits for accepted
loads, observable acknowledgment) stays in the wrapper; the adapter
contributes `load_active` as the load-side quiescence observation only.
No wrapper is implemented in this change.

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
