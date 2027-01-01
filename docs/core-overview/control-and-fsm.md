# Control Unit and Top-Level FSM

**Sources:** `src/main.spade`, `src/common.spade`

The top-level entity `ingrid_spade_core` orchestrates variable-length 16-bit/32-bit instruction fetch (`RV64C`/`Zca`+`Zcb`+`Zcmop`), decompression and decode, register-file access, ALU/`Zicond`/`Zba`/`Zbb`/`Zbs`/MDU/atomic (`Zaamo`+`Zalrsc`) execution, `Zifencei` (`FENCE.I`) instruction coherence, `Zicbom` + `Zicboz` cache-block management/zeroing, non-faulting hints (`Zihintntl`/`Zicbop`/`Zihintpause`) and `Zimop`/`Zcmop` may-be-operations, memory transactions, M/S/U privilege with **integrated Bare/Sv39 virtual memory** (`src/mmu.spade`, `satp`, `SFENCE.VMA`) and `Zicntr`/`Zihpm` (0-mapped)/trap CSR updates, shared pre-bus PMP checks (for Sv39 PTW PTE loads as well as final-PA `FetchRequest`, `DataRequest`, and `CboCheck`), trap/interrupt delegation and redirection, and M/S-mode `WFI` sleep as a single-instruction, non-pipelined, in-order state machine. PMP state and the single shared precomputed matcher (`pmp_access_allowed_pa32`, `cmp30_entry`) are implemented in `src/pmp.spade` and consumed through `ingrid_machine_csr` outputs (`src/csr.spade`).

---

## 1. Entity Port Table (`ingrid_spade_core`)

`ingrid_spade_core` is annotated `#[no_mangle(all)]` so Swim emits flat SystemVerilog port names directly into `build/spade.sv`.

| Port | Direction | Spade Type | Width | Domain / Timing | Description |
|---|---|---|---:|---|---|
| `clk` | Input | `clock` | 1 | Core clock (`80 MHz` default) | Rising-edge synchronous clock (`core_pll.outclk0` in GHRD, configured via `build.py`). |
| `rst` | Input | `bool` | 1 | Synchronous, active-high | Clears FSM, `pc`, `fetched_r`, `prepared`, reservation, `sc_failed_r`, trap/CSR latches, regfile, CSRs, MDU, and memory adapter. |
| `avm_waitrequest` | Input | `bool` | 1 | Core clock | Avalon-MM stall signal (`waitrequestAllowance = 0`). |
| `avm_readdata` | Input | `uint<64>` | 64 | Core clock | 64-bit little-endian Avalon-MM read data bus. |
| `avm_readdatavalid` | Input | `bool` | 1 | Core clock | Qualifies `avm_readdata`; accepted on command-acceptance edge (latency 0) or later. |
| `irq_software` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine software interrupt (`mip.MSIP`, bit 3, cause 3). |
| `irq_timer` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine timer interrupt (`mip.MTIP`, bit 7, cause 7). |
| `irq_m_external` | Input | `bool` | 1 | Core clock, level-high | Synchronous machine external interrupt from PLIC Context 0 (`mip.MEIP`, bit 11, cause 11). |
| `irq_s_external` | Input | `bool` | 1 | Core clock, level-high | Synchronous supervisor external interrupt from PLIC Context 1 (ORed into `mip.SEIP` read view, bit 9, cause 9). |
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
| `amo_addr` | Output | `inv uint<32>` | 32 | Core clock | Registered `data_addr_r[31:0]` feeding `ingrid_spade_core_wrapper` for `amo_allowed` RAM checks and 32-byte-aligned `Zicbom` block addresses (`rs1 & ~31`) in `CboExecute`. |
| `halt` | Output | `inv bool` | 1 | Constant `false` | Inactive legacy compatibility port; always `false`. |
| `halt_reason` | Output | `inv HaltReason` | 3 | Constant `None` (`0`) | Inactive legacy compatibility port; always `HaltReason::None`. |
| `halt_pc` | Output | `inv uint<64>` | 64 | Constant `0` | Inactive legacy compatibility port; always `0`. |
| `dbg_value` | Output | `inv uint<64>` | 64 | Combinational | Asynchronous read value of `regs[dbg_addr]` (`x0` always reads `0`). |

> [!NOTE]
> Under the M/S/U-mode trap architecture, `ECALL`, `EBREAK`, S/U-mode privileged/illegal instructions, PMP-denied accesses, and all fault conditions latch into `TrapEntry` and enter the M-mode (or delegated S-mode) trap handler rather than halting the core. The `halt`, `halt_reason`, and `halt_pc` ports are preserved solely so existing GHRD and archived simulation wrappers continue to elaborate; `dbg_addr`/`dbg_value` remain fully active in every state.

---

## 2. Core Registers and Shared Enums

### Architectural and Microarchitectural Registers in `src/main.spade`

