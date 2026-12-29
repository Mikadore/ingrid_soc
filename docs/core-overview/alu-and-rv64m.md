# ALU and RV64M Multiply/Divide Units

**Sources:** `src/alu.spade`, `src/multiplier.spade`, `src/divider.spade`, `src/main.spade`, `src/common.spade`

Integer arithmetic in `ingrid_spade_core` is divided into a combinational **RV64I ALU** fed by registered operands (`PreparedExec`) and two dedicated **RV64M** execution units (`ingrid_multiplier` and `ingrid_divider`) sharing a uniform request/response handshake protocol.

---

## 1. Registered ALU Boundary (`src/alu.spade`)

`ingrid_alu` is purely combinational (`(op: AluOp, a: uint<64>, b: uint<64>) -> AluResult`), instantiated with `prepared.alu_op`, `prepared.a`, and `prepared.b`. Capturing the register-file outputs and immediate muxes into `prepared` during `Execute` ensures the ALU path starts from flip-flops in `Compute` (and holds effective load/store addresses stable across `DataRequest` and `DataResponse`).

### `AluOp` Operations

| `AluOp` | Width | Operation | Shift Amount / Sign Extension |
|---|---|---|---|
| `ADD`, `SUB` | 64-bit | `trunc(a + b)`, `trunc(a - b)` | Wrapping 64-bit two's complement |
| `SLL`, `SRL` | 64-bit | `a << shamt`, `a >> shamt` | `shamt = b[5:0]` (6 bits) |
| `SRA` | 64-bit | Arithmetic right shift | Sign-extends `a` to 128 bits, shifts by `b[5:0]`, truncates to 64 bits |
| `SLT`, `SLTU` | 64-bit | Signed / unsigned `<` | Returns `1` or `0` (64-bit) |
| `XOR`, `OR`, `AND` | 64-bit | Bitwise logic | Full 64-bit |
| `ADDW`, `SUBW` | 32-bit (`OP-32`) | `sext_w(trunc(a[31:0] ± b[31:0]))` | 32-bit wrapping arithmetic, sign-extended to 64 bits |
| `SLLW`, `SRLW` | 32-bit (`OP-32`) | `sext_w(a[31:0] << / >> shamt_w)` | `shamt_w = b[4:0]` (5 bits), result sign-extended to 64 bits |
| `SRAW` | 32-bit (`OP-32`) | `sext_w(trunc(sext_w(a[31:0]) >> shamt_w))` | 32-bit sign-extended operand shifted by `b[4:0]`, sign-extended to 64 bits |

`ingrid_alu` also computes `a_eq_b`, `a_lt_b`, and `a_ltu_b` (verified by `ingrid_spade_alu_dut`). Inside `ingrid_spade_core`, branch decisions are evaluated directly on `rs1` and `rs2` in `Execute` (stored in `prepared.branch_taken`) because `prepared.a`/`b` carry `pc` and `b_imm` for branch target addition in `Compute`.

---

## 2. Shared RV64M Unit Protocol

Both `ingrid_multiplier` and `ingrid_divider` expose an identical one-outstanding request/response interface:

| Signal | Direction | Description |
|---|---|---|
| `request_valid` | Core → Unit | Asserted in `MduRequest` only when `seq_ok && !rst` and the matching unit is selected. |
| `request_ready` | Unit → Core | Unit can accept a request on this rising clock edge. |
| `request_op` | Core → Unit | `MulOp` or `DivOp` from `prepared`. |
| `request_a`, `request_b` | Core → Unit | Registered `rs1` and `rs2` from `prepared.a` / `prepared.b`. |
| `response_valid` | Unit → Core | Result is ready on `response_result` and held stable until consumed. |
| `response_ready` | Core → Unit | Asserted in `MduResponse` only to the selected unit. |
| `response_result` | Unit → Core | 64-bit RV64M result written back to `prepared.rd`. |

### Core Sequencing (`MduRequest` / `MduResponse`)

1. **`Execute`:** captures `rs1`, `rs2`, `rd`, and `mul_op`/`div_op` into `prepared`, then transitions directly to `MduRequest` (bypassing `Compute`).
2. **`MduRequest`:** checks `seq_ok = ((pc + 4) >> 32) == 0` **before** asserting `request_valid`. If `pc + 4` would leave the 32-bit physical space, the core traps immediately with cause 1 (`mtval = pc + 4`) without launching arithmetic. Otherwise, it holds `request_valid` until `request_ready` is observed, then enters `MduResponse`.
3. **`MduResponse`:** asserts `response_ready` to the active unit and waits for `response_valid`. On the handshake edge (`mdu_response_consumed`), the core writes `prepared.rd`, advances `pc <= pc + 4`, and returns to `FetchRequest`.

