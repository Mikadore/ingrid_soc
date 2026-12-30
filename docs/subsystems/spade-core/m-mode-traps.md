# 18 — M-mode trap/interrupt MVP: interface and verification contract

> [!NOTE]
> **Current CSR & privilege extensions:** This document preserves the initial
> M-mode trap/interrupt MVP contract. The active core (`src/csr.spade`,
> `src/pmp.spade`, `src/main.spade`) now extends it with **M/U privilege
> modes**, **8-entry PMP** (`0x3A0` `pmpcfg0`, `0x3B0`–`0x3B7` `pmpaddr0..7`),
> **`0x301` `misa`** (`0x8000_0000_0010_1100` = RV64 + I + M + U, MRW with
> writes legally ignored), **Machine Information CSRs** (`0xF11`
> `mvendorid = 0`, `0xF12` `marchid = 0`, `0xF13` `mimpid = 0x0000_0000_0001_0000`,
> `0xF14` `mhartid = 0`, `0xF15` `mconfigptr = 0`, all MRO), and RISC-V
> **read-only CSR write-trap enforcement** (`csr[11:10] == 2'b11 &&
> write_enabled` → Illegal Instruction cause 2). For the authoritative current
> CSR/privilege/PMP contract, see
> [Machine/User CSR Unit, Exceptions, PMP, and Interrupts](../../core-overview/csr-and-traps.md).

Status: **implementation contract, written before coding**. This document is
the single agreed contract for the exploratory single-hart RV64I M-mode
trap/interrupt MVP in the Spade core. It deliberately does **not** claim full
RISC-V privileged-specification coverage.

## 1. Scope and non-goals

In scope: RV64I base integer execution (32-bit instructions, physical fetch and
data addresses constrained to `ADDR_WIDTH=32`), single hart, M-mode only from
reset, the eight machine CSRs listed in §5, Zicsr operations, `MRET`, synchronous
traps for the causes in §7, and the three existing machine interrupt inputs.

Explicitly out of scope (must trap as illegal instruction or remain unsupported
as stated, never silently invented):

- S-mode, U-mode, delegation (`medeleg`/`mideleg`), privilege-stack/MPRV/TVM/
  TW/TSR semantics, virtualization/VM, PMP/MMU, caches, Linux;
- NMI, a full interrupt controller, PLIC claim/complete, timer devices, or any
  invented HPS/Platform Designer IRQ or CDC assignment. The core inputs
  `irq_software`, `irq_timer`, `irq_external` are synchronous, active-high,
  level-sensitive pending signals in the core clock domain; CDC, if needed,
  belongs outside the core;
- M/A/F/D/C extensions, `FENCE.I`, WFI, SRET, and every other encoding not
  already accepted by `src/decode.spade` (except that MRET and the six Zicsr
  encodings, already decoded as `System`/`SystemOp`, are now implemented);
  **update:** WFI is now implemented too (docs/19 section 5, this document's
  WFI exclusion is superseded there);
- bus-error reporting: Avalon-MM has no error response, so an interconnect
  decode/timeout error is not observable by the core;
- a non-architectural halt instruction/CSR. No instruction exists whose
  architectural meaning is "stop". `HaltReason`/halt-on-fault execution is
  retired; see §9 for the simulation completion convention and the retained
  compatibility ports;
- full CSR WARL/privilege conformance beyond the field masks and access rules
  in §5; writes to `mcause`/`mtval` accept arbitrary 64-bit data and are not
  checked against implemented cause codes.

## 2. Components, ownership, and build integration

```text
+--------------------------- ingrid_spade_core (src/main.spade) -----------+
|  decode/regfile/ALU + CoreState FSM + Avalon adapter (memory_unit)       |
|                                                                          |
|   Execute/Compute/Data/Fetch decision + trap selection                   |
|        | csr_check/commit, trap_valid/cause/pc/tval, mret_valid           |
|        v                                                                 |
|   ingrid_machine_csr (src/csr.spade): CSR storage/read/write, WARL masks, |
|   trap-entry/MRET updates, mip/mie pending priority, trap vector target   |
+--------------------------------------------------------------------------+
```

- **Orchestrator** owns this contract, `docs/`, `build.py`, Bender/build wiring,
  the GHRD wrapper/bring-up integration compatibility, review, and integration.
- **Spade implementation agent** owns only files under `src/`. Expected edits:
  `src/csr.spade` (new), `src/common.spade` (only if shared constants/types are
  needed), `src/main.spade`. `src/decode.spade`, `src/memory_unit.spade`,
  `src/alu.spade`, and `src/regfile.spade` stay behavior-compatible unless a
  concrete interface need is reported and the contract is updated first.
- **Verification agent** owns `sim/test/` Cocotb benches/harness and `sim/ref/`
  reference integration. It must not edit `src/`, `build.py`, or `Bender.yml`;
  it reports required build/test declarations to the orchestrator.

