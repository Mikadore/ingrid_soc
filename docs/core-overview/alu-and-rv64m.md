# ALU (`RV64I` + `Zicond`), Bit-Manipulation (`Zba`/`Zbb`/`Zbs`), and RV64M Multiply/Divide Units

**Sources:** `src/alu.spade`, `src/bitmanip.spade`, `src/multiplier.spade`, `src/divider.spade`, `src/main.spade`, `src/common.spade`

Integer execution in `ingrid_spade_core` fans out from the registered
`PreparedExec` operands (`prepared.a`, `prepared.b`, and decoded op selectors)
into two 0-cycle combinational units evaluated in `Compute` — the **RV64I + `Zicond` ALU**
(`ingrid_alu_core`, with `ingrid_alu` preserved for standalone `ingrid_spade_alu_dut`) and the 40-op **RV64 `Zba`/`Zbb`/`Zbs` bit-manipulation unit**
(`ingrid_bitmanip_core`, with `ingrid_bitmanip` preserved for standalone `ingrid_spade_bitmanip_dut`) — plus a dedicated fast address adder (`addr_sum = prepared.a + prepared.b` in `src/main.spade`) and two **RV64M** sequential units
(`ingrid_multiplier` and `ingrid_divider`) sharing a uniform request/response
handshake in `MduRequest` / `MduResponse`.

```mermaid
flowchart LR
    PREP["prepared: PreparedExec FFs\na[63:0], b[63:0], rd[4:0]\nalu_op, bitmanip_op, mul_op, div_op"]

    subgraph COMB["0-Cycle Combinational Units (Compute)"]
        ALU["ingrid_alu_core (src/alu.spade)\nShared 65b add/sub/cmp + 2x radix-4 shifters\nPre-registered shift ctrl from Execute"]
        BM["ingrid_bitmanip_core (src/bitmanip.spade)\n4-lvl nibble CLZ/CTZ + 1x radix-4 cyclic rotator\nPre-registered rot_sh + single 65b MIN/MAX"]
    end

    subgraph MDU["Sequential RV64M Units (MduRequest -> MduResponse)"]
        MUL["ingrid_multiplier (src/multiplier.spade)\n2-stage pipelined 4x 32x32 DSPs (12 DSPs)\nStage 1 partial products -> Stage 2 128b sum"]
        DIV["ingrid_divider (src/divider.spade)\nnormalize_operand + div-by-0 fast path\n64-step restoring loop (65b rem)"]
    end

    OUT["ingrid_spade_core Commit\nregfile writeback (rd)\nfast addr_sum -> data_addr_r / target"]

    PREP --> ALU
    PREP --> BM
    PREP -->|"request_valid (seq_ok)"| MUL
    PREP -->|"request_valid (seq_ok)"| DIV
    ALU -->|"alu.result"| OUT
    BM -->|"bitmanip_result"| OUT
    MUL -->|"response_result (2 cyc)"| OUT
    DIV -->|"response_result (1 or 65 cyc)"| OUT
```

---

## 1. Registered ALU & Bit-Manipulation Boundaries (`src/alu.spade`, `src/bitmanip.spade`)

`ingrid_alu_core` (standalone wrapper `ingrid_alu`) and `ingrid_bitmanip_core`
(standalone wrapper `ingrid_bitmanip`) are purely combinational units
instantiated in parallel on registered `prepared.a`, `prepared.b`, and
pre-registered shift/rotate controls captured in `Execute` (`alu_shamt`,
`alu_rshift_is_w`, `alu_rshift_sign`, `bitmanip_rot_sh`). For `80+ MHz` Cyclone
V closure and compact area, `ingrid_alu_core` shares a single 65-bit
add/sub/compare carry chain and two radix-4 shifters with folded 32-bit word
extension (`303.5 ALMs`), while `ingrid_bitmanip_core` uses 4-level parallel
nibble trees for `CLZ`/`CTZ`, a single 3-stage radix-4 cyclic 64-bit right
rotator (serving `ROL`/`ROR`/`RORI`/`ROLW`/`RORW`/`RORIW`/`BEXT`/`BEXTI`) plus
a slim `SLLIUW` shifter, one 65-bit `MIN/MAX` comparator, and a balanced 2-level
output mux (`671.0 ALMs`). Load/store/atomic effective addresses and branch/jump
targets bypass `ingrid_alu_core` entirely through a dedicated fast adder
`addr_sum = trunc(prepared.a + prepared.b)` in `src/main.spade`.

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
| `CZERO_EQZ` (`Zicond`) | 64-bit (`OP`) | `(b == 0) ? 0 : a` | Full 64-bit zero check on `rs2`; conditional zero of `rs1` |
| `CZERO_NEZ` (`Zicond`) | 64-bit (`OP`) | `(b != 0) ? 0 : a` | Full 64-bit non-zero check on `rs2`; conditional zero of `rs1` |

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

