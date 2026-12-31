# 36 — Memory, L1 Cache, and 50 MHz Cyclone V Timing Engineering Lessons

Status: **Immutable point-in-time engineering lessons record** anchored strictly to `master` (`1065b31`, 2026-12-30 – 2026-12-31).

This record captures five concrete RTL, memory-ordering, FPGA-inference, and
verification lessons learned across Phases 10–13 (`bf64452` through `1065b31`)
so future core, cache, and Sv39 integration work does not re-introduce solved
timing violations, M10K inference failures, or coherence bugs.

---

## Lesson 1 — Decoupling `shared_pmp_ok` from `regfile`/`pc`/`minstret` via `sc_failed_r` (`1065b31`)

### Observation & Root Cause

Post-fit Cyclone V timing reports on the L1-cached 50 MHz build
([Experiment 34](34-l1-cache-v0-board-results.md), `5d2c689`) already identified
the core's single shared PMP path (`u_ingrid_spade_core|state[4] -> pmp_access_allowed_precomp -> regfile_0|regs[*]`)
as the dominant Slow-corner setup bottleneck (`+0.827 ns` Slow 100 °C).
Under subsequent ISA additions and Cyclone V placement seed variation, the
combinational path through failed Store-Conditional retirement:

```text
state / data_addr_r -> pmp_access_allowed_precomp (shared_pmp_ok)
    -> !data_request_trap -> sc_fail_commit
    -> writeback -> regfile_0|regs[*]  (and next_pc / minstret)
```

added ~6 ns onto the PMP cone and caused a **`-0.033 ns` (`49.92 MHz`) Slow
−40 °C setup violation** (recorded in commit `1065b31`).

### Fix Implemented (`1065b31`, `src/main.spade`)

A failed `SC.W`/`SC.D` in `DataRequest` already transitioned to
`CoreState::AtomicOrderAfter` to wait for the post-atomic platform barrier
(`order_ack`). Commit `1065b31` moved the architectural commit of a failed `SC`
out of `DataRequest` with **zero extra cycles**:

1. Added a 1-bit register `sc_failed_r` latched in `DataRequest`
   (`next_sc_failed = prepared.is_sc && !res_match`, cleared in `FetchRequest`).
2. Renamed the `DataRequest` transition guard to `sc_fail_enter` (suppressing
   `data_req_valid` and entering `AtomicOrderAfter` on reservation miss).
3. Moved `sc_fail_commit` to `AtomicOrderAfter` on `order_ack`:
   `let sc_fail_commit = atomic_order_after && !rst && order_ack && sc_failed_r;`,
   which commits `rd = 1`, `pc + len`, `minstret`, and reservation clear purely
   from registered state.

### Engineering Rule Going Forward

- **Never feed `shared_pmp_ok` into architectural writeback (`regfile`), `pc`,
  or `minstret` enable cones.** Keep `shared_pmp_ok` feeding only lightweight
  next-state / trap-latch / bus-request control flops (`TrapEntry` already
  applies this exact principle for trap redirection).

---

## Lesson 2 — Multi-Granule `CboCheck` PMP Scanning Off the Critical Path (`911fcd0`)

### Observation & Root Cause

Ratified RISC-V `Zicbom` v1.0 (`cbo.inval`, `cbo.clean`, `cbo.flush`) operates
on a fixed 32-byte cache block (`[rs1 & ~31, (rs1 & ~31) + 32)`) and must
validate PMP `R || W` permission across **all 8 × 4-byte PMP granules** covering
that block — plus 32-bit physical range and RAM-only `amo_allowed` — strictly
before issuing any cache or DDR maintenance operation, trapping Store/AMO Access
Fault (cause 7) with the exact unmasked `rs1` in `mtval`/`stval` on any denial.

Widening `pmp_access_allowed_precomp` (`src/pmp.spade`) from its 3-granule
maximum (8-byte naturally/unaligned spans) to 8 parallel granules would more
than double the combinational PMP matcher inside the single shared checker and
directly attack the 50 MHz Cyclone V setup margin.

### Fix Implemented (`911fcd0`, `src/main.spade`)

- `Compute` validates M/S/U `menvcfg`/`senvcfg` gating, latches
  `data_addr_r <= prepared.a & ~31` (`cbo_block_base`), `cbo_chunk_r <= 0`, and
  `cbo_eff_op_r`, and enters `CoreState::CboCheck`.
