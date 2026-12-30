# Control Unit and Top-Level FSM

**Sources:** `src/main.spade`, `src/common.spade`

The top-level entity `ingrid_spade_core` orchestrates instruction fetch, decode, register-file access, ALU/MDU execution, memory transactions, M/U privilege and CSR updates, PMP checks before bus issue, trap/interrupt redirection, and `WFI` sleep as a single-instruction, non-pipelined, in-order state machine. PMP state and matching are implemented in `src/pmp.spade` and consumed through `ingrid_machine_csr` outputs (`src/csr.spade`).

---

## 1. Entity Port Table (`ingrid_spade_core`)

`ingrid_spade_core` is annotated `#[no_mangle(all)]` so Swim emits flat SystemVerilog port names directly into `build/spade.sv`.

| Port | Direction | Spade Type | Width | Domain / Timing | Description |
|---|---|---|---:|---|---|
| `clk` | Input | `clock` | 1 | 40 MHz core clock | Rising-edge synchronous clock (`core_pll.outclk0` in GHRD). |
| `rst` | Input | `bool` | 1 | Synchronous, active-high | Clears FSM, `pc`, `instruction`, `prepared`, regfile, CSRs, MDU, and memory adapter. |
| `avm_waitrequest` | Input | `bool` | 1 | Core clock | Avalon-MM stall signal (`waitrequestAllowance = 0`). |
| `avm_readdata` | Input | `uint<64>` | 64 | Core clock | 64-bit little-endian Avalon-MM read data bus. |
| `avm_readdatavalid` | Input | `bool` | 1 | Core clock | Qualifies `avm_readdata`; accepted on command-acceptance edge (latency 0) or later. |
| `irq_software` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine software interrupt (`mip.MSIP`, bit 3, cause 3). |
| `irq_timer` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine timer interrupt (`mip.MTIP`, bit 7, cause 7). |
| `irq_external` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine external interrupt (`mip.MEIP`, bit 11, cause 11). |
| `dbg_addr` | Input | `uint<5>` | 5 | Combinational | Architectural register index (`0`–`31`) for live debug observation. |
| `avm_address` | Output | `inv uint<32>` | 32 | Core clock | 8-byte-aligned Avalon-MM byte address (`addr & 0xFFFF_FFF8`). |
| `avm_read` | Output | `inv bool` | 1 | Core clock | Avalon-MM read request; suppressed during `rst` and for misaligned, out-of-range, or PMP-denied fetch/load accesses (a denied access never asserts `avm_read`). |
| `avm_write` | Output | `inv bool` | 1 | Core clock | Avalon-MM write request; mutually exclusive with `avm_read`; suppressed during `rst` and for misaligned, out-of-range, or PMP-denied stores. |
| `avm_writedata` | Output | `inv uint<64>` | 64 | Core clock | Store data shifted left to the byte lanes selected by `addr[2:0]`. |
| `avm_byteenable` | Output | `inv uint<8>` | 8 | Core clock | Active byte lanes (`mask << addr[2:0]`). |
| `halt` | Output | `inv bool` | 1 | Constant `false` | Inactive legacy compatibility port; always `false`. |
| `halt_reason` | Output | `inv HaltReason` | 3 | Constant `None` (`0`) | Inactive legacy compatibility port; always `HaltReason::None`. |
| `halt_pc` | Output | `inv uint<64>` | 64 | Constant `0` | Inactive legacy compatibility port; always `0`. |
| `dbg_value` | Output | `inv uint<64>` | 64 | Combinational | Asynchronous read value of `regs[dbg_addr]` (`x0` always reads `0`). |

> [!NOTE]
> Under the M/U-mode trap architecture, `ECALL`, `EBREAK`, U-mode privileged/illegal instructions, PMP-denied accesses, and all fault conditions enter the M-mode trap handler rather than halting the core. The `halt`, `halt_reason`, and `halt_pc` ports are preserved solely so existing GHRD and archived simulation wrappers continue to elaborate; `dbg_addr`/`dbg_value` remain fully active in every state.

---

## 2. Core Registers and Shared Enums

### Architectural and Microarchitectural Registers in `src/main.spade`

| Register | Type | Reset Value | Purpose |
|---|---|---|---|
| `state` | `CoreState` | `CoreState::FetchRequest` | Current top-level FSM state (9 variants). |
| `pc` | `uint<64>` | `0u64` | Architectural 64-bit program counter; held constant during multi-cycle execution until commit or trap. |
| `instruction` | `uint<32>` | `0u32` | Registered 32-bit fetched instruction word; decoded combinationally throughout execution and data phases. |
| `prepared` | `PreparedExec` | Zeroed / `AluOp::ADD` / `None` / `false` | Execution context captured at the end of `Execute` and held stable through `Compute`, `Data*`, and `Mdu*`. |

