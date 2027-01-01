# Machine/Supervisor/User CSR Unit, Exceptions, PMP, and Interrupts

**Sources:** `src/csr.spade`, `src/pmp.spade`, `src/main.spade`, `src/common.spade`

`ingrid_spade_core` supports **Machine mode (M, privilege 3)**, **Supervisor
mode (S, privilege 1, Bare + Sv39 MMU)**, and **User mode (U, privilege 0)**,
resetting into M-mode with `medeleg = mideleg = 0`, `satp = 0` (`Bare`), and
all PMP entries `OFF`. `SFENCE.VMA` invalidates the 16-entry unified FF TLB in
1 cycle (trapping Illegal Instruction in U-mode or in S-mode when
`mstatus.TVM == 1`). CSR storage, WARL masking, Zicsr read/write logic, `Zicntr` base
counters (`mcycle`, `minstret`, `mcounteren`, `scounteren`, `mcountinhibit`,
`cycle`, `time`, `instret`), `Zihpm` hardwired-zero v0 HPM CSRs
(`mhpmevent3..31`, `mhpmcounter3..31`, `hpmcounter3..31`), current-privilege
tracking, interrupt enable/delegation/priority encoding, trap-vector
calculation (`mtvec`/`stvec`), and `MRET`/`SRET` privilege restoration live in
`ingrid_machine_csr` (`src/csr.spade`). The shared 29-bit PMP matcher
(`pmp_access_allowed_pa32`) lives in `src/pmp.spade`; `src/main.spade` drives
per-state trap detection, pre-registered pre-bus PMP checks (`FetchRequest`,
`FetchResponse`, `DataRequest`, `DataMisalignPmp`, `CboCheck`, and Sv39 PTW
PTE loads), and PC redirection.

M-mode-only firmware remains backward-compatible: reset privilege is M and
reset PMP entries are all `OFF`, so unmatched accesses are allowed in M-mode.
Dropping to S-mode or U-mode requires software (such as the resident M-mode
monitor in `sw/bootloader/bootloader.zig`) to configure PMP entries,
delegation CSRs, counter-enable CSRs, and `mstatus.MPP`. See
[Supervisor Mode & Resident M-Monitor](../features/s-mode-and-monitor.md).

---

## 1. Implemented CSRs (`src/csr.spade`, `src/pmp.spade`)

The core implements **132 CSRs**: 14 machine trap/ISA/delegation/counter-control/envcfg
CSRs, 12 supervisor CSRs (`satp` Bare/Sv39, `senvcfg`, and `Sstc` `stimecmp`
`0x14D`), 5 read-only Machine
Information CSRs (`0xF11`–`0xF15`), 9 PMP CSRs (`pmpcfg0`, `pmpaddr0..7`), 5
`Zicntr` base counter CSRs (`mcycle`, `minstret`, `cycle`, `time`, `instret`;
note `mcounteren`/`scounteren`/`mcountinhibit` and `menvcfg`/`senvcfg` are
counted in the M/S control rows), and **87 hardwired-zero `Zihpm` v0 CSRs**
(`mhpmevent3..31`, `mhpmcounter3..31`, `hpmcounter3..31`). Any other 12-bit CSR
address — including adjacent gaps (`0x321`, `0x322`, `0xB01`, `0xB20`, `0xC20`),
RV32 `*h` high-half CSRs (`0x15D` `stimecmph`, `0xB80..0xB9F`, `0xC80..0xC9F`),
and `pmpcfg1..3` — is unsupported and traps with Illegal Instruction (cause 2).

### Machine Trap, ISA, Delegation & Counter-Control CSRs (MRW)

