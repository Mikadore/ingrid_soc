# RV64 M-extension integration shell

The Spade decoder recognizes the RV64I `M` register-register encodings and
selects one of two execution units. The multiplier implements `MUL`, `MULH`,
`MULHU`, and `MULHSU` with one explicit 64-by-64 unsigned multiply whose
complete 128-bit product is registered. Signed high-half forms use two's
complement corrections to that product. The divider accepts `DIV`, `DIVU`,
`REM`, and `REMU`, but its arithmetic remains an intentional zero-result stub
marked `UNIMPLEMENTED` in `src/divider.spade`.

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
cycle, and can accept a replacement request in the same cycle its current
response is consumed. Its `request_ready` is low while a response is stalled.
The divider can use variable latency while keeping the same interface.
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

## Cocotb benches

The unit interface benches cover request capture, one outstanding request,
response backpressure, and reset. The separate arithmetic benches compare
operations against Python reference arithmetic with directed and seeded
random operands. The multiplier arithmetic bench passes with this
implementation. The divider arithmetic bench remains expected to fail until
its `UNIMPLEMENTED` arithmetic body is filled in.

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
