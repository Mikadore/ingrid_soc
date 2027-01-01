# Sv39 Memory Management Unit (`ingrid_spade_mmu`)

**Sources:** `src/mmu.spade`, `sim/test/test_spade_mmu.py`, `build.py`

This page documents Ingrid's **Bare + Sv39 Memory Management Unit**
(`ingrid_spade_mmu` in `src/mmu.spade`), covering its architectural translation
contract (including ratified **RISC-V `Svpbmt` v1.0** page-based memory types
and **RISC-V `Svvptc` v1.0** invalid-to-valid PTE transitions without
`SFENCE.VMA`), exact fault precedence, permission and privilege matrix, entity
interface, 80 MHz Cyclone V microarchitecture (including the 16-entry unified
FF TLB with flat 4×4 lookup mux, direct `pmp_core_g_r` PTW shadow, and 1-cycle
`SFENCE.VMA`), standalone + integrated verification suites, and core-integration
architecture.

> [!NOTE]
> **Integrated & Verified (`master`):**
> - **Integrated into `ingrid_spade_core`:** `src/mmu.spade` is wired into
>   `src/main.spade` with writable `satp` (`MODE ∈ {Bare (0), Sv39 (8)}`,
>   `ASIDLEN = 0`), `mstatus.{MPRV,MXR,SUM,TVM}`, **`Svpbmt` v1.0**
>   (`menvcfg.PBMTE`, PTE `[62:61]` `PMA`/`NC`/`IO` decoded through the TLB to
>   registered core sideband `avm_pbmt[1:0]`), **`Svvptc` v1.0** (zero negative
>   leaf caching, zero non-leaf page-walk cache, immediate sequential
>   store-to-PTW visibility), `SFENCE.VMA`, delegated page faults
>   (`12`/`13`/`15`), shared 30-bit PMP checking for PTW PTE loads and final
>   PAs, and 2-beat RV64C cross-page fetch straddles.
> - **Baseline Bare + Sv39 verification (simulation, STA & live silicon):**
>   Verified via `test_ingrid_spade_sv39` (`8/8`, including whole-core
>   `Svvptc` demand paging without `SFENCE.VMA`), pre-`Svpbmt` 80 MHz 4-corner
>   Quartus STA ([Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md):
>   `81.87 / 82.22 MHz` top-level, `85.3 / 88.0 MHz` MMU implied Fmax,
>   `739.7 ALMs` inside `ingrid_spade_core`), and live **DE10-Nano silicon**
>   (`c44bfc2` 50 MHz OpenSBI v1.6 → Sv39 Zig kernel `satp = 0x8000000000080040`
>   and Buildroot Linux 6.12 LTS in
>   [Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md)
>   and [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md);
>   `1ddc25e` 80 MHz CoreMark and custom S/M-mode benchmarks in
>   [Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md)).
> - **`Svpbmt` v1.0 + `Svvptc` v1.0 verification (simulation, QSys torture & 4-corner 80 MHz STA):**
>   Passes standalone `test_spade_mmu` (`14/14`, including comprehensive
>   `Svvptc` L2/L1/L0 `V=0 -> V=1`, malformed/`A=0` recovery, and `D=0 -> D=1`
>   boundary checks), whole-core `test_ingrid_spade_sv39` (`8/8`), standalone
>   L1 `test_spade_cache_l1_v0` (`13/13`), integrated core+wrapper
>   `test_ingrid_spade_svpbmt` (`2/2`), Verilator ↔ Rust `hps-sim` E2E
>   (`11/11`, live OpenSBI v1.6 + `sstc`/`svpbmt`/`svvptc` DTB → Sv39 Zig
>   kernel), `10/10` QSys restart torture, and 4-corner 80 MHz Cyclone V
>   Quartus STA (**`82.39 / 83.09 MHz`**, `TNS = 0.000 ns` all 4 corners;
>   `Svvptc` required zero RTL edits). Live DE10-Nano silicon bring-up of
>   `Svpbmt` + `Sstc` + `Svvptc` remains an explicit operator step.
>
> For physical memory attributes, L1 cache coherence, and the pre-bus fault
> pipeline, see [Memory Model & Coherence](../architecture/memory-model-and-coherence.md).

---

## 1. Architectural Contract (`src/mmu.spade`)

`ingrid_spade_mmu` implements the RISC-V Privileged **Bare** and **Sv39**
virtual-memory modes behind a single request/response + PTW + shared-PMP
interface tailored for Ingrid's 32-bit physical address space (`ADDR_WIDTH = 32`)
and 80 MHz Cyclone V timing budget.

### Supported Modes, Page Sizes, and Policy Summary

| Property | Implemented Behavior (`src/mmu.spade`) |
|---|---|
| **Paging modes (`satp[63:60]`)** | **Bare (`0`)** and **Sv39 (`8`)**. Any other `satp.MODE` value falls back defensively to Bare bypass (`satp_mode != 8`). |
| **Page-table geometry** | 3-level radix-512 Sv39 tree (`level = 2, 1, 0`; 8-byte PTEs): **4 KiB** pages (`level = 0`), **2 MiB** megapages (`level = 1`), and **1 GiB** gigapages (`level = 2`). |
| **Physical address width** | **32 bits** (`ADDR_WIDTH = 32`, `rsp_paddr: uint<32>`). Any Bare/M-mode address with `vaddr[63:32] != 0`, or any walked root/non-leaf/leaf `PPN[43:20] != 0` (`PA >= 4 GiB`), raises `MmuFault::AccessFault`. |
| **A/D bit policy (Svade)** | **Software-managed Accessed/Dirty bits (`Svade`)**. The PTW is strictly read-only: a leaf PTE with `A == 0`, or a `Store` to a leaf PTE with `D == 0`, raises `MmuFault::PageFault`. |
| **Page-Based Memory Types (`Svpbmt` v1.0)** | Gated by `menvcfg.PBMTE` (`menvcfg[62]`, latched into `req_pbmte_r` on request acceptance). When `PBMTE == 1`, leaf PTE bits `[62:61]` select `00 = PMA`, `01 = NC` (uncached, weakly ordered), `10 = IO` (uncached, strongly ordered), or `11` (reserved → `MmuFault::PageFault`). Non-leaf PTEs must keep `[63:54] == 0`. Output on registered `rsp_pbmt[1:0]` (`00` in Bare/M-mode bypass and PTW reads). Software executes `SFENCE.VMA` after changing `menvcfg.PBMTE`. |
| **ASIDs & Global (`G`) bit** | **`ASIDLEN = 0`** (`satp[59:44]` ignored). Non-leaf `G` bits are legal and propagated down the walk (`entry.g = walk_g || pte.G`); `SFENCE.VMA` honors `G` via `sfence_flush_global` (`rs2 == x0`). |
| **PMP checking split** | Every Sv39 PTW PTE read queries the core's shared PMP checker via `ptw_pmp_valid` / `ptw_pmp_addr` → `ptw_pmp_ok` (always an **8-byte non-M `Load`**). Final-PA PMP checks remain in `ingrid_spade_core` using `rsp_paddr` and `rsp_eff_is_m_mode`. |
| **TLB, `Svvptc` v1.0 & negative caching** | 16-entry unified fully-associative FF TLB, round-robin replacement, 1-cycle `SFENCE.VMA` across all 4 modes. **Compliant with ratified `Svvptc` v1.0**: (1) only non-faulting leaf translations (`MmuFault::None`) are installed — invalid (`V=0`), malformed, PBMT-invalid, or Svade `A=0` PTEs are never negative-cached; (2) no non-leaf / page-walk cache exists — every TLB miss walks fresh from `satp.PPN` (L2 → L1 → L0); (3) sequential in-order execution over the unified write-through L1/Avalon bus makes `V=0 -> V=1` PTE stores immediately visible to the next PTW read without `SFENCE.VMA`. Architectural boundary: valid cached leaves (e.g., `V=1, A=1, D=0 -> D=1` or RO → RW upgrades) still hit the TLB and require `SFENCE.VMA`. |

