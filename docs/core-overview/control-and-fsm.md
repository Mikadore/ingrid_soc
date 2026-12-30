# Control Unit and Top-Level FSM

**Sources:** `src/main.spade`, `src/common.spade`

The top-level entity `ingrid_spade_core` orchestrates variable-length 16-bit/32-bit instruction fetch (`RV64C`/`Zca`+`Zcb`+`Zcmop`), decompression and decode, register-file access, ALU/`Zba`/`Zbb`/`Zbs`/MDU/atomic (`Zaamo`+`Zalrsc`) execution, `Zifencei` (`FENCE.I`) instruction coherence, `Zicbom` cache-block management, non-faulting hints (`Zihintntl`/`Zicbop`/`Zihintpause`) and `Zimop`/`Zcmop` may-be-operations, memory transactions, M/S/U privilege (`satp=Bare`) and `Zicntr`/`Zihpm` (0-mapped)/trap CSR updates, shared pre-bus PMP checks (`FetchRequest` and `DataRequest`), trap/interrupt delegation and redirection, and M/S-mode `WFI` sleep as a single-instruction, non-pipelined, in-order state machine. PMP state and the single shared 30-bit matcher are implemented in `src/pmp.spade` and consumed through `ingrid_machine_csr` outputs (`src/csr.spade`).

---

## 1. Entity Port Table (`ingrid_spade_core`)

`ingrid_spade_core` is annotated `#[no_mangle(all)]` so Swim emits flat SystemVerilog port names directly into `build/spade.sv`.

| Port | Direction | Spade Type | Width | Domain / Timing | Description |
|---|---|---|---:|---|---|
| `clk` | Input | `clock` | 1 | Core clock (`50 MHz` default) | Rising-edge synchronous clock (`core_pll.outclk0` in GHRD, configured via `build.py`). |
| `rst` | Input | `bool` | 1 | Synchronous, active-high | Clears FSM, `pc`, `instruction`, `prepared`, reservation, regfile, CSRs, MDU, and memory adapter. |
| `avm_waitrequest` | Input | `bool` | 1 | Core clock | Avalon-MM stall signal (`waitrequestAllowance = 0`). |
| `avm_readdata` | Input | `uint<64>` | 64 | Core clock | 64-bit little-endian Avalon-MM read data bus. |
| `avm_readdatavalid` | Input | `bool` | 1 | Core clock | Qualifies `avm_readdata`; accepted on command-acceptance edge (latency 0) or later. |
| `irq_software` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine software interrupt (`mip.MSIP`, bit 3, cause 3). |
| `irq_timer` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine timer interrupt (`mip.MTIP`, bit 7, cause 7). |
| `irq_external` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine external interrupt (`mip.MEIP`, bit 11, cause 11). |
| `mtime_value` | Input | `uint<64>` | 64 | Core clock | Live 64-bit CLINT `MTIME` conduit feeding the read-only `Zicntr` `time` CSR (`0xC01`). |
| `amo_allowed` | Input | `bool` | 1 | Combinational from registered `data_addr_r` | Asserted (`is_bram \|\| is_ddr`) by `ingrid_spade_core_wrapper` for RAM regions; `0` traps `LR` (cause 5) / `SC`, `AMO`, and `cbo.*` (cause 7) pre-bus on MMIO/unmapped addresses. |
| `order_ack` | Input | `bool` | 1 | Core clock | Completes the requested platform ordering barrier (and L1 invalidation when `fence_i_req` is asserted). |
| `order_req` | Output | `inv bool` | 1 | Core clock | Held until acknowledgement for non-`PAUSE` `FENCE`, `FENCE.I`, and before and after each atomic operation. |
| `fence_i_req` | Output | `inv bool` | 1 | Core clock | Asserted alongside `order_req` during `FENCE.I` (`Zifencei`) so the platform wrapper additionally invalidates `ingrid_cache_l1_v0` (`inval_req`/`inval_ack`) after draining low-bus and DDR dirty banks. |
| `cbo_ack` | Input | `bool` | 1 | Core clock | Completes the requested `Zicbom` cache-block management operation (`CboExecute`). |
| `cbo_req` | Output | `inv bool` | 1 | Core clock | Held in `CboExecute` until `cbo_ack` after all 32-byte block PMP/RAM checks succeed. |
| `cbo_op` | Output | `inv uint<2>` | 2 | Core clock | Effective CBO operation (`1 = Inval`, `2 = Clean`, `3 = Flush`, including S/U `CBIE = 01` flush override); 32-byte aligned block address is presented on `amo_addr`. |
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
| `state` | `CoreState` | `CoreState::FetchRequest` | Current top-level FSM state (20 variants). |
| `pc` | `uint<64>` | `0u64` | Architectural 64-bit program counter; held constant during multi-cycle execution until commit or trap. |
| `instruction` | `uint<32>` | `0u32` | Registered 32-bit fetched instruction word; decoded combinationally throughout execution and data phases. |
| `prepared` | `PreparedExec` | Zeroed / `AluOp::ADD` / `None` / `false` | Execution context captured at the end of `Execute` and held stable through `Compute`, `Data*`, and `Mdu*`. |

