# RV64 M-extension integration shell

The Spade decoder recognizes the RV64I `M` register-register encodings and
selects one of two execution units. The multiplier implements `MUL`, `MULH`,
`MULHU`, and `MULHSU` with one explicit 64-by-64 unsigned multiply whose
complete 128-bit product is registered. Signed high-half forms use two's
complement corrections to that product. The divider implements `DIV`, `DIVU`,
`REM`, and `REMU` with a 64-step restoring algorithm.

## Unit protocol

Each unit has a 64-bit request operand pair and these control/data fields:

| Field | Direction | Meaning |
| --- | --- | --- |
| `request_valid` | core to unit | Request payload is valid |
| `request_ready` | unit to core | Unit can accept a request |
| `request_op` | core to unit | `MulOp` or `DivOp` selector |
| `request_a`, `request_b` | core to unit | RV64 source operands |
| `response_valid` | unit to core | Result is available |
| `response_ready` | core to unit | Core consumes the result |
| `response_result` | unit to core | RV64 result |

A request transfers on `request_valid && request_ready`. Each unit has one
request slot and holds `response_valid` and `response_result` until
`response_valid && response_ready`. The multiplier captures the operation and
full 128-bit product on acceptance, raises `response_valid` in the following
cycle, retains the source operands for signed high-half correction, and can
accept a replacement request in the same cycle its current response is
consumed. Its `request_ready` is low while a response is stalled. The divider
returns a divide-by-zero result in the cycle after acceptance; other requests
run 64 restoring steps before the response. It holds the response under
backpressure and accepts no second request until that response is consumed.
Synchronous reset discards an outstanding request or response and returns a
unit to idle.

`MulOp::None` and `DivOp::None` are decoder defaults, not legal requests. A
unit must only receive its corresponding operation variants. Arithmetic
results follow the RV64M instruction definitions, including the RISC-V
divide-by-zero and signed overflow results.

## Core sequencing

The existing core is a single-instruction, in-order state machine. `Execute`
reads rs1/rs2 and captures them, rd, and the decoded operation in
`PreparedExec`. An M instruction then enters `MduRequest`, where the selected
unit sees request valid until it accepts the saved payload. `MduResponse`
waits with response ready asserted only to that selected unit. The core writes
rd and advances PC together on the response handshake. A fault on the
sequential `PC+4` boundary is detected before request valid is asserted, so
the operation is not launched when it cannot commit. There is at most one
outstanding M instruction because the core has one instruction in flight.
External reset clears both core state and unit state.

No M-operation interrupt sampling is added: as in the current core, maskable
interrupts are sampled at the next `FetchRequest` boundary after the M
instruction has committed.

## Multiplier timing snapshot

I synthesized the M-unit shell before and after the registered multiplier
change in separate fresh worktrees. Both used the same DE10-Nano GHRD,
Quartus Prime Lite 25.1std.0 Build 1129, Cyclone V `5CSEBA6U23I7`, 40 MHz
core-clock constraint, byte-identical SDC, and fitter seed 1. The baseline is
`e1a3529` with the zero-result multiplier shell; the candidate is `296f152`
with the registered 64-by-64 multiplier.

| Core-clock metric | Stub baseline | Registered multiplier | Change |
| --- | ---: | ---: | ---: |
| Reported Fmax | 52.17 MHz | 52.69 MHz | +0.52 MHz (+1.0%) |
| Worst core setup slack | 5.831 ns | 6.021 ns | +0.190 ns |
| Critical path data delay | 18.581 ns | 18.368 ns | -0.213 ns |
| Full GHRD ALMs | 7,081 | 7,312 | +231 |
| Full GHRD registers | 9,365 | 9,653 | +288 |
| Full GHRD DSP blocks | 0 | 9 | +9 |

The top core-clock path remains in instruction decode and `prepared` capture:
`instruction[31] -> prepared[0]` in the baseline and
`instruction[28] -> prepared[0]` with the multiplier. It does not enter the
multiplier product register. The measured Fmax rise is about the same size as
the placement variation seen in earlier one-seed project measurements, so
this result shows no measurable core-clock regression at 40 MHz and does not
establish a multiplier-driven Fmax gain. The extra 9 DSP blocks are the
inferred multiply implementation on this device. Both full compiles completed
with zero errors; their warning totals differ because the multiplier changes
the generated netlist. This was synthesis and timing analysis only; no board
was programmed.

The post-fit reports and hash provenance are preserved under
`build/mul-fmax/{baseline,registered-multiplier}/`.

## Divider timing comparison

I compared the multiplier-only revision `296f152` with the iterative-divider
revision `208b30b` using fresh full-GHRD builds. Both used Quartus Prime Lite
25.1std.0 Build 1129, Cyclone V `5CSEBA6U23I7`, the byte-identical SDC from
the multiplier comparison, and fitter seed 1.

| Core-clock metric | Multiplier only | With iterative divider | Change |
| --- | ---: | ---: | ---: |
| Reported Fmax | 52.69 MHz | 53.82 MHz | +1.13 MHz (+2.1%) |
| Worst core setup slack | 6.021 ns | 6.420 ns | +0.399 ns |
| Critical path data delay | 18.368 ns | 18.024 ns | -0.344 ns |
| Full GHRD ALMs | 7,312 | 7,689 | +377 |
| Full GHRD registers | 9,653 | 9,987 | +334 |
| Full GHRD DSP blocks | 9 | 9 | unchanged |

The top core-clock path remains instruction decode into `prepared` capture
(`instruction[28] -> prepared[0]` before the divider and
`instruction[12] -> prepared[0]` with it). The 64-step divider path is not a
top-ten core-clock path, and the added divider logic uses no extra DSP blocks.
The measured Fmax rise comes with the expected netlist placement changes and
is only one seed, so it does not establish that the divider improves Fmax.
Both full compiles completed with zero errors. Reports and hash provenance are
preserved under `build/div-fmax/{multiplier-only,iterative-divider}/`.

The project flow used for each revision was:

```sh
uv run ingrid graph soc
ninja -f build/build.ninja platform-generate ghrd-bitstream
(cd build/ghrd && quartus_sta -t ../../experiments/core_paths.tcl \
  DE10_NANO_SoC_GHRD)
```

## Cocotb benches

The unit interface benches cover request capture, one outstanding request,
response backpressure, and reset. The separate arithmetic benches compare
operations against Python reference arithmetic with directed and seeded
random operands. Both arithmetic benches pass with these implementations.

Run the unit-level interface benches individually:

```sh
uv run python -m pybuild.sim.runner --dut ingrid_spade_multiplier_dut --test-module test_spade_multiplier --sim verilator
uv run python -m pybuild.sim.runner --dut ingrid_spade_divider_dut --test-module test_spade_divider --sim verilator
```

Run the arithmetic benches:

```sh
uv run python -m pybuild.sim.runner --dut ingrid_spade_multiplier_dut --test-module test_spade_multiplier_arithmetic --sim verilator
uv run python -m pybuild.sim.runner --dut ingrid_spade_divider_dut --test-module test_spade_divider_arithmetic --sim verilator
```

The same commands accept `--sim questa` when the licensed Questa environment
is available.
