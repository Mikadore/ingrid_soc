# Machine CSR Unit, Exceptions, and Interrupts

**Sources:** `src/csr.spade`, `src/main.spade`, `src/common.spade`

`ingrid_spade_core` executes solely in **Machine mode (M-mode)** from reset. All CSR storage, WARL masking, Zicsr read/write logic, interrupt priority encoding, trap-vector calculation, and `MRET` state restoration live in `ingrid_machine_csr` (`src/csr.spade`), while `src/main.spade` drives per-state trap detection and PC redirection.

---

## 1. Implemented Machine CSRs (`src/csr.spade`)

Only the eight M-mode CSRs below are implemented. Accessing any other 12-bit CSR address (even via `CSRRS` with `rs1 = x0` or `CSRRW` with `rd = x0`) sets `csr_illegal = true` and traps with cause 2 (`mtval = zext(instruction)`).

| Address | Name | Reset Value | Implemented Fields & Read Value | Write Mask / WARL Rule |
|---:|---|---|---|---|
| `0x300` | `mstatus` | `0x0000_0000_0000_1800` | `MPP[12:11]` fixed `3` (M-mode); `MPIE[7]` RW; `MIE[3]` RW; all other bits RAZ/WI. | `0x1800 \| (val & 0x88)` |
| `0x304` | `mie` | `0x0000_0000_0000_0000` | `MEIE[11]` RW; `MTIE[7]` RW; `MSIE[3]` RW; all other bits RAZ/WI. | `val & 0x888` |
| `0x305` | `mtvec` | `0x0000_0000_0000_0000` | `BASE[63:2]` RW; `MODE[1:0]` WARL: `0` = direct, `1` = vectored. | `(val & ~3) \| ((val & 3) == 1 ? 1 : 0)` (modes `2`/`3` coerce to `0`) |
| `0x340` | `mscratch` | `0x0000_0000_0000_0000` | Full 64-bit RW scratch register. | `val` |
| `0x341` | `mepc` | `0x0000_0000_0000_0000` | Bits `[63:2]` RW; bits `[1:0]` hardwired `0` (4-byte aligned, no C extension). | `val & ~3` (`0xFFFF_FFFF_FFFF_FFFC`) |
| `0x342` | `mcause` | `0x0000_0000_0000_0000` | Full 64-bit RW (bit 63 = interrupt flag; bits `[62:0]` = cause code). | `val` (software writes are not range-checked) |
| `0x343` | `mtval` | `0x0000_0000_0000_0000` | Full 64-bit RW trap value register. | `val` |
| `0x344` | `mip` | Live inputs (`0` when IRQs low) | Read-only live combinational view: bit 3 = `irq_software`, bit 7 = `irq_timer`, bit 11 = `irq_external`. | Ignored (supported address; writes never trap and do not latch) |

---

## 2. Zicsr Query and Commit Rules

The core asserts `csr_check` combinationally during `Execute` for any decoded Zicsr instruction (`SystemOp` indices 4–9). State changes occur only on a rising clock edge with strict priority **`rst > trap_valid > mret_valid > csr_commit`**.

| Operation | Source Value | `csr_read_value` (written to `rd` if `rd != x0`) | CSR Write Condition & New Value |
|---|---|---|---|
| `CSRRW` | `rs1` (`csr_source`) | Old CSR value if `rd != x0`; `0` if `rd == x0` (read suppressed) | Always writes `source` |
| `CSRRWI` | `zext(instr[19:15])` | Old CSR value if `rd != x0`; `0` if `rd == x0` (read suppressed) | Always writes `zext(zimm)` |
| `CSRRS` | `rs1` (`csr_source`) | Always returns old CSR value | Writes `old \| source` only when encoded `rs1 != 0` |
| `CSRRC` | `rs1` (`csr_source`) | Always returns old CSR value | Writes `old & ~source` only when encoded `rs1 != 0` |
| `CSRRSI` | `zext(instr[19:15])` | Always returns old CSR value | Writes `old \| zext(zimm)` only when `zimm != 0` |
| `CSRRCI` | `zext(instr[19:15])` | Always returns old CSR value | Writes `old & ~zext(zimm)` only when `zimm != 0` |

> [!IMPORTANT]
> Write suppression for `CSRRS`/`CSRRC` checks the **encoded register index** (`csr_source_field != 0`), not the runtime value of `rs1` (so `csrrs t0, mie, t1` still performs a write even if `t1 == 0`). Illegal-address checks (`csr_illegal`) run **before** both `rd == x0` read suppression and `rs1/zimm == 0` write suppression, and override the `pc + 4` sequential range check in `Execute`.