Build wiring (orchestrator): add `src/csr.spade` to `SpadeConfig.sources` in
`build.py`; the existing `ingrid_spade_core` fileset/Bender target continues to
consume `build/spade.sv`. Add a flattened CSR component fileset
`ingrid_spade_csr_dut` consuming the same `build/spade.sv` and Bender target
`ingrid_spade_core`, and register `("test_spade_csr", "ingrid_spade_csr_dut")`
in `spade_tests`. Existing `spade_test_support_files` remain sufficient for
core tests; add new support modules only if the verification agent creates
them. Never write generated copies under `src/`; do not run `swim clean`
without documenting that it wipes the shared `build/` directory.

## 3. Exact entities and flattened DUT ports

Widths are literal (`uint<64>`, `uint<32>`, `uint<12>`, `uint<5>`, etc.).
`SystemOp` is the existing enum in `src/common.spade` (indices 0..9 unchanged:
`None`, `Ecall`, `Ebreak`, `Mret`, `CsrReadWrite`, `CsrReadSet`,
`CsrReadClear`, `CsrReadWriteImmediate`, `CsrReadSetImmediate`,
`CsrReadClearImmediate`). `HaltReason` keeps its existing declaration order
(indices 0..7) for shell compatibility.

### 3.1 Production CSR entity (`src/csr.spade`)

```spade
pub struct MachineCsrResult {
    csr_read_value: uint<64>,
    csr_illegal: bool,
    interrupt_pending: bool,
    interrupt_cause: uint<64>,
    trap_target: uint<64>,
    mret_target: uint<64>,
    mstatus: uint<64>,
    mtvec: uint<64>,
    mepc: uint<64>,
    mcause: uint<64>,
    mtval: uint<64>,
    mie: uint<64>,
    mip: uint<64>,
    mscratch: uint<64>,
}

pub entity ingrid_machine_csr(
    clk: clock, rst: bool,
    csr_check: bool, csr_commit: bool, csr_op: SystemOp,
    csr_address: uint<12>, csr_source: uint<64>, csr_source_field: uint<5>,
    csr_rd: uint<5>,
    trap_valid: bool, trap_cause: uint<64>, trap_pc: uint<64>,
    trap_tval: uint<64>,
    mret_valid: bool,
    irq_software: bool, irq_timer: bool, irq_external: bool,
) -> MachineCsrResult
```

Semantics of the request pins:

- `csr_check`: asserted by the core in Execute for a decoded CSR instruction
  (one of `SystemOp` indices 4..9). It is a combinational query only; it never
  changes state. `csr_illegal` and `csr_read_value` are valid when
  `csr_check` is high. When `csr_check` is low, `csr_illegal=false` and
  `csr_read_value=0`. `csr_read_value` is also exactly `0` whenever
  `csr_illegal=true`, and combinational query outputs remain responsive to
  inputs while `rst=1` (reset only suppresses clocked state transitions).
- `csr_commit`: asserted by the core in Execute only when the CSR instruction
  completes without a trap; it causes the CSR write (if any) on that rising
  clock edge. The core also writes `csr_read_value` to `rd` on that edge when
  `rd != x0`. `csr_commit` is only ever asserted together with `csr_check` and
  `!csr_illegal`.
- `csr_op`, `csr_address`, `csr_source_field` are the decoded CSR operation,
  12-bit CSR address and the raw `instr[19:15]` field (`rs1` address for
  register forms, `zimm` for immediate forms). `csr_source` is the `rs1`
  register value (regfile x0 reads as zero) for register forms; immediate
  forms **ignore `csr_source`** and use `zext(csr_source_field)` as the
  5-bit zero-extended source value.
- `csr_rd` is the encoded `rd` field; it controls CSRRW/CSRRWI read
  suppression in `csr_read_value` (no architectural read side effects exist
  beyond this observable zero).
- At most one of `trap_valid`, `mret_valid`, and `csr_commit` may be asserted
  by the core in a cycle. If tested illegally together, the CSR entity applies
  deterministic priority `rst > trap_valid > mret_valid > csr_commit`; none of
  the three has any effect while `rst` is high.

### 3.2 Flattened CSR component DUT (`src/csr.spade`)

`#[no_mangle(all)] entity ingrid_spade_csr_dut` has the exact same input ports,
in the order above (including `clk`, `rst`), and the following `inv` outputs,
one per `MachineCsrResult` field, in this order:

```text
csr_read_value: uint<64>      csr_illegal: bool
interrupt_pending: bool       interrupt_cause: uint<64>
trap_target: uint<64>         mret_target: uint<64>
mstatus: uint<64>             mtvec: uint<64>       mepc: uint<64>
mcause: uint<64>              mtval: uint<64>
mie: uint<64>                 mip: uint<64>          mscratch: uint<64>
```

`test_spade_csr.py` drives the inputs and reads these outputs; `SystemOp` enum
indices are the documented `sim/ref/reference.py` `SYSTEM_OP` mapping.

### 3.3 Core top (`src/main.spade`)

`#[no_mangle(all)] entity ingrid_spade_core` keeps the **exact existing port
names, types, widths and order** so the GHRD wrapper, bring-up simulation top
and archived differential top remain buildable:

```text
clk: clock, rst: bool
avm_waitrequest: bool
avm_readdata: uint<64>
avm_readdatavalid: bool
irq_software: bool, irq_timer: bool, irq_external: bool
dbg_addr: uint<5>
avm_address: inv uint<32>, avm_read: inv bool, avm_write: inv bool
avm_writedata: inv uint<64>, avm_byteenable: inv uint<8>
halt: inv bool, halt_reason: inv HaltReason, halt_pc: inv uint<64>
dbg_value: inv uint<64>
```