`ingrid_machine_csr` (`src/csr.spade`) holds the architectural current-privilege register `priv_r` (`M=3`, `U=0`, reset `M`), `mstatus.MPP` WARL, the machine trap/ISA CSRs (`mstatus`, `misa`, `mie`, `mtvec`, `mscratch`, `mepc`, `mcause`, `mtval`, `mip`), read-only Machine Information CSRs (`mvendorid`, `marchid`, `mimpid`, `mhartid`, `mconfigptr`, enforcing `csr[11:10] == 2'b11` write traps), and `pmpcfg0`/`pmpaddr0..7`. `src/pmp.spade` implements PMP WARL/lock helpers and the combinational matcher used before bus requests.

### `PreparedExec` Struct

Splitting `Execute` (decode + operand read) from `Compute` (ALU evaluation + target/range validation) shortens the 40 MHz critical path by isolating the combinational ALU and address-range logic behind registers. `prepared` captures:

- **Operands and write data:** `a: uint<64>` (`pc` or `rs1`), `b: uint<64>` (`immediate` or `rs2`), `write_data: uint<64>` (`rs2` for stores), `rd: uint<5>`.
- **Operation selectors:** `alu_op: AluOp`, `mul_op: MulOp`, `div_op: DivOp`.
- **Classification flags:** `is_alu`, `is_bitmanip`, `is_multiply`, `is_divide`, `is_load`, `is_store`, `is_atomic`, `is_branch`, `is_jump_or_jalr`, `is_jalr`, `is_fence`, `is_fence_i`, and `branch_taken` (pre-evaluated in `Execute` from `rs1` and `rs2`).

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
| 9 | `FetchHiRequest` | `CsrReadClearImmediate` | — |
| 10 | `FetchHiResponse` | `Wfi` | — |
| 11 | `AmoReadResponse` | `Sret` | — |
| 12 | `AmoWriteRequest` | — | — |
| 13 | `AmoWriteResponse` | — | — |
| 14 | `TrapEntry` | — | — |
| 15 | `CsrCommit` | — | — |
| 16 | `AtomicOrderBefore` | — | — |
| 17 | `AtomicOrderAfter` | — | — |
| 18 | `CboCheck` | — | — |
| 19 | `CboExecute` | — | — |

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
    FetchResponse --> FetchHiRequest : 32-bit instr straddling pc+2 (range & PMP ok)
    FetchResponse --> Execute : 16-bit C or 32-bit aligned instr ready

    FetchHiRequest --> FetchHiResponse : Beat-2 fetch handshake at pc+2
    FetchHiResponse --> Execute : Beat-2 upper halfword merged
    FetchHiResponse --> FetchRequest : fetch_fault (cause 1, tval=pc+2)

    Execute --> FetchRequest : execute_trap (cause 0/1/2/3/8/9/11)
    Execute --> FetchRequest : mret_valid / sret_valid (pc <- mepc/sepc)
    Execute --> FetchRequest : csr_commit (pc <- pc+len, optional rd wr)
    Execute --> Wait : M/S WFI & seq_ok
    Execute --> MduRequest : is_multiply or is_divide
    Execute --> Compute : ALU / BitManip / Load / Store / Atomic / Branch / Jump / Fence / CBO

    Compute --> FetchRequest : compute_trap (target/seq 0/1 or CBO priv 2)
    Compute --> CboCheck : permitted CBO (data_addr_r <= rs1 & ~31)
    CboCheck --> CboCheck : scanning 4x8B chunks (PMP + RAM)
    CboCheck --> FetchRequest : range / PMP / !amo_allowed fault (cause 7)
    CboCheck --> CboExecute : all 32B block checks passed
    CboExecute --> CboExecute : !cbo_ack
    CboExecute --> FetchRequest : cbo_ack (clears reservation, retires)
    Compute --> DataRequest : (Load / Store / Atomic) & seq_ok (data_addr_r <= alu.result)
    Compute --> FetchRequest : ALU / BitManip / Branch / Jump commit or FENCE acknowledged
    Compute --> Compute : FENCE waiting for platform barrier

    DataRequest --> FetchRequest : !data_in_range or !data_pmp_ok or !amo_allowed or atomic misalign (cause 4/5/6/7)
    DataRequest --> AtomicOrderBefore : valid atomic before first request
    AtomicOrderBefore --> DataRequest : platform barrier acknowledged
    DataRequest --> AtomicOrderAfter : SC fail (rd=1, zero bus write)
    DataRequest --> DataRequest : allowed & !data_ready
    DataRequest --> DataResponse : Load / Store / LR / SC handshake
    DataRequest --> AmoReadResponse : AMO read handshake

    DataResponse --> DataResponse : !data_done
    DataResponse --> FetchRequest : data_done & data_fault (cause 4 or 6)
    DataResponse --> FetchRequest : non-atomic data_done & !data_fault
    DataResponse --> AtomicOrderAfter : LR or SC commits

    AmoReadResponse --> AmoWriteRequest : AMO read done (non-interruptible)
    AmoWriteRequest --> AmoWriteResponse : AMO write handshake
    AmoWriteResponse --> AtomicOrderAfter : AMO write done and commit
    AtomicOrderAfter --> FetchRequest : platform barrier acknowledged

    MduRequest --> FetchRequest : !seq_ok (cause 1)
    MduRequest --> MduRequest : seq_ok & !mdu_request_accepted
    MduRequest --> MduResponse : seq_ok & mdu_request_accepted

    MduResponse --> MduResponse : !mdu_response_valid
    MduResponse --> FetchRequest : mdu_response_consumed (rd wr, pc <- pc+len)

    Wait --> Wait : (mie & mip) == 0
    Wait --> FetchRequest : wait_wake & irq_enabled (trap, epc <- pc+len)
    Wait --> FetchRequest : wait_wake & !irq_enabled (resume, pc <- pc+len)