> [!NOTE]
> Maskable interrupts are never sampled inside `MduRequest` or `MduResponse`. Any interrupt arriving during a multi-cycle multiply or 64-step divide is sampled cleanly at the next `FetchRequest` boundary after the instruction commits.

---

## 3. Multiplier (`src/multiplier.spade`)

`ingrid_multiplier` implements `MUL`, `MULH`, `MULHU`, `MULHSU`, and `MULW` using a single 64×64 unsigned multiply whose full 128-bit product is registered on request acceptance.

### Datapath and Signed Correction

1. **Acceptance edge (`request_valid && request_ready`):** computes the unsigned 128-bit product `request_a * request_b` (`uint<128>`) and registers `product`, `op`, `a`, `b`, and `valid <= true`. On Cyclone V (`5CSEBA6U23I7`), Quartus infers 9 DSP blocks for this 64×64 multiplier.
2. **Response cycle (`response_valid = valid && !rst`):** combinationally selects the output from the registered `product`, `a`, `b`, and `op`:
   - `MUL`: `product[63:0]`
   - `MULHU`: `product_high = product[127:64]`
   - `MULH`: two's-complement correction `product_high - (a[63] ? b : 0) - (b[63] ? a : 0)` (mod `2^64`)
   - `MULHSU`: signed-by-unsigned correction `product_high - (a[63] ? b : 0)` (mod `2^64`)
   - `MULW`: `sext(product[31:0])` (low 32 bits sign-extended to 64 bits)
3. **Back-to-back readiness:** `request_ready = !rst && (!valid || response_ready)` allows a standalone consumer to stream back-to-back multiplies while stalling cleanly when `valid && !response_ready`. Inside the sequential core, the unit drains to idle (`valid <= false`) on every `MduResponse` commit.

---

## 4. Divider (`src/divider.spade`)

`ingrid_divider` implements `DIV`, `DIVU`, `REM`, `REMU`, `DIVW`, `DIVUW`, `REMW`, and `REMUW` with a 3-state, single-outstanding **64-step restoring long-division** engine.

```mermaid
stateDiagram-v2
    [*] --> Idle : rst = 1
    Idle --> Idle : !request_valid
    Idle --> Response : request_accepted & (eff_b == 0)
    Idle --> Calculate : request_accepted & (eff_b != 0)
    Calculate --> Calculate : count < 63 (1 bit per cycle)
    Calculate --> Response : count == 63 (latch step_result)
    Response --> Response : !response_ready (hold result)
    Response --> Idle : response_ready
```

### Algorithm and Word-Operation Normalization

1. **Operand normalization (`normalize_operand`):**
   - 64-bit ops (`DIV`, `DIVU`, `REM`, `REMU`) use full 64-bit `request_a` and `request_b`.
   - Signed 32-bit ops (`DIVW`, `REMW`) sign-extend bits `[31:0]` (`sext32`).
   - Unsigned 32-bit ops (`DIVUW`, `REMUW`) zero-extend bits `[31:0]` (`zext`), ignoring upper operand bits `[63:32]`.
2. **Divide-by-zero fast path:** checks `eff_b == 0` on the acceptance edge. For word ops, `rs2[31:0] == 0` triggers divide-by-zero regardless of `rs2[63:32]`. The unit latches `is_zero_divisor_result(request_op, request_a)` and transitions straight from `Idle` to `Response` (skipping `Calculate`).
3. **Magnitude conversion:** for signed ops (`DIV`, `REM`, `DIVW`, `REMW`), converts negative operands via two's-complement negation `trunc(0 - value)` and records `dividend_negative` and `quotient_negative = sign_a != sign_b`.
4. **Restoring loop (64 cycles, `count = 0..63`):** each cycle shifts `{remainder[63:0], dividend[63]}` into a 65-bit `shifted_remainder`, compares against `zext(divisor)`, subtracts if `>=`, shifts the quotient bit into `quotient`, and shifts `dividend << 1`.
5. **Sign restoration and `OP-32` extension:** on `count == 63`, negates the quotient (if `DIV`/`DIVW` and `quotient_negative`) or remainder (if `REM`/`REMW` and `dividend_negative`), applies `sext32` for word operations, latches `result`, and transitions to `Response`.

