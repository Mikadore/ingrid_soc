# Machine/User CSR Unit, Exceptions, PMP, and Interrupts

**Sources:** `src/csr.spade`, `src/pmp.spade`, `src/main.spade`, `src/common.spade`

`ingrid_spade_core` supports **Machine mode (M, privilege 3)** and **User mode
(U, privilege 0)** and resets into M-mode. There is no Supervisor mode, no
`satp`/virtual memory, no `sfence.vma`, and no trap delegation (`medeleg` /
`mideleg`): every trap enters M-mode. CSR storage, WARL masking, Zicsr
read/write logic, current-privilege tracking, interrupt enable/priority
encoding, trap-vector calculation, and `MRET` privilege restoration live in
`ingrid_machine_csr` (`src/csr.spade`). The PMP CSR helpers and combinational
matcher live in `src/pmp.spade`; `src/main.spade` drives per-state trap
detection, PMP checks before bus requests, and PC redirection.

M-mode-only firmware remains backward-compatible: reset privilege is M and
reset PMP entries are all `OFF`, so unmatched accesses are allowed in M-mode.
Dropping to U-mode requires software to configure PMP entries and `mstatus.MPP`.

---

## 1. Implemented CSRs (`src/csr.spade`, `src/pmp.spade`)

The core implements the original eight machine CSRs plus nine PMP CSRs. Any
other 12-bit CSR address is unsupported and traps with Illegal Instruction
(cause 2). `pmpcfg1`, `pmpcfg2`, and `pmpcfg3` are not implemented.

### Machine CSRs

| Address | Name | Reset Value | Implemented Fields & Read Value | Write Mask / WARL Rule |
|---:|---|---|---|---|
| `0x300` | `mstatus` | `0x0000_0000_0000_1800` (`MPP=M`) | `MPP[12:11]` WARL; `MPIE[7]` RW; `MIE[3]` RW; all other bits RAZ/WI. | `MPP` keeps `3` only for written `2'b11`; `2'b00` and illegal `2'b01`/`2'b10` normalize to U (`2'b00`). Then `\| (val & 0x88)`. |
| `0x304` | `mie` | `0x0000_0000_0000_0000` | `MEIE[11]` RW; `MTIE[7]` RW; `MSIE[3]` RW; all other bits RAZ/WI. | `val & 0x888` |
| `0x305` | `mtvec` | `0x0000_0000_0000_0000` | `BASE[63:2]` RW; `MODE[1:0]` WARL: `0` = direct, `1` = vectored. | `(val & ~3) \| ((val & 3) == 1 ? 1 : 0)` (modes `2`/`3` coerce to `0`) |
| `0x340` | `mscratch` | `0x0000_0000_0000_0000` | Full 64-bit RW scratch register. | `val` |
| `0x341` | `mepc` | `0x0000_0000_0000_0000` | Bits `[63:2]` RW; bits `[1:0]` hardwired `0` (4-byte aligned, no C extension). | `val & ~3` (`0xFFFF_FFFF_FFFF_FFFC`) |
| `0x342` | `mcause` | `0x0000_0000_0000_0000` | Full 64-bit RW (bit 63 = interrupt flag; bits `[62:0]` = cause code). | `val` (software writes are not range-checked) |
| `0x343` | `mtval` | `0x0000_0000_0000_0000` | Full 64-bit RW trap value register. | `val` |
| `0x344` | `mip` | Live inputs (`0` when IRQs low) | Read-only live combinational view: bit 3 = `irq_software`, bit 7 = `irq_timer`, bit 11 = `irq_external`. | Ignored (supported address; writes never trap and do not latch) |

Current privilege is architectural state (`M=3`, `U=0`) inside the CSR unit,
reset to M, and is not directly readable as a CSR. `mstatus.MPP` records the
privilege saved at trap entry (or explicitly written by software) and is
consumed by `MRET`.

### PMP CSRs

Eight PMP entries are implemented, packed into one 64-bit `pmpcfg0`
(`pmpcfg0` byte `i` = entry `i`; no `pmpcfg2` is needed). `G=0` (4-byte minimum granule) and
`ADDR_WIDTH=32`, so each `pmpaddr` stores physical address bits `[31:2]` in
bits `[29:0]`; bits `[63:30]` are WARL zero on write and read as zero. All PMP
CSRs reset to zero (`OFF`, unlocked).