### Effective Privilege & Data-Only `mstatus.MPRV`

On request acceptance (`Idle`), the MMU computes the effective privilege mode:

```text
eff_priv = if (priv == 3) && mstatus_mprv && (req_access != MmuAccess::Fetch) {
               mstatus_mpp
           } else {
               priv
           }
```

- **Instruction fetches (`MmuAccess::Fetch`)** are **never** affected by
  `mstatus.MPRV` and always use `priv` directly.
- **Data accesses (`Load` / `Store`)** in M-mode (`priv == 3`) with
  `mstatus.MPRV == 1` translate and check permissions under `mstatus.MPP`
  (`U = 0`, `S = 1`, or `M = 3`).
- `rsp_eff_is_m_mode` latches `eff_priv == 3` for the accepted request so the
  core applies the exact same effective M-mode privilege to its final-PA PMP
  check.

### Bare / M-Mode Bypass and Canonical 39-Bit VA Check

1. **Bare / effective M-mode bypass (`eff_priv == 3 || satp[63:60] != 8`):**
   - Immediately transitions `Idle -> Respond` with **zero** TLB lookup,
     **zero** PMP queries, and **zero** PTW memory reads.
   - If `req_vaddr[63:32] != 0`: returns `rsp_fault = MmuFault::AccessFault`,
     `rsp_paddr = 0`.
   - Otherwise: returns `rsp_fault = MmuFault::None`,
     `rsp_paddr = req_vaddr[31:0]`.
2. **Sv39 canonical 39-bit virtual address check (`eff_priv != 3 && satp[63:60] == 8`):**
   - Bits `req_vaddr[63:39]` (upper 25 bits) must all equal `req_vaddr[38]`
     (valid canonical ranges: `0x0000_0000_0000_0000..0x0000_003F_FFFF_FFFF` and
     `0xFFFF_FFC0_0000_0000..0xFFFF_FFFF_FFFF_FFFF`).
   - Any non-canonical VA immediately transitions `Idle -> Respond` with
     `rsp_fault = MmuFault::PageFault` and **zero** TLB/PMP/PTW activity.

### Sv39 PTE Format, Walk Rules, and Exact Fault Precedence

Each 64-bit Sv39 PTE is decoded by `decode_pte` (`RSW = pte[9:8]` ignored):

| Bits | Field | Walk / Decode Rule |
|---:|---|---|
| `[63]` | `N` (Reserved) | Must be `0` on both leaf and non-leaf PTEs (`Svnapot` not implemented); non-zero → `MmuFault::PageFault`. |
| `[62:61]` | `PBMT` (`Svpbmt` v1.0) | **Non-leaf PTEs** and **all PTEs when `menvcfg.PBMTE == 0`**: must be `00`, else `MmuFault::PageFault`. **Leaf PTEs when `menvcfg.PBMTE == 1`**: `00` = `PMA`, `01` = `NC` (uncached, weakly ordered), `10` = `IO` (uncached, strongly ordered), `11` = reserved → `MmuFault::PageFault` (takes priority over `PPN[43:20] != 0` `AccessFault`). |
| `[60:54]` | `Reserved` | Must be `0` on both leaf and non-leaf PTEs; non-zero → `MmuFault::PageFault`. |
| `[53:30]` | `PPN[43:20]` | Upper 24 PPN bits (`PA >= 4 GiB`). Non-zero → `MmuFault::AccessFault` (only after higher-priority `PageFault` checks pass). |
| `[29:10]` | `PPN[19:0]` | Lower 20 PPN bits covering the 32-bit physical address space. |
| `[9:8]` | `RSW` | Reserved for supervisor software; ignored by hardware. |
| `[7]` | `D` (Dirty) | Must be `0` on non-leaf PTEs (`PageFault`); must be `1` on leaf PTEs for `Store` (Svade → `PageFault`). |
| `[6]` | `A` (Accessed) | Must be `0` on non-leaf PTEs (`PageFault`); must be `1` on leaf PTEs for all accesses (Svade → `PageFault`). |
| `[5]` | `G` (Global) | Legal on **both** non-leaf and leaf PTEs. Accumulated during the walk (`walk_g_r = walk_g_r || pte.G`) and stored into the TLB entry (`walk_g_r || leaf.G`). |
| `[4]` | `U` (User) | Must be `0` on non-leaf PTEs (`PageFault`); governs U-mode and S-mode (`SUM`) access on leaves. |
| `[3:1]` | `X`, `W`, `R` | `R == 0 && W == 1` is reserved (`PageFault`). `R == 0 && X == 0` is a non-leaf pointer PTE; `R == 1 || X == 1` is a leaf PTE. |
| `[0]` | `V` (Valid) | `V == 0` → `MmuFault::PageFault`. |

**Exact fault-precedence order** (matching both `src/mmu.spade` and
`sv39_reference_translate` in `sim/test/test_spade_mmu.py`):

1. **Bare / effective M-mode bypass (`Idle`):** `req_vaddr[63:32] != 0` →
   `AccessFault`; otherwise succeeds (`None`).
2. **Canonical Sv39 VA check (`Idle`):** non-canonical `req_vaddr` → `PageFault`
   with zero PMP/PTW activity.
3. **TLB lookup (`TlbLookup`):**
   - On **TLB hit**: dynamically rechecks permissions, `eff_priv`, `mstatus.SUM`,
     `mstatus.MXR`, and Svade `D` (`A == 1` is guaranteed by install) with zero
     PTW reads; failure → `PageFault`, pass → `None` + assembled 32-bit PA.
   - On **TLB miss**: checks latched `satp.PPN[43:20] != 0` (`req_satp_ppn_hi_nonzero_r`)
     → `AccessFault` with **zero** PMP queries and **zero** PTW bus reads.