Meanings changed by this contract:

- `irq_software`, `irq_timer`, `irq_external` are now consumed as described in
  §6.
- The legacy `halt`, `halt_reason`, `halt_pc` outputs are **inactive
  compatibility ports**: `halt=false`, `halt_reason=HaltReason::None`,
  `halt_pc=0` every cycle (including reset and while trapping). They are not
  a completion indication. The GHRD/bring-up shell still elaborates; its old
  halt status will not assert under the trap MVP (orchestrator updates the
  bring-up test/documentation to use the §9 completion convention).
- `dbg_addr`/`dbg_value` remain an asynchronous architectural register-file
  read port (x0 reads zero) in every state, including trap handling.

### 3.4 Core internal CSR connection and state

Core state enum: `FetchRequest, FetchResponse, Execute, Compute, DataRequest,
DataResponse` (the old `Halt` state is removed). The existing split
`Execute` (decode + operand/context capture) / `Compute` (registered ALU
evaluation and commit) is preserved for ALU/branch/jump/load/store/FENCE
instructions. ECALL/EBREAK/illegal/CSR/MRET are resolved in `Execute` (no
`Compute` cycle). The core instantiates one `ingrid_machine_csr` and drives:

- `csr_check = executing && (decoded.system_op is one of the six CSR ops)`;
- `csr_source = rs1` (the regfile read value; x0 is zero), `csr_source_field =
  decoded.rs1`, `csr_address = decoded.csr_address`, `csr_op =
  decoded.system_op`, `csr_rd = decoded.rd`;
- `csr_commit` only for a successful CSR commit as defined in §5/§7;
- one-cycle `trap_valid`/`trap_cause`/`trap_pc`/`trap_tval` on the clock edge
  that redirects to the handler, and `mret_valid` only for a valid MRET commit;
- the three IRQ inputs;
- uses `csr_read_value`, `csr_illegal`, `interrupt_pending`,
  `interrupt_cause`, `trap_target`, `mret_target`.

## 4. Avalon-MM and precise transaction rules (unchanged)

The core keeps the existing single-master Avalon-MM contract: 32-bit word
address (bits [2:0] of the word address are zero; byte lanes selected by
address bits [2:0] through `byteenable`/shifted write data), 64-bit data, one
command at a time, `waitrequestAllowance=0`, commands and payload held stable
while `waitrequest` is high, reads accepted on the edge `read && !waitrequest`
with `readdatavalid` on the same or any later edge, writes committed when
`write && !waitrequest` is accepted (one response is still generated locally
for stores by the adapter). The adapter keeps its data-over-fetch arbitration
and response buffering; reset requires the slave/interconnect to discard
in-flight read responses.

Precise-retirement rules preserved/added for traps:

- No trap entry or interrupt redirection issues an Avalon command on that
  clock edge. Fetch commands are gated off when an interrupt/trap is taken in
  `FetchRequest`; no data request is emitted for an out-of-range access.
- A misaligned load/store never emits an Avalon command: the adapter accepts
  the core request, returns a local fault in the Issue state (no
  `avm_read`/`avm_write`), and the core consumes that response in
  `DataResponse` and traps there. An out-of-range data address traps in
  `DataRequest` before the request is handed to the adapter, so no command is
  emitted.
- A faulting instruction never partially commits: no register write, no store
  byte enable, no PC sequential update, and no link-register write before a
  trap is detected; the trap entry instead writes `mepc`/`mcause`/`mtval` and
  `mstatus` and sets PC to the handler. A taken branch/jump with a bad target
  does not write its link register.
- A trap from `FetchResponse` or `DataResponse` consumes exactly the buffered
  response that was presented (the core readiness is asserted in that state),
  so the adapter returns to `Idle` on the same edge; no response is lost or
  duplicated. A trap from `DataRequest` with an out-of-range address leaves
  the adapter idle (request not accepted).
- While waiting in `FetchResponse`, `DataRequest`, or `DataResponse`, the core
  holds all request context in registers (`prepared`/`instruction`/`pc`), so
  commands and payloads stay stable through arbitrary `waitrequest` stalls and
  delayed/same-edge read responses. Interrupts are never sampled mid
  transaction; they are sampled only at the next `FetchRequest` boundary.
- Reset synchronously clears the FSM, PC, instruction, prepared context and
  all CSRs (§5), suppresses Avalon commands, and clears the legacy status
  outputs. Any outstanding read response is the slave's reset responsibility.

## 5. CSR map, access rules, resets and updates

Implemented CSR addresses (all others are unsupported and trap as illegal
instruction on any CSR instruction, including zero-source/`rd=x0` forms):

