# RV64 M-extension integration shell

The Spade decoder recognizes the RV64I `M` register-register encodings and
selects one of two execution units. The multiplier accepts `MUL`, `MULH`,
`MULHU`, and `MULHSU`; the divider accepts `DIV`, `DIVU`, `REM`, and `REMU`.
The multiply and divide arithmetic functions are intentional compileable
stubs returning zero. They are marked `UNIMPLEMENTED` in
`src/multiplier.spade` and `src/divider.spade`; this is not a functional M
implementation.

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

A request transfers on `request_valid && request_ready`. Each unit captures
the operation and both operands on that edge. It has one request slot, keeps
`request_ready` low while processing or holding a response, and holds
`response_valid` and `response_result` until `response_valid &&
response_ready`. Response latency is not fixed by this contract, so an
iterative divider can use the same interface. Synchronous reset discards an
outstanding request or response and returns the unit to idle.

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
all operations against Python reference arithmetic with directed and seeded
random operands. The arithmetic benches are expected to fail until the two
Spade arithmetic placeholders are implemented.

Run the unit-level interface benches individually:

```sh
uv run python -m pybuild.sim.runner --dut ingrid_spade_multiplier_dut --test-module test_spade_multiplier --sim verilator
uv run python -m pybuild.sim.runner --dut ingrid_spade_divider_dut --test-module test_spade_divider --sim verilator
```

Run the arithmetic benches after filling in the arithmetic functions:

```sh
uv run python -m pybuild.sim.runner --dut ingrid_spade_multiplier_dut --test-module test_spade_multiplier_arithmetic --sim verilator
uv run python -m pybuild.sim.runner --dut ingrid_spade_divider_dut --test-module test_spade_divider_arithmetic --sim verilator
```

The same commands accept `--sim questa` when the licensed Questa environment
is available.