4. **Per-level walk (`level = 2`, then `1`, then `0`; `pte_addr = {ppn[19:0], vpn[level], 3'b0}`):**
   1. **PTW PMP check (`PtwPmpCheck`):** drives `ptw_pmp_valid = 1`,
      `ptw_pmp_addr = ptw_addr_r`. If `!ptw_pmp_ok` → `AccessFault` immediately;
      **`ptw_req_valid` is strictly suppressed** (zero bus read to a PMP-denied
      PTE address).
   2. **PTW bus read (`PtwIssueReq` / `PtwWaitRsp`):** issues 64-bit read at
      `ptw_addr_r`. If `ptw_rsp_fault` → `AccessFault`.
   3. **Basic PTE validity (`PtwDecode`):** if `!V || (!R && W) || pte[63] != 0 || pte[60:54] != 0 || (!req_pbmte_r && pte[62:61] != 0)`
      → `PageFault`.
   4. **Non-leaf pointer (`!R && !X`):**
      - If `level == 0 || D || A || U || pte[62:61] != 0` → **`PageFault`** (takes priority over
        `PPN[43:20] != 0`).
      - Else if `pte[53:30] != 0` → **`AccessFault`** (before descending).
      - Else accumulate `walk_g_r <= walk_g_r || pte.G`, register next
        `ptw_addr_r <= {pte.ppn20, vpn[level - 1], 3'b0}`, and loop to
        `PtwPmpCheck`.
   5. **Leaf PTE (`R || X`):**
      - **Reserved `PBMT` (`Svpbmt`):** when `req_pbmte_r == true && pte[62:61] == 2'b11`
        → **`PageFault`** (strictly before `PPN[43:20] != 0` `AccessFault`).
      - **Superpage alignment:** `level == 2 && pte[27:10] != 0` (1 GiB) or
        `level == 1 && pte[18:10] != 0` (2 MiB) → **`PageFault`**.
      - **Permissions, privilege, and Svade A/D (`check_leaf_perms`):** any
        failure → **`PageFault`**.
      - **32-bit PA range check (strictly AFTER all `PageFault` checks):** if
        `pte[53:30] != 0` → **`AccessFault`**.
      - **Success (`MmuFault::None`):** assembles 32-bit PA, latches `rsp_pbmt_r`
        (`pte[62:61]` when `req_pbmte_r`, else `0`), and installs the
        entry (including `pbmt`) into the TLB:
        - `level == 0` (4 KiB): `{pte[29:10], va[11:0]}`
        - `level == 1` (2 MiB): `{pte[29:19], va[20:0]}`
        - `level == 2` (1 GiB): `{pte[29:28], va[29:0]}`

> [!NOTE]
> Because **PageFault takes priority over the 32-bit PA `AccessFault`**, a
> leaf PTE with `PPN[43:20] != 0` that also fails superpage alignment, `R`/`W`/`X`,
> `U`/`SUM`, `MXR`, or Svade `A`/`D` returns `MmuFault::PageFault` rather than
> `MmuFault::AccessFault`. Similarly, a non-leaf PTE with `D`/`A`/`U` set or at
> `level == 0` returns `PageFault` even if its upper PPN bits are non-zero.

### Complete Permission & Privilege Matrix

#### Effective Mode Selection (`satp.MODE == Sv39`)

| Current `priv` | `mstatus.MPRV` | `mstatus.MPP` | `Fetch` `eff_priv` | `Load` / `Store` `eff_priv` | `rsp_eff_is_m_mode` (Fetch / Data) |
|---|---|---|---|---|---|
| `M (3)` | `0` | any | `M` (Bare bypass) | `M` (Bare bypass) | `true` / `true` |
| `M (3)` | `1` | `M (3)` | `M` (Bare bypass) | `M` (Bare bypass) | `true` / `true` |
| `M (3)` | `1` | `S (1)` | `M` (Bare bypass) | **`S` (Sv39 translated)** | `true` / `false` |
| `M (3)` | `1` | `U (0)` | `M` (Bare bypass) | **`U` (Sv39 translated)** | `true` / `false` |
| `S (1)` | ignored | ignored | `S` (Sv39 translated) | `S` (Sv39 translated) | `false` / `false` |
| `U (0)` | ignored | ignored | `U` (Sv39 translated) | `U` (Sv39 translated) | `false` / `false` |

#### Sv39 Leaf Permission & Svade Matrix (Valid, Aligned Leaf with `PPN[43:20] == 0`)

| `eff_priv` | Access | Leaf `U` | `mstatus.SUM` | `mstatus.MXR` | Leaf `R`/`W`/`X` Requirement | Svade `A`/`D` Requirement | Result on Failure |
|---|---|---|---|---|---|---|---|
| **`U (0)`** | `Fetch` | `1` required | ignored | ignored | `X == 1` | `A == 1` (`D` ignored) | `PageFault` |
| **`U (0)`** | `Load` | `1` required | ignored | `0`: `R == 1`<br/>`1`: `R == 1 \|\| X == 1` | `R \|\| (MXR && X)` | `A == 1` (`D` ignored) | `PageFault` |
| **`U (0)`** | `Store` | `1` required | ignored | ignored | `W == 1` (and `R == 1` via validity) | **`A == 1 && D == 1`** | `PageFault` |
| **`S (1)`** | `Fetch` | **`0` required** | **ignored** (`U=1` faults even if `SUM=1`) | ignored | `X == 1` | `A == 1` (`D` ignored) | `PageFault` |
| **`S (1)`** | `Load` | `0` or (`1` with `SUM=1`) | required iff `U == 1` | `0`: `R == 1`<br/>`1`: `R == 1 \|\| X == 1` | `R \|\| (MXR && X)` | `A == 1` (`D` ignored) | `PageFault` |
| **`S (1)`** | `Store` | `0` or (`1` with `SUM=1`) | required iff `U == 1` | ignored | `W == 1` (and `R == 1` via validity) | **`A == 1 && D == 1`** | `PageFault` |
| **`M (3)`** | Any | bypass (no PTE walk) | ignored | ignored | bypass | bypass | `AccessFault` iff `vaddr[63:32] != 0` |

---

## 2. Entity Interface & Port Tables

### Public Spade Types (`src/mmu.spade`)

| Type | Kind | Variants / Fields | Flattened `ingrid_spade_mmu_dut` Encoding |
|---|---|---|---|
| `MmuAccess` | `pub enum` | `Fetch`, `Load`, `Store` | `req_access: uint<2>`: `0` = `Fetch`, `1` = `Load`, `2` (or `3`) = `Store` |
| `MmuFault` | `pub enum` | `None`, `PageFault`, `AccessFault` | `rsp_fault: inv uint<2>`: `0` = `None`, `1` = `PageFault`, `2` = `AccessFault` |
| `MmuResult` | `pub struct` | 16 output signals driven by `ingrid_spade_mmu` (table below, including registered `rsp_pbmt`, ungated `ptw_addr_raw`, and 1-cycle-earlier `ptw_addr_update_en`/`ptw_addr_next` for direct `pmp_core_g_r` shadowing) | Expanded 1:1 to `inv` ports on `ingrid_spade_mmu_dut` (`#[no_mangle(all)]`; `ptw_addr_raw` / `ptw_addr_update_en` / `ptw_addr_next` internal to core) |