| Addr | Name | Implemented fields / read value | Reset | Writes |
|---:|---|---|---|---|
| `0x300` | `mstatus` | bits 12:11 `MPP` fixed `3` (M-mode); bit 7 `MPIE` RW; bit 3 `MIE` RW; all other bits RAZ/WI. Read = `0x1800 | (mpie<<7) | (mie<<3)` | `0x0000000000001800` | only bits 7 and 3 stored; MPP/others ignored |
| `0x304` | `mie` | bits 11 `MEIE`, 7 `MTIE`, 3 `MSIE` RW; all other bits RAZ/WI | `0` | `source & 0x888` |
| `0x305` | `mtvec` | base bits 63:2 RW; mode bits 1:0 WARL: `0` direct, `1` vectored; writes of mode `2`/`3` read back as `0` (direct). Read = base \| mode | `0` (base 0, direct) | `base=source & ~3`; `mode = (source[1:0]==1) ? 1 : 0` |
| `0x340` | `mscratch` | full 64-bit RW | `0` | `source` |
| `0x341` | `mepc` | bits 63:2 RW; bits 1:0 read zero and ignore writes (4-byte aligned) | `0` | `source & ~3` |
| `0x342` | `mcause` | full 64-bit RW (store/readback; no cause validation) | `0` | `source`; trap writes full mcause |
| `0x343` | `mtval` | full 64-bit RW | `0` | `source`; trap writes tval |
| `0x344` | `mip` | read-only live view: bit 3 = `irq_software`, bit 7 = `irq_timer`, bit 11 = `irq_external`; all other bits 0 | live; with IRQs low = `0` | all writes ignored (CSR address itself is supported and does not trap) |

`mip` is not a stored register; a read samples the current input pins
combinationally. `mip` writes never trap and never change the live view.
`mstatus.MPP` is fixed to M-mode (`3`) because only M-mode exists; MRET/trap
entry leave/restore it as M (the only supported mode).

### 5.1 Zicsr operations and zero-source/`rd=x0` rules

Source value: register forms use `csr_source` (x0 reads zero); immediate forms
use `zext(csr_source_field)` (5-bit `zimm`). Read/write rules:

| Op | `csr_read_value` (old CSR read into rd) | CSR write |
|---|---|---|
| `CSRRW` | old value unless `rd == x0`, in which case output `0` and no read is performed | always writes `source` (even if `rd==x0` or source is zero) |
| `CSRRWI` | same as CSRRW using `rd` and `zimm` | always writes `zext(zimm)` |
| `CSRRS` | old value (always read; even if `rd==x0`) | if `csr_source_field != 0`: `old \| source`; if the encoded field is x0: no write |
| `CSRRC` | old value (always read) | if `csr_source_field != 0`: `old & ~source`; if encoded field is x0: no write |
| `CSRRSI` | old value (always read) | if `zimm != 0`: `old \| zext(zimm)`; if `zimm==0`: no write |
| `CSRRCI` | old value (always read) | if `zimm != 0`: `old & ~zext(zimm)`; if `zimm==0`: no write |

All CSR operations use full 64-bit values/bitwise complement. `csr_illegal` is
true whenever `csr_check` is high and the op is not one of the six CSR ops or
`csr_address` is not in the table; this is checked before read/write
suppression, so any access to an unsupported address (even CSRRS rs1=x0 or
CSRRW rd=x0) traps with cause 2. On illegal access: no CSR changes, no register
write, and `csr_read_value` is exactly `0`.

Core writeback for a successful CSR op in Execute: write `csr_read_value` to
`decoded.rd` only if `decoded.rd != 0` (`decoded.writes_rd` is format-level);
the rd==x0 rule only suppresses the architectural write (the CSR write and
PC=PC+4 still occur). No read side effects exist beyond returning the old
value and the CSRRW[I] rd==x0 suppression noted above.

### 5.2 Trap entry and MRET CSR updates

On a `trap_valid` rising edge, atomically with PC ← `trap_target` and state ←
`FetchRequest`:

- `mstatus`: `MIE <= 0`, `MPIE <= old MIE`, `MPP=3` (unchanged fixed);
- `mepc <= trap_pc & ~3`;
- `mcause <= trap_cause` (full 64-bit value including bit 63 for interrupts);
- `mtval <= trap_tval`;
- `mtvec`, `mie`, `mip`, `mscratch`, all other bits unchanged.

On a valid `mret_valid` rising edge, atomically with PC ← `mret_target` and
state ← `FetchRequest`:

- `mstatus`: `MIE <= old MPIE`, `MPIE <= 1`, `MPP=3`;
- `mepc`, `mcause`, `mtval`, `mtvec`, `mie`, `mip`, `mscratch` unchanged;
- no integer register write and no link write.

`mret_target = current mepc` (already 4-byte aligned). A trap entered for a
synchronous exception at the MRET instruction itself (when `mret_target` is
invalid) uses the normal trap-entry writes above and does **not** apply the
MRET `mstatus` update. `trap_target` is computed combinationally from the
current (pre-trap) `mtvec` and the supplied `trap_cause`:

```text
base = mtvec & 0xFFFFFFFFFFFFFFFC
mode = mtvec[1:0]
if mode == 1 and trap_cause[63] == 1:
    trap_target = trunc64(base + 4 * (trap_cause & 0x7FFFFFFFFFFFFFFF))  // 64-bit wrap; implemented codes 3, 7, 11
else:
    trap_target = base
```