## 3. 2-Stage Pipelined Multiplier (`src/multiplier.spade`)

`ingrid_multiplier` implements `MUL`, `MULH`, `MULHU`, `MULHSU`, and `MULW` as a
**2-stage pipelined** (`Idle → Sum → Respond`, 2-cycle unit latency) 64×64→128
multiplier closing `>91 MHz` across all Cyclone V Slow corners (up from the
`65.08 MHz` 1-cycle DSP ceiling):

### Datapath and Signed Correction

1. **Stage 1 (`Idle → Sum`, acceptance edge `request_valid && request_ready`):**
   Splits `request_a` and `request_b` into 32-bit halves and computes four
   independent 32×32 → 64-bit unsigned DSP partial products (`p_ll`, `p_lh`,
   `p_hl`, `p_hh`, inferring **12 DSP blocks** on Cyclone V `5CSEBA6U23I7`) in
   parallel with the folded signed-high correction `corr = (sign_a ? b : 0) +
   (sign_b ? a : 0)`, registering `(p_ll, p_lh, p_hl, p_hh, corr, op)` into
   Stage 1 flip-flops.
2. **Stage 2 (`Sum → Respond`):** Combines the four partial products into the
   128-bit product while folding `p_hh - corr` in parallel, selects the
   operation output (`MUL`: `[63:0]`, `MULH`/`MULHU`/`MULHSU`: corrected
   `[127:64]`, `MULW`: `sext(low[31:0])`), and registers the final 64-bit
   `result_r` so `MduResponse → regfile_sync_scalar` launches directly from
   pure flip-flops (`response_valid = (state == Respond) && !rst`).
3. **Handshake readiness:** `request_ready = !rst && (state == Idle || (state == Respond && response_ready))`
   holds `result_r` stable across arbitrary `response_ready == 0` stalls and
   accepts a new multiply as soon as the current result is consumed.

```mermaid
stateDiagram-v2
    [*] --> Idle : rst = 1
    Idle --> Idle : !request_valid
    Idle --> Sum : request_valid & request_ready (register 4x 32x32 partial products + corr)
    Sum --> Respond : combine 128b sum & select final 64b result_r
    Respond --> Respond : !response_ready (hold result_r stable)
    Respond --> Sum : response_ready & request_valid (back-to-back launch)
    Respond --> Idle : response_ready & !request_valid
```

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

    Note over Core,Mul: Multiply (4 execution cycles: Execute -> MduRequest -> 2x MduResponse)
    Core->>Mul: [MduRequest] request_valid=1, op, a, b (request_ready=1)
    Note right of Mul: Stage 1 (Sum): latches 4x 32x32 DSP partial products + corr
    Note right of Mul: Stage 2 (Respond): combines 128b sum into registered 64b result_r
    Mul-->>Core: [MduResponse cycle 2] response_valid=1, result_r (response_ready=1)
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
| `MUL`, `MULH`, `MULHU`, `MULHSU`, `MULW` | 2 cycles (`Sum` + `Respond`) | 4 | `Execute`, `MduRequest`, 2× `MduResponse` |
| `DIV*` / `REM*` with `eff_b == 0` | 1 cycle | 3 | `Execute`, `MduRequest`, `MduResponse` |
| `DIV*` / `REM*` with `eff_b != 0` | 65 cycles (64 `Calculate` + `Response`) | 67 | `Execute`, `MduRequest`, 65× `MduResponse` |

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Decoder and Register File](./decode-and-regfile.md)
- [RV64M Multiply and Divide Extension](../subsystems/spade-core/rv64m-extension.md)