- `CboCheck` scans `cbo_chunk_r = 0..3` sequentially across the four 8-byte
  aligned chunks of the 32-byte block (`+0`, `+8`, `+16`, `+24`), reusing the
  **exact existing 8-byte shared PMP checker** with `PmpAccess::Load`
  (`R` equals `R || W` because PMP WARL in `src/pmp.spade` normalizes `R=0, W=1`
  to `R=0, W=0`) and `amo_allowed`.
- Any failing chunk transitions to `TrapEntry` with cause `7` and
  `pending_trap_tval = prepared.a` (the untouched, unmasked `rs1`). After
  `cbo_chunk_r == 3` passes, `data_addr_r` restores `rs1 & ~31` and enters
  `CboExecute`.

### Engineering Rule Going Forward

- **Time-multiplex infrequent multi-granule checks over the existing registered
  shared PMP checker** rather than widening combinational comparators on the
  core's critical path. The same principle governs Sv39 MMU PTW PMP checks
  (`ptw_pmp_*` in `src/mmu.spade`, [Decision 35](../decisions/35-sv39-mmu-architecture-and-contract.md)).

---

## Lesson 3 — Cyclone V SDRAM Inter-Bank Reordering (`ADDRORDER=0`, `REORDEREN=1`), `dirty_bank_mask[7:0]`, and Non-Ordering `PAUSE` (`bf64452`, `4fa3e0d`, `3966e12`, `2d066f8`)

### Observation & Root Cause

On DE10-Nano silicon, Cyclone V's hard HPS SDRAM controller runs with
`ADDRORDER = 0` (`CHIP-ROW-BANK-COL`) and `REORDEREN = 1` (`INTER_BANK`), which
allows posted 256-bit `f2h_sdram0` writes targeting different SDRAM banks
(`ddr_offset[14:12]`, 4 KiB bank stride) to reorder relative to each other and
relative to lightweight-bridge (`mm_bridge_0`) BRAM/mailbox writes. A single
fixed-address readback cannot prove that writes to other SDRAM banks have
committed before HPS observes a BRAM flag or `HPS_NOTIFY` interrupt.

Conversely, once `4fa3e0d` wired `FENCE` (and both sides of every RV64A atomic)
to execute the full platform ordering barrier — 5 sequential low-bus readbacks
(BRAM, mailbox, UART, CLINT, `cache_ctrl`) plus per-dirty-bank DDR readbacks —
a clean `FENCE` took **`38.12 cyc/op`** uncached (`4fa3e0d`,
[Experiment 33](33-board-performance-baseline.md)) and **`29.00 cyc/op`** with
L1 (`5d2c689`, [Experiment 34](34-l1-cache-v0-board-results.md)). Leaving
`Zihintpause` `PAUSE` (`0x0100000F`, a `MISC-MEM` `funct3 = 000` encoding)
mapped onto `InstructionKind::Fence` would force spinloops to assert
`order_req` and burn full platform barriers on every iteration.

### Mechanism Implemented (`ingrid_spade_core_wrapper.sv`, `src/decode.spade`, `src/main.spade`)

- **Per-bank write tracking & readback drain (`bf64452`, `4fa3e0d`):**
  `ingrid_spade_core_wrapper.sv` sets
  `dirty_bank_mask_q[cache_ddr_address[14:12]] <= 1'b1` on every accepted
  256-bit DDR write. A Platform DDR Drain runs `cache.drain_req/ack` followed
  by a 1-beat 256-bit readback per dirty bank `b` (or all 8 banks on
  `CMD.DRAIN_FORCE`) at `{6'b001100, 11'b0, b[2:0], 7'b0}` (HPS physical
  `0x3000_0000 + (b << 12)`), clearing bit `b` on `avm_ddr_readdatavalid`.
- **Automatic & ISA triggers (`4fa3e0d`, `911fcd0`, `2d066f8`):**
  - Automatic drain before forwarding any core write to HPS-visible BRAM
    (`0x0..0x7FFF`) or mailbox (`0x20000..0x200FF`) while `dirty_bank_mask_q != 0`.
  - Explicit `order_req` on non-`PAUSE` `FENCE` and both sides of every RV64A
    atomic (`4fa3e0d`), `order_req + fence_i_req` on `FENCE.I` adding 1-cycle L1
    invalidation (`2d066f8`), and `cbo.clean`/`cbo.flush` (`911fcd0`).