Trap-target arithmetic is full 64-bit wrapping/truncation and uses the
pre-trap `mtvec` and supplied `trap_cause`. Synchronous exceptions always use
`base` even in vectored mode. `trap_target` is a full 64-bit value; if it is
outside the 32-bit physical fetch space or not 4-byte aligned, the following
`FetchRequest` takes an instruction address/access fault (possible trap loop if
`mtvec` itself is invalid; not recoverable in this MVP and explicitly
documented).

## 6. Pending/enable semantics and interrupt selection

`mip` bits are the live synchronous level inputs; no edge latch exists in the
core. `mie` has only bits 3/7/11 WR. Global enable is `mstatus.MIE` (bit 3).

- `interrupt_pending = mstatus.MIE && ((mie & mip) != 0)`.
- `interrupt_cause` priority among simultaneously pending and individually
  enabled interrupts: **machine external (MEI, code 11) > machine software
  (MSI, code 3) > machine timer (MTI, code 7)**; the returned value when any
  `(mie & mip)` bit is set is `0x8000000000000000 | code`, otherwise `0`.
  `interrupt_cause` is valid combinationally regardless of `csr_check`/
  `trap_valid`, and is independent of global `mstatus.MIE`: it is the encoded
  priority-selected pending cause whenever `(mie & mip) != 0`; only
  `interrupt_pending` is gated by `mstatus.MIE`.
- Per-source enables: `irq_software` needs `mie.MSIE` bit 3 and
  `mstatus.MIE`; `irq_timer` needs `mie.MTIE` bit 7 and `mstatus.MIE`;
  `irq_external` needs `mie.MEIE` bit 11 and `mstatus.MIE`. With global
  `mstatus.MIE=0` no interrupt is taken regardless of pending/enables.
- Sampling point is **only** the `FetchRequest` state at the instruction
  boundary before issuing a fetch. `irq_*` must be held asserted across the
  clock edge where that sampling/redirect occurs (level-sensitive; a pulse
  that begins and ends entirely within `FetchResponse`/`Execute`/`Compute`/
  `DataRequest`/`DataResponse` and is low at the next `FetchRequest` is not
  recorded; integration must hold or latch pending levels externally). An
  eligible interrupt in `FetchRequest` takes priority over the fetch-address
  check and over issuing a fetch command; on that edge `mcause=interrupt_cause`,
  `mepc=pc` (the next instruction address at the boundary), `mtval=0`,
  `pc=trap_target`, `state=FetchRequest`, no fetch command is issued, and
  `mstatus.MIE` becomes 0. The handler fetch begins on the following clock.
- Because sampling is at the boundary, a synchronous exception from the
  instruction currently in `FetchResponse`/`Execute`/`Compute`/`Data*` always
  wins over a pending interrupt (it is never sampled mid-instruction). If a
  load/store completes successfully with an IRQ pending, it retires
  (register/PC update, no lost command) and the interrupt is taken at the next
  `FetchRequest` with `mepc=PC+4`. If the current instruction traps
  synchronously, that trap's cause is recorded and trap entry clears MIE;
  pending remains masked until software re-enables it (e.g. via MRET/CSR).
- MRET restores `MIE` on the edge that sets PC to `mepc`; if a pending enabled
  interrupt is still high at the next `FetchRequest`, it is taken there with
  `mepc = mret_target` (architectural RISC-V behavior). A CSR write that sets
  `mstatus.MIE=1` or writes `mie`/`mtvec` takes effect on its commit edge; the
  next `FetchRequest` sees the new state.

## 7. Trap causes, `mtval`, `mepc`, priority and timing

`mcause` full value = `(1 << 63) | code` for interrupts; synchronous causes
have bit 63 = 0. Implemented synchronous causes:

| Code | Cause | Trigger in this core | `mepc` | `mtval` |
|---:|---|---|---|---|
| 0 | Instruction address misaligned | taken branch/JAL/JALR target with `(target & 3) != 0` (JALR clears bit 0 first; `mtval` is the bit-0-cleared target); defensive fetch address misaligned and defensive MRET target misaligned (mepc masks low bits, so these fetch/MRET paths are architecturally unreachable, not test-only ports) | trapping instruction PC (or boundary PC for fetch-side) | full 64-bit offending target/PC; for JALR the bit-0-cleared target |
| 1 | Instruction access fault | taken branch/JAL/JALR target outside 32-bit physical space (`target >> 32 != 0`); next sequential PC `pc+4` outside 32-bit space for ALU/FENCE/CSR/load/store/untaken branch; fetch address outside 32-bit at `FetchRequest` or adapter fetch fault in `FetchResponse`; MRET target outside 32-bit (reachable via writing `mepc` above the physical range) | trapping instruction PC (or boundary PC for fetch-side) | full 64-bit offending target / `pc+4` / fetch PC; for MRET the full current `mret_target` |
| 2 | Illegal instruction | decode `Illegal` (unsupported encoding, M/A/F/... extension, WFI/SRET/FENCE.I/etc.); unsupported CSR address/op via `csr_illegal` | faulting instruction PC | zero-extended raw 32-bit instruction word (`{32'b0, instr}`) |
| 3 | Breakpoint | `EBREAK` encoding | EBREAK PC | `0` |
| 4 | Load address misaligned | valid load with address in 32-bit range but not naturally aligned (adapter local fault; no bus command) | load PC | full 64-bit effective address (`alu.result`) |
| 5 | Load access fault | valid load effective address outside 32-bit physical space (detected before adapter request; no bus command) | load PC | full 64-bit effective address |
| 6 | Store address misaligned | valid store with address in range but misaligned (adapter local fault; no bus command) | store PC | full 64-bit effective address |
| 7 | Store access fault | valid store effective address outside 32-bit physical space (detected before adapter request; no bus command) | store PC | full 64-bit effective address |
| 11 | Machine ECALL | `ECALL` encoding | ECALL PC | `0` |