```

### Per-State Behavior Summary

| State | Bus / Unit Activity | Checks Performed | Next State & Side Effects |
|---|---|---|---|
| `FetchRequest` | Asserts `fetch_req` only when `!rst && pc_aligned && pc_in_range && fetch_pmp_ok && !csr.interrupt_pending` (16-bit alignment `(pc & 1) == 0`, 2 B Beat-1 span if `pc[1] == 1`). | Priority: `csr.interrupt_pending` > `!pc_aligned` (cause 0) > `!pc_in_range` or PMP-denied fetch (cause 1, `tval = pc`). | Trap → `FetchRequest` (`pc <= trap_target`, no bus command). Handshake → `FetchResponse`. |
| `FetchResponse` | Holds `fetch_response` readiness high (`awaiting_fetch`); checks Beat-2 range & PMP at `pc + 2` when a 32-bit instruction straddles `pc % 4 == 2`. | `fetch_done && fetch_fault` → cause 1 (`tval = pc`); straddling 32-bit instruction with `!hi_in_range` or `!hi_pmp_ok` → cause 1 (`tval = pc + 2`, zero Beat-2 bus read). | Fault → `FetchRequest`. 32-bit straddle → `FetchHiRequest`. Otherwise latches instruction + `length_bytes` (`2` or `4`), enters `Execute`. |
| `FetchHiRequest` / `FetchHiResponse` | Issues Beat-2 halfword fetch at `pc + 2` and merges `{hi16, lo16}` into the 32-bit instruction word. | `fetch_fault` → cause 1 (`tval = pc + 2`). | Merges 32-bit instruction (`length_bytes = 4`) and enters `Execute`. |
| `Execute` | Combinational RV64C decompression + decode, regfile read, CSR query (`csr_check`); M/S/U privilege checks in CSR/Execute. | Priority: `Illegal` (2, `tval = zext(raw16)` or `zext(raw32)`) > `ECALL` (8 in U / 9 in S / 11 in M) > `EBREAK` (3) > `MRET` (S/U illegal 2; M target misalign `(mepc & 1) != 0` 0 > range 1) > `SRET` (U illegal 2; M/S target misalign `(sepc & 1) != 0` 0 > range 1) > `CSR` (illegal/privilege/RO-write 2 > `seq_ok` 1) > `WFI` (U illegal 2; M/S legal > `seq_ok` 1). | Trap/`MRET`/`SRET`/CSR → `FetchRequest`; M/S-mode `WFI` → `Wait`; MDU → captures `prepared`, enters `MduRequest`; others → captures `prepared`, enters `Compute`. |
| `Compute` | Evaluates `ingrid_alu` and `ingrid_bitmanip` (`Zba`/`Zbb`/`Zbs`) on registered `prepared`; evaluates S/U `menvcfg`/`senvcfg` gating for `cbo.*`. | Checks target and sequential PC; `FENCE` and `FENCE.I` wait for `order_ack`; disallowed S/U `cbo.*` traps Illegal (cause 2). | Load/store/atomic registers `data_addr_r` and enters `DataRequest`; permitted `cbo.*` latches `data_addr_r <= rs1 & ~31`, `cbo_eff_op_r`, and enters `CboCheck`; `FENCE` commits after its barrier; `FENCE.I` additionally asserts `fence_i_req` for L1 invalidation and clears any `Zalrsc` reservation on commit. |
| `CboCheck` | Scans all 4 × 8-byte aligned chunks (all 8 × 4-byte PMP granules) of the 32-byte block using the shared 30-bit PMP checker (`PmpAccess::Load`, i.e., `R \|\| W`) and `amo_allowed`. | Any chunk failing 32-bit range, PMP `R \|\| W`, or `!amo_allowed` traps Store/AMO Access Fault (cause 7, `tval = prepared.a` unmasked `rs1`) strictly pre-bus. | All 4 chunks pass → enters `CboExecute` (holding `data_addr_r = rs1 & ~31`). |
| `CboExecute` | Holds `cbo_req = 1`, `cbo_op = cbo_eff_op_r`, and `amo_addr = rs1 & ~31` until `cbo_ack`. | Interrupt entry suppressed while `cbo_req` is in flight. | On `cbo_ack`, retires (`instret_retire`), clears core-local `Zalrsc` reservation, advances `pc <= pc + length_bytes`, and returns to `FetchRequest`. |
| `DataRequest` | Shared PMP, range, RAM-only atomic and alignment checks precede any atomic barrier or data command. | Faults trap before issuing the operation. Failed `SC` writes `rd = 1` without a store. | Valid atomics enter `AtomicOrderBefore` once, then return to issue the operation; failed `SC` enters `AtomicOrderAfter`. |
| `DataResponse` | Holds `data_response` readiness high (`awaiting_data`). | `data_done && data_fault` → cause 4 (load) or 6 (store), `tval = data_addr_r`. | Successful loads/stores enter `FetchRequest`; LR/SC enter `AtomicOrderAfter`. |
| `AmoReadResponse` / `AmoWriteRequest` / `AmoWriteResponse` | Executes non-interruptible `AMO*.{W,D}` read → ALU compute → write. | Interrupt entry suppressed between read and write. | Commits the result, then waits in `AtomicOrderAfter`. |
| `AtomicOrderBefore` / `AtomicOrderAfter` | Hold `order_req` until the wrapper acknowledges a full platform barrier. | The pre-barrier is requested only after the atomic access passes range, PMP, MMIO and alignment checks. | The pre-barrier leads to `DataRequest`; the post-barrier leads to `FetchRequest`. |
| `MduRequest` | Asserts `mul_request_valid` or `div_request_valid` when `seq_ok && !rst`. | `!seq_ok` → cause 1 (`tval = pc + length_bytes`) before launching arithmetic. | Fault → `FetchRequest`. Handshake → `MduResponse`. |
| `MduResponse` | Holds `response_ready` high only to the selected MDU unit. | None (MDU ops never raise arithmetic traps). | `mdu_response_valid` → writes `rd`, `pc <= pc + length_bytes`, enters `FetchRequest`. |
| `Wait` | None (no Avalon command, no MDU/ALU activity). | Entered by M-mode or S-mode `WFI`; evaluates `(csr.mie & csr.mip) != 0` every clock (not gated by global `MIE`/`SIE`). | If an enabled interrupt is globally eligible → trap (M or delegated S) with `mepc`/`sepc <= pc + length_bytes`, `pc <= trap_target`. Else → resume at `pc <= pc + length_bytes`. Both enter `FetchRequest`. U-mode `WFI` traps Illegal (cause 2). |

---

## 4. Precise Retirement Rules

Every instruction commits its register write, store, CSR mutation, `minstret` increment (`instret_retire`), and PC update atomically, and **only** if all preconditions succeed:

1. **No partial commit on trap:** when `trap_taken` is asserted, `writeback` is forced to `None`, `csr_commit`, `mret_valid`, `sret_valid`, and `instret_retire` are suppressed, `next_pc` is redirected to `csr.trap_target`, and no Avalon command is emitted on that edge.
2. **Physical address space vs. RV64 link values:** physical fetch and data addresses are checked against the 32-bit bus (`addr >> 32 == 0`). Sequential `pc + length_bytes` (`+2` for compressed, `+4` for 32-bit) is computed as `uint<65>` so `seq_ok = (pc_sum >> 32) == 0` catches wrap-out past `0xFFFF_FFFF` for sequential instructions. By contrast, a valid `JAL`/`JALR` at the top of 32-bit space does **not** check `seq_ok` and writes the full 64-bit link value `pc + length_bytes` to `rd` while jumping to its valid 32-bit target.
3. **Target validation before link write (IALIGN=16):** for `JAL`, `JALR` (after clearing target bit 0), and taken branches, 16-bit alignment (`(target & 1) == 0`) and 32-bit range (`(target >> 32) == 0`) are validated in `Compute`; a faulting jump writes no link register and leaves `pc` untouched for `mepc`/`sepc`.
4. **No forbidden bus transactions:** PMP-denied fetches trap in `FetchRequest` (or `FetchResponse` for Beat-2 `pc + 2` straddles); PMP-denied, out-of-range, and `!amo_allowed` loads/stores/atomics all trap in `DataRequest` on registered `data_addr_r` before the memory adapter sees a request, so `avm_read`/`avm_write` never assert; misaligned in-range PMP-allowed loads/stores are rejected locally in `ingrid_spade_memory` (and atomic misalignment in `DataRequest`) with `avm_read = false` and `avm_write = false`.
5. **Ordering (`FENCE`, `FENCE.I`, vs. `PAUSE`):** non-`PAUSE` `FENCE` encodings hold `order_req` until the platform has completed low-bus readbacks and DDR dirty-bank drains, and every atomic uses the same full barrier before and after its operation (conservatively implementing `aq` and `rl`). `FENCE.I` (`Zifencei`) asserts `fence_i_req` alongside `order_req` so the wrapper additionally runs a 1-cycle `ingrid_cache_l1_v0` invalidation and clears the core-local `Zalrsc` reservation on commit. Exact `Zihintpause` `PAUSE` (`0x0100000F`) decodes as a non-ordering ALU NOP and does not assert `order_req`.

---

## 4.1 PMP Check Placement, 2-Beat RV64C Fetch, and Atomic Sequencing

PMP is evaluated in `FetchRequest` (fetch) and **`DataRequest` (loads, stores,
and atomics)** — never inside `src/memory_unit.spade` — using **one shared
30-bit PMP checker** (`addr[31:2]` with NAPOT masks computed once across the 8
entries and real `+1` granule span checks):

- **Zero-latency 50 MHz timing break:** `Compute` registers
  `data_addr_r <= alu.result` on the `Compute -> DataRequest` edge (adding zero
  extra cycles to normal loads/stores), severing the combinational
  `ingrid_alu -> pmp -> mtvec -> pc` path. `DataRequest` checks `data_in_range`,
  `data_pmp_ok`, and `amo_allowed` strictly **before** asserting `avm_read` or
  `avm_write`, so no denied load, store, or atomic can cause a bus or MMIO side
  effect.
- **2-beat RV64C (`Zca`) halfword fetch:** when `pc` is `2 mod 4`, the core
  fetches the low halfword at `pc` (with PMP checked at `pc`). If `raw16[1:0] == 2'b11`
  (a 32-bit instruction spanning `pc` and `pc + 2`), a second fetch beat checks
  PMP at `pc + 2` (recording `tval = pc + 2` on a continuation fault) and
  assembles the 32-bit word before `Execute`. Sequential PC advances by
  `zext(length_bytes)` (`+2` or `+4`).
- **Non-interruptible single-hart `AMO` RMW:** `AMO*.{W,D}` runs
  `read -> compute -> write` over the single 64-bit Avalon-MM master with
  interrupt entry suppressed between the read and write phases, committing
  `rd = old_val` and `minstret` only once the write completes. Failed `SC`
  writes `rd = 1` with zero bus traffic.
- PMP confines only the core's Avalon-MM master, not the HPS's separate
  Avalon-MM path into shared BRAM or HPS peripherals, and applies identically
  to S-mode and U-mode (`!is_m_mode`).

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
