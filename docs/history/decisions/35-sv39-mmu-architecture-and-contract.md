# 35 — Standalone Sv39 MMU Architecture and Contract

Status: **Implemented and simulation-verified as a standalone unit** (`src/mmu.spade`, commits `64b9885`..`abd6d85`, anchored to `master` `1065b31`). **Not yet integrated into `ingrid_spade_core`**, synthesized in Quartus, or executed on DE10-Nano silicon.

Living specification: [Sv39 Memory Management Unit](../../core-overview/mmu-sv39.md).

---

## 1. Context & Goal

With Phase 10–11 establishing 64 MiB DDR3 main memory, S-mode (`satp=Bare`),
8-entry PMP, and a 16 KiB direct-mapped unified L1 cache at 50 MHz across all
four Cyclone V PVT corners (`5CSEBA6U23I7`), the next architectural building
block toward full virtual-memory support is an **Sv39 Memory Management Unit**.

Rather than coupling MMU bring-up directly into the 20-state `ingrid_spade_core`
FSM (where CSR, trap, PMP, 2-beat RV64C fetch, and 50 MHz timing interactions
are dense), we chose to design, lock, and thoroughly verify **`ingrid_spade_mmu`
as a standalone Spade entity** (`src/mmu.spade`) behind a clean, frozen
interface before wiring it into the core.

### Commit Provenance (`master` `1065b31`)

| Commit | Summary |
|---|---|
| `64b9885` | Locked `ingrid_spade_mmu` / `ingrid_spade_mmu_dut` interface skeleton, `build.py` fileset + `test_spade_mmu` registration, and full 12-test standalone cocotb contract suite (`sim/test/test_spade_mmu.py`, 1,542 lines) with independent Python reference model `sv39_reference_translate`. |
| `9807ada` .. `8ea43a3` | Milestone 1 implementation: Bare/M-mode bypass + `MPRV`, canonical 39-bit VA check, 3-level radix-512 Sv39 PTW (4 KiB / 2 MiB / 1 GiB), Svade A/D checks, shared PMP query, 32-bit PA checks, and latency-≥-0 PTW handshake. |
| `ca4ef0b` .. `abd6d85` | Milestone 2 implementation: `TlbLookup` state, 16-entry unified FF TLB (`TlbEntry`, 4-level balanced lookup tree, round-robin replacement, dynamic permission/CSR/D rechecks), 1-cycle 4-mode `SFENCE.VMA` with propagated non-leaf `G` bit, Spade polish, and changelog entry. |

---

## 2. Key Architectural Decisions & Trade-Offs

### Decision 1 — Locked Standalone Interface with Two-Milestone Delivery

- **Decision:** Freeze the `ingrid_spade_mmu` / `MmuResult` / `ingrid_spade_mmu_dut`
  contract up front in commit `64b9885`, then deliver Milestone 1 (Bare + PTW)
  and Milestone 2 (16-entry unified FF TLB + `SFENCE.VMA`) strictly behind that
  same port list.
- **Rationale:** Separating unit-level Sv39 correctness from core FSM wiring lets
  the entire Sv39 permission matrix, fault-priority rules, PTW stall/latency
  behavior, and 4-mode `SFENCE.VMA` semantics be proven independently against a
  reference scoreboard (`test_spade_mmu`) without risking regressions on the
  existing 50 MHz `satp=Bare` core.

### Decision 2 — `Svade` (Software-Managed A/D) and Strictly Read-Only PTW

- **Decision:** Implement **`Svade`** semantics: leaf PTEs with `A == 0`, or
  `Store` translations hitting leaf PTEs with `D == 0`, raise
  `MmuFault::PageFault` so supervisor software updates `A`/`D`. The PTW issues
  **only 64-bit physical reads** (`ptw_req_*` has no write channel).
- **Trade-off vs. `Svadu`:** Hardware atomic A/D updates (`Svadu`) require an
  atomic read-modify-write PTE path, PMP write checks on page tables, and
  coherence edge cases with write-through L1 and `SFENCE.VMA`. `Svade` is
  ratified, standard across RISC-V software stacks, eliminates PTW write paths,
  and keeps the MMU small and deterministic for Cyclone V.