| Address | Name | Reset Value | Implemented Fields & Read Value | Write Mask / WARL Rule |
|---:|---|---|---|---|
| `0x300` | `mstatus` | `0x0000_000A_0000_1800` (`SXL=2, UXL=2, MPP=M`) | `SXL[35:34]=2` (RO), `UXL[33:32]=2` (RO), `TSR[22]` RW, `TW[21]` RW, `TVM[20]` RW, `MXR[19]` RW, `SUM[18]` RW, `MPRV[17]` RW, `MPP[12:11]` WARL (`M=3`, `S=1`, `U=0`; reserved `2` normalizes to `U=0`), `SPP[8]` RW, `MPIE[7]` RW, `SPIE[5]` RW, `MIE[3]` RW, `SIE[1]` RW; all other bits RAZ/WI. | `SXL/UXL` stay `2`; `MPP` keeps `3`/`1`/`0` (`2 -> 0`); RW bits masked cleanly. |
| `0x301` | `misa` | `0x8000_0000_0014_1105` | Fixed ISA bitmap: `MXL = 2` (RV64, bits `[63:62]`) \| `A` (bit 0) \| `C` (bit 2) \| `I` (bit 8) \| `M` (bit 12) \| `S` (bit 18) \| `U` (bit 20). | MRW with fixed ISA bits: M-mode writes are legally ignored (no trap, readback unchanged). |
| `0x302` | `medeleg` | `0x0000_0000_0000_0000` | Exception delegation bits `[9:0]` plus page-fault causes `{12, 13, 15}` (M-mode `ECALL` cause 11 is never delegatable). | `val & 0xB3FF` |
| `0x303` | `mideleg` | `0x0000_0000_0000_0000` | Interrupt delegation bits `{9, 5, 1}` (`SEIP`, `STIP`, `SSIP`); M-mode IRQs never delegatable. | `val & 0x0222` |
| `0x304` | `mie` | `0x0000_0000_0000_0000` | `MEIE[11]`, `SEIE[9]`, `MTIE[7]`, `STIE[5]`, `MSIE[3]`, `SSIE[1]` RW; others RAZ/WI. | `val & 0x0AAA` |
| `0x305` | `mtvec` | `0x0000_0000_0000_0000` | `BASE[63:2]` RW; `MODE[1:0]` WARL: `0` = direct, `1` = vectored. | `(val & ~3) \| ((val & 3) == 1 ? 1 : 0)` |
| `0x306` | `mcounteren` | `0x0000_0000_0000_0000` | Enables S-mode reads of URO counters: `IR[2]` (`instret`), `TM[1]` (`time`, also required alongside `menvcfg.STCE` for S-mode `stimecmp` access under `Sstc`), `CY[0]` (`cycle`). Bits `[31:3]` (`HPM3..31`) are WARL-0 because all 29 HPM counters are hardwired `0`. | `val & 0x7` (HPM bits RAZ/WI per Priv Spec) |
| `0x30A` | `menvcfg` | `0x0000_0000_0000_0000` | Machine environment config: `STCE[63]` (`Sstc` v1.0 enable — delegates `mip.STIP`/`sip.STIP` to `mtime >= stimecmp` and gates S-mode `stimecmp` with `mcounteren.TM`), `PBMTE[62]` (`Svpbmt` v1.0 enable — enables Sv39 leaf PTE `[62:61]` `PBMT`), `CBZE[7]` (allow `cbo.zero` in S/U), `CBCFE[6]` (allow `cbo.clean`/`cbo.flush` in S/U), `CBIE[5:4]` (`00` illegal in S/U, `01` execute `cbo.inval` as flush, `11` execute as inval). All other bits hardwired `0`. | WARL `0xC000_0000_0000_00F0`: `CBIE[5:4]` legalizes `10 -> 00`; `CBCFE[6]`, `CBZE[7]`, `PBMTE[62]`, `STCE[63]` RW (`0xC000_0000_0000_00C0`); all other bits `0` |
| `0x320` | `mcountinhibit` | `0x0000_0000_0000_0000` | Inhibits `minstret` (`IR[2]`) and `mcycle` (`CY[0]`). Bit 1 (`TM`) is hardwired `0` (`time` is never inhibited); bits `[31:3]` are WARL-0 for hardwired-zero HPM counters. | `val & 0x5` |
| `0x340` | `mscratch` | `0x0000_0000_0000_0000` | Full 64-bit RW scratch register. | `val` |
| `0x341` | `mepc` | `0x0000_0000_0000_0000` | Bits `[63:1]` RW; bit `0` hardwired `0` (IALIGN=16 for RV64C `Zca`). | `val & ~1` (`0xFFFF_FFFF_FFFF_FFFE`) |
| `0x342` | `mcause` | `0x0000_0000_0000_0000` | Full 64-bit RW (bit 63 = interrupt flag; bits `[62:0]` = cause code). | `val` |
| `0x343` | `mtval` | `0x0000_0000_0000_0000` | Full 64-bit RW trap value register. | `val` |
| `0x344` | `mip` | Live inputs + `0` S-bits | Read-only live bits `[11, 7, 3]` (`MEIP` from `irq_m_external`, `MTIP`, `MSIP`); software-writable latched bits `[9, 1]` (`SEIP`, `SSIP`) and conditional bit `5` (`STIP`). `SEIP` reads as `seip_r \|\| irq_s_external` (PLIC Context 1), while `CSRRS`/`CSRRC` RMW operates on the software-writable latch `seip_r` per RISC-V Priv Spec. When `menvcfg.STCE == 1` (`Sstc`), `STIP` (bit `5`) is **read-only** and reflects the 1-cycle registered hardware comparator `sstc_stip_r` (`mtime_value >= next_stimecmp`, unsigned 64-bit); when `menvcfg.STCE == 0`, `STIP` reverts to the separate legacy RW software latch `stip_r`. | Writes update `seip_r` (`[9]`), `ssip_r` (`[1]`), and — iff `menvcfg.STCE == 0` — `stip_r` (`[5]`); writes to `mip[5]` are ignored while `menvcfg.STCE == 1`; M-bits ignored |

### Supervisor CSRs (SRW, `csr[9:8] == 2'b01`, Bare + Sv39 + Svpbmt + Sstc)

| Address | Name | Reset Value | Implemented Fields & Alias / Write Rule |
|---:|---|---|---|
| `0x100` | `sstatus` | `0x0000_0002_0000_0000` (`UXL=2`) | Restricted view of `mstatus`: `UXL[33:32]=2` (RO), `MXR[19]`, `SUM[18]`, `SPP[8]`, `SPIE[5]`, `SIE[1]` RW. |
| `0x104` | `sie` | `0x0000_0000_0000_0000` | Restricted view of `mie & mideleg` (bits `{9, 5, 1}` when delegated). |
| `0x105` | `stvec` | `0x0000_0000_0000_0000` | `BASE[63:2]` RW; `MODE[1:0]` WARL (`0` direct, `1` vectored; `2`/`3` coerce to `0`). |
| `0x106` | `scounteren` | `0x0000_0000_0000_0000` | Enables U-mode reads of `cycle`/`time`/`instret` (when also enabled in `mcounteren`); mask `0x7`. |
| `0x10A` | `senvcfg` | `0x0000_0000_0000_0000` | `Zicbom` + `Zicboz` supervisor environment config for U-mode (`CBZE[7]`, `CBCFE[6]`, `CBIE[5:4]`; `10 -> 00` WARL, mask `0x0000_0000_0000_00F0`; `PBMTE` and `STCE` do not exist in `senvcfg` and stay hardwired `0`). Combined with `menvcfg` in U-mode (`01` overrides `11` to flush; `CBZE`/`CBCFE` require both `menvcfg` and `senvcfg` bits set). |
| `0x140` | `sscratch` | `0x0000_0000_0000_0000` | Full 64-bit RW supervisor scratch register. |
| `0x141` | `sepc` | `0x0000_0000_0000_0000` | Bits `[63:1]` RW; bit `0` hardwired `0` (IALIGN=16). |
| `0x142` | `scause` | `0x0000_0000_0000_0000` | Full 64-bit RW supervisor trap cause. |
| `0x143` | `stval` | `0x0000_0000_0000_0000` | Full 64-bit RW supervisor trap value. |
| `0x144` | `sip` | `0x0000_0000_0000_0000` | Restricted view of `mip & mideleg`; software writes update `SSIP` (bit 1) only when `mideleg[1]==1`. `STIP` (bit 5) is always read-only in `sip` (driven by `sstc_stip_r` when `menvcfg.STCE == 1`, or legacy `stip_r` when `menvcfg.STCE == 0`). |
| `0x14D` | `stimecmp` | `0xFFFF_FFFF_FFFF_FFFF` | **`Sstc` v1.0** 64-bit unsigned supervisor timer compare register. Reset to `0xFFFF_FFFF_FFFF_FFFF` so enabling `menvcfg.STCE = 1` never fires a spurious boot `STIP`. **Access rules:** unconditionally RW in M-mode; RW in S-mode **iff `menvcfg.STCE == 1 && mcounteren.TM == 1`** (else traps Illegal Instruction cause 2); always Illegal in U-mode. RV32 `stimecmph` (`0x15D`) is unimplemented on RV64 and traps Illegal in all modes. |
| `0x180` | `satp` | `0x0000_0000_0000_0000` | **Bare (`MODE=0`) and Sv39 (`MODE=8`)** with `ASIDLEN = 0` (`satp[59:44]` RAZ/WI) and 44-bit `PPN[43:0]`. Unsupported modes are ignored (previous `satp` retained); S-mode access traps Illegal (cause 2) when `mstatus.TVM == 1`. |