Implemented interrupt causes (`mcause = 0x8000000000000000 | code`): code 3
machine software, code 7 machine timer, code 11 machine external. Their
`mepc` is the boundary PC and `mtval=0`.

Precise priority/timing by state:

1. **FetchRequest**: reset suppress; else eligible interrupt (§6) > defensive
   fetch address misaligned (cause 0) > fetch address out-of-range (cause 1) >
   issue fetch. A trap here sets PC to `trap_target` and emits no command.
2. **FetchResponse**: wait for `fetched`; if `fetch_fault` → cause 1 with
   `mepc=pc`, `mtval=pc` (consuming the response); otherwise latch instruction
   and enter `Execute`. Interrupts not sampled here.
3. **Execute**: decoded `Illegal` → cause 2; `ECALL` → 11; `EBREAK` → 3;
   otherwise `MRET`: check target alignment then range (cause 0 then 1) or
   commit `mret_valid` (PC=mepc, state FetchRequest); otherwise CSR op: first
   `csr_illegal` (cause 2) overrides any next-PC fault, then next sequential
   PC range check (cause 1, `mtval=pc+4`) before commit, otherwise
   `csr_commit`, optional rd write, PC=pc+4, state FetchRequest. Normal
   ALU/load/store/branch/jump/FENCE instructions capture `prepared` and enter
   `Compute`; no normal instruction traps in Execute except illegal/system.
4. **Compute**: ALU evaluated on registered operands. For a taken branch/JAL/
   JALR: target alignment (cause 0) then target 32-bit range (cause 1); on
   fault no link write/no PC update/no commit. For untaken branch: next-PC
   range check (cause 1). For ALU/FENCE and loads/stores: require `pc+4` in
   32-bit range; failure → cause 1 before any side effect (`mtval=pc+4`). CSR
   next-PC checking is completed in Execute (§7 item 3). Valid ALU/FENCE/
   branch commits register/PC and returns to FetchRequest; valid load/store
   enters DataRequest with PC held at the instruction. JAL/JALR with valid
   target commits full 64-bit link `pc+4` (may be `0x1_0000_0000` at
   `0xFFFFFFFC`), PC=target, no next-PC check on the sequential value.
5. **DataRequest**: if full effective address out of 32-bit range → cause 5
   (load) or 7 (store), `mtval=alu.result`, no request/command; else assert
   data request and wait for adapter acceptance → DataResponse. Interrupts
   not sampled.
6. **DataResponse**: wait for `data_done`; if `data_fault` → cause 4 (load) or
   6 (store), `mtval=alu.result` (effective address), consuming the local
   fault response, no rd/PC update; otherwise load writes rd and load/store
   PC=pc+4, state FetchRequest (then interrupts may sample at the boundary).
7. **Trap entry edge** (from any state): CSR entity applies §5.2 updates,
   PC ← `trap_target`, state ← `FetchRequest`; no Avalon command, no
   architectural register write from the faulting instruction, no link write.
   Handler fetch begins next `FetchRequest`; if that fetch faults, the normal
   fetch/address rules apply again.

## 8. FENCE, FENCE.I, and reset

`FENCE` requests a platform ordering barrier (`order_req`) and retires only
after the wrapper has completed low-bus readbacks and drained dirty DDR banks.
`FENCE.I` (`Zifencei`) additionally asserts `fence_i_req` so the wrapper also
invalidates `ingrid_cache_l1_v0`, and clears the core-local `Zalrsc`
reservation on commit. Both remain subject to the sequential-PC range check
before commit.

Reset is synchronous active-high, reset privilege is M-mode (MPP fixed M), PC=0,
state=FetchRequest, register file zero, CSRs at §5 reset values, and
no Avalon read/write asserted during reset. After reset deasserts, MIE=0 so
interrupts cannot be taken before software enables them; the first fetch is
address 0. An outstanding response across reset remains the external memory
system's responsibility (`docs/12`).

## 9. Simulation completion convention (retire EBREAK-as-success)

Architecturally, EBREAK/ECALL/faults **always enter the trap handler**; none is
a successful terminal instruction. Core RTL has no halt/exit instruction and
the legacy `halt` ports stay inactive (§3.3). Completion for cocotb is a
testbench-level mailbox convention:

- A directed core test program ends by performing an accepted store to a
  testbench-selected completion mailbox address (default `0x000007F0`,
  aligned, using `sd x0, 0x7F0(x0)`; tests may pass a different
  `completion_address` and/or pointer-built mailbox store). Note `0x7F0` is
  not guaranteed outside every test's code region (e.g.
  `branch_offset_boundaries` places filler code across it); an accepted
  mailbox write terminates the run after all preceding fetches, so a
  write-after-use overlap is harmless, and a test that cares may override the
  address. The store itself is an ordinary architectural store. The harness
  steps until the slave model accepts a write touching the configured
  completion address (or a bounded cycle budget expires), then **immediately**
  stops stepping and reads registers via `dbg_addr`/`dbg_value` and inspects
  memory/writes/commands; completion is observed at write acceptance, before
  the core consumes the store's local adapter response or advances PC, so
  tests must not expect post-mailbox PC updates or further traffic. Mailbox
  and handler-log writes appear in the final `writes` list; fault tests that
  assert absence of forbidden writes must account for them. The harness
  **never** calls EBREAK/ECALL or any trap "successful halt"; tests that need
  a handler may have the handler write the mailbox and/or a recorded
  `mcause`/`mepc` value to memory.
- All `sim/test/test_ingrid_spade_core.py` programs and the QEMU differential
  programs must be converted to this convention. New whole-core coverage may
  be split into `sim/test/test_ingrid_spade_traps.py` and
  `sim/test/test_ingrid_spade_interrupts.py` (both DUT `ingrid_spade_core`;
  orchestrator registers them in `spade_tests`). For QEMU user-mode
  differential programs (`sim/ref/rv64_programs.py`) the concrete mailbox is
  `0x27F0`: after the 31 dump stores and the exit `a7/a0` setup, insert
  `sd x0, -16(x30)` while the dump pointer `x30=0x2800`, before the Linux exit
  `ECALL`; `generate()` returns `mailbox_address=0x27F0` and the harness stops
  the core on that write. This address is inside the writable ELF data segment
  (`0x2000..0x2FFF`), disjoint from body data (`<=0x2700`) and the dump region
  (`0x2800..0x28F8`), does not alter any register, and preserves the
  `first_dump_pc` state comparison; QEMU still exits via its ECALL after the
  store while the core stops at the mailbox before that ECALL traps.
- `test_ingrid_bringup_core.py` switches to mailbox detection for its
  program-completion check. The orchestrator updates
  `sw/rv64-bringup/program.S` and the bench's `FIRMWARE_WORDS` coherently:
  success path stores the mailbox (e.g. `sd x0, 0x7F0(x0)`) and then loops;
  failure path stores its failure marker (`0x408`) and loops, never writing
  the mailbox; no EBREAK is used for completion. The GHRD/`ingrid_bringup`
  legacy halt registers remain compatibility shell state and must stay
  inactive (0) with the trap core; tests assert that status remains
  inactive, and `docs/12`/`docs/15` document the compatibility update. No
  SD-card or hardware programming is part of any test.

## 10. Verification contract (Verification agent)

All benches run under the existing Cocotb runner (Verilator and Questa where
available; report a Questa license blocker instead of substituting). Use
independent directed expected-state tests; QEMU system-mode is **not**
claimed as a validated privilege reference unless actually validated first
and documented. Existing user-mode QEMU differential RV64I coverage continues
for unprivileged instructions via the §9 mailbox stop.

Required coverage:

1. **Standalone CSR DUT** (`test_spade_csr.py`, `ingrid_spade_csr_dut`):
   reset values and field readback/WARL masks for every CSR; every supported
   address; unsupported addresses/ops illegal (including zero-source and
   rd=x0 forms) with no state change; all six CSR instructions register and
   immediate, `rd=x0` read suppression/writeback, encoded source-field zero
   write suppression vs CSRRW zero write; transfer of arbitrary 64-bit values
   and masking for mstatus/mie/mtvec/mepc; mtvec direct/vectored and mode 2/3
   coercion; mip live/RO/WI; mie per-source/global pending rules; simultaneous
   IRQ priority; interrupt cause values; direct/vectored trap target; trap
   entry CSR updates; MRET CSR/target updates; reset.
2. **Whole-core directed suite** (`test_ingrid_spade_core.py` updated, plus
   `test_ingrid_spade_traps.py`/`test_ingrid_spade_interrupts.py` as needed,
   reported to orchestrator): existing RV64I coverage preserved including the
   extra `Compute` cycle, plus every black-box reachable synchronous trap cause
   in §7 with `mcause`, `mepc`, `mtval`, handler redirected PC and
   handler-observable state; ECALL/EBREAK enter handler (never halt); illegal
   encodings and unsupported CSRs; misaligned/out-of-range loads/stores issue
   no forbidden bus command and have no rd/PC/store side effects;
   sequential-PC/next-PC and branch/jump/MRET target faults; `mtvec` direct and
   vectored behavior: synchronous exceptions always use `base` in both modes,
   interrupt vectors use `base + 4*code` only in vectored mode; CSR read/write
   through real instructions including rd=x0/zero-source; MRET restoring
   interrupt state and returning to `mepc`; programs whose trap handler logs
   CSRs/state, fixes causes if needed, and returns via MRET (including returning
   to a continued program); FENCE behavior; reset. Defensive `FetchRequest`
   misalignment, adapter `fetch_fault`, and misaligned MRET-target paths are
   architecturally unreachable given the masks/checks and have no test-only
   injection port; they are covered by standalone CSR/entity review, not by
   fabricated black-box core inputs. `reset_pc_zero_executes_zero_word_as_illegal`
   becomes a bounded reset/trap-loop observation (illegal at PC 0 with reset
   `mtvec=0` traps back to 0; do not wait for a mailbox).