| Register | Type | Reset Value | Purpose |
|---|---|---|---|
| `state` | `CoreState` | `CoreState::FetchRequest` | Current top-level FSM state (27 variants, including `FetchTranslate`..`CboTranslate`, `CboZeroRequest`/`CboZeroResponse`, and `DataMisalignPmp`). |
| `pc` | `uint<64>` | `0u64` | Architectural 64-bit program counter; held constant during multi-cycle execution until commit or `TrapEntry`. |
| `pc_plus_2_r` / `pc_plus_4_r` / `*_in_range_r` | `uint<64>` / `bool` | `0u64` / `true` | Registered `pc + 2`, `pc + 4`, and 32-bit range flags captured in `FetchRequest` so Beat-2 continuation PMP checks and `seq_ok` in `Execute`/`Compute`/`MduRequest` reduce to 1-LUT FF muxes with zero 64-bit adders. |
| `fetched_r` / `fetch_lo_half_r` | `FetchedInstruction` / `uint<16>` | Zeroed (`length_bytes = 4`) / `0u16` | Registered raw/canonical instruction word and length (`2` or `4` bytes), plus Beat-1 low halfword for `(pc & 7) == 6` 2-beat straddles. |
| `prepared` | `PreparedExec` | Zeroed / `AluOp::ADD` / `None` / `false` | Execution context captured at the end of `Execute` and held stable through `Compute`, `CsrCommit`, `Data*`, `Cbo*`, and `Mdu*`. |
| `data_addr_r` | `uint<64>` | `0u64` | Effective data/atomic/CBO address registered on `Compute -> DataRequest` / `CboCheck`, decoupling `ingrid_alu` from the shared 30-bit PMP checker and `amo_allowed`. |
| `res_valid_r` / `res_addr_r` / `res_is_d_r` | `bool` / `uint<32>` / `bool` | `false` / `0u32` / `false` | Single-hart core-local `Zalrsc` (`LR`/`SC`) reservation state. |
| `amo_old_r` / `atomic_order_ready` / `sc_failed_r` | `uint<64>` / `bool` / `bool` | `0u64` / `false` / `false` | Latched `AMO` read value, pre-atomic barrier status, and registered failed-`SC` flag latched in `DataRequest` and committed in `AtomicOrderAfter` on `order_ack` (0 extra cycles; decouples `shared_pmp_ok` from `regfile`/`pc`/`minstret`). |
| `cbo_chunk_r` / `cbo_eff_op_r` | `uint<2>` / `uint<2>` | `0u2` / `0u2` | `Zicbom`/`Zicboz` 4 × 8-byte block chunk counter (used both for the 8 × 4-byte PMP granule scan in `CboCheck` and the 4 × 64-bit aligned `SD 0` stores in `CboZeroRequest`/`CboZeroResponse`) and resolved `Zicbom` effective op (`1 = Inval`, `2 = Clean`, `3 = Flush`). |
| `trap_cause_r` / `trap_tval_r` / `trap_epc_r` | `uint<64>` × 3 | `0u64` | Latched trap descriptor applied in the 1-cycle `TrapEntry` state, decoupling PMP/ALU/IRQ from CSR delegation and 64-bit `mtvec`/`stvec` vector addition. |
| `csr_old_r` / `csr_wdata_r` / `csr_wen_r` | `uint<64>` / `uint<64>` / `bool` | `0u64` / `0u64` / `false` | Latched CSR readback, RMW write value, and write-enable applied in `CsrCommit` (`direct_write_valid`). |
| `in_mmu_translate_r` / `pmp_core_g_r` / `pmp_hi_one_r` / `pmp_two_g_r` / `pmp_is_m_r` / `pmp_access_r` / `pmp_misalign_step_r` | `bool` / `uint<30>` / `bool` × 3 / `PmpAccess` / `bool` | `false` / `0` / `false` / `false` / `true` / `Fetch` / `false` | Pre-registered PMP inputs updated on state transitions; `pmp_core_g_r` directly shadows `mmu.ptw_addr_next` on `mmu.ptw_addr_update_en` so `pmp_access_allowed_pa32` reads pure FFs with **zero** combinational mux ahead of the PMP matcher (0 extra cycles on aligned accesses); `pmp_misalign_step_r` drives sequential multi-granule scans in `DataMisalignPmp`. |
| `pa_pbmt_r` | `uint<2>` | `0u2` | Latched `Svpbmt` page-based memory type (`00 = PMA`, `01 = NC`, `10 = IO`) from `mmu.rsp_pbmt`, passed into `ingrid_spade_memory_core` (`PendingCmd.avm_pbmt` → registered core sideband `avm_pbmt[1:0]`). |