| Address | Name | Implemented Bits | Write / Lock Rule |
|---:|---|---|---|
| `0x3A0` | `pmpcfg0` | Eight 8-bit cfg entries for entries `0..7`: byte `i` at bits `[8i+7:8i]`. Fields: `L[7]`, `A[4:3]` (`OFF=0`, `TOR=1`, `NA4=2`, `NAPOT=3`), `X[2]`, `W[1]`, `R[0]`. | Reserved bits `[6:5]` hardwired zero. Reserved `R=0, W=1` normalizes to `R=0, W=0`. If entry `i` has `L=1`, writes to its cfg byte are ignored until reset. |
| `0x3B0..0x3B7` | `pmpaddr0..pmpaddr7` | Low 30 bits store physical address `[31:2]`; upper bits RAZ/WI. | Write ignored when entry `i` has `L=1`, or when entry `i+1` has `L=1` and `A=TOR` (because `pmpaddr[i]` is that entry's TOR lower bound). Reset clears all locks. |

There are no other PMP CSRs (no `pmpcfg2`, no configuration lock register).

### PMP Matching and Enforcement (`src/pmp.spade`)

- **Modes:** `OFF` never matches; `TOR` matches
  `[pmpaddr[i-1] << 2, pmpaddr[i] << 2)` (entry 0 lower bound is `0`); `NA4`
  matches the 4-byte naturally aligned region at `pmpaddr[i] << 2`; `NAPOT`
  decodes trailing ones `k` in `pmpaddr[i]` as a `2^(k+3)`-byte naturally
  aligned region (all-ones 30-bit address covers the 32-bit physical space).
- **Priority:** the lowest-numbered matching entry wins.
- **Default (no match):** allow in M-mode, deny in U-mode.
- **Permissions:** a matching entry checks `X` for fetch, `R` for load, and
  `W` (normalized to `W && R`) for store. In U-mode permissions are always
  enforced. In M-mode a matching **unlocked** (`L=0`) entry's permissions are
  bypassed (allow); a matching **locked** (`L=1`) entry enforces `R`/`W`/`X`
  for M-mode as well.
- **Full byte span:** prior to bus issue, each access checks every byte span
  covered by its width (1/2/4/8 bytes). Because every PMP region boundary is
  4-byte aligned, a span covers at most three 4-byte granules; the matcher
  checks the first, optional middle, and last granule, which is equivalent to
  checking every byte. An 8-byte load/store straddling a PMP boundary faults
  if either granule is denied or lacks sufficient permission.
- **Zero side effects:** PMP is checked before an Avalon-MM transaction can be
  issued. A denied fetch traps in `FetchRequest` with no `avm_read`; a denied
  load/store traps in `Compute` before `DataRequest` with no `avm_read` or
  `avm_write`. No BRAM write, UART DATA pop/push, mailbox, or CLINT side effect
  can occur for a denied access.

> [!IMPORTANT]
> PMP restricts only the RV64IM core's single Avalon-MM master. The HPS has a
> separate Avalon-MM path into the shared BRAM and HPS peripherals; PMP does
> **not** confine HPS accesses, and no PMP check applies to them.

---

## 2. Zicsr Query, Commit, and Privilege Rules

The core asserts `csr_check` combinationally during `Execute` for any decoded
Zicsr instruction (`SystemOp` indices 4–9). State changes occur only on a
rising clock edge with strict priority **`rst > trap_valid > mret_valid >
csr_commit`**.

| Operation | Source Value | `csr_read_value` (written to `rd` if `rd != x0`) | CSR Write Condition & New Value |
|---|---|---|---|
| `CSRRW` | `rs1` (`csr_source`) | Old CSR value if `rd != x0`; `0` if `rd == x0` (read suppressed) | Always writes `source` |
| `CSRRWI` | `zext(instr[19:15])` | Old CSR value if `rd != x0`; `0` if `rd == x0` (read suppressed) | Always writes `zext(zimm)` |
| `CSRRS` | `rs1` (`csr_source`) | Always returns old CSR value | Writes `old \| source` only when encoded `rs1 != 0` |
| `CSRRC` | `rs1` (`csr_source`) | Always returns old CSR value | Writes `old & ~source` only when encoded `rs1 != 0` |
| `CSRRSI` | `zext(instr[19:15])` | Always returns old CSR value | Writes `old \| zext(zimm)` only when `zimm != 0` |
| `CSRRCI` | `zext(instr[19:15])` | Always returns old CSR value | Writes `old & ~zext(zimm)` only when `zimm != 0` |

> [!IMPORTANT]
> Write suppression for `CSRRS`/`CSRRC` checks the **encoded register index**
> (`csr_source_field != 0`), not the runtime value of `rs1`. Illegal-address,
> unsupported-address, and privilege checks (`csr_illegal`) run **before**
> both `rd == x0` read suppression and `rs1/zimm == 0` write suppression, and
> override the `pc + 4` sequential range check in `Execute`.
>
> In U-mode, any CSR instruction targeting an M-mode CSR (`csr[9:8] == 2'b11`)
> or an unsupported CSR traps as **Illegal Instruction (cause 2)**, leaves the
> CSR unchanged, and does not write `rd`. Every supported CSR in this milestone
> is an M-mode CSR.

Other privilege-sensitive instructions:

- `ECALL` in U-mode raises **Environment call from U-mode (cause 8)**;
  `ECALL` in M-mode raises **Environment call from M-mode (cause 11)**.
- `MRET` in U-mode raises **Illegal Instruction (cause 2)** with
  `mtval = zext(instruction)` and performs no state update.
- `WFI` in U-mode unconditionally raises **Illegal Instruction (cause 2)** with
  `mtval = zext(instruction)`. This milestone does not implement `mstatus.TW`;
  U-mode WFI is always illegal.

---

## 3. Synchronous Exceptions and Priority

All synchronous exceptions set `mcause[63] = 0`. A faulting instruction performs
**no** register write, link write, store, CSR write, PMP state change, or
sequential PC update.

| Code | Cause | Detecting State | Trigger Condition | `mepc` | `mtval` |
|---:|---|---|---|---|---|
| `0` | Instruction address misaligned | `Compute`, `Execute` (`MRET`), `FetchRequest` | Taken branch / `JAL` / `JALR` (bit 0 cleared) target with `(target & 3) != 0`; defensive `MRET` or fetch PC alignment check | Instruction PC (or boundary PC) | Full 64-bit offending target / PC |
| `1` | Instruction access fault | `FetchRequest`, `FetchResponse`, `Execute`, `Compute`, `MduRequest` | Target or sequential `pc + 4` outside 32-bit physical space; PMP-denied fetch; adapter `fetch_fault`; `MRET` target `>> 32 != 0` | Instruction PC (or boundary PC; for denied fetch `pc` is the denied target) | Offending target, `pc + 4`, `mret_target`, or `pc` |
| `2` | Illegal instruction | `Execute` | Decoder returns `InstructionKind::Illegal`; `csr.csr_illegal` (unsupported/illegal CSR or U-mode M-CSR access); U-mode `MRET` or `WFI` | Faulting instruction PC | `zext(instruction)` (32-bit raw word) |
| `3` | Breakpoint | `Execute` | `EBREAK` (`0x00100073`) | `EBREAK` PC | `0` |
| `4` | Load address misaligned | `DataResponse` | In-range, PMP-allowed load rejected locally by `ingrid_spade_memory` (no bus command) | Load PC | Full 64-bit effective address (`alu.result`) |
| `5` | Load access fault | `Compute`, `DataRequest` | PMP-denied load in `Compute` (before `DataRequest`); or PMP-allowed load with `alu.result >> 32 != 0` in `DataRequest` | Load PC | Full 64-bit effective address (`alu.result`) |
| `6` | Store address misaligned | `DataResponse` | In-range, PMP-allowed store rejected locally by `ingrid_spade_memory` (no bus command) | Store PC | Full 64-bit effective address (`alu.result`) |
| `7` | Store access fault | `Compute`, `DataRequest` | PMP-denied store in `Compute` (before `DataRequest`); or PMP-allowed store with `alu.result >> 32 != 0` in `DataRequest` | Store PC | Full 64-bit effective address (`alu.result`) |
| `8` | Environment call from U-mode | `Execute` | `ECALL` while current privilege is U | `ECALL` PC | `0` |
| `11` | Environment call from M-mode | `Execute` | `ECALL` while current privilege is M | `ECALL` PC | `0` |

### Deterministic Exception Priority

1. **Interrupts vs. synchronous exceptions:** interrupts are sampled only at
   `FetchRequest` instruction boundaries. A synchronous exception from an
   instruction already in `FetchResponse`..`DataResponse` wins over a pending
   interrupt. At the `FetchRequest` boundary, an eligible interrupt wins over
   fetch address/PMP faults and suppresses the fetch command.
2. **`FetchRequest`:** `csr.interrupt_pending` > `!pc_aligned` (cause 0) >
   `!pc_in_range` or PMP-denied fetch (both cause 1, `mtval = pc`).
3. **`Execute`:** `is_illegal` (2) > `ECALL` (8 in U / 11 in M) > `EBREAK`
   (3) > `MRET` (U-mode illegal cause 2 before target checks; in M-mode
   `!mret_target_aligned` 0 > `!mret_target_in_range` 1) > `CSR`
   (`csr_illegal` 2 > `!seq_ok` 1) > `WFI` (U-mode illegal 2 > `!seq_ok` 1).
4. **`Compute`:** taken branch/jump target alignment (0) > range (1);
   untaken-branch/ALU/FENCE/load/store `!seq_ok` (1) > load/store PMP denial
   (cause 5 for load, 7 for store, `mtval = alu.result`). Because the PMP check
   resolves in `Compute` before `DataRequest`, a PMP-denied load/store takes
   its access fault before any Avalon command even if the address is also
   misaligned or outside the 32-bit range (for out-of-range the cause and
   `mtval` are identical).
5. **`DataRequest` / `DataResponse`:** PMP-allowed load/store with
   `alu.result >> 32 != 0` traps in `DataRequest` (5/7); an in-range,
   PMP-allowed but misaligned access reaches the adapter's local fault and
   traps in `DataResponse` (4/6). No bus command is emitted in either case.

---

## 4. Interrupt Sampling, Priority, and `mtvec` Routing

The three core interrupt inputs (`irq_software`, `irq_timer`, `irq_external`)
are **synchronous, active-high, level-sensitive** signals in the 50 MHz core
clock domain. Because `mip` is combinational and has no edge latch, external
sources must hold their level until software clears them.

### Enable Logic and Priority

```text
enabled_pending   = mie_r & mip_value
global_enable     = (current privilege == M) ? mstatus.MIE : 1   // U ignores MIE
interrupt_pending = global_enable && (enabled_pending != 0)
```

Per the RISC-V Privileged Spec, M-mode interrupts are always globally enabled
while executing in U-mode (ignoring `mstatus.MIE`), and are gated by
`mstatus.MIE` while executing in M-mode. Individual sources remain gated by
`mie`. Among simultaneously enabled and pending sources, priority is fixed:

1. **Machine External Interrupt (`MEI`):** `enabled_pending[11]` → `mcause = 0x8000_0000_0000_000B` (code 11)
2. **Machine Software Interrupt (`MSI`):** `enabled_pending[3]` → `mcause = 0x8000_0000_0000_0003` (code 3)
3. **Machine Timer Interrupt (`MTI`):** `enabled_pending[7]` → `mcause = 0x8000_0000_0000_0007` (code 7)

`interrupt_cause` is computed combinationally whenever `(mie & mip) != 0`,
independent of global enable; only `interrupt_pending` is gated by it.

### Sampling Boundaries

Interrupts are sampled **only** at two boundaries:

1. **`FetchRequest`:** before issuing an instruction fetch. An eligible
   interrupt preempts the fetch (no Avalon command is emitted) and records
   `mepc = pc` (the next unexecuted instruction) and `mtval = 0`. This applies
   in both M-mode (gated by `mstatus.MIE`) and U-mode (always globally
   enabled).
2. **`Wait` (`WFI`, M-mode only):** `(mie & mip) != 0` wakes the core
   regardless of `mstatus.MIE`. If `mstatus.MIE == 1`, the core takes the
   interrupt on the wake edge with `mepc = pc + 4` (because `WFI` has
   completed) and `mtval = 0`; if `mstatus.MIE == 0`, it resumes at `pc + 4`
   without trapping. U-mode `WFI` never enters `Wait` because it traps as
   Illegal Instruction (cause 2).

### Trap Vector Target (`trap_target`)

Computed combinationally from the pre-trap `mtvec` and the selected
`trap_cause`:

```text
base = mtvec & 0xFFFF_FFFF_FFFF_FFFC
mode = mtvec & 3
if mode == 1 && trap_cause[63] == 1:
    trap_target = trunc64(base + ((trap_cause & 0x7FFF_FFFF_FFFF_FFFF) << 2))
else:
    trap_target = base
```

- Synchronous exceptions (`trap_cause[63] == 0`) **always** jump to `base`,
  even in vectored mode.
- Asynchronous interrupts in vectored mode (`mode == 1`) jump to `base + 12`
  (MSI), `base + 28` (MTI), or `base + 44` (MEI), wrapping at 64 bits.
- All traps target M-mode; there is no delegation.

---

## 5. Trap Entry, `MRET`, and Timing Diagram

### Atomic State Updates

| Event | Privilege & `mstatus` Update | `mepc` / `mcause` / `mtval` | `pc` & `state` |
|---|---|---|---|
| **Trap entry** (`trap_valid`) | Current privilege saved into `MPP` (`M=3` or `U=0`); current privilege <= `M`; `MIE <= 0`, `MPIE <= old MIE` | `mepc <= trap_pc & ~3`, `mcause <= trap_cause`, `mtval <= trap_tval` | `pc <= trap_target`, `state <= FetchRequest` |
| **`MRET`** (`mret_valid`, M-mode only) | Current privilege <= old `MPP` (`M` only for `3`, otherwise `U`); `MPP <= U (0)`; `MIE <= old MPIE`, `MPIE <= 1` | Unchanged | `pc <= mepc`, `state <= FetchRequest` |

If `MRET` executes in U-mode it traps as Illegal Instruction (cause 2) with no
`mstatus` or privilege update. If executed in M-mode with `mret_target`
(`mepc`) outside the 32-bit physical space or misaligned, it traps in `Execute`
with cause 1 or 0 (`mtval = mepc`) and does not apply the `MRET` `mstatus`
update.

```mermaid
sequenceDiagram
    participant Ext as Peripheral IRQ (50 MHz)
    participant FSM as CoreState FSM
    participant CSR as ingrid_machine_csr
    participant PMP as PMP matcher
    participant Bus as Avalon-MM Bus

    Note over Ext,Bus: Interrupt arrives while core executes a load (not sampled mid-instruction)
    Ext->>CSR: irq_external = 1 (mip.MEIP = 1, mie.MEIE = 1)
    Note over FSM: Core finishes DataResponse (commits rd, pc <= pc+4) -> FetchRequest
    CSR-->>FSM: interrupt_pending = 1 (in U-mode ignores mstatus.MIE), cause, trap_target
    Note over FSM,PMP: FetchRequest edge: fetch_allowed = 0 (NO avm_read emitted!)
    FSM->>CSR: trap_valid = 1, trap_pc = pc+4, trap_cause = MEI, trap_tval = 0
    Note over CSR: MPP <= old privilege, priv <= M, MPIE <= old MIE, MIE <= 0
    Note over FSM: pc <= trap_target, state stays FetchRequest
    FSM->>PMP: Next cycle: fetch PMP check at trap_target (M-mode)
    FSM->>Bus: Allowed fetch issues avm_read at trap_target (handler first instr)

    Note over Ext,Bus: Handler clears peripheral IRQ, then executes MRET (M-mode)
    FSM->>CSR: [Execute] mret_valid = 1 (mret_target = mepc, in range & aligned)
    Note over CSR: priv <= old MPP, MPP <= U, MIE <= old MPIE, MPIE <= 1
    Note over FSM: pc <= mepc, state <= FetchRequest
    FSM->>PMP: Fetch PMP check at mepc under restored privilege
    FSM->>Bus: Next cycle: FetchRequest issues avm_read at mepc
```

---

## 6. Explicit Non-Goals and Scope Boundaries

- No Supervisor mode, virtual memory/`satp`, `sfence.vma`, or trap delegation
  (`medeleg`/`mideleg`).
- No OS process model, syscall dispatcher, or scheduler in this milestone; CPL
  reduction is a hardware mechanism available to future software.
- PMP confines only the RV64IM core's Avalon-MM master. The HPS's separate
  Avalon-MM path into shared BRAM and HPS peripherals is outside PMP scope.

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Avalon-MM Memory Unit and Bus Contract](./avalon-memory-unit.md)
- [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md)
- [Memory & Interrupt Map](../architecture/memory-and-irq-map.md)
- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