- **Non-ordering `PAUSE` (`3966e12`):** `src/decode.spade` explicitly decodes
  exact `0x0100000F` as `InstructionKind::Alu` (`AluOp::ADD`, `0 + 0 -> x0`,
  `writes_rd = false`) so spinlocks never assert `order_req`, while all other
  `MISC-MEM` `funct3 = 000` encodings remain full ordering `Fence` barriers.

### Engineering Rule Going Forward

- **Keep platform-specific SDRAM bank ordering strictly inside the platform
  wrapper** (outside `ingrid_spade_core` and `ingrid_cache_l1_v0`), and
  **distinguish architectural hints (`PAUSE`, `Zihintntl`, `Zicbop`) from
  ordering fences at decode** so hint instructions never pay interconnect or
  SDRAM barrier penalties.

---

## Lesson 4 — Portable 17-M10K `simple_dual_port_ram` Inference & Reset Isolation (`2fa13e2`, `c96aca0`, `db154a1`)

### M10K Inference Without Vendor IP (`src/cache_l1_v0.spade`)

Cyclone V Quartus synthesis rejects inferred byte-enabled simple dual-port
M10K blocks from generic HDL patterns (falling back to MLABs or logic FFs),
and Spade `Option::None` read addresses drive `'bx` which can break synthesis
assumptions. To achieve portable, zero-vendor-IP M10K inference for the 16 KiB
unified L1 cache (`512 sets × 32-byte lines`):

1. **Five byte-enable-free `std::mem::simple_dual_port_ram` banks:**
   - `1 × [uint<12>; 512]` tag RAM (`6,144` bits → `1` M10K),
   - `4 × [uint<64>; 512]` per-lane data RAMs (`4 × 32,768 = 131,072` bits →
     `16` M10Ks),
   - Total: **exact `+17` M10Ks** (`137,216` bits, `0` MLABs, confirmed in
     Quartus post-fit reports in [Experiment 34](34-l1-cache-v0-board-results.md):
     `37 -> 54` M10Ks, with `+6.744 ns` / `+6.025 ns` Slow 100 °C cache setup
     margin).
2. **Unconditional read address:** always pass `Option::Some(rd_idx)` to the
   synchronous 1-cycle read ports so no `'bx` address reaches the RAM macro.
3. **Partial-byte-enable write hits via `merge_u64`:** during `Lookup`, read
   the existing 64-bit lane word, byte-merge `req_wdata` under `req_be` in
   `merge_u64`, and write the full 64-bit word back to only the targeted lane
   RAM — preserving exact write-through coherence without M10K byte enables.
4. **512-bit FF `valid` bitmask & targeted line inval (`911fcd0`):** keeping
   `valid: uint<512>` in FFs gives 1-cycle reset and global `InvalAck` clears.
   For `Zicbom` targeted single-line invalidation (`InvalLineLookup`), checking
   `tag_rdata == req_tag` directly (without feeding the 512:1 `valid` mux back
   into the `valid` FFs) avoids a feedback timing loop while preserving exact
   semantics because clearing an already-`0` bit is a no-op.

### Hard-Reset-Only L1 Cache & Non-Reset `mm_interconnect_0`

- **Clock-crosser reset hazard:** `sim/test/test_ghrd_clock_crosser_reset.py`
  proved that pulsing reset on only one side of QSys's
  `altera_avalon_st_handshake_clock_crosser` leaves stale/phantom tokens across
  the `core_pll` ↔ `clk_0` boundary.
- **Avalon-MM stability across warm restart:** pulsing reset on `ingrid_cache_l1_v0`
  while an `avm_ddr` transfer is active would drop `avm_ddr_read`/`avm_ddr_write`
  while `avm_ddr_waitrequest == 1`, violating Avalon-MM protocol.
- **Design contract (`ingrid_spade_core_wrapper.sv`):** warm core restart keeps
  `mm_interconnect_0`, `onchip_memory2_0`, `ingrid_cache_l1_v0` (wired to
  **hard `rst` only**), and `f2h_sdram0` continuously out of reset, relying on
  `C_QUIESCE_CMD` → `C_WAIT_CORE_RD` → 5 low-bus barrier reads → Platform DDR
  Drain → `cache.inval` before asserting `core_soft_rst` and `periph_soft_rst`.

---

## Lesson 5 — HPS-Side Backing DDR Mutation vs. Non-Coherent L1 Cache (`5a9c7c3`)