`ingrid_machine_csr` (`src/csr.spade`) holds the architectural current-privilege register `priv_r` (`M=3`, `S=1`, `U=0`, reset `M`), `mstatus`/`sstatus` (including `TSR`/`TW`/`TVM`/`MXR`/`SUM`/`MPRV`), `misa`, `medeleg`/`mideleg`, `mie`/`sie`/`mip`/`sip`, `mtvec`/`stvec`, `mscratch`/`sscratch`, `mepc`/`sepc`, `mcause`/`scause`, `mtval`/`stval`, `satp` (`Bare`/`Sv39`, `ASIDLEN = 0`, 44-bit `PPN`), `mcounteren`/`scounteren`/`mcountinhibit`, `menvcfg` (`CBIE`/`CBCFE`/`CBZE`/`PBMTE`/`STCE`) / `senvcfg`, `Sstc` `stimecmp` (`0x14D`, reset `0xFFFF_FFFF_FFFF_FFFF`) + 1-cycle registered `sstc_stip_r`, `Zicntr` (`mcycle`/`minstret`/`cycle`/`time`/`instret`) and hardwired-zero `Zihpm` v0 CSRs, read-only Machine Information CSRs (`mvendorid`, `marchid`, `mimpid`, `mhartid`, `mconfigptr`), `pmpcfg0`/`pmpaddr0..7`, and pre-registered 30-bit NAPOT high masks (`pmp_hm0_r..pmp_hm7_r`). `src/pmp.spade` implements PMP WARL/lock helpers and the single shared precomputed carry-chain matcher (`pmp_access_allowed_pa32`, `cmp30_entry` with direct 31-bit `lt0` and 30-bit `lt_hi`).

### `PreparedExec` Struct

Splitting `Execute` (decode + parallel M10K regfile read + opcode-fast operand/shift prep) from `Compute` (ALU/`BitManip`/fast `addr_sum`/CSR evaluation + target/range validation) and `CsrCommit`/`TrapEntry` closes the **80 MHz** Cyclone V timing target (`82.39 / 83.09 MHz` 4-corner STA, `TNS = 0.000 ns`) by isolating combinational decode, ALU, PMP, and CSR paths behind registers. `prepared` captures:

- **Operands and write data:** `a: uint<64>` (`pc` or `rs1`), `b: uint<64>` (`immediate` or `rs2`), `write_data: uint<64>` (`rs2` for stores/`AMO`/`SC`), `rd: uint<5>`.
- **Operation selectors:** `alu_op: AluOp`, `bitmanip_op: BitManipOp`, `mul_op: MulOp`, `div_op: DivOp`, `memory_op: MemoryOp`, `atomic_op: AtomicOp`, `atomic_is_d: bool`, `cbo_op: CboOp`, `system_op: SystemOp`, `csr_address: uint<12>`, `csr_source_field: uint<5>`.
- **Classification flags:** `is_alu`, `is_bitmanip`, `is_multiply`, `is_divide`, `is_load`, `is_store`, `is_atomic`, `is_lr`, `is_sc`, `is_amo`, `is_cbo`, `is_branch`, `is_jump_or_jalr`, `is_jalr`, `is_fence`, `is_fence_i`, `is_csr`, `is_mret`, `is_sret`, `is_sfence_vma`, `sfence_flush_global`, and `branch_taken` (pre-evaluated in `Execute` directly from `rs1_raw` and `rs2`).

Because `prepared`, `fetched_r`, and `data_addr_r` stay frozen until the next instruction enters `Execute`, all memory, atomic, CSR, and CBO outputs remain stable across arbitrary `avm_waitrequest`, `order_ack`, and `cbo_ack` stalls.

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
| 12 | `AmoWriteRequest` | `SfenceVma` | — |
| 13 | `AmoWriteResponse` | — | — |
| 14 | `TrapEntry` | — | — |
| 15 | `CsrCommit` | — | — |
| 16 | `AtomicOrderBefore` | — | — |
| 17 | `AtomicOrderAfter` | — | — |
| 18 | `CboCheck` | — | — |
| 19 | `CboExecute` | — | — |
| 20 | `FetchTranslate` | — | — |
| 21 | `FetchHiTranslate` | — | — |
| 22 | `DataTranslate` | — | — |
| 23 | `CboTranslate` | — | — |
| 24 | `CboZeroRequest` | — | — |
| 25 | `CboZeroResponse` | — | — |
| 26 | `DataMisalignPmp` | — | — |

---

## 3. FSM State Transitions