### `ingrid_spade_mmu` Input Ports

| Group | Port | Spade Type | Width | Description |
|---|---|---|---:|---|
| **Clock / Reset** | `clk` | `clock` | 1 | Core clock (`core_pll.outclk0`, 80 MHz default). |
| **Clock / Reset** | `rst` | `bool` | 1 | Synchronous active-high reset; returns FSM to `Idle`, clears active outputs, invalidates all 16 TLB entries. |
| **CSR Controls** | `satp` | `uint<64>` | 64 | Supervisor address translation and protection (`MODE = [63:60]`, `ASID = [59:44]` ignored, `PPN = [43:0]`). |
| **CSR Controls** | `priv` | `uint<2>` | 2 | Current privilege level (`0` = U, `1` = S, `3` = M). |
| **CSR Controls** | `mstatus_mprv` | `bool` | 1 | Modify privilege (`mstatus.MPRV`); applies to `Load`/`Store` in M-mode only, never `Fetch`. |
| **CSR Controls** | `mstatus_mpp` | `uint<2>` | 2 | Machine previous privilege (`mstatus.MPP`) used when `priv == 3 && mstatus_mprv && !Fetch`. |
| **CSR Controls** | `mstatus_mxr` | `bool` | 1 | Make executable readable (`mstatus.MXR`); allows `Load` on `X=1` leaves. |
| **CSR Controls** | `mstatus_sum` | `bool` | 1 | Permit supervisor user memory access (`mstatus.SUM`); allows S-mode `Load`/`Store` (never `Fetch`) on `U=1` leaves. |
| **CSR Controls** | `menvcfg_pbmte` | `bool` | 1 | `Svpbmt` enable (`menvcfg.PBMTE`, bit 62); latched into `req_pbmte_r` on `req_accept` to enable leaf PTE `[62:61]` decoding. |
| **Translation Req** | `req_valid` | `bool` | 1 | Core requests translation of `req_vaddr` for `req_access`. Sampled on `req_valid && req_ready`. |
| **Translation Req** | `req_vaddr` | `uint<64>` | 64 | 64-bit virtual address (latched as 39-bit canonical VA after `Idle`). |
| **Translation Req** | `req_access` | `MmuAccess` | enum (`2b` in DUT) | Access kind: `Fetch`, `Load`, or `Store`. |
| **Response** | `rsp_ready` | `bool` | 1 | Core ready to consume registered translation response in `Respond`. |
| **SFENCE.VMA** | `sfence_valid` | `bool` | 1 | Core requests 1-cycle TLB invalidation (has priority over `req_valid` in `Idle`). |
| **SFENCE.VMA** | `sfence_vaddr_valid` | `bool` | 1 | `true` when `rs1 != x0` (invalidate matching VA / covering superpages); `false` for all VAs. |
| **SFENCE.VMA** | `sfence_flush_global` | `bool` | 1 | `true` when `rs2 == x0` (flush global `G=1` entries too); `false` preserves `G=1` entries. |
| **SFENCE.VMA** | `sfence_vaddr` | `uint<64>` | 64 | Target virtual address when `sfence_vaddr_valid == true` (`vpn = sfence_vaddr[38:12]`). |
| **Shared PMP** | `ptw_pmp_ok` | `bool` | 1 | Combinational PMP verdict from the core's shared PMP checker for `ptw_pmp_addr` (8-byte non-M `Load`). |
| **PTW Memory** | `ptw_req_ready` | `bool` | 1 | Memory subsystem ready to accept 64-bit PTW read at `ptw_req_addr`. |
| **PTW Memory** | `ptw_rsp_valid` | `bool` | 1 | 64-bit PTW read response valid (latency ≥ 0 supported, including same-cycle during `PtwIssueReq`). |
| **PTW Memory** | `ptw_rsp_rdata` | `uint<64>` | 64 | 64-bit little-endian PTE read data. |
| **PTW Memory** | `ptw_rsp_fault` | `bool` | 1 | Physical bus/memory error on PTW read (`MmuFault::AccessFault`). |

### `MmuResult` Output Bundle (and `ingrid_spade_mmu_dut` `inv` Outputs)

| Group | Field / Port | Spade Type | Width | Driving Rule & Stability Invariant |
|---|---|---|---:|---|
| **Translation Req** | `req_ready` | `bool` | 1 | `!rst && is_idle && !sfence_valid`. Drops to `0` whenever `sfence_valid` is asserted in `Idle`. |
| **Response** | `rsp_valid` | `bool` | 1 | `!rst && is_respond`. Held high until `rsp_valid && rsp_ready && !rst`. |
| **Response** | `rsp_paddr` | `uint<32>` | 32 | Registered `rsp_paddr_r` (valid when `rsp_fault == None`; unspecified on fault); held stable across `rsp_ready == 0`. |
| **Response** | `rsp_fault` | `MmuFault` | enum (`2b` in DUT) | Registered `rsp_fault_r` (`None`, `PageFault`, or `AccessFault`); held stable across `rsp_ready == 0`. |
| **Response** | `rsp_eff_is_m_mode` | `bool` | 1 | Registered `rsp_eff_is_m_r` (`eff_priv == 3` for the accepted request); held stable across `rsp_ready == 0`. |
| **Response** | `rsp_pbmt` | `uint<2>` | 2 | Registered `rsp_pbmt_r` (`00` = `PMA` / Bare / M-bypass, `01` = `NC`, `10` = `IO`; valid when `rsp_fault == None`, unspecified on fault); held stable across `rsp_ready == 0` and latched into `ingrid_spade_core`'s `pa_pbmt_r` → `avm_pbmt` only on non-faulting translations. |
| **SFENCE.VMA** | `sfence_ready` | `bool` | 1 | `!rst && is_idle`. Strictly takes priority over `req_valid` when both assert in `Idle`. |
| **Shared PMP** | `ptw_pmp_valid` | `bool` | 1 | `!rst && is_ptw_pmp`. Active for 1 cycle before every PTW bus read. |
| **Shared PMP** | `ptw_pmp_addr` | `uint<32>` | 32 | Driven directly from registered `ptw_addr_r` during `PtwPmpCheck` (`0` otherwise); always 8-byte aligned (`[2:0] == 0`). |
| **Shared PMP** | `ptw_addr_raw` | `uint<32>` | 32 | Ungated `ptw_addr_r` FF output (retained for observability / compatibility). |
| **Shared PMP** | `ptw_addr_update_en`, `ptw_addr_next` | `bool`, `uint<32>` | 1, 32 | 1-cycle-earlier PTW address update strobe (`req_accept \|\| ptw_descend`) and next 32-bit PTE address so `ingrid_spade_core` shadows `ptw_addr_r` directly into `pmp_core_g_r` with zero combinational mux ahead of `pmp_access_allowed_pa32`. |
| **PTW Memory** | `ptw_req_valid` | `bool` | 1 | `!rst && is_ptw_issue`. Driven solely from FF state; never asserted if `ptw_pmp_ok == 0`. |
| **PTW Memory** | `ptw_req_addr` | `uint<32>` | 32 | Driven directly from registered `ptw_addr_r` during `PtwIssueReq` (`0` otherwise); always 8-byte aligned and held bit-stable across arbitrary `ptw_req_ready == 0` stalls. |
| **PTW Memory** | `ptw_rsp_ready` | `bool` | 1 | `!rst && (is_ptw_issue || is_ptw_wait)`. Accepts latency-0 (`PtwIssueReq && ptw_req_ready && ptw_rsp_valid`) and latency ≥ 1 (`PtwWaitRsp && ptw_rsp_valid`) responses. |
| **Status** | `busy` | `bool` | 1 | `!rst && !is_idle`. High for the entire translation lifetime until `Respond` exits to `Idle`. |