### Observation & Root Cause

Cyclone V `hps_0.f2h_sdram0_data` provides **no hardware cache snooping**
between the ARM Cortex-A9 HPS and FPGA soft-core caches. When
`ingrid_cache_l1_v0` enabled real 16 KiB storage (`2fa13e2` / `c96aca0`), the
stack-guard corruption test
`kernel_m6_panic_reports_uart_and_bram_on_stack_guard_corruption` in
`sim/test/test_ingrid_kernel_boot.py` mutated backing DDR directly from the HPS
side (`bench.ddr.xor_byte(top_guard_addr, 0x01)`) while the S-mode kernel was
running. Because the guard line was still clean and valid in `ingrid_cache_l1_v0`,
the kernel's periodic stack-guard read hit the stale L1 line and never observed
the injected corruption.

### Fix Implemented (`5a9c7c3`, `sim/test/test_ingrid_kernel_boot.py`)

Immediately after mutating backing DDR from the HPS side, the bench writes
`CACHE_CTRL.CMD.INVAL_ALL` and polls `STATUS.BUSY == 0` / `STATUS.INVAL_DONE == 1`
so the next core read refills from backing DDR and triggers the expected panic
report on UART and `RESULT` BRAM.

### Engineering Rule Going Forward

- **Software-managed coherence is mandatory across the HPS ↔ DDR3 boundary:**
  - **HPS → Core:** any HPS write to DDR3 (new payload staging, DMA buffer
    update, or test fault injection) must be followed by `CACHE_CTRL.CMD.INVAL_ALL`
    (from HPS or resident bootloader) or core-side `Zicbom` `cbo.inval` /
    `FENCE.I` before the core reads the updated lines.
  - **Core → HPS:** core writes to DDR3 are write-through (no dirty lines in
    L1 v0), but still require Platform DDR Drain (automatic before any core
    write to BRAM/mailbox, or explicit `CACHE_CTRL.CMD.DRAIN` / `cbo.clean` /
    `cbo.flush`) so Cyclone V inter-bank reordering cannot delay visibility.

---

## Verification Boundary Summary

| Lesson | Primary Commit(s) | Verification Level Actually Checked |
|---|---|---|
| **1. `sc_failed_r` PMP decoupling** | `1065b31` | Slow −40 °C `-0.033 ns` failure diagnosed from Quartus STA; fix committed in `1065b31` (`src/main.spade`). *No separate post-`1065b31` DE10-Nano silicon run is claimed here.* |
| **2. `CboCheck` 4×8B PMP scan** | `911fcd0` | Verilator cocotb (`test_ingrid_spade_zicbom` 5/5, `test_spade_cache_l1_v0` 12/12, `test_ingrid_ddr_wrapper` 7/7, `test_spade_decode`, `test_spade_csr`) and `uv run pytest`. |
| **3. Cyclone V `dirty_bank_mask[7:0]` & non-ordering `PAUSE`** | `bf64452`, `4fa3e0d`, `3966e12`, `2d066f8` | `bf64452` + `4fa3e0d` ordering verified in simulation, 4-corner 50 MHz Quartus STA, and live DE10-Nano silicon ([Experiment 33](33-board-performance-baseline.md), [Experiment 34](34-l1-cache-v0-board-results.md)); `3966e12` (`PAUSE`) and `2d066f8` (`FENCE.I`) verified in Verilator cocotb (`test_ingrid_spade_hints`, `test_ingrid_ddr_wrapper`, `test_ingrid_spade_czbb`) and QEMU differential tests. |
| **4. 17-M10K `simple_dual_port_ram` & reset isolation** | `2fa13e2`, `c96aca0`, `db154a1` | Quartus 4-corner 50 MHz STA (`5d2c689`: `+17` M10Ks, `0` MLABs, `52.16 MHz` Slow 100 °C) and live DE10-Nano acceptance + CoreMark `v1.02` ([Experiment 34](34-l1-cache-v0-board-results.md)); clock-crosser & warm-restart isolation verified in `test_ghrd_clock_crosser_reset`, `test_ingrid_restart_torture`, and live board warm restarts (`RESTART_EPOCH` up to `13`). |
| **5. HPS DDR mutation vs. L1 coherence** | `5a9c7c3` | Verilator cocotb E2E (`test_ingrid_kernel_boot` stack-guard panic test with explicit `CACHE_CTRL.CMD.INVAL_ALL`). |