```mermaid
stateDiagram-v2
    [*] --> FetchRequest : rst = 1

    FetchRequest --> TrapEntry : fetch_request_trap (irq, misalign, range/PMP fault)
    FetchRequest --> FetchTranslate : Sv39 active & !fetch_translated_r
    FetchTranslate --> FetchRequest : TLB/PTW ok (fetch_translated_r <= true)
    FetchTranslate --> TrapEntry : page / PTW access fault (cause 12/1)
    FetchRequest --> FetchRequest : !rst & fetch_allowed & !fetch_ready
    FetchRequest --> FetchResponse : !rst & fetch_allowed & fetch_ready

    FetchResponse --> FetchResponse : !fetch_done
    FetchResponse --> TrapEntry : fetch_fault or Beat-2 range/PMP fault (cause 1)
    FetchResponse --> FetchHiTranslate : 32-bit straddle & Sv39 active
    FetchHiTranslate --> FetchHiRequest : Beat-2 TLB/PTW ok
    FetchHiTranslate --> TrapEntry : Beat-2 page / PTW access fault (cause 12/1)
    FetchResponse --> FetchHiRequest : 32-bit straddle at (pc & 7) == 6 (Bare, pc+2 ok)
    FetchResponse --> Execute : 16-bit C or 32-bit instr ready

    FetchHiRequest --> FetchHiResponse : Beat-2 fetch handshake at pc_plus_2_r
    FetchHiResponse --> Execute : Beat-2 upper halfword merged
    FetchHiResponse --> TrapEntry : fetch_fault (cause 1, tval=pc_plus_2_r)

    Execute --> TrapEntry : execute_trap (illegal, ECALL, EBREAK, U/TW-WFI, !seq_ok WFI)
    Execute --> Wait : M/S WFI & seq_ok
    Execute --> MduRequest : is_multiply or is_divide
    Execute --> Compute : ALU / BitManip / Load / Store / Atomic / Branch / Jump / Fence / CBO / CSR / MRET / SRET / SFENCE.VMA

    Compute --> TrapEntry : target/seq 0/1, CSR/MRET/SRET/SFENCE/CBO priv 2
    Compute --> CsrCommit : valid CSR (latches csr_old_r, csr_wdata_r, csr_wen_r)
    CsrCommit --> FetchRequest : direct_write_valid + rd writeback + pc+len
    Compute --> CboTranslate : permitted CBO & Sv39 active
    CboTranslate --> CboCheck : TLB/PTW ok (cbo_pa_r latched)
    CboTranslate --> TrapEntry : CBO page / PTW access fault (cause 15/7)
    Compute --> CboCheck : permitted CBO in Bare (data_addr_r <= rs1 & ~31)
    CboCheck --> CboCheck : scanning 4x8B chunks (PMP + RAM)
    CboCheck --> TrapEntry : range / PMP / !amo_allowed fault (cause 7)
    CboCheck --> CboExecute : Zicbom 32B block checks passed
    CboCheck --> CboZeroRequest : Zicboz (cbo.zero) 32B W-PMP & RAM checks passed
    CboExecute --> CboExecute : !cbo_ack
    CboExecute --> FetchRequest : cbo_ack (clears reservation, retires)
    CboZeroRequest --> CboZeroResponse : aligned SD 0 handshake (chunk 0..3)
    CboZeroResponse --> CboZeroRequest : chunk < 3 (advance +8B)
    CboZeroResponse --> FetchRequest : chunk == 3 (clears reservation, retires)
    Compute --> DataTranslate : (Load / Store / Atomic) & Sv39 active
    DataTranslate --> DataRequest : TLB/PTW ok (data_pa_r latched)
    DataTranslate --> TrapEntry : data page / PTW access fault (cause 13/15/5/7)
    Compute --> DataRequest : (Load / Store / Atomic) & Bare & seq_ok (data_addr_r <= alu.result)
    Compute --> FetchRequest : ALU / BitManip / Branch / Jump / MRET / SRET / SFENCE.VMA commit or Fence/Fence.I acked
    Compute --> Compute : Fence / Fence.I waiting for order_ack

    DataRequest --> DataMisalignPmp : misaligned multi-granule PMP scan (g0 ok)
    DataMisalignPmp --> DataMisalignPmp : scanning g0+1 -> g0+2
    DataMisalignPmp --> TrapEntry : PMP denial (cause 5/7) or misaligned (cause 4/6)
    DataRequest --> TrapEntry : !data_in_range or !data_pmp_ok or !amo_allowed or atomic misalign (cause 4/5/6/7)
    DataRequest --> AtomicOrderBefore : valid atomic before first request
    AtomicOrderBefore --> DataRequest : order_ack (atomic_order_ready <= true)
    DataRequest --> AtomicOrderAfter : sc_fail_enter (latches sc_failed_r, zero bus write)
    DataRequest --> DataRequest : allowed & !data_ready
    DataRequest --> DataResponse : Load / Store / LR / valid SC handshake
    DataRequest --> AmoReadResponse : AMO read handshake

    DataResponse --> DataResponse : !data_done
    DataResponse --> TrapEntry : data_done & data_fault (cause 4 or 6)
    DataResponse --> FetchRequest : non-atomic data_done & !data_fault
    DataResponse --> AtomicOrderAfter : LR or valid SC commits

    AmoReadResponse --> TrapEntry : data_done & data_fault (cause 6)
    AmoReadResponse --> AmoWriteRequest : AMO read done (latches amo_old_r, non-interruptible)
    AmoWriteRequest --> AmoWriteResponse : AMO write handshake
    AmoWriteResponse --> TrapEntry : data_done & data_fault (cause 6)
    AmoWriteResponse --> AtomicOrderAfter : AMO write done and commit
    AtomicOrderAfter --> FetchRequest : order_ack (also commits failed SC if sc_failed_r)

    MduRequest --> TrapEntry : !seq_ok (cause 1)
    MduRequest --> MduRequest : seq_ok & !mdu_request_accepted
    MduRequest --> MduResponse : seq_ok & mdu_request_accepted

    MduResponse --> MduResponse : !mdu_response_valid
    MduResponse --> FetchRequest : mdu_response_consumed (rd wr, pc <- pc+len)

    Wait --> Wait : (mie & mip) == 0
    Wait --> TrapEntry : wait_wake_trap (epc <- pc+len)
    Wait --> FetchRequest : wait_wake & !irq_enabled (resume, pc <- pc+len)

    TrapEntry --> FetchRequest : apply trap_*_r, clear reservation, pc <- csr.trap_target
```