### Handshake & Reset Invariants

- **`SFENCE.VMA` priority over `req_valid`:** in `Idle`, `sfence_accept = is_idle && !rst && sfence_valid` and `req_accept = is_idle && !rst && !sfence_valid && req_valid`. When both assert on the same cycle, `sfence_ready == 1`, `req_ready == 0`, the TLB invalidates in that single cycle, and the pending translation waits until the next cycle.
- **Request context isolation:** once `req_accept` fires, all request-relevant inputs (`req_va39_r`, `req_access_r`, `req_eff_is_u_r`, `req_mxr_r`, `req_sum_r`, `req_pbmte_r`, `req_satp_ppn_hi_nonzero_r`, `rsp_eff_is_m_r`, initial `ptw_addr_r`) are latched into FFs so subsequent input changes cannot perturb an in-flight walk.
- **Zero combinational PTW command path:** `ptw_req_valid` and `ptw_req_addr` depend solely on `state == PtwIssueReq`, `ptw_addr_r`, and `!rst`. Backpressure on `ptw_req_ready == 0` holds the exact 8-byte-aligned address until acceptance.
- **Shared PMP contract:** `ptw_pmp_valid` / `ptw_pmp_addr` query the core's shared precomputed PMP checker with `access_size = 8`, `is_m_mode = false`, `access = PmpAccess::Load`. When `!ptw_pmp_ok`, the FSM transitions `PtwPmpCheck -> Respond` (`AccessFault`) and never enters `PtwIssueReq`.
- **Synchronous reset (`rst`):** clears `state <= Idle`, zeroes all walk/response registers, clears `rsp_valid`/`ptw_req_valid`/`ptw_pmp_valid`/`busy`, and resets all 16 `TlbEntry` slots to `valid = false` (`tlb_repl_ptr <= 0`). Mid-walk reset recovers cleanly on the very next cycle after `rst` deasserts.

---

## 3. Microarchitecture & 80 MHz Cyclone V Timing Boundaries

### FSM State Diagram (`MmuState`)

```mermaid
stateDiagram-v2
    [*] --> Idle : rst = 1 (clears all 16 TLB entries)

    Idle --> Idle : sfence_valid (1-cycle TLB inval, priority over req)
    Idle --> Respond : req_accept & (Bare/M-bypass or non-canonical VA)
    Idle --> TlbLookup : req_accept & canonical Sv39 (latches context & L2 ptw_addr_r)

    TlbLookup --> Respond : tlb_hit (dynamic perm check -> None or PageFault)
    TlbLookup --> Respond : !tlb_hit & satp.PPN[43:20] != 0 (AccessFault)
    TlbLookup --> PtwPmpCheck : !tlb_hit & satp.PPN[43:20] == 0

    PtwPmpCheck --> Respond : !ptw_pmp_ok (AccessFault, zero bus read)
    PtwPmpCheck --> PtwIssueReq : ptw_pmp_ok

    PtwIssueReq --> PtwIssueReq : !ptw_req_ready (holds ptw_addr_r stable)
    PtwIssueReq --> PtwWaitRsp : ptw_req_ready & !ptw_rsp_valid (latency >= 1)
    PtwIssueReq --> Respond : ptw_req_ready & ptw_rsp_valid & ptw_rsp_fault (AccessFault)
    PtwIssueReq --> PtwDecode : ptw_req_ready & ptw_rsp_valid & !ptw_rsp_fault (latency 0, latches pte_r)

    PtwWaitRsp --> PtwWaitRsp : !ptw_rsp_valid
    PtwWaitRsp --> Respond : ptw_rsp_valid & ptw_rsp_fault (AccessFault)
    PtwWaitRsp --> PtwDecode : ptw_rsp_valid & !ptw_rsp_fault (latches pte_r)

    PtwDecode --> PtwPmpCheck : valid non-leaf & ppn_hi == 0 (descend level, register next ptw_addr_r)
    PtwDecode --> Respond : valid leaf (TLB install if None) or PageFault / AccessFault

    Respond --> Respond : !rsp_ready (holds rsp_* stable)
    Respond --> Idle : rsp_ready
```

### Per-State Timing & Activity Table

| State | Active Outputs | Operations Performed | Timing-Boundary Role (80 MHz Cyclone V) |
|---|---|---|---|
| `Idle` | `sfence_ready = !rst`, `req_ready = !rst && !sfence_valid`, `busy = 0` | Accepts `SFENCE.VMA` (1-cycle parallel TLB clear) or latches request context (`req_va39_r`, CSR flags, `rsp_eff_is_m_r`, L2 `ptw_addr_r`, `walk_level_r = 2`, `walk_g_r = false`). Evaluates Bare bypass and `is_canonical_sv39`. | Keeps TLB lookup and PTW isolated from core-side muxes and changing CSR/address wires. |
| `TlbLookup` | `busy = 1` | Runs flat 4×4 group lookup (`tlb_lookup` via `tlb_group4`) over 27-bit `TlbLookupPayload` on registered `req_vpn_r`, dynamically checks `check_leaf_perms` on hit, or checks `req_satp_ppn_hi_nonzero_r` on miss. | Pure FF-to-FF TLB lookup + decoupled `rsp_paddr_r` PA assembly (`87.6 / 88.5 MHz` STA); never shares a cycle with PMP or bus arbitration. |
| `PtwPmpCheck` | `ptw_pmp_valid = 1`, `ptw_pmp_addr = ptw_addr_r`, `busy = 1` | Queries shared 30-bit PMP checker on registered `ptw_addr_r`. | Separates PMP combinational tree from `ptw_addr_r` computation and from `avm` bus request emission. |
| `PtwIssueReq` | `ptw_req_valid = 1`, `ptw_req_addr = ptw_addr_r`, `ptw_rsp_ready = 1`, `busy = 1` | Drives FF-backed 64-bit PTW read until `ptw_req_ready`; latches `pte_r <= ptw_rsp_rdata` on latency-0 response. | Zero combinational path into `ptw_req_*`; cuts memory-read data into `pte_r` before PTE decode. |
| `PtwWaitRsp` | `ptw_rsp_ready = 1`, `busy = 1` | Waits for delayed `ptw_rsp_valid`; latches `pte_r <= ptw_rsp_rdata` (or faults to `Respond`). | Isolates external DDR/BRAM read-data return from PTE validation and PA assembly. |
| `PtwDecode` | `busy = 1` | Decodes registered `pte_r`: validates `V`/`R`/`W`/`X`/`D`/`A`/`U`/reserved bits, superpage alignment, `check_leaf_perms`, and `ppn_hi_nonzero`. Either registers next-level `ptw_addr_r`/`walk_g_r` or installs non-faulting leaf into TLB and registers `rsp_paddr_r`/`rsp_fault_r`. | Operates strictly from registered `pte_r` and `req_*_r`; pre-registers next-level `ptw_addr_r` before `PtwPmpCheck`. |
| `Respond` | `rsp_valid = 1`, `rsp_paddr`, `rsp_fault`, `rsp_eff_is_m_mode`, `busy = 1` | Holds registered response stable until `rsp_ready`. | Clean registered handoff back into `ingrid_spade_core` before final-PA PMP check. |