### `Zicntr` Base Counters & `Zihpm` Hardware Performance Monitor (Hardwired-Zero v0, NO RV32 `*h`)

> [!NOTE]
> **Honest Zero-Counter `Zihpm` v0:** All 29 `Zihpm` event selectors and
> counters (`mhpmevent3..31`, `mhpmcounter3..31`, and `hpmcounter3..31`) are
> currently **mapped to hardwired `0`** (zero live hardware event counters).
> Per the RISC-V Privileged Specification, `mcounteren[31:3]`,
> `scounteren[31:3]`, and `mcountinhibit[31:3]` stay **WARL-0** (read-only
> zero), so M-mode firmware/SBI discovers `0` writable counters cleanly and S/U
> reads of `hpmcounter3..31` trap Illegal Instruction (cause 2) while M-mode
> reads return `0`. See [Section 7](#7-future-real-performance-counters-roadmap)
> for concrete plans to wire real microarchitectural/cache/DDR3 counters later.

| Address | Name | Privilege / Access | Behavior |
|---:|---|---|---|
| `0xB00` | `mcycle` | MRW | 64-bit cycle counter incrementing `+1` every core clock (including stalls and `WFI`) unless `mcountinhibit[0] == 1`. On a cycle where M-mode writes `mcycle`, the written value wins over automatic `+1` (Priv Spec §3.1.10). |
| `0xB02` | `minstret` | MRW | 64-bit retired-instruction counter incrementing on one precise architectural `instret_retire` pulse per committed instruction (ALU/`Zicond`/CSR/memory/MDU/`Zba`/`Zbb`/`Zbs`/`Zcb`/`Zifencei`/`Zicbom`/`Zicboz`/`Zimop`/`Zcmop`/`LR`/`SC`/`AMO`/`MRET`/`SRET`/`SFENCE.VMA`/completed `WFI`), never on exceptions or interrupt entry, never double-counted on stalls or multi-cycle `WFI`, inhibited when `mcountinhibit[2] == 1`. M-mode writes win over automatic `+1`. |
| `0xC00` | `cycle` | URO (`csr[11:10]==11`) | Read-only alias of `mcycle`. Readable in M always, in S iff `mcounteren[0]==1`, in U iff `mcounteren[0] && scounteren[0]`; else Illegal (cause 2). Any write attempt traps Illegal (cause 2). |
| `0xC01` | `time` | URO (`csr[11:10]==11`) | Read-only live view of `ingrid_clint` 64-bit `mtime_value` conduit (`core_pll`, 80 MHz default, never inhibited). Gated by `mcounteren[1]` (S) and `mcounteren[1] && scounteren[1]` (U). Any write attempt traps Illegal (cause 2). |
| `0xC02` | `instret` | URO (`csr[11:10]==11`) | Read-only alias of `minstret`. Gated by `mcounteren[2]` (S) and `mcounteren[2] && scounteren[2]` (U). Any write attempt traps Illegal (cause 2). |
| `0x323..0x33F` | `mhpmevent3..31` | MRW (`csr[9:8]==11`) | **Hardwired `0` (WARL=0):** M-mode reads return `0`, M-mode writes are legally ignored; S/U accesses trap Illegal Instruction (cause 2). Adjacent `0x321`/`0x322` stay Illegal. |
| `0xB03..0xB1F` | `mhpmcounter3..31` | MRW (`csr[9:8]==11`) | **Hardwired `0` (WARL=0):** M-mode reads return `0`, M-mode writes are legally ignored; S/U accesses trap Illegal Instruction (cause 2). Adjacent `0xB01`/`0xB20` and RV32 `*h` (`0xB80..0xB9F`) stay Illegal. |
| `0xC03..0xC1F` | `hpmcounter3..31` | URO (`csr[11:10]==11`) | **Hardwired `0` (RO):** M-mode pure reads return `0`. Any write attempt in M/S/U traps Illegal Instruction (cause 2). S/U reads trap Illegal Instruction (cause 2) because `mcounteren[31:3]` and `scounteren[31:3]` are WARL-0. Adjacent `0xC20` and RV32 `*h` (`0xC80..0xC9F`) stay Illegal. |

### Machine Information CSRs (Read-Only, MRO, `csr[11:10] == 2'b11`)

| Address | Name | Read Value | Meaning | Write Rule |
|---:|---|---|---|---|
| `0xF11` | `mvendorid` | `0x0000_0000_0000_0000` | Non-commercial implementation | MRO — any write attempt (`write_enabled`) traps Illegal Instruction (cause 2) |
| `0xF12` | `marchid` | `0x0000_0000_0000_0000` | Unallocated architecture ID | MRO — any write attempt traps Illegal Instruction (cause 2) |
| `0xF13` | `mimpid` | `0x0000_0000_0001_0000` | Ingrid RV64IM v1.0 | MRO — any write attempt traps Illegal Instruction (cause 2) |
| `0xF14` | `mhartid` | `0x0000_0000_0000_0000` | Single hart (`0`) | MRO — any write attempt traps Illegal Instruction (cause 2) |
| `0xF15` | `mconfigptr` | `0x0000_0000_0000_0000` | No configuration data structure pointer | MRO — any write attempt traps Illegal Instruction (cause 2) |

Current privilege is architectural state (`M=3`, `S=1`, `U=0`) inside the CSR
unit, reset to M, and is not directly readable as a CSR. `mstatus.MPP` and
`sstatus.SPP` record the privilege saved at trap entry (or explicitly written
by software) and are consumed by `MRET` and `SRET`.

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
- **Default (no match):** allow in M-mode, deny in S-mode and U-mode.
- **Permissions:** a matching entry checks `X` for fetch, `R` for load / `LR`,
  `W` (normalized to `W && R`) for store / `SC` / `AMO` / `Zicboz` `cbo.zero`
  (`AMO` requires both `R` and `W`, which equals `W` since `R=0, W=1` is
  normalized to `0`; `cbo.zero` checks `W` across all 8 × 4-byte PMP granules
  of `[rs1 & ~31, (rs1 & ~31) + 32)` before issuing any store), and `R || W`
  (= `R` since `R=0, W=1` is forbidden) across all 8 × 4-byte PMP granules of
  the 32-byte cache block for `Zicbom` `cbo.{inval,clean,flush}`. Any CBO PMP
  denial traps Store/AMO Access Fault (cause 7) with exact unmasked `rs1` in
  `mtval`/`stval` and zero memory modification.
  In S-mode and U-mode permissions are always enforced identically
  (`!is_m_mode`). In M-mode a matching **unlocked** (`L=0`) entry's permissions
  are bypassed (allow); a matching **locked** (`L=1`) entry enforces `R`/`W`/`X`
  for M-mode as well.
- **Single shared 29-bit PMP checker & zero side effects:** to close `>60 MHz`
  Cyclone V timing with minimal ALMs (Experiment 39), `FetchRequest`,
  `FetchResponse` (registered `pc_plus_2_r`), `DataRequest` (registered
  `data_addr_r`), `DataMisalignPmp`, `CboCheck` (4 × 8-byte block scan), and
  Sv39 PTW PTE loads share **one** 29-bit carry-chain comparator matcher
  (`pmp_access_allowed_pa32`) using pre-registered NAPOT high masks
  (`pmp_hm0_r..pmp_hm7_r` updated on `pmpaddr` CSR writes), a balanced 3-level
  priority tree, and pre-registered core PMP inputs behind a 1-LUT
  `in_mmu_translate_r` mux against `mmu.ptw_addr_raw`. Naturally aligned
  1/2/4/8-byte accesses cover `g0` and `g0 | 1` with zero 30-bit granule
  adders; misaligned data accesses spanning multiple 4-byte PMP granules scan
  `g0+1` / `g0+2` sequentially in `DataMisalignPmp` to preserve exact `Access
  Fault > Misaligned` precedence. `Compute` registers `data_addr_r <=
  alu.result` on the `Compute -> DataRequest` edge (zero extra cycles on normal
  loads/stores) and evaluates `data_pmp_ok` in `DataRequest` alongside
  `data_in_range` and `amo_allowed` — strictly **before** `avm_read`/`avm_write`
  can assert. No BRAM write, UART DATA pop/push, mailbox, CLINT, or PLIC side
  effect can occur for a denied fetch, load, store, atomic, or `Zicbom`/`Zicboz`
  access.

> [!IMPORTANT]
> PMP restricts only the RV64IM core's single Avalon-MM master. The HPS has a
> separate Avalon-MM path into the shared BRAM and HPS peripherals; PMP does
> **not** confine HPS accesses, and no PMP check applies to them.

---

## 2. Zicsr Query, Commit, and Privilege Rules

For 50 MHz Cyclone V timing closure, `ingrid_spade_core` executes Zicsr
instructions across a split 2-cycle path after `Execute` captures the decoded
CSR fields into `prepared`:

1. **`Compute`:** asserts `csr_check` from registered `prepared`, evaluating
   `csr_read_value`, `csr_illegal`, `csr_write_value`, and `csr_write_enabled`
   and latching `(csr_old_r, csr_wdata_r, csr_wen_r)` when legal and `seq_ok`.
2. **`CsrCommit`:** commits `csr_wdata_r` via `direct_write_valid` (keeping
   `csr_commit = false` in production; `ingrid_spade_csr_dut` retains the
   single-cycle `csr_commit` path for standalone unit tests) and writes
   `csr_old_r` to `rd`.

State changes inside `ingrid_machine_csr` occur only on a rising clock edge
with strict priority **`rst > trap_valid > mret_valid > sret_valid >
direct_write_valid / csr_commit`**.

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
> unsupported-address, privilege (`priv_r < csr[9:8]`), and
> **read-only CSR write (`csr[11:10] == 2'b11 && write_enabled`)** checks
> (`csr_illegal`) run **before** `rd == x0` read suppression, and override the
> `pc + length_bytes` sequential range check in `Compute`.
>
> - **Read-only CSR enforcement (`csr[11:10] == 2'b11`):** in M-mode, pure
>   reads (`csrr rd, csr` = `csrrs rd, csr, x0`, `csrrc rd, csr, x0`,
>   `csrrsi rd, csr, 0`, `csrrci rd, csr, 0`, where `write_enabled == false`)
>   succeed. Any write-enabling form — `csrrw`/`csrrwi` (even with `rd == x0`
>   and `rs1 == x0`/`zimm == 0`), `csrrs`/`csrrc` with encoded `rs1 != x0`
>   (even if `rs1` holds `0` at runtime), or `csrrsi`/`csrrci` with `zimm != 0`
>   — traps **Illegal Instruction (cause 2)** without modifying the CSR or `rd`.
> - **Privilege checks (`priv_r < csr[9:8]` + counter enables):** in S-mode,
>   accessing an M-mode CSR (`csr[9:8] == 2'b11`) traps Illegal Instruction
>   (cause 2); reading URO `cycle`/`time`/`instret` requires `mcounteren[bit]==1`.
>   In U-mode, accessing any M-mode or S-mode CSR (`csr[9:8] != 2'b00`) traps
>   Illegal (cause 2); reading `cycle`/`time`/`instret` requires
>   `mcounteren[bit] && scounteren[bit]`.

Other privilege-sensitive instructions:

- `ECALL` raises **cause 8** (U-mode, delegatable via `medeleg[8]`), **cause 9**
  (S-mode, delegatable via `medeleg[9]`, kept `0` by the resident M-monitor for
  SBI), or **cause 11** (M-mode, never delegatable).
- `MRET` in S-mode or U-mode raises **Illegal Instruction (cause 2)** with
  `tval = zext(raw_instruction)` and performs no state update.
- `SRET` is legal in M-mode, legal in S-mode iff `mstatus.TSR == 0` (traps
  **Illegal Instruction (cause 2)** in S-mode when `mstatus.TSR == 1`), and
  always raises **Illegal Instruction (cause 2)** in U-mode.
- `WFI` is legal in M-mode, legal in S-mode iff `mstatus.TW == 0` (traps
  **Illegal Instruction (cause 2)** in S-mode when `mstatus.TW == 1`), and
  unconditionally raises **Illegal Instruction (cause 2)** in U-mode.
- `cbo.inval`, `cbo.clean`, `cbo.flush` (`Zicbom` v1.0) and `cbo.zero`
  (`Zicboz` v1.0): always permitted in M-mode; in S-mode gated by
  `menvcfg.{CBZE,CBCFE,CBIE}`; in U-mode gated by both `menvcfg` and `senvcfg`
  (if either `CBIE == 00`, `cbo.inval` traps Illegal cause 2; if either
  `CBIE == 01`, `cbo.inval` executes with flush semantics; only if both
  `CBIE == 11` does U-mode execute true invalidate; `cbo.clean`/`cbo.flush`
  require `CBCFE == 1` and `cbo.zero` requires `CBZE == 1` in both `menvcfg`
  and `senvcfg`).
- `SFENCE.VMA` invalidates the 16-entry unified FF TLB in 1 cycle (`rs1 == x0`
  global flush or `rs1 != x0` targeted VA flush), is legal in M-mode and in
  S-mode when `mstatus.TVM == 0`, and raises **Illegal Instruction (cause 2)**
  in U-mode or in S-mode when `mstatus.TVM == 1`.

---

## 3. Synchronous Exceptions and Priority

All synchronous exceptions set `mcause[63]` / `scause[63] = 0`. A faulting
instruction performs **no** register write, link write, store, atomic write,
CSR write, PMP state change, `minstret` increment, or sequential PC update.
When executing in S-mode or U-mode and `medeleg[code] == 1`, the exception
delegates to S-mode (`sepc`/`scause`/`stval`/`stvec`, `SPP <= priv`,
`SPIE <= SIE`, `SIE <= 0`); otherwise it traps to M-mode (`mepc`/`mcause`/
`mtval`/`mtvec`).

| Code | Cause | Detecting State | Trigger Condition | `mepc` / `sepc` | `mtval` / `stval` |
|---:|---|---|---|---|---|
| `0` | Instruction address misaligned | `Compute` (branches/jumps/`MRET`/`SRET`), `FetchRequest` | Taken branch / `JAL` / `JALR` (bit 0 cleared) target with `(target & 1) != 0` (IALIGN=16); `MRET`/`SRET` or fetch PC odd-address check | Instruction PC (or boundary PC) | Full 64-bit offending target / PC |
| `1` | Instruction access fault | `FetchRequest`, `FetchResponse`, `FetchHiResponse`, `Execute` (`WFI`), `Compute`, `MduRequest` | Target or sequential `pc + length_bytes` outside 32-bit physical space; PMP-denied Beat-1 (`pc`) or Beat-2 (`pc + 2`) fetch; adapter `fetch_fault`; `MRET`/`SRET` target `>> 32 != 0` | Instruction PC (or boundary PC) | Offending target, `pc + length_bytes`, `mret/sret_target`, `pc`, or `pc + 2` (Beat-2 continuation fault) |
| `2` | Illegal instruction | `Execute`, `Compute` | Decompressor/decoder returns `Illegal` (incl. `C.FLD*`/`C.FSD*`, `LR rs2!=0`, `Zabha`/`Zacas`) or U-mode / S-mode `TW=1` `WFI` (`Execute`); `csr.csr_illegal` (unsupported CSR incl. `0x15D`, RO write, privilege, `TVM=1` `satp`, S-mode `stimecmp` when `menvcfg.STCE==0 \|\| mcounteren.TM==0`, or disabled `Zicntr`), S/U `MRET`, U-mode or S-mode `TSR=1` `SRET`, U-mode or S-mode `TVM=1` `SFENCE.VMA`, or S/U `cbo.*` disallowed by `menvcfg`/`senvcfg` (`Compute`) | Faulting instruction PC | `zext(raw16)` for compressed illegals, or `zext(raw32)` for 32-bit illegals |
| `3` | Breakpoint | `Execute` | `EBREAK` (`0x00100073`) or `C.EBREAK` (`0x9002`) | Breakpoint PC | `0` |
| `4` | Load address misaligned | `DataRequest` (`LR`), `DataResponse` (loads) | In-range, PMP-allowed `LR.W/D` misaligned in `DataRequest` (or load rejected locally by `ingrid_spade_memory` in `DataResponse`; no bus command) | Instruction PC | Full 64-bit effective address (`data_addr_r`) |
| `5` | Load access fault | `DataTranslate`, `DataRequest`, `DataMisalignPmp` | Out-of-range (`pa >> 32 != 0`), PMP-denied load/`LR` or Sv39 PTW PTE load, or `!amo_allowed` `LR` on MMIO/unmapped address (all strictly pre-bus) | Instruction PC | Full 64-bit faulting virtual/effective address (`data_addr_r`) |
| `6` | Store/AMO address misaligned | `DataRequest` (`SC`/`AMO`), `DataResponse` (stores) | In-range, PMP-allowed `SC`/`AMO` misaligned in `DataRequest` (or store rejected locally by `ingrid_spade_memory` in `DataResponse`; no bus command) | Instruction PC | Full 64-bit effective address (`data_addr_r`) |
| `7` | Store/AMO access fault | `DataTranslate`, `CboTranslate`, `DataRequest`, `DataMisalignPmp`, `CboCheck` | Out-of-range (`pa >> 32 != 0`), PMP-denied store/`SC`/`AMO`/`cbo.*` (including sub-32B PMP granule denial in the 32 B block or Sv39 PTW PTE load), or `!amo_allowed` `SC`/`AMO`/`cbo.*` on MMIO/unmapped address (all strictly pre-bus) | Instruction PC | Full 64-bit faulting virtual/effective address (`data_addr_r` for data/atomic, or exact unmasked `rs1` for `cbo.*`) |
| `8` | Environment call from U-mode | `Execute` | `ECALL` while current privilege is U (delegated to S when `medeleg[8] == 1`) | `ECALL` PC | `0` |
| `9` | Environment call from S-mode | `Execute` | `ECALL` while current privilege is S (handled by M-monitor / OpenSBI when `medeleg[9] == 0`) | `ECALL` PC | `0` |
| `11` | Environment call from M-mode | `Execute` | `ECALL` while current privilege is M (never delegatable) | `ECALL` PC | `0` |
| `12` | Instruction page fault | `FetchTranslate`, `FetchHiTranslate` | Sv39 translation fault (non-canonical VA, invalid/malformed PTE, `X=0`, `A=0`, U/S privilege mismatch) on Beat-1 (`pc`) or Beat-2 (`pc + 2`) fetch | Instruction PC | Faulting virtual address (`pc` or `pc + 2`) |
| `13` | Load page fault | `DataTranslate` | Sv39 translation fault (non-canonical VA, invalid/malformed PTE, `R=0` with `MXR=0`, `A=0`, U/S/`SUM` mismatch) on load / `LR` | Instruction PC | Faulting virtual address (`data_addr_r`) |
| `15` | Store/AMO page fault | `DataTranslate`, `CboTranslate` | Sv39 translation fault (non-canonical VA, invalid/malformed PTE, `W=0` or `D=0` for store/`SC`/`AMO`/`cbo.zero`, `R=0` with `MXR=0` or `A=0` for `Zicbom` `cbo.{inval,clean,flush}`, U/S/`SUM` mismatch) | Instruction PC | Faulting virtual address (`data_addr_r` or unmasked `rs1` for `cbo.*`) |

### Deterministic Exception Priority

1. **Interrupts vs. synchronous exceptions:** interrupts are sampled only at
   `FetchRequest` instruction boundaries (never between `AMO` read and write,
   and never between Beat-1 and Beat-2 of a straddling 32-bit fetch). A
   synchronous exception from an instruction already in `FetchResponse`..
   `AmoWriteResponse` wins over a pending interrupt. At `FetchRequest`, an
   eligible interrupt wins over fetch address/PMP faults.
2. **`FetchRequest` / `FetchResponse`:** `csr.interrupt_pending` > `!pc_aligned`
   (`(pc & 1) != 0`, cause 0) > `!pc_in_range` or Beat-1 PMP-denied fetch (cause 1,
   `tval = pc`). For a 32-bit instruction straddling `pc % 4 == 2`, Beat-2
   range/PMP at `pc + 2` is checked in `FetchResponse` before issuing Beat-2
   (cause 1, `tval = pc + 2`, zero Beat-2 bus read).
3. **`Execute`:** `is_illegal` (2) > `ECALL` (8 in U / 9 in S / 11 in M) >
   `EBREAK` (3) > `WFI` (U illegal 2; M/S `!seq_ok` 1). Decoded CSR/`MRET`/
   `SRET` instructions latch into `prepared` and resolve in `Compute`.
4. **`Compute`:** taken branch/jump target alignment (`(target & 1) != 0`, 0) >
   range (1); `MRET` (S/U illegal 2; M target misalign 0 > range 1); `SRET` (U
   illegal 2; M/S target misalign 0 > range 1); `CSR` (`csr_illegal` 2 >
   `!seq_ok` 1); `cbo.*` (`cbo_priv_illegal` 2 > `!seq_ok` 1); other sequential
   ops `!seq_ok` (`(pc + length_bytes) >> 32 != 0`, 1). Valid loads/stores/
   atomics register `data_addr_r <= alu.result` and transition to `DataRequest`
   (zero PMP combinational cone in `Compute`).
5. **`DataRequest` / `DataMisalignPmp` / `CboCheck` / `DataResponse`:** on
   registered `data_addr_r` (or translated Sv39 PA), `DataRequest` checks
   `!data_in_range`, shared 29-bit `!data_pmp_ok`, and (`is_atomic &&
   !amo_allowed`) → cause 5 (load/`LR`) or 7 (store/`SC`/`AMO`), scanning
   `g0+1` / `g0+2` via `DataMisalignPmp` for misaligned multi-granule accesses,
   then atomic natural misalignment → cause 4 (`LR`) or 6 (`SC`/`AMO`).
   `CboCheck` scans all 4 × 8-byte chunks (8 × 4-byte PMP granules) for range,
   PMP (`W` for `cbo.zero`, `R || W` for `Zicbom`), and `amo_allowed` → cause 7
   (`tval = rs1`). Normal in-range, PMP-allowed misaligned loads/stores are
   rejected locally in `ingrid_spade_memory` and trap in `DataResponse` (4/6).
   Every trap latches into `TrapEntry` with zero bus command emitted.

---

## 4. Interrupt Sampling, Delegation, Priority, and `mtvec` / `stvec` Routing

The four external interrupt inputs (`irq_software`, `irq_timer`,
`irq_m_external` from PLIC Context 0, and `irq_s_external` from PLIC Context 1)
are **synchronous, active-high, level-sensitive** signals in the core clock
domain; the three S-mode software-writable pending latches (`seip_r`, `stip_r`,
`ssip_r`) and the 1-cycle registered `Sstc` timer comparator latch
(`sstc_stip_r`, updated each cycle from unsigned `mtime_value >= next_stimecmp`
for zero 80 MHz combinational critical-path impact) live inside
`ingrid_machine_csr` (delegatable via `mideleg = 0x0222`). `mip.SEIP` reads as
`seip_r || irq_s_external`, and `mip.STIP` reads as `sstc_stip_r` when
`menvcfg.STCE == 1` (read-only, direct S-mode timer delivery without M-mode
`MTI` trapping) or legacy software-writable `stip_r` when `menvcfg.STCE == 0`.

### Enable Logic, Delegation, and Priority

- **M-mode interrupts (`MEI > MSI > MTI`, causes `11, 3, 7`):** globally enabled
  whenever `priv < M`, or when `priv == M && mstatus.MIE == 1`. Always target
  M-mode (`mtvec`), preempting S-mode even when `sstatus.SIE == 0`.
- **Delegated S-mode interrupts (`SEI > SSI > STI`, causes `9, 1, 5` when
  `mideleg[bit] == 1`):** globally enabled whenever `priv == U`, or when
  `priv == S && sstatus.SIE == 1` (never taken while in M-mode). Target S-mode
  (`stvec`).
- **Sampling boundaries:** `FetchRequest` (`epc = pc`, `tval = 0`) and `Wait`
  (M-mode or S-mode `WFI`: wakes on any `(mie & mip) != 0` regardless of
  `MIE`/`SIE`; takes eligible trap with `epc = pc + length_bytes`, or resumes at
  `pc + length_bytes` if globally masked).
- **Trap vector calculation (`mtvec` or `stvec`):** `base = tvec & ~3`,
  `mode = tvec & 3`; synchronous exceptions always jump to `base`; interrupts in
  vectored mode (`mode == 1`) jump to `base + 4 * code`.

---

## 5. Trap Entry, `MRET` / `SRET`, and Timing Diagram

### Atomic State Updates

| Event | Privilege & `mstatus` / `sstatus` Update | `epc` / `cause` / `tval` | `pc` & `state` |
|---|---|---|---|
| **M-mode trap entry** | `MPP <= old priv`, `priv <= M`, `MPIE <= old MIE`, `MIE <= 0` | `mepc <= trap_pc & ~1`, `mcause <= cause`, `mtval <= tval` | `pc <= mtvec_target`, `state <= FetchRequest` |
| **Delegated S-mode trap entry** | `SPP <= old priv[0]` (`S=1` or `U=0`), `priv <= S`, `SPIE <= old SIE`, `SIE <= 0` | `sepc <= trap_pc & ~1`, `scause <= cause`, `stval <= tval` | `pc <= stvec_target`, `state <= FetchRequest` |
| **`MRET`** (M-mode only) | `priv <= old MPP` (`M`/`S`/`U`), `MPP <= U (0)`, `MIE <= old MPIE`, `MPIE <= 1` | Unchanged | `pc <= mepc`, `state <= FetchRequest` |
| **`SRET`** (M or S mode) | `priv <= old SPP` (`S` or `U`), `SPP <= U (0)`, `SIE <= old SPIE`, `SPIE <= 1` | Unchanged | `pc <= sepc`, `state <= FetchRequest` |

Every trap entry (`TrapEntry`), `MRET`, `SRET`, `cbo.*`, and `FENCE.I` also
clears any core-local `LR`/`SC` reservation (`res_valid_r <= false`). Traps
commit in the 1-cycle `TrapEntry` state (from registered `trap_cause_r`,
`trap_tval_r`, `trap_epc_r`) before transitioning to `FetchRequest`. `MRET` and
`SRET` resolve in `Compute`; if `mepc`/`sepc` targets an odd (`& 1 != 0`) or
out-of-range (`>> 32 != 0`) PC, it latches into `TrapEntry` with cause 0 or 1
(`tval = epc`) without applying the return privilege update.

```mermaid
sequenceDiagram
    participant Ext as Peripheral IRQ (50 MHz)
    participant FSM as CoreState FSM
    participant CSR as ingrid_machine_csr
    participant PMP as PMP matcher
    participant Bus as Avalon-MM Bus

    Note over Ext,Bus: Interrupt arrives while core executes a load (not sampled mid-instruction)
    Ext->>CSR: irq_m_external = 1 (PLIC Ctx 0 -> mip.MEIP = 1, mie.MEIE = 1)
    Note over FSM: Core finishes DataResponse (commits rd, pc <= pc+4) -> FetchRequest
    CSR-->>FSM: interrupt_pending = 1 (in S/U-mode ignores mstatus.MIE), cause
    Note over FSM,PMP: FetchRequest edge: fetch_allowed = 0 (NO avm_read emitted!) -> TrapEntry
    FSM->>CSR: [TrapEntry] trap_valid = 1, trap_pc = pc+4, trap_cause = MEI, trap_tval = 0
    Note over CSR: MPP <= old privilege, priv <= M, MPIE <= old MIE, MIE <= 0
    Note over FSM: pc <= csr.trap_target, state <= FetchRequest
    FSM->>PMP: Next cycle: fetch PMP check at trap_target (M-mode)
    FSM->>Bus: Allowed fetch issues avm_read at trap_target (handler first instr)

    Note over Ext,Bus: Handler clears peripheral IRQ, then executes MRET (M-mode)
    FSM->>CSR: [Compute] mret_valid = 1 (mret_target = mepc, in range & aligned)
    Note over CSR: priv <= old MPP, MPP <= U, MIE <= old MPIE, MPIE <= 1
    Note over FSM: pc <= mepc, state <= FetchRequest
    FSM->>PMP: Fetch PMP check at mepc under restored privilege
    FSM->>Bus: Next cycle: FetchRequest issues avm_read at mepc
```

---

## 6. Explicit Non-Goals and Scope Boundaries

- **Sv39 `ASIDLEN = 0` & Svade A/D policy:** `ingrid_spade_core` integrates the
  Sv39 MMU (`src/mmu.spade`) with `satp.MODE` supporting `Bare (0)` and
  `Sv39 (8)`, 16-entry unified FF TLB, and `SFENCE.VMA`. `ASID` bits
  `satp[59:44]` are RAZ/WI (`ASIDLEN = 0`), and `A`/`D` bits follow Svade
  (hardware faults on `A=0` or store `D=0` rather than writing back PTEs); see
  [Sv39 Memory Management Unit](./mmu-sv39.md) and
  [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md).
- **PMP S/U non-isolation:** PMP applies identically to S-mode and U-mode
  (`!is_m_mode`), isolating M-mode from S/U while Sv39 page tables isolate S
  from U.
- **Hardwired-zero `Zihpm` v0 & no RV32 `*h` counters:** `mhpmevent3..31`
  (`0x323..0x33F`), `mhpmcounter3..31` (`0xB03..0xB1F`), and `hpmcounter3..31`
  (`0xC03..0xC1F`) are implemented as **hardwired `0`** (zero live hardware
  event counters today; `mcounteren[31:3]`, `scounteren[31:3]`, and
  `mcountinhibit[31:3]` stay WARL-0). RV32 high-half counters (`0xB80..0xB9F`,
  `0xC80..0xC9F`) remain unsupported and trap Illegal (cause 2).
- **HPS master outside PMP:** PMP confines only the soft core's single
  Avalon-MM master; HPS accesses into shared BRAM and peripherals are outside
  PMP scope.

---

## 7. Future Real Performance Counters Roadmap

The current `Zihpm` v0 baseline provides architectural CSR compliance at zero
flip-flop and zero 50 MHz timing cost by mapping all 29 counters/events to
hardwired `0`. Wiring up **real hardware performance counters** is a high-value
next step for profiling Ingrid's 16 KiB L1 cache, Cyclone V DDR3 bandwidth, and
S-mode kernel workloads without perturbing runtime with software instrumentation.

### Candidate Event IDs Mapped to Existing RTL Signals

All of the events below already exist as clean single-cycle pulses or state
indicators in the current RTL and require no architectural redesign:

| Event Group | Candidate Events | Existing RTL Source Signals |
|---|---|---|
| **L1 Cache (`ingrid_cache_l1_v0`)** (`src/cache_l1_v0.spade`) | Read hits, read misses, write hits, write misses, 32-byte line refills, full/line invalidations (`INVAL_ALL` / `Zifencei` `FENCE.I` / `Zicbom` `cbo.*`) | `do_read_hit`, `is_lookup && !req_is_write && !cache_hit`, `do_write_hit`, `is_lookup && req_is_write && !cache_hit`, `ddr_read_arrived`, `is_inval_ack` (rising edge) |
| **DDR3 & SDRAM Wrapper** (`ingrid_spade_core_wrapper.sv`) | `f2h_sdram0` command `waitrequest` stall cycles, DDR3 read-response latency cycles, Cyclone V `dirty_bank_mask` drain-barrier cycles, low-bus ordering barrier cycles | `(avm_ddr_read \|\| avm_ddr_write) && avm_ddr_waitrequest`, `cache_busy` in `WaitRead`, `shim_state` in `C_DDR_DRAIN_CACHE..C_DDR_BANK_WAIT`, `C_BARRIER_ISSUE..C_BARRIER_WAIT` |
| **Core Fetch & Data Cycles** (`src/main.spade`) | Instruction-fetch cycles (Beat-1 & Beat-2 straddlers), data-bus wait cycles, 2-beat straddling fetches | `fetching \|\| awaiting_fetch \|\| fetching_hi \|\| awaiting_fetch_hi`, `requesting_data \|\| awaiting_data \|\| awaiting_amo_read \|\| requesting_amo_write \|\| awaiting_amo_write`, `beat1_needs_hi_beat` |
| **Instruction Mix & Control Flow** (`src/main.spade`) | Branches taken vs. not taken, loads retired, stores retired, atomics (`LR`/`SC` pass/fail/`AMO`), MDU multiplies/divides retired, `Zba`/`Zbb`/`Zbs` retires | `branch_taken_commit`, `branch_untaken_commit`, `load_commit`, `store_commit`, `lr_commit`/`sc_success_commit`/`sc_fail_commit`/`amo_commit`, `mdu_commit && prepared.is_multiply` / `is_divide`, `bitmanip_commit` |
| **Traps, IRQs & Sleep** (`src/main.spade`) | Synchronous exceptions taken, asynchronous interrupts taken, `WFI` sleep cycles | `trap_commit && !trap_cause_r[63]`, `trap_commit && trap_cause_r[63]`, `waiting` (`CoreState::Wait`) |

### Cyclone V 50 MHz Hardware Cost & Timing Trade-Offs

- **4 vs. 8 live 64-bit counters:** Each live counter requires a 64-bit
  accumulator (`mhpmcounterN`, 64 FFs + 64-bit `+1` carry chain), an event
  selector (`mhpmeventN`, ~5–6 FFs for 32–64 event IDs), and an arm on
  `ingrid_machine_csr`'s 64-bit `selected_read` mux. Starting with **4 live
  counters (`mhpmcounter3..6`, ~280 FFs, leaving `7..31` hardwired `0`)** keeps
  ALM usage low (~1% of `5CSEBA6U23I7`) and preserves the current `+0.8 ns`
  Slow-100 °C 50 MHz setup margin. Scaling to **8 live counters
  (`mhpmcounter3..10`, ~560 FFs)** widens `selected_read` and warrants a
  pre-grouped CSR read sub-mux for the HPM bank so `Compute` does not regress
  on Slow-100 °C timing.
- **Registered event pulses (critical-path isolation):** Every event pulse from
  `ingrid_spade_core`, `ingrid_cache_l1_v0`, and `ingrid_spade_core_wrapper`
  must pass through a **1-cycle pipeline register (`hpm_ev_r[E-1:0]`)** before
  feeding the per-counter event muxes and 64-bit incrementers. That completely
  decouples HPM logic from `state -> PMP -> regfile`, `Lookup -> hit/miss`, and
  `avm_ddr_waitrequest`, at the negligible cost of 1 cycle of counter skew
  relative to `mcycle`/`minstret` (explicitly permitted by the RISC-V spec).
- **Selective `mcountinhibit` / `mcounteren` / `scounteren` expansion:** Only
  the `k` implemented bits (`[3+k-1:3]`, e.g., `[6:3]` for 4 counters) need
  storage in `mcountinhibit`, `mcounteren`, and `scounteren` (remaining bits
  stay WARL-0). Checking `uro_counter_allowed` across 3 + 4 = 7 bits avoids a
  32-bit dynamic shifter on `csr_illegal` while allowing M-mode to freeze or
  delegate individual live HPM counters to S/U-mode cleanly.
- **`Sscofpmf` overflow IRQ & SBI PMU (`perf`) path:** Adding a 1-bit overflow
  latch on bit-63 wrap (`mhpmeventN.OF[63]`, `MINH[62]`/`SINH[61]`/`UINH[60]`
  privilege filters), read-only `scountovf` (`0xDA0`), and local counter
  overflow interrupt (`LCOFI`, cause `13`, `mip[13]`/`mie[13]`/`mideleg[13]`)
  unlocks sampling profilers. Pairing that with an M-monitor **SBI PMU**
  extension (`sbi_pmu_num_counters`, `sbi_pmu_counter_get_info`,
  `sbi_pmu_counter_config_matching`, `sbi_pmu_counter_start`/`stop`) lets the
  Zig S-mode kernel (and any future MMU/Linux `perf` stack) configure, read,
  and sample hardware counters through the standard RISC-V SBI interface.

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [Sv39 Memory Management Unit](./mmu-sv39.md)
- [Avalon-MM Memory Unit and Bus Contract](./avalon-memory-unit.md)
- [Platform Wrapper, CDC, and Peripherals](./platform-wrapper-and-bus.md)
- [Memory & Interrupt Map](../architecture/memory-and-irq-map.md)
- [M-Mode Trap and Interrupt MVP Contract](../subsystems/spade-core/m-mode-traps.md)