### Per-State Behavior Summary

| State | Bus / Unit Activity | Checks Performed | Next State & Side Effects |
|---|---|---|---|
| `FetchRequest` | Asserts `fetch_req` only when `!rst && pc_aligned && pc_in_range && fetch_pmp_ok && !csr.interrupt_pending` (16-bit alignment `(pc & 1) == 0`, 2 B Beat-1 PMP check at `pc`). Unconditionally latches `pc_plus_2_r <= pc + 2` and `pc_plus_2_in_range_r`. | Priority: `csr.interrupt_pending` > `!pc_aligned` (cause 0) > `!pc_in_range` or Beat-1 PMP-denied fetch (cause 1, `tval = pc`). | Trap → `TrapEntry` (no bus command). Handshake → `FetchResponse`. |
| `FetchResponse` | Holds `fetch_response` readiness high (`awaiting_fetch`); for any 32-bit instruction (`half0[1:0] == 2'b11`), checks `pc_plus_2_in_range_r` and 2-byte PMP at registered `pc_plus_2_r`. | `fetch_done && fetch_fault` → cause 1 (`tval = pc`); 32-bit instruction with `!pc_plus_2_in_range_r` or `!fetch_cont_pmp_ok` → cause 1 (`tval = pc_plus_2_r`, zero Beat-2 bus read). | Fault → `TrapEntry`. 32-bit instruction at `(pc & 7) == 6` → latches `fetch_lo_half_r`, enters `FetchHiRequest`. Otherwise latches `fetched_r` (`length_bytes` = `2` or `4`), enters `Execute`. |
| `FetchHiRequest` / `FetchHiResponse` | Issues Beat-2 halfword fetch at `pc_plus_2_r` and merges `{beat2_half1, fetch_lo_half_r}` into `fetched_r`. | `fetch_fault` → cause 1 (`tval = pc_plus_2_r`). | Fault → `TrapEntry`. Otherwise merges 32-bit instruction (`length_bytes = 4`) and enters `Execute`. |
| `Execute` | Parallel regfile read from `fetched_r` bits + combinational `DecodedInstruction::decode` and branch evaluation; captures `prepared` (including decoded CSR/`MRET`/`SRET` fields so `decode` never drives `ingrid_machine_csr` combinationally). | Priority: `is_illegal` (2, `tval = zext(raw16)` or `zext(raw32)`) > `ECALL` (8 in U / 9 in S / 11 in M) > `EBREAK` (3) > `WFI` (U illegal 2; M/S legal > `!seq_ok` 1). | Trap → `TrapEntry`; M/S-mode `WFI` → `Wait`; MDU → `MduRequest`; all others (including CSR/`MRET`/`SRET`) → `Compute`. |
| `Compute` | Evaluates `ingrid_alu`, `ingrid_bitmanip` (`Zba`/`Zbb`/`Zbs`), CSR query (`csr_check` from registered `prepared`), `MRET`/`SRET`, and S/U `menvcfg`/`senvcfg` gating for `cbo.*`. | Checks taken branch/jump target (align 0 > range 1), `MRET`/`SRET` privilege (2) and target (0/1), CSR legality (2) > `seq_ok` (1), CBO privilege (2) > `seq_ok` (1), and sequential `seq_ok` (1); `FENCE` and `FENCE.I` wait for `order_ack`. | Trap → `TrapEntry`; valid CSR latches `csr_old_r`/`csr_wdata_r`/`csr_wen_r` → `CsrCommit`; `MRET`/`SRET` restores privilege/PC and clears reservation → `FetchRequest`; load/store/atomic registers `data_addr_r <= alu.result` → `DataRequest`; permitted `cbo.*` latches `data_addr_r <= rs1 & ~31`, `cbo_eff_op_r` → `CboCheck`; `ALU`/`BitManip`/`Branch`/`Jump`/`FENCE`/`FENCE.I` commit → `FetchRequest` (`FENCE.I` also asserts `fence_i_req` and clears reservation). |
| `CsrCommit` | Commits pre-latched `csr_wdata_r` via `direct_write_valid` and writes `csr_old_r` to `rd` (`rd != x0`), advancing `pc <= pc + length_bytes` and retiring `minstret`. | None (validated in `Compute`). | Always transitions to `FetchRequest`. |
| `TrapEntry` | 1-cycle registered trap-commit state applying `trap_cause_r`, `trap_tval_r`, and `trap_epc_r` to `ingrid_machine_csr` (`trap_valid = true`). | None (latched on `enter_trap`). | Clears `Zalrsc` reservation, redirects `pc <= csr.trap_target` (M-mode or delegated S-mode), suppresses `instret_retire`, and enters `FetchRequest`. |
| `FetchTranslate` / `FetchHiTranslate` / `DataTranslate` / `CboTranslate` | Drives `ingrid_spade_mmu` TLB lookup and 3-level Sv39 PTW over the core Avalon-MM master, with every PTW PTE load PMP-checked through the shared 29-bit matcher (`in_mmu_translate_r = true`). | Page fault (causes `12`/`13`/`15`) or PTW PMP/bus access fault (causes `1`/`5`/`7`) with exact faulting VA in `tval`. | Fault → `TrapEntry`. Success latches translated PA and advances to `FetchRequest`, `FetchHiRequest`, `DataRequest`, or `CboCheck`. |
| `CboCheck` | Scans all 4 × 8-byte aligned chunks (all 8 × 4-byte PMP granules) of the 32-byte block using the shared 29-bit PMP checker (`PmpAccess::Store` for `cbo.zero`, `PmpAccess::Load`, i.e., `R \|\| W`, for `Zicbom`) and `amo_allowed`. | Any chunk failing 32-bit range, PMP permission, or `!amo_allowed` traps Store/AMO Access Fault (cause 7, `tval = prepared.a` unmasked `rs1`) strictly pre-bus. | Trap → `TrapEntry`. All 4 chunks pass → restores block base, enters `CboExecute` (`Zicbom`) or `CboZeroRequest` (`Zicboz`). |
| `CboExecute` | Holds `cbo_req = 1`, `cbo_op = cbo_eff_op_r`, and `amo_addr = pa & ~31` until `cbo_ack`. | Interrupt entry suppressed while `cbo_req` is in flight. | On `cbo_ack`, retires (`instret_retire`), clears core-local `Zalrsc` reservation, advances `pc <= pc + length_bytes`, and returns to `FetchRequest`. |
| `CboZeroRequest` / `CboZeroResponse` | Issues 4 sequential aligned 64-bit `SD 0` (`byteenable = 0xFF`) writes across the verified 32-byte block. | None (validated across all 8 PMP granules + `amo_allowed` in `CboCheck`). | After chunk `3` completes, clears `Zalrsc` reservation, retires once (`instret_retire`), advances `pc <= pc + length_bytes`, and returns to `FetchRequest`. |
| `DataRequest` | Shared 29-bit PMP, 32-bit range, RAM-only `amo_allowed`, and atomic alignment checks precede any atomic barrier or data command. | Faults trap to `TrapEntry` before issuing the operation. Misaligned multi-granule accesses whose `g0` passed enter `DataMisalignPmp` to scan `g0+1` / `g0+2`. On reservation miss (`sc_fail_enter`), latches `sc_failed_r <= true` with **zero bus write** (committing `rd = 1`, `pc + len`, `minstret`, and reservation clear later in `AtomicOrderAfter` on `order_ack`). | Valid atomics enter `AtomicOrderBefore` once (`!atomic_order_ready`), then return to `DataRequest`; failed `SC` enters `AtomicOrderAfter`; loads/stores/`LR`/valid `SC` → `DataResponse`; `AMO` → `AmoReadResponse`. |
| `DataMisalignPmp` | Trap-only sequential scan of `g0+1` (and `g0+2` when `offset + size > 8`) through the shared 29-bit PMP matcher for misaligned multi-granule data accesses. | Any denied granule traps Access Fault (cause `5`/`7`); if all spanned granules are permitted, traps Misaligned (cause `4`/`6`) with zero bus traffic. | Always terminates in `TrapEntry` (preserves `Access Fault > Misaligned` precedence with zero extra cycles on aligned accesses). |
| `DataResponse` | Holds `data_response` readiness high (`awaiting_data`). | `data_done && data_fault` → cause 4 (load) or 6 (store), `tval = data_addr_r`. | Fault → `TrapEntry`. Successful non-atomic loads/stores → `FetchRequest`; `LR` / valid `SC` commit (`rd` / reservation) and enter `AtomicOrderAfter`. |
| `AmoReadResponse` / `AmoWriteRequest` / `AmoWriteResponse` | Executes non-interruptible `AMO*.{W,D}` read (latching `amo_old_r`) → compute from FFs → write. | Interrupt entry suppressed between read and write; defensive adapter fault → cause 6 (`TrapEntry`). | Commits `rd = amo_old_r`, clears reservation, and waits in `AtomicOrderAfter`. |
| `AtomicOrderBefore` / `AtomicOrderAfter` | Hold `order_req` until the wrapper acknowledges a full platform barrier (`order_ack`). | Pre-barrier runs only after `DataRequest` passes range, PMP, `amo_allowed`, and alignment checks. | `AtomicOrderBefore` sets `atomic_order_ready <= true` → `DataRequest`. `AtomicOrderAfter` (on `order_ack`) also performs `sc_fail_commit` when `sc_failed_r` is set, then enters `FetchRequest`. |
| `MduRequest` | Asserts `mul_request_valid` or `div_request_valid` when `seq_ok && !rst`. | `!seq_ok` → cause 1 (`tval = pc + length_bytes`) before launching arithmetic. | Fault → `TrapEntry`. Handshake → `MduResponse`. |
| `MduResponse` | Holds `response_ready` high only to the selected MDU unit. | None (MDU ops never raise arithmetic traps). | `mdu_response_valid` → writes `rd`, `pc <= pc + length_bytes`, enters `FetchRequest`. |
| `Wait` | None (no Avalon command, no MDU/ALU activity). | Entered by M-mode or S-mode `WFI`; evaluates `(csr.mie & csr.mip) != 0` every clock (not gated by global `MIE`/`SIE`). | If an enabled interrupt is globally eligible → `TrapEntry` (M or delegated S) with `epc <= pc + length_bytes`. Else → retires `WFI`, resumes at `pc <= pc + length_bytes` (`FetchRequest`). U-mode `WFI` traps Illegal (cause 2) in `Execute`. |