### 16-Entry Unified FF TLB Organization

The TLB is implemented as a 16-entry register array (`tlb: [TlbEntry; 16]`) so
that synchronous reset and all four `SFENCE.VMA` modes complete in **1 cycle**:

| `TlbEntry` Field | Type | Width | Semantics |
|---|---|---:|---|
| `valid` | `bool` | 1 | Cleared on synchronous `rst` and matching `SFENCE.VMA`. |
| `vpn` | `uint<27>` | 27 | Cached `va[38:12]`. Compared with superpage masking: `level == 2` compares `[26:18]` (9b), `level == 1` compares `[26:9]` (18b), `level == 0` compares `[26:0]` (27b). |
| `ppn20` | `uint<20>` | 20 | Lower 20 PPN bits (`pte[29:10]`), validated to have `PPN[43:20] == 0`. |
| `level` | `uint<2>` | 2 | Leaf page-size tag (`0` = 4 KiB, `1` = 2 MiB, `2` = 1 GiB). |
| `r`, `w`, `x`, `u` | `bool` | 4 | Cached leaf permissions and user bit, dynamically rechecked on every hit. |
| `g` | `bool` | 1 | Effective global bit (`walk_g_r \|\| pte.G`), capturing global attributes set on either non-leaf pointers or the leaf PTE. |
| `d` | `bool` | 1 | Cached Svade dirty bit (`pte[7]`), dynamically rechecked on `Store` hits (`A == 1` is implicit for every installed entry). |
| `pbmt` | `uint<2>` | 2 | Cached `Svpbmt` page-based memory type (`pte[62:61]` when `menvcfg.PBMTE == 1`, else `00`), carried through `TlbLookupPayload` into `rsp_pbmt_r` on TLB hits and cleared on `SFENCE.VMA`/reset. |

Key TLB microarchitectural properties:

- **Flat 4×4 group priority lookup tree (`tlb_lookup` / `tlb_group4`):** computes
  16 parallel match signals (`entries[i].valid && tlb_entry_matches_vpn(entries[i], vpn)`),
  then reduces 16 → 4 → 1 across a compact 29-bit `TlbLookupPayload`
  (`ppn20`, `level`, `r`, `w`, `x`, `u`, `d`, `pbmt`, omitting `valid`/`vpn`/`g`) with
  `rsp_paddr_r` decoupled from `ptw_pmp_ok` (lower slot index wins on any
  hypothetical overlap), achieving `>85 MHz` Cyclone V timing closure.
- **Dynamic permission / CSR / Svade-`D` recheck on hit:** on a TLB hit in
  `TlbLookup`, `check_leaf_perms` re-evaluates `r`, `w`, `x`, `u`, `a = true`,
  `d` against the *current* request's `req_access_r`, `req_eff_is_u_r`,
  `req_mxr_r`, and `req_sum_r`. Switching `mstatus.SUM`, `mstatus.MXR`,
  `priv`, or issuing a `Store` to a cached `D == 0` page therefore produces the
  exact architectural result with **zero** PTW reads and without requiring an
  `SFENCE.VMA`.
- **Non-faulting-leaf-only install & round-robin replacement:** `tlb_install = is_ptw_decode && ptw_decode_ok` writes `new_tlb_entry` at `tlb_repl_ptr: uint<4>` and increments `tlb_repl_ptr` modulo 16. Faulting translations (`V == 0`, permission/Svade faults, `AccessFault`) never allocate a TLB slot.
- **All 4 1-cycle `SFENCE.VMA` invalidation modes (`tlb_should_inval`):**
  Every entry is evaluated in parallel on `sfence_accept`:
  `e.valid && (sfence_flush_global || !e.g) && (!sfence_vaddr_valid || tlb_entry_matches_vpn(e, sfence_vpn))`.

| `SFENCE.VMA` Operand Form | `sfence_vaddr_valid` (`rs1 != x0`) | `sfence_flush_global` (`rs2 == x0`) | Entries Invalidated (1 Cycle) |
|---|---|---|---|
| `sfence.vma x0, x0` | `false` | `true` | **All** entries (both `G=0` and `G=1`). |
| `sfence.vma x0, rs2` | `false` | `false` | All **non-global** (`G=0`) entries; preserves `G=1` (including non-leaf-propagated `G=1`). |
| `sfence.vma rs1, x0` | `true` | `true` | Entries matching `sfence_vaddr` (including covering 2 MiB / 1 GiB superpages), **including `G=1`**. |
| `sfence.vma rs1, rs2` | `true` | `false` | **Non-global** (`G=0`) entries matching `sfence_vaddr` (including covering superpages); preserves `G=1`. |

### Transaction Timelines