### Decision 3 — `ASIDLEN = 0` with Propagated Non-Leaf `G` Bit and 4-Mode `SFENCE.VMA`

- **Decision:** Hardwire `ASIDLEN = 0` (`satp[59:44]` ignored), while still
  honoring the global `G` bit (`pte[5]`) across **both** non-leaf pointers and
  leaf PTEs (`walk_g_r <= walk_g_r || pte.g`, installed as `walk_g_r || leaf.g`)
  and implementing all four `SFENCE.VMA` invalidation modes
  (`sfence_vaddr_valid` × `sfence_flush_global`) in 1 cycle.
- **Rationale:** Avoiding a 16-bit ASID comparator across all 16 TLB entries
  saves FFs and lookup-path LUTs on Cyclone V, while propagating non-leaf `G`
  and respecting `rs2 == x0` vs. `rs2 != x0` preserves exact RISC-V global
  mapping semantics (e.g., keeping kernel global mappings resident across
  non-global user address-space flushes).

### Decision 4 — 32-Bit Physical Address Width (`ADDR_WIDTH = 32`) & Fault Precedence

- **Decision:** Keep Ingrid's 32-bit physical bus contract (`rsp_paddr: uint<32>`)
  explicit in the MMU and enforce strict architectural fault precedence:
  1. Bare / effective M-mode (`eff_priv == 3 || satp[63:60] != 8`):
     `req_vaddr[63:32] != 0` → `AccessFault` (zero PMP/PTW activity).
  2. Sv39 non-canonical VA (`va[63:39]` not all equal to `va[38]`) → `PageFault`
     immediately (zero PMP/PTW activity).
  3. TLB miss with `satp.PPN[43:20] != 0` → `AccessFault` (zero PMP/PTW).
  4. PMP-denied PTW address → `AccessFault` and **strictly suppresses
     `ptw_req_valid`** (no bus read reaches a PMP-denied address).
  5. PTE decode: invalid `V=0`, reserved `W && !R`, non-zero `pte[63:54]`,
     non-leaf `level == 0 || D || A || U`, misaligned 2 MiB/1 GiB superpage,
     permission/`U`/`SUM`/`MXR` failure, and Svade `A`/`D` failure all raise
     **`PageFault` BEFORE checking `pte.PPN[43:20] != 0` (`AccessFault`)**.
- **Rationale:** Checking architectural `PageFault` conditions ahead of the
  implementation's 32-bit physical bus bound prevents masking invalid/unmapped
  PTE or permission traps as physical access faults.

### Decision 5 — Shared PMP Reuse & Registered 50 MHz Cyclone V Boundaries

- **Decision:**
  - Reuse the core's single precomputed 30-bit PMP checker via `ptw_pmp_valid` /
    `ptw_pmp_addr` → `ptw_pmp_ok` (always an 8-byte non-M `Load`) instead of
    instantiating a second 8-entry PMP matcher inside the MMU. Final-PA PMP
    checks stay in `ingrid_spade_core` using `rsp_paddr` and `rsp_eff_is_m_mode`.
  - Pre-register `ptw_addr_r` before `PtwPmpCheck` so both `ptw_pmp_addr` and
    `ptw_req_addr` drive straight from FFs (and stay bit-stable across
    arbitrary `ptw_req_ready == 0` stalls).
  - Register `pte_r` on `ptw_rsp_arrived` before `PtwDecode` to cut the
    memory-read → PTE-decode → PA-assembly path.
  - Register all accepted request context (`req_va39_r`, CSR flags) and all
    response outputs (`rsp_paddr_r`, `rsp_fault_r`, `rsp_eff_is_m_r`).
- **Rationale:** On Cyclone V at 50 MHz, the core's single PMP matcher is
  already the dominant timing path (see
  [Experiment 34](../experiments/34-l1-cache-v0-board-results.md) and
  [Experiment 36](../experiments/36-memory-cache-and-50mhz-timing-lessons.md)).
  Duplicating PMP or feeding combinational bus data into PTE decode would both
  bloat ALMs and threaten 50 MHz closure once integrated.