---

## 4. Precise Retirement Rules

Every instruction commits its register write, store, CSR mutation, `minstret` increment (`instret_retire`), and PC update atomically, and **only** if all preconditions succeed:

1. **No partial commit on trap:** when any `enter_trap` condition fires, `writeback` is forced to `None`, `csr_direct_write_valid`, `mret_valid`, `sret_valid`, and `instret_retire` are suppressed, no Avalon/`cbo_req` command is emitted, and the core transitions to `TrapEntry` (which applies `trap_*_r`, clears any `Zalrsc` reservation, and redirects `next_pc` to `csr.trap_target`).
2. **Physical address space vs. RV64 link values:** physical fetch and data addresses are checked against the 32-bit bus (`addr >> 32 == 0`). Sequential `pc + length_bytes` (`+2` for compressed, `+4` for 32-bit) is computed as `uint<65>` so `seq_ok = (pc_sum >> 32) == 0` catches wrap-out past `0xFFFF_FFFF` for sequential instructions. By contrast, a valid `JAL`/`JALR` at the top of 32-bit space does **not** check `seq_ok` and writes the full 64-bit link value `pc + length_bytes` to `rd` while jumping to its valid 32-bit target.
3. **Target validation before link write (IALIGN=16):** for `JAL`, `JALR` (after clearing target bit 0), and taken branches, 16-bit alignment (`(target & 1) == 0`) and 32-bit range (`(target >> 32) == 0`) are validated in `Compute`; a faulting jump writes no link register and leaves `pc` untouched for `mepc`/`sepc`.
4. **No forbidden bus transactions:** PMP-denied fetches trap in `FetchRequest` (or `FetchResponse` for Beat-2 `pc + 2` straddles); PMP-denied, out-of-range, and `!amo_allowed` loads/stores/atomics all trap in `DataRequest` on registered `data_addr_r` before the memory adapter sees a request, so `avm_read`/`avm_write` never assert; misaligned in-range PMP-allowed loads/stores are rejected locally in `ingrid_spade_memory` (and atomic misalignment in `DataRequest`) with `avm_read = false` and `avm_write = false`.
5. **Ordering (`FENCE`, `FENCE.I`, vs. `PAUSE`):** non-`PAUSE` `FENCE` encodings hold `order_req` until the platform has completed low-bus readbacks and DDR dirty-bank drains, and every atomic uses the same full barrier before and after its operation (conservatively implementing `aq` and `rl`). `FENCE.I` (`Zifencei`) asserts `fence_i_req` alongside `order_req` so the wrapper additionally runs a 1-cycle `ingrid_cache_l1_v0` invalidation and clears the core-local `Zalrsc` reservation on commit. Exact `Zihintpause` `PAUSE` (`0x0100000F`) decodes as a non-ordering ALU NOP and does not assert `order_req`.