```mermaid
sequenceDiagram
    participant Core as "Core (Client)"
    participant MMU as "ingrid_spade_mmu"
    participant PMP as "Shared PMP Checker"
    participant Mem as "PTW Memory (64-bit)"

    Note over Core,Mem: 1. 3-Level Sv39 PTW Miss (4 KiB Leaf) + Shared PMP + TLB Install
    Core->>MMU: req_valid=1, req_vaddr=VA (canonical), req_access=Load
    Note right of MMU: Idle -> TlbLookup (latches context + L2 ptw_addr_r)
    Note right of MMU: TlbLookup -> PtwPmpCheck (TLB miss, satp.PPN[43:20] == 0)
    MMU->>PMP: ptw_pmp_valid=1, ptw_pmp_addr=L2_PTE_PA (8B non-M Load)
    PMP-->>MMU: ptw_pmp_ok=1
    MMU->>Mem: ptw_req_valid=1, ptw_req_addr=L2_PTE_PA
    Mem-->>MMU: ptw_req_ready=1 -> ptw_rsp_valid=1, L2 non-leaf PTE
    Note right of MMU: PtwDecode (L2 -> L1, accumulates walk_g_r, latches L1 ptw_addr_r)
    MMU->>PMP: ptw_pmp_valid=1, ptw_pmp_addr=L1_PTE_PA
    PMP-->>MMU: ptw_pmp_ok=1
    MMU->>Mem: ptw_req_valid=1, ptw_req_addr=L1_PTE_PA
    Mem-->>MMU: ptw_req_ready=1 -> ptw_rsp_valid=1, L1 non-leaf PTE
    Note right of MMU: PtwDecode (L1 -> L0, latches L0 ptw_addr_r)
    MMU->>PMP: ptw_pmp_valid=1, ptw_pmp_addr=L0_PTE_PA
    PMP-->>MMU: ptw_pmp_ok=1
    MMU->>Mem: ptw_req_valid=1, ptw_req_addr=L0_PTE_PA
    Mem-->>MMU: ptw_req_ready=1 -> ptw_rsp_valid=1, L0 leaf PTE (R=1, A=1)
    Note right of MMU: PtwDecode: valid leaf -> installs TlbEntry[repl_ptr], repl_ptr++
    MMU-->>Core: rsp_valid=1, rsp_paddr=PA32, rsp_fault=None, rsp_eff_is_m_mode=0
    Core->>MMU: rsp_ready=1 (Respond -> Idle)

    Note over Core,Mem: 2. Subsequent TLB Hit (Different Offset in Same Page, Zero PTW Reads)
    Core->>MMU: req_valid=1, req_vaddr=VA_same_page, req_access=Load
    Note right of MMU: Idle -> TlbLookup (flat 4x4 group hit + dynamic check_leaf_perms)
    MMU-->>Core: rsp_valid=1, rsp_paddr=PA32_2, rsp_fault=None (0 PMP / 0 Mem ops)
    Core->>MMU: rsp_ready=1 (Respond -> Idle)

    Note over Core,Mem: 3. Simultaneous SFENCE.VMA + Translation Request in Idle
    Core->>MMU: sfence_valid=1 AND req_valid=1
    MMU-->>Core: sfence_ready=1, req_ready=0 (1-cycle TLB invalidation wins)
    Note right of MMU: Next cycle (sfence_valid=0): req_ready=1 accepts waiting translation
```

---

## 4. Verification & Core Integration Checklist

### Running the Standalone MMU Contract Suite

`build.py` registers `ingrid_spade_mmu_dut` in `filesets` and
`("test_spade_mmu", "ingrid_spade_mmu_dut")` in `sim.spade_tests`:

```bash
# 1. Compile Spade sources (emits ingrid_spade_mmu_dut into build/spade.sv)
uv run ingrid build spade

# 2. Run the standalone 14-test Sv39 MMU cocotb contract suite (Verilator)
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_spade_mmu_dut --test-module test_spade_mmu

# 3. Same suite under licensed Questa
uv run python -m pybuild.sim.runner --root . --sim questa \
    --dut ingrid_spade_mmu_dut --test-module test_spade_mmu

# 4. Run the full Spade cocotb suite (includes test_spade_mmu)
uv run ingrid test spade --sim verilator
```

### Standalone Test Coverage (`sim/test/test_spade_mmu.py`, `14/14` Pass)

Every test compares DUT outputs against an independent Python Sv39 reference
model (`sv39_reference_translate`) and a protocol-checking PTW + PMP responder
BFM (`PtwResponderBfm`) that asserts 8-byte alignment, command stability across
stalls, and **zero bus reads to PMP-denied addresses**:

| # | Test Name | Milestone | Verified Behavior |
|---:|---|---|---|
| 1 | `test_reset_and_idle_defaults` | M1 (PTW) | Reset defaults, mid-walk synchronous reset recovery, post-reset walk completion. |
| 2 | `test_bare_mode_and_mprv` | M1 (PTW) | Bare mode across M/S/U, `vaddr[63:32] != 0` `AccessFault`, M-mode bypass, data-only `MPRV` (`Fetch` stays M-mode while `Load`/`Store` translate as S), `MPP=M`, defensive Bare fallback on unsupported `satp.MODE`. |
| 3 | `test_non_canonical_vaddr_page_faults` | M1 (PTW) | Non-canonical Sv39 VAs raise `PageFault` immediately with zero PMP/PTW activity; canonical boundaries (`0x0000_003F_FFFF_F000`, `0xFFFF_FFC0_0000_0000`) initiate L2 walks. |
| 4 | `test_sv39_4k_2m_1g_walks` | M1 (PTW) | 3-level 4 KiB (low & high canonical), 2-level 2 MiB megapage, and 1-level 1 GiB gigapage walks with exact read counts (`3`/`2`/`1`). |
| 5 | `test_sv39_pte_validity_and_superpage_alignment` | M1 (PTW) | `V=0`, reserved `W=1 && R=0`, non-zero `pte[63:54]` (leaf & non-leaf), non-leaf at L0, non-leaf `D`/`A`/`U` faults, legal non-leaf `G=1`, misaligned 1 GiB / 2 MiB superpages. |
| 6 | `test_sv39_permission_matrix_and_svade` | M1 (PTW) | Exhaustive `U/S × Fetch/Load/Store × (R,W,X) × U × SUM × MXR` matrix, explicit S-mode `Fetch` on `U=1` with `SUM=1` fault, and all 4 Svade `(A,D)` combinations. |
| 7 | `test_sv39_access_faults_and_priority` | M1 (PTW) | `satp.PPN[43:20] != 0` (0 PMP/bus ops), non-leaf `PPN[43:20] != 0`, leaf `PageFault`-before-`AccessFault` priority (permission & Svade `A=0`), PMP denial at L2/L1/L0 (asserting zero bus read to denied PA), bus `ptw_rsp_fault` at L2/L1/L0. |
| 8 | `test_ptw_handshake_stalls_latencies_and_backpressure` | M1 (PTW) | Combined `ptw_req_ready` stalls (0..4 cycles), latency-0 and delayed `ptw_rsp_valid` (0..7 cycles), and `rsp_ready` backpressure stability (0..5 cycles). |
| 9 | `test_sv39_randomized_reference_scoreboard` | M1 (PTW) | 250-op deterministic seeded (`0x5F39_0001`) randomized scoreboard across two Sv39 trees + Bare mode, mixed 4K/2M/1G, faults, PMP/bus errors, CSR switches, stalls, and latencies. |
| 10 | `test_tlb_hit_avoids_ptw_and_rechecks_permissions` | M2 (TLB) | 4K/2M/1G TLB hits issue 0 PTW reads across offsets; dynamic `MXR`/`SUM`/`priv`/Svade-`D` rechecks on cached entries with 0 PTW reads. |
| 11 | `test_tlb_sfence_vma_modes_and_global_bit` | M2 (TLB) | All 4 `SFENCE.VMA` modes, leaf and non-leaf-propagated `G=1` preservation, superpage targeted invalidation at alternate offset, and simultaneous `sfence_valid` priority over `req_valid`. |
| 12 | `test_tlb_capacity_replacement_and_satp_switch` | M2 (TLB) | 24-page overflow across the 16-entry TLB, clean round-robin eviction, and proof that faulting PTEs (`V=0`) are never negative-cached. |
| 13 | `test_svpbmt_leaf_nonleaf_tlb_and_priority` | Svpbmt | `menvcfg.PBMTE=0` vs. `1` leaf `PBMT ∈ {PMA, NC, IO, Reserved}`, non-leaf `PBMT != 0` fault regardless of `PBMTE`, TLB `pbmt` caching/hit propagation, `SFENCE.VMA` reload, and Bare/M-mode `PMA` forcing. |
| 14 | `test_svvptc_invalid_to_valid_without_sfence` | Svvptc | Zero-`SFENCE.VMA` `V=0 -> V=1` transitions across L2/L1/L0 (4 KiB, 2 MiB, 1 GiB, plus L2/L1 non-leaf pointers) for Fetch/Load/Store in S & U modes; malformed/PBMT-invalid/Svade `A=0` → valid recovery without `SFENCE.VMA`; negative boundary check proving cached `V=1, A=1, D=0 -> D=1` and RO → RW upgrades still hit the TLB and require `SFENCE.VMA`. |