`ingrid_machine_csr` (`src/csr.spade`) holds the architectural current-privilege register `priv_r` (`M=3`, `U=0`, reset `M`), `mstatus.MPP` WARL, the eight machine CSRs, and `pmpcfg0`/`pmpaddr0..7`. `src/pmp.spade` implements PMP WARL/lock helpers and the combinational matcher used before bus requests.

### `PreparedExec` Struct

Splitting `Execute` (decode + operand read) from `Compute` (ALU evaluation + target/range validation) shortens the 40 MHz critical path by isolating the combinational ALU and address-range logic behind registers. `prepared` captures:

- **Operands and write data:** `a: uint<64>` (`pc` or `rs1`), `b: uint<64>` (`immediate` or `rs2`), `write_data: uint<64>` (`rs2` for stores), `rd: uint<5>`.
- **Operation selectors:** `alu_op: AluOp`, `mul_op: MulOp`, `div_op: DivOp`.
- **Classification flags:** `is_alu`, `is_multiply`, `is_divide`, `is_load`, `is_store`, `is_branch`, `is_jump_or_jalr`, `is_jalr`, `is_fence`, and `branch_taken` (pre-evaluated in `Execute` from `rs1` and `rs2`).

Because `prepared` and `instruction` stay frozen until the next instruction enters `Execute`, `alu.result`, `prepared.write_data`, and `decoded.memory_op` remain stable across arbitrary `avm_waitrequest` stalls and multi-cycle data responses.

### Contractual Enum Indices (`src/main.spade`, `src/common.spade`)

Verification harnesses and probe tooling read the declaration-order indices of `CoreState`, `SystemOp`, and `HaltReason`:

| Index | `CoreState` (`src/main.spade`) | `SystemOp` (`src/common.spade`) | `HaltReason` (`src/common.spade`) |
|---:|---|---|---|
| 0 | `FetchRequest` | `None` | `None` |
| 1 | `FetchResponse` | `Ecall` | `IllegalInstruction` |
| 2 | `Execute` | `Ebreak` | `Ecall` |
| 3 | `Compute` | `Mret` | `Ebreak` |
| 4 | `DataRequest` | `CsrReadWrite` | `TargetFault` |
| 5 | `DataResponse` | `CsrReadSet` | `NextPcFault` |
| 6 | `Wait` | `CsrReadClear` | `AddressFault` |
| 7 | `MduRequest` | `CsrReadWriteImmediate` | `FetchFault` |
| 8 | `MduResponse` | `CsrReadSetImmediate` | — |
| 9 | — | `CsrReadClearImmediate` | — |
| 10 | — | `Wfi` | — |

---

## 3. FSM State Transitions

```mermaid
stateDiagram-v2
    [*] --> FetchRequest : rst = 1

    FetchRequest --> FetchRequest : trap_taken (irq, misalign, range/PMP fetch fault)
    FetchRequest --> FetchRequest : !rst & fetch_allowed & !fetch_ready
    FetchRequest --> FetchResponse : !rst & fetch_allowed & fetch_ready

    FetchResponse --> FetchResponse : !fetch_done
    FetchResponse --> FetchRequest : fetch_done & fetch_fault (cause 1)
    FetchResponse --> Execute : fetch_done & !fetch_fault

    Execute --> FetchRequest : execute_trap (cause 0/1/2/3/8/11)
    Execute --> FetchRequest : mret_valid (pc <- mepc)
    Execute --> FetchRequest : csr_commit (pc <- pc+4, optional rd wr)
    Execute --> Wait : is_wfi_op & seq_ok
    Execute --> MduRequest : is_multiply or is_divide
    Execute --> Compute : ALU / Load / Store / Branch / Jump / Fence

    Compute --> FetchRequest : compute_trap (target/seq 0/1 or PMP load/store 5/7)
    Compute --> DataRequest : (is_load or is_store) & seq_ok & PMP-allowed
    Compute --> FetchRequest : ALU / Fence / Branch / Jump commit

    DataRequest --> FetchRequest : !data_in_range (cause 5 or 7)
    DataRequest --> DataRequest : data_in_range & !data_ready
    DataRequest --> DataResponse : data_in_range & data_ready

    DataResponse --> DataResponse : !data_done
    DataResponse --> FetchRequest : data_done & data_fault (cause 4 or 6)
    DataResponse --> FetchRequest : data_done & !data_fault (load wr, pc <- pc+4)

    MduRequest --> FetchRequest : !seq_ok (cause 1)
    MduRequest --> MduRequest : seq_ok & !mdu_request_accepted
    MduRequest --> MduResponse : seq_ok & mdu_request_accepted

    MduResponse --> MduResponse : !mdu_response_valid
    MduResponse --> FetchRequest : mdu_response_consumed (rd wr, pc <- pc+4)

    Wait --> Wait : (mie & mip) == 0
    Wait --> FetchRequest : wait_wake & MIE=1 (trap, mepc <- pc+4)
    Wait --> FetchRequest : wait_wake & MIE=0 (resume, pc <- pc+4)
```