---

## 4.1 PMP Check Placement, 2-Beat RV64C Fetch, and Atomic Sequencing

PMP is evaluated in `FetchRequest`, `FetchResponse`, `DataRequest`,
`DataMisalignPmp`, `CboCheck`, and Sv39 PTW PTE loads — never inside
`src/memory_unit.spade` — using **one shared precomputed carry-chain PMP checker**
(`pmp_access_allowed_pa32` / `cmp30_entry` with direct 31-bit `lt0`, 30-bit
`lt_hi`, and pre-registered NAPOT masks across the 8 entries):

- **Zero-latency 80 MHz timing break:** `Compute` registers
  `data_addr_r <= addr_sum` and `pmp_core_*_r` on the `Compute -> DataRequest`
  edge (adding zero extra cycles to normal loads/stores), severing both
  `ingrid_alu_core` and FSM state muxes from the single shared carry-chain
  PMP checker (`pmp_access_allowed_pa32`, checking `g0` and `g0 | 1` with zero
  30-bit granule adders for naturally aligned 1/2/4/8-byte accesses).
  Naturally misaligned data accesses spanning multiple 4-byte PMP granules
  enter `DataMisalignPmp` to scan `g0+1` / `g0+2` sequentially before trapping,
  preserving exact `Access Fault > Misaligned` precedence with zero bus side
  effects. `DataRequest` checks `data_in_range`, `data_pmp_ok`, and
  `amo_allowed` strictly **before** asserting `avm_read` or `avm_write`, so no
  denied load, store, or atomic can cause a bus or MMIO side effect.