---

## 3. Synchronous Exceptions and Priority

All synchronous exceptions set `mcause[63] = 0`. A faulting instruction performs **no** register write, link write, store, CSR write, or sequential PC update.

| Code | Cause | Detecting State | Trigger Condition | `mepc` | `mtval` |
|---:|---|---|---|---|---|
| `0` | Instruction address misaligned | `Compute`, `Execute` (`MRET`), `FetchRequest` | Taken branch / `JAL` / `JALR` (bit 0 cleared) target with `(target & 3) != 0`; defensive `MRET` or fetch PC alignment check | Instruction PC (or boundary PC) | Full 64-bit offending target / PC |
| `1` | Instruction access fault | `FetchRequest`, `FetchResponse`, `Execute`, `Compute`, `MduRequest` | Target or sequential `pc + 4` outside 32-bit physical space (`>> 32 != 0`); adapter `fetch_fault`; `MRET` target `>> 32 != 0` | Instruction PC (or boundary PC) | Offending target, `pc + 4`, `mret_target`, or `pc` |
| `2` | Illegal instruction | `Execute` | Decoder returns `InstructionKind::Illegal`, or `csr.csr_illegal` is true | Faulting instruction PC | `zext(instruction)` (32-bit raw word) |
| `3` | Breakpoint | `Execute` | `EBREAK` (`0x00100073`) | `EBREAK` PC | `0` |
| `4` | Load address misaligned | `DataResponse` | In-range load rejected locally by `ingrid_spade_memory` (no bus command emitted) | Load PC | Full 64-bit effective address (`alu.result`) |
| `5` | Load access fault | `DataRequest` | Load effective address `alu.result >> 32 != 0` (traps before adapter request) | Load PC | Full 64-bit effective address (`alu.result`) |
| `6` | Store address misaligned | `DataResponse` | In-range store rejected locally by `ingrid_spade_memory` (no bus command emitted) | Store PC | Full 64-bit effective address (`alu.result`) |
| `7` | Store access fault | `DataRequest` | Store effective address `alu.result >> 32 != 0` (traps before adapter request) | Store PC | Full 64-bit effective address (`alu.result`) |
| `11` | Environment call from M-mode | `Execute` | `ECALL` (`0x00000073`) | `ECALL` PC | `0` |

### Intra-State Priority Order (`src/main.spade`)

- **`FetchRequest`:** `csr.interrupt_pending` > `!pc_aligned` (cause 0) > `!pc_in_range` (cause 1).
- **`Execute`:** `is_illegal` (2) > `is_ecall_op` (11) > `is_ebreak_op` (3) > `MRET` (`!mret_target_aligned` (0) > `!mret_target_in_range` (1)) > `CSR` (`csr_illegal` (2) > `!seq_ok` (1)) > `WFI` (`!seq_ok` (1)).
- **`Compute`:** for taken branches/jumps, `!target_aligned` (0) > `!target_in_range` (1); for ALU/FENCE/load/store/untaken branches, `!seq_ok` (1).
- **`MduRequest`:** `!seq_ok` (1) before asserting `request_valid`.
- **`DataRequest` / `DataResponse`:** out-of-range (`5`/`7`) is checked in `DataRequest` before misalignment (`4`/`6`) in `DataResponse`.

---

## 4. Interrupt Sampling, Priority, and `mtvec` Routing

The three core interrupt inputs (`irq_software`, `irq_timer`, `irq_external`) are **synchronous, active-high, level-sensitive** signals in the 40 MHz core clock domain. Because `mip` is combinational and has no edge latch, external sources must hold their level until software clears them.

### Enable Logic and Priority

```text
enabled_pending   = mie_r & mip_value
interrupt_pending = mstatus_r[3] && (enabled_pending != 0)
```

Among simultaneously enabled and pending sources, priority is fixed:

1. **Machine External Interrupt (`MEI`):** `enabled_pending[11]` → `mcause = 0x8000_0000_0000_000B` (code 11)
2. **Machine Software Interrupt (`MSI`):** `enabled_pending[3]` → `mcause = 0x8000_0000_0000_0003` (code 3)
3. **Machine Timer Interrupt (`MTI`):** `enabled_pending[7]` → `mcause = 0x8000_0000_0000_0007` (code 7)