### Divide-by-Zero and Signed-Overflow Corner Cases

All RISC-V RV64M edge cases are handled without raising exceptions:

| Corner Case | Operation(s) | Exact Result (`response_result`) | How `src/divider.spade` Produces It |
|---|---|---|---|
| Divide by zero (`eff_b == 0`) | `DIV`, `DIVU`, `DIVW`, `DIVUW` | `0xFFFF_FFFF_FFFF_FFFF` (`-1`) | Fast path in `is_zero_divisor_result` (`Idle` → `Response`). |
| Remainder by zero (`eff_b == 0`) | `REM`, `REMU` | `request_a` (64-bit dividend) | Fast path in `is_zero_divisor_result`. |
| Word remainder by zero (`rs2[31:0] == 0`) | `REMW`, `REMUW` | `sext32(request_a)` | Fast path sign-extends `request_a[31:0]` to 64 bits. |
| Signed 64-bit overflow (`INT64_MIN / -1`) | `DIV` | `0x8000_0000_0000_0000` (`INT64_MIN`) | `magnitude(INT64_MIN) = 2^63`, `divisor = 1`, `quotient_negative = false` → unsigned quotient `2^63` naturally equals `INT64_MIN`. |
| Signed 64-bit overflow remainder | `REM` | `0` | Unsigned remainder is `0`; `trunc(0 - 0) = 0`. |
| Signed 32-bit overflow (`INT32_MIN / -1`) | `DIVW` | `0xFFFF_FFFF_8000_0000` (`sext32(INT32_MIN)`) | `magnitude(sext32(INT32_MIN)) = 2^31`, `divisor = 1`, `quotient_negative = false`, `sext32(0x8000_0000)` → `0xFFFF_FFFF_8000_0000`. |
| Signed 32-bit overflow remainder | `REMW` | `0` | Unsigned remainder is `0`; `sext32(0) = 0`. |

---

## 5. Handshake Timing and Cycle Latencies

```mermaid
sequenceDiagram
    participant Core as CoreState FSM
    participant Mul as ingrid_multiplier
    participant Div as ingrid_divider

    Note over Core,Mul: Multiply (3 execution cycles: Execute -> MduRequest -> MduResponse)
    Core->>Mul: [MduRequest] request_valid=1, op, a, b (request_ready=1)
    Note right of Mul: Latches 128-bit product, valid=1
    Mul-->>Core: [MduResponse] response_valid=1, response_result (response_ready=1)
    Note left of Core: Writes rd, pc <= pc+4, -> FetchRequest

    Note over Core,Div: Non-zero Divide (67 execution cycles: Execute -> MduRequest -> 65x MduResponse)
    Core->>Div: [MduRequest] request_valid=1, op, a, b (request_ready=1)
    Note right of Div: Idle -> Calculate (64 cycles: count 0..63)
    Note right of Div: count==63 -> latches result, enters Response
    Div-->>Core: [MduResponse cycle 65] response_valid=1, response_result (response_ready=1)
    Note left of Core: Writes rd, pc <= pc+4, -> FetchRequest

    Note over Core,Div: Divide by Zero (3 execution cycles: Execute -> MduRequest -> MduResponse)
    Core->>Div: [MduRequest] request_valid=1, eff_b==0 (request_ready=1)
    Note right of Div: Idle -> Response (skips Calculate)
    Div-->>Core: [MduResponse cycle 1] response_valid=1, response_result (response_ready=1)
```

| Operation | Unit Latency (Acceptance → `response_valid`) | Core Execution Cycles (`Execute` → Commit) | Core States |
|---|---:|---:|---|
| ALU (`ADD`, `SUB`, `ADDW`, shifts, logic) | 0 (combinational on `prepared`) | 2 | `Execute`, `Compute` |
| `MUL`, `MULH`, `MULHU`, `MULHSU`, `MULW` | 1 cycle | 3 | `Execute`, `MduRequest`, `MduResponse` |
| `DIV*` / `REM*` with `eff_b == 0` | 1 cycle | 3 | `Execute`, `MduRequest`, `MduResponse` |
| `DIV*` / `REM*` with `eff_b != 0` | 65 cycles (64 `Calculate` + `Response`) | 67 | `Execute`, `MduRequest`, 65× `MduResponse` |

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Decoder and Register File](./decode-and-regfile.md)
- [RV64M Multiply and Divide Extension](../subsystems/spade-core/rv64m-extension.md)