- **2-beat RV64C (`Zca`) halfword fetch:** `FetchRequest` always checks 2-byte PMP at `pc` and latches `pc_plus_2_r <= pc + 2`. For any 32-bit instruction (`half0[1:0] == 2'b11`), `FetchResponse` validates `pc_plus_2_in_range_r` and 2-byte PMP at registered `pc_plus_2_r` (recording `tval = pc_plus_2_r` on continuation fault). When `(pc & 7) == 6` (8-byte Avalon word straddle), a second bus beat (`FetchHiRequest` → `FetchHiResponse`) fetches the upper halfword at `pc_plus_2_r` and merges it before `Execute`. Sequential PC advances by `zext(length_bytes)` (`+2` or `+4`).
- **Non-interruptible single-hart `AMO` RMW & registered failed-`SC` commit:** `AMO*.{W,D}` runs `read -> compute -> write` over the single 64-bit Avalon-MM master with interrupt entry suppressed between the read and write phases, committing `rd = amo_old_r` and `minstret` only once the write completes. On a failed `SC`, `DataRequest` latches `sc_failed_r <= true` with zero bus traffic and transitions to `AtomicOrderAfter`, where `order_ack` commits `rd = 1`, `pc + length_bytes`, `minstret`, and reservation clear (`0` extra cycles, decoupling `shared_pmp_ok` from `regfile`/`pc`/`minstret`).
- PMP confines only the core's Avalon-MM master, not the HPS's separate
  Avalon-MM path into shared BRAM or HPS peripherals, and applies identically
  to S-mode and U-mode (`!is_m_mode`).

## 5. Reset, `WFI`, and Interrupt Boundaries

### Synchronous Reset

Asserting `rst` synchronously resets:
- `state <= FetchRequest`, `pc <= 0`, `fetched_r <= default`, `prepared <= default`, `sc_failed_r <= false`, `res_valid_r <= false`,
- all 32 register-file entries to `0`,
- current privilege `M`, `mstatus = 0x0000_000A_0000_1800` (`SXL=2, UXL=2, MPP=M`), all other M/S CSRs `0`, all nine PMP CSRs `0` (`OFF`, unlocked, clearing all locks), and precomputed `pmp_hm0_r..pmp_hm7_r = 0x3FFFFFFE`,
- the multiplier, divider, and Avalon memory adapter (`MemoryState::Idle`).

While `rst` is high, `avm_read`, `avm_write`, `order_req`, `cbo_req`, `fence_i_req`, `mul_request_valid`, `div_request_valid`, and all trap/commit strobes are suppressed. Because Avalon-MM has no transaction cancellation, external slaves and interconnects must discard any pre-reset in-flight read response across reset.

### `WFI` and `Wait`

In U-mode, or in S-mode when `mstatus.TW == 1`, `WFI` (`0x10500073`) traps as Illegal Instruction (cause 2, `tval = zext(raw_instruction)`) before the `seq_ok` check. In M-mode or S-mode with `mstatus.TW == 0`, it checks `seq_ok` in `Execute` and transitions to `Wait` without changing `pc`. (Similarly, `SRET` traps Illegal in S-mode when `mstatus.TSR == 1`.) In `Wait`:
- No bus transactions occur (`fetching = false`, `requesting_data = false`).
- Wake-up depends strictly on `(csr.mie & csr.mip) != 0` — global `mstatus.MIE` / `sstatus.SIE` do **not** block waking.
- When `wait_wake` fires with a globally eligible interrupt (`wait_wake_trap = true`), `Wait` enters `TrapEntry` with `trap_epc_r <= pc_plus_len` so `mepc`/`sepc` points to the instruction immediately after `WFI` and `mtval`/`stval = 0`.
- When `wait_wake` fires with no globally eligible interrupt, `WFI` retires (`instret_retire`), `next_pc` advances to `pc_plus_len` with no trap (`FetchRequest`), and the interrupt remains pending until `MIE`/`SIE` is enabled.
- `Wait` is a plain FSM stall with no clock gating. Because `mip` has no hardware edge latches for external inputs, interrupt sources must hold their level until serviced.

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [Sv39 Memory Management Unit](./mmu-sv39.md)
- [Decoder and Register File](./decode-and-regfile.md)
- [Machine/Supervisor/User CSRs, Exceptions, PMP, and Interrupts](./csr-and-traps.md)
- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