`interrupt_cause` is computed combinationally whenever `(mie & mip) != 0`, independent of `mstatus.MIE`; only `interrupt_pending` is gated by `mstatus.MIE`.

### Sampling Boundaries

Interrupts are sampled **only** at two boundaries:

1. **`FetchRequest`:** before issuing an instruction fetch. An eligible interrupt preempts the fetch (no Avalon command is emitted) and records `mepc = pc` (the next unexecuted instruction) and `mtval = 0`. Synchronous exceptions raised by an instruction already in `FetchResponse`..`DataResponse` always win over pending interrupts.
2. **`Wait` (`WFI`):** `(mie & mip) != 0` wakes the core regardless of `mstatus.MIE`. If `mstatus.MIE == 1`, the core takes the interrupt on the wake edge with `mepc = pc + 4` (because `WFI` has completed) and `mtval = 0`; if `mstatus.MIE == 0`, it resumes at `pc + 4` without trapping.

### Trap Vector Target (`trap_target`)

Computed combinationally from the pre-trap `mtvec` and the selected `trap_cause`:

```text
base = mtvec & 0xFFFF_FFFF_FFFF_FFFC
mode = mtvec & 3
if mode == 1 && trap_cause[63] == 1:
    trap_target = trunc64(base + ((trap_cause & 0x7FFF_FFFF_FFFF_FFFF) << 2))
else:
    trap_target = base
```

- Synchronous exceptions (`trap_cause[63] == 0`) **always** jump to `base`, even in vectored mode.
- Asynchronous interrupts in vectored mode (`mode == 1`) jump to `base + 12` (MSI), `base + 28` (MTI), or `base + 44` (MEI), wrapping at 64 bits.

---

## 5. Trap Entry, `MRET`, and Timing Diagram

### Atomic State Updates

| Event | `mstatus` Update | `mepc` / `mcause` / `mtval` | `pc` & `state` |
|---|---|---|---|
| **Trap entry** (`trap_valid`) | `MIE <= 0`, `MPIE <= old MIE`, `MPP = 3` | `mepc <= trap_pc & ~3`, `mcause <= trap_cause`, `mtval <= trap_tval` | `pc <= trap_target`, `state <= FetchRequest` |
| **`MRET`** (`mret_valid`) | `MIE <= old MPIE`, `MPIE <= 1`, `MPP = 3` | Unchanged | `pc <= mepc`, `state <= FetchRequest` |

If `mret_target` (`mepc`) is outside the 32-bit physical space (for example after software writes a 64-bit value above `0xFFFF_FFFF` into `mepc`), `MRET` traps in `Execute` with cause 1 (`mtval = mepc`) and does **not** apply the `MRET` `mstatus` update.

```mermaid
sequenceDiagram
    participant Ext as Peripheral IRQ (40 MHz)
    participant FSM as CoreState FSM
    participant CSR as ingrid_machine_csr
    participant Bus as Avalon-MM Bus

    Note over Ext,Bus: Interrupt arrives while core executes a load (not sampled mid-instruction)
    Ext->>CSR: irq_external = 1 (mip.MEIP = 1, mie.MEIE = 1, mstatus.MIE = 1)
    Note over FSM: Core finishes DataResponse (commits rd, pc <= pc+4) -> FetchRequest
    CSR-->>FSM: interrupt_pending = 1, interrupt_cause = 0x8000...000B, trap_target
    Note over FSM,Bus: FetchRequest edge: fetch_allowed = 0 (NO avm_read emitted!)
    FSM->>CSR: trap_valid = 1, trap_pc = pc+4, trap_cause = MEI, trap_tval = 0
    Note over CSR: mstatus.MPIE <= 1, mstatus.MIE <= 0, mepc <= pc+4, mcause <= MEI, mtval <= 0
    Note over FSM: pc <= trap_target, state stays FetchRequest
    FSM->>Bus: Next cycle: FetchRequest issues avm_read at trap_target (handler first instr)

    Note over Ext,Bus: Handler clears peripheral IRQ, then executes MRET
    FSM->>CSR: [Execute] mret_valid = 1 (mret_target = mepc, in range & aligned)
    Note over CSR: mstatus.MIE <= mstatus.MPIE (1), mstatus.MPIE <= 1
    Note over FSM: pc <= mepc, state <= FetchRequest
    FSM->>Bus: Next cycle: FetchRequest resumes fetching at mepc
```

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md)
- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
- [Core-Local Interruptor (CLINT)](../features/clint.md)