3. **Interrupt suite**: each of the three `irq_*` sources with global
   `mstatus.MIE`/per-source `mie` enable matrices; simultaneous pending
   priority external > software > timer; interrupt during every core state
   (`FetchRequest`, `FetchResponse`, `Execute`, `Compute`, `DataRequest`,
   `DataResponse`) including while `waitrequest` stalls, delayed read
   responses, same-edge responses, and with load/store in flight; held vs
   deasserted level behavior; no lost/duplicated Avalon commands, no partial
   instruction retirement, `mepc` at the correct boundary, handler return via
   MRET and subsequent interrupt re-entry; trap-entry MIE masking and MRET
   restoration; interrupts disabled globally or per-source. Because the core
   exposes no FSM-state/PC port, state-at-IRQ-arrival cases are targeted by
   deterministic cycle/bus-event schedules (fetch command/response edges,
   completion states/stalls, data request/response latency); document each
   schedule in the bench and keep the core port list unchanged.
4. **Completion/timeouts**: every run is bounded by an explicit cycle limit;
   a timeout fails with transaction/state diagnostics; EBREAK/ECALL/trap are
   never accepted as a clean stop except when the test's expected trap asserts
   the handler path. Existing tests updated to §9.
   - **Archived SV twin**: the opt-in `archive_spade_sv` differential suite
     compares against the historical halt-on-fault SystemVerilog twin and is
     not expected to be behaviorally green under the trap MVP; it remains
     buildable via the retained inactive core halt ports, and stays outside
     `spade_tests` and default aliases. Only the updated active `spade_tests`
     benches are part of this MVP's verification claims.
5. **Regression**: existing decoder/ALU/regfile/memory component tests remain
   green (decode's documented CSR/MRET encodings unchanged); whole-core RV64I
   and QEMU user-mode differential suites remain green via mailbox completion;
   run `uv run pytest`, `uv run ingrid test spade --sim verilator` and
   `uv run ingrid test spade --sim questa` (or report exact blocker), lint/build
   checks; do not run `swim clean`. State which level was actually verified;
   no board/SD actions.

## 11. Spade implementation requirements (Implementation agent)

- Keep code readable and names/helpers clear; comment trap priority, CSR side
  effects, precise commit/non-retirement points and interrupt sampling
  boundaries directly at the logic. Preserve existing style and Bender/Swim
  module layout; no generated files under `src/`.
- Implement §3–§8 exactly; if any interface/ambiguity disagreement arises,
  report it to the orchestrator and update this contract before changing
  dependent code.
- Do not silently add nonstandard CSRs, hidden halt behavior, extra
  architectural state, or S/U/delegation logic. Report any compile/syntax
  adjustment needed to the entity/DUT port contract for contract update.

## 12. Implementation and verification evidence (post-coding)

Implemented in `src/csr.spade` (new) and `src/main.spade`; build filesets/tests
registered in `build.py`; `sw/rv64-bringup/program.S` updated to the §9
mailbox convention; documentation/verification benches updated under
`docs/`, `sim/ref/`, and `sim/test/`. No contract-forced interface change was
needed after the acknowledgement review.

Checks actually run on this branch (Verilator 5.054, Questa-Altera Starter
2025.2 with license present, QEMU user-mode 11.1.3/11.2.0):

| Check | Result |
|---|---|
| `uv run pytest` | 122 passed, 3 skipped (host skips unrelated to this MVP) |
| `uv run ingrid test spade --sim verilator` | all active modules pass: `test_ingrid_spade_core` 21, `test_ingrid_spade_traps` 19, `test_ingrid_spade_interrupts` 12, `test_spade_core_reference` 1 (8 QEMU seeds), `test_spade_csr` 10, `test_spade_alu`, `test_spade_regfile`, `test_spade_decode`, `test_spade_memory`, `test_ingrid_bringup_core` 3 |
| `uv run ingrid test spade --sim questa` | same active modules all pass (Questa license available) |
| `uv run ingrid test lint` | passes (existing RTL warnings only); requires `PERL5LIB=/home/linuxbrew/.linuxbrew/lib/perl5/5.44` for the host Linuxbrew Perl/Verilator wrapper in this environment |
| `uv run ingrid build spade` | succeeds; `build/spade.sv` regenerated with `ingrid_spade_core` and `ingrid_spade_csr_dut` |
| `uv run ingrid build firmware` | blocked: xPack RISC-V GCC missing (`toolchain/dl/riscv-gcc.tar.gz`); `sw/rv64-bringup/program.S` was updated but not reassembled by a toolchain; the bring-up core simulation uses the coordinated embedded words and passes |
| `swim clean` / SD card / hardware programming | not run |

Verification limits: QEMU system-mode is available in the environment but was
not validated/used as a privilege-capable M-mode reference; M-mode and
CSR/trap expectations are independent directed expected-state tests with the
contract-derived oracle. The opt-in archived SV-twin comparison remains
historical and outside the active `spade_tests` claims. The updated
bring-up firmware/status compatibility was verified in simulation only, not
on DE10-Nano hardware.