### Core Integration Summary (Completed on `master`)

`ingrid_spade_mmu` is wired into `ingrid_spade_core` with all of the following
coordinated components verified in Verilator cocotb (`test_ingrid_spade_sv39`),
Quartus 4-corner 80 MHz STA, and live DE10-Nano hardware
([Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md),
[Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md)):

1. **CSR & decode updates (`src/csr.spade`, `src/decode.spade`):**
   - Make `satp` (`0x180`) writable with WARL `MODE ∈ {Bare (0), Sv39 (8)}`,
     `ASID = 0` (WARL-0), and `PPN[43:0]` (or 32-bit/44-bit PPN per Sv39
     contract); add `mstatus.{MPRV, MXR, SUM, TVM}` support and `sstatus.{MXR, SUM}`
     shadowing.
   - Decode `SFENCE.VMA` (`SYSTEM` `funct7 = 0001001`, `funct3 = 000`, `rd = 0`),
     enforcing U-mode Illegal trap and S-mode `mstatus.TVM == 1` Illegal trap,
     and drive `sfence_valid`, `sfence_vaddr_valid = (rs1 != 0)`,
     `sfence_flush_global = (rs2 == 0)`, and `sfence_vaddr = rs1_val`.
   - Extend `medeleg` writable bits and trap delegation for **Instruction Page
     Fault (cause 12)**, **Load Page Fault (cause 13)**, and **Store/AMO Page
     Fault (cause 15)**.
2. **Core FSM, shared PMP, and Avalon PTW arbitration (`src/main.spade`):**
   - Drive the single shared precomputed PMP checker
     (`pmp_access_allowed_pa32`, `cmp30_entry`) directly from `pmp_core_g_r`, which shadows
     `mmu.ptw_addr_next[31:2]` whenever `mmu.ptw_addr_update_en` asserts
     (eliminating the combinational `in_mmu_translate_r` mux ahead of PMP) to
     serve PTW PTE loads as an 8-byte non-M `Load` while the MMU is active, then
     apply the final-PA PMP check using `rsp_paddr` and `rsp_eff_is_m_mode`.
   - Route `ptw_req_*` / `ptw_rsp_*` through `ingrid_spade_memory` (64-bit
     physical reads), preserving non-speculative ordering and avoiding
     combinational loops into `avm_*`.
   - Handle **2-beat RV64C (`Zca`/`Zcb`) cross-page fetch straddles** cleanly:
     translate `pc` for Beat-1 and `pc + 2` independently for Beat-2 (recording
     the faulting virtual address `pc + 2` in `mtval`/`stval` on a Beat-2 page
     or access fault).
   - Translate `Zicbom` `cbo.*` virtual addresses before `CboCheck` physical
     granule/PMA checks (recording unmasked virtual `rs1` in `mtval`/`stval` on
     Store/AMO Page Fault cause 15 or Access Fault cause 7).
   - Define `SFENCE.VMA` interaction with `ingrid_spade_core_wrapper` and
     `ingrid_cache_l1_v0` (PTE writes live in cached DDR3, which is unified with
     PTW reads through `ingrid_cache_l1_v0`, so core-written PTEs are visible
     to PTW reads without extra DDR drains; HPS-written PTEs still follow the
     explicit cache-invalidation protocol).
3. **End-to-end verification:**
   - **`Svpbmt` v1.0 + `Sstc` v1.0 + `Svvptc` v1.0 (simulation, QSys torture & 4-corner STA):**
     Verified via Verilator cocotb (`sim/test/test_ingrid_spade_sv39.py` `8/8`,
     including whole-core `sv39_svvptc_v0_to_v1_no_sfence_in_smode_and_umode`,
     `test_ingrid_spade_svpbmt.py` `2/2`, `test_spade_mmu.py` `14/14`,
     `test_spade_cache_l1_v0.py` `13/13`, and QEMU differential tests),
     Verilator ↔ Rust `hps-sim` E2E (`11/11`, live OpenSBI v1.6 +
     `sstc`/`svpbmt`/`svvptc` DTB → Sv39 Zig kernel), `10/10` QSys restart
     torture, and 4-corner 80 MHz Cyclone V Quartus STA (**`82.39 MHz` Slow
     100 °C / `83.09 MHz` Slow −40 °C**, `TNS = 0.000 ns` all 4 corners;
     `Svvptc` required zero RTL changes). Live DE10-Nano silicon bring-up of
     `Svpbmt` + `Sstc` + `Svvptc` remains an explicit operator step.
   - **Baseline Bare + Sv39 (historical pre-`Svpbmt`/pre-`Sstc` silicon runs):**
     Live DE10-Nano silicon bring-up ran OpenSBI v1.6 → Sv39 Zig kernel and
     Buildroot Linux 6.12 LTS to interactive BusyBox `/bin/sh` at 50 MHz on
     `c44bfc2` ([Bring-Up Log 37](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md),
     [Bring-Up Log 38](../history/bringup-log/38-buildroot-linux-rv64-board-bringup.md)),
     and live 80 MHz DE10-Nano silicon CoreMark + custom S/M-mode benchmarks on
     `1ddc25e` ([Experiment 40](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md),
     pre-`Svpbmt` baseline STA `81.87 / 82.22 MHz` top-level and `85.3 / 88.0 MHz`
     MMU; fresh 80 MHz OpenSBI/Linux board re-bring-up remains an explicit
     operator step).

---

## Related Pages

- [Memory Model & Coherence](../architecture/memory-model-and-coherence.md)
- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [Machine/Supervisor/User CSR Unit, Exceptions, PMP, and Interrupts](./csr-and-traps.md)
- [Avalon-MM Memory Unit](./avalon-memory-unit.md)
- [Supervisor Mode & Resident M-Monitor](../features/s-mode-and-monitor.md)
- [Decision 35 — Sv39 MMU Architecture & Contract](../history/decisions/35-sv39-mmu-architecture-and-contract.md)