### Decision 6 — 16-Entry Unified FF TLB with 4-Level Balanced Reduction Tree

- **Decision:** Implement a 16-entry unified (I+D) fully-associative TLB in
  flip-flops (`[TlbEntry; 16]`) using:
  - Superpage-aware VPN matching (`level 0/1/2` masks 0/9/18 lower VPN bits),
  - A **4-level balanced binary reduction tree** (`tlb_merge`, 16→8→4→2→1)
    rather than a 16-deep serial priority chain,
  - **Dynamic permission / `SUM` / `MXR` / `eff_priv` / Svade-`D` rechecking**
    on every hit via shared `check_leaf_perms`,
  - **Non-faulting-leaf-only installation** (`tlb_install = is_ptw_decode && ptw_decode_ok`; zero negative caching),
  - **Round-robin replacement** (`tlb_repl_ptr: uint<4>`), and
  - **1-cycle parallel `SFENCE.VMA` invalidation** across all 16 entries (with
    `sfence_valid` taking strict priority over `req_valid` in `Idle`).
- **Rationale:** An FF-backed 16-entry TLB supports single-cycle global and
  superpage-aware targeted `SFENCE.VMA` without M10K clear loops, avoids
  duplicated I-TLB / D-TLB storage in a sequential single-issue core, and uses
  the balanced tree to bound lookup depth for 50 MHz closure.

---

## 3. Verification Boundary (Point-in-Time Record)

| Verification Level | Status | Exact Evidence |
|---|---|---|
| **Spade compile** | **PASS** | `uv run ingrid build spade` emits `ingrid_spade_mmu_dut` into `build/spade.sv` (verified through `abd6d85` / `1065b31`). |
| **Standalone Verilator cocotb (`test_spade_mmu`)** | **PASS (`12/12`)** | All 9 Milestone 1 tests (reset, Bare/`MPRV`, non-canonical VA, 4K/2M/1G walks, PTE validity/superpages, exhaustive permission/`SUM`/`MXR`/Svade matrix, `AccessFault` + priority + PMP suppression, stalls/latency-0..7/backpressure, 250-op randomized scoreboard vs. `sv39_reference_translate`) and all 3 Milestone 2 tests (TLB hits + dynamic rechecks, 4-mode `SFENCE.VMA` + propagated `G` + priority, 24-page replacement + no negative caching). |
| **Python build-graph tests** | **PASS** | `uv run pytest` validates `ingrid_spade_mmu_dut` fileset and `test_spade_mmu` Ninja edge registration (`build.py`, `tests/conftest.py`). |
| **Core integration (`ingrid_spade_core`)** | **NOT YET DONE** | `ingrid_spade_core` on `master` (`1065b31`) remains `satp=Bare` (`SFENCE.VMA` traps Illegal Instruction cause 2). |
| **Quartus synthesis / 4-corner STA** | **NOT YET DONE** | `ingrid_spade_mmu` is not instantiated in `ingrid_spade_core_wrapper` on `master`; no ALM/FF/Fmax numbers are claimed here. |
| **DE10-Nano live hardware** | **NOT YET DONE** | No Sv39 execution has run on physical DE10-Nano silicon. |

---

## 4. Open Items Deferred to Core Integration

1. Writable `satp` WARL (`Bare`/`Sv39`, `ASID = 0`), `mstatus.{MPRV, MXR, SUM, TVM}`,
   and `medeleg` bits for Page Fault causes `12`, `13`, and `15` in `src/csr.spade`.
2. `SFENCE.VMA` decode/privilege/TVM gating in `src/decode.spade` and `src/main.spade`.
3. Shared PMP arbitration (`ptw_pmp_*` vs. final-PA PMP) and Avalon-MM PTW read
   multiplexing inside `ingrid_spade_core`.
4. Cross-page 2-beat RV64C (`Zca`/`Zcb`) fetch translation (`pc` and `pc + 2`
   independently) and `Zicbom` virtual-to-physical translation before `CboCheck`.
5. Quartus 4-corner 50 MHz timing closure and live DE10-Nano Sv39 bring-up.