### Per-State Behavior Summary

| State | Bus / Unit Activity | Checks Performed | Next State & Side Effects |
|---|---|---|---|
| `FetchRequest` | Asserts `fetch_req` only when `!rst && pc_aligned && pc_in_range && fetch_pmp_ok && !csr.interrupt_pending` (U-mode interrupts ignore `mstatus.MIE`). | Priority: `csr.interrupt_pending` > `!pc_aligned` (cause 0) > `!pc_in_range` or PMP-denied fetch (cause 1, `mtval = pc`). | Trap → `FetchRequest` (`pc <= trap_target`, no bus command). Handshake → `FetchResponse`. |
| `FetchResponse` | Holds `fetch_response` readiness high (`awaiting_fetch`). | `fetch_done && fetch_fault` → cause 1 (`mtval = pc`). | Fault → `FetchRequest` (consumes response). Success → latches `instruction`, enters `Execute`. |
| `Execute` | Combinational decode, regfile read, CSR query (`csr_check`); privilege checks in CSR/Execute. | Priority: `Illegal` (2) > `ECALL` (8 in U / 11 in M) > `EBREAK` (3) > `MRET` (U illegal 2; M target misalign 0 > range 1) > `CSR` (illegal/privilege 2 > `seq_ok` 1) > `WFI` (U illegal 2 > `seq_ok` 1). | Trap/MRET/CSR → `FetchRequest`; M-mode `WFI` → `Wait`; MDU → captures `prepared`, enters `MduRequest`; others → captures `prepared`, enters `Compute`. |
| `Compute` | Evaluates `ingrid_alu` on registered `prepared`; full-byte-span PMP matcher check for loads/stores. | Taken branch/jump: `target_aligned` (0) then `target_in_range` (1). ALU/FENCE/load/store/untaken branch: `seq_ok` (`(pc+4)>>32 == 0`, cause 1). Load/store PMP denial: cause 5/7 with `mtval = alu.result`. | Trap → `FetchRequest` (no bus command for PMP denial). Valid load/store → `DataRequest` (`pc` held). Valid ALU/FENCE/branch/jump → commits `rd`/`pc`, enters `FetchRequest`. |
| `DataRequest` | Asserts `data_req` only when `!rst && data_in_range` (only reachable for PMP-allowed loads/stores). | `(alu.result >> 32) != 0` → cause 5 (load) or 7 (store), `mtval = alu.result`. | Out-of-range → `FetchRequest` (adapter untouched). Handshake → `DataResponse`. |
| `DataResponse` | Holds `data_response` readiness high (`awaiting_data`). | `data_done && data_fault` → cause 4 (load) or 6 (store), `mtval = alu.result`. | Fault → `FetchRequest` (consumes local fault). Success → load writes `rd`, `pc <= pc + 4`, enters `FetchRequest`. |
| `MduRequest` | Asserts `mul_request_valid` or `div_request_valid` when `seq_ok && !rst`. | `!seq_ok` → cause 1 (`mtval = pc + 4`) before launching arithmetic. | Fault → `FetchRequest`. Handshake → `MduResponse`. |
| `MduResponse` | Holds `response_ready` high only to the selected MDU unit. | None (MDU ops never raise arithmetic traps). | `mdu_response_valid` → writes `rd`, `pc <= pc + 4`, enters `FetchRequest`. |
| `Wait` | None (no Avalon command, no MDU/ALU activity). | Entered only by M-mode `WFI`; evaluates `(csr.mie & csr.mip) != 0` every clock (not gated by `mstatus.MIE`). | If `MIE == 1` → trap with `mepc <= pc + 4`, `pc <= trap_target`. If `MIE == 0` → resume at `pc <= pc + 4`. Both enter `FetchRequest`. U-mode `WFI` traps as Illegal Instruction instead of entering `Wait`. |

---

## 4. Precise Retirement Rules

Every instruction commits its register write, store, CSR mutation, and PC update atomically, and **only** if all preconditions succeed:

1. **No partial commit on trap:** when `trap_taken` is asserted, `writeback` is forced to `None`, `csr_commit` and `mret_valid` are suppressed, `next_pc` is redirected to `csr.trap_target`, and no Avalon command is emitted on that edge.
2. **Physical address space vs. RV64 link values:** physical fetch and data addresses are checked against the 32-bit bus (`addr >> 32 == 0`). Sequential `pc + 4` is computed as `uint<65>` (`pc_sum = pc + 4u64`) so `seq_ok = (pc_sum >> 32) == 0` catches wrap-out from `0xFFFF_FFFC` for sequential instructions. By contrast, a valid `JAL`/`JALR` at `0xFFFF_FFFC` does **not** check `seq_ok` and writes the full 64-bit link value `0x0000_0001_0000_0000` to `rd` while jumping to its valid 32-bit target.
3. **Target validation before link write:** for `JAL`, `JALR` (after clearing target bit 0), and taken branches, alignment (`(target & 3) == 0`) and 32-bit range (`(target >> 32) == 0`) are validated in `Compute`; a faulting jump writes no link register and leaves `pc` untouched for `mepc`.
4. **No forbidden bus transactions:** PMP-denied fetches trap in `FetchRequest` and PMP-denied loads/stores trap in `Compute` before `DataRequest`, so `avm_read`/`avm_write` never assert; out-of-range PMP-allowed loads/stores trap in `DataRequest` before the adapter sees them; misaligned in-range PMP-allowed loads/stores are rejected locally in `ingrid_spade_memory` with `avm_read = false` and `avm_write = false`.
5. **Strict serialization (`FENCE`):** because at most one Avalon command is ever in flight and the core waits for its response before starting the next instruction, `FENCE` (`funct3 = 000`) executes as a 2-cycle no-op (`Execute` → `Compute`) with no bus traffic while still checking `seq_ok`.

---

## 4.1 PMP Check Placement and Timing

PMP is deliberately evaluated in the existing `FetchRequest` (fetch) and
`Compute` (load/store) states, not inside `src/memory_unit.spade`:

- `FetchRequest` checks the PC and its 4-byte fetch span against `pmpcfg0`/
  `pmpaddr0..7` before `fetch_allowed` can assert `fetch_req`.
- `Compute` checks the effective address and full byte span of load/store ops
  before the FSM can enter `DataRequest`. `DataRequest` therefore only ever
  sees in-range, PMP-allowed requests.
- The matcher checks at most three 4-byte granules (first, optional middle,
  last) rather than replicating an 8-byte byte loop, keeping the combinational
  PMP cone modest. PMP state (`pmpcfg0`, `pmpaddr0..7`, current privilege) is
  registered in `ingrid_machine_csr`, so the matcher sits behind registers.
- No new FSM states or bus cycles are added, and `avm_read`/`avm_write` remain
  gated so a denied access can never reach the Avalon adapter or a slave with
  side effects (BRAM write, UART DATA pop/push, mailbox/CLINT access).
- PMP confines only the RV64IM core's Avalon-MM master, not the HPS's separate
  Avalon-MM path into shared BRAM or HPS peripherals.

## 5. Reset, `WFI`, and Interrupt Boundaries

### Synchronous Reset

Asserting `rst` synchronously resets:
- `state <= FetchRequest`, `pc <= 0`, `instruction <= 0`, `prepared <= default`,
- all 32 register-file entries to `0`,
- current privilege `M`, `mstatus = 0x1800` (`MPP=M`), all other machine CSRs `0`, and all nine PMP CSRs `0` (`OFF`, unlocked, clearing all locks),
- the multiplier, divider, and Avalon memory adapter (`MemoryState::Idle`).

While `rst` is high, `avm_read`, `avm_write`, `mul_request_valid`, `div_request_valid`, and all trap/commit strobes are suppressed. Because Avalon-MM has no transaction cancellation, external slaves and interconnects must discard any pre-reset in-flight read response across reset.

### `WFI` and `Wait`

In U-mode, `WFI` (`0x10500073`) traps as Illegal Instruction (cause 2, `mtval = instruction`) before the `seq_ok` check. In M-mode it checks `seq_ok` in `Execute` and transitions to `Wait` without changing `pc`. In `Wait`:
- No bus transactions occur (`fetching = false`, `requesting_data = false`).
- Wake-up depends strictly on `(csr.mie & csr.mip) != 0` — global `mstatus.MIE` does **not** block waking.
- When `wait_wake` fires with `mstatus.MIE == 1` (`wait_wake_trap = true`), `trap_pc_value` selects `pc_plus_four` so `mepc` points to the instruction immediately after `WFI` and `mtval = 0`.
- When `wait_wake` fires with `mstatus.MIE == 0`, `next_pc` advances to `pc_plus_four` with no trap and the interrupt remains pending until `MIE` is set.
- `Wait` is a plain FSM stall with no clock gating. Because `mip` has no edge latches, interrupt sources must hold their level until serviced.

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Decoder and Register File](./decode-and-regfile.md)
- [Machine CSRs, Exceptions, and Interrupts](./csr-and-traps.md)
- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
