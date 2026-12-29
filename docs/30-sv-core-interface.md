# 30 — SystemVerilog core interface and implementation (Ingrid SV core)

Status: implementation and verification contract for the from-scratch
SystemVerilog reimplementation of the `ingrid_spade_core` hierarchy. The
specification is the Spade sources (`src/*.spade`), docs/12, docs/18, docs/19
§5, docs/27, docs/29, the Platform Designer metadata under
`platform/ghrd/ip/ingrid_spade_core/`, and the Cocotb benches. `rtl/archive/
spade_sv/` is deliberately out of scope: it is the archived 1:1 twin with no
traps, CSRs, or RV64M and was not read for this implementation.

This document is written in stages. §1–§3 are the milestone-1 interface
outline. §4 onward records the microarchitecture, deviations from the
recommended structure, unit-test results, and black-box triage.

---

## 1. Exact module boundary

The SV core top is `ingrid_svc_core` and must have exactly the port list of
the generated `ingrid_spade_core` (`src/main.spade`, instantiated by
`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`):

| Port | Direction | Width/type | Meaning / source |
|---|---|---|---|
| `clk` | input | logic | 40 MHz core clock (`docs/12`, `docs/29` §1). |
| `rst` | input | logic | Synchronous, active-high reset (`docs/12` Reset contract; `docs/18` §8). |
| `avm_waitrequest` | input | logic | Avalon-MM waitrequest (`ingrid_spade_core_hw.tcl`; `docs/12` Avalon-MM host; `docs/18` §4). |
| `avm_readdata` | input | logic [63:0] | Avalon-MM read data (`hw.tcl`; `docs/12`). |
| `avm_readdatavalid` | input | logic | Read response valid on acceptance edge or later (`hw.tcl`; `docs/12`; `sim/test/spade_core_harness.py`). |
| `irq_software` | input | logic | Level, core clock domain (`docs/29` §1 CLINT `msip`; `docs/18` §6 MSI cause 3; wrapper line 29/98). |
| `irq_timer` | input | logic | Level, core clock domain (`docs/29` §1 CLINT `mtime >= mtimecmp`; `docs/18` §6 MTI cause 7; wrapper line 30/99). |
| `irq_external` | input | logic | Level, wrapper ORs the 2-bit mailbox/UART vector (`docs/18` §6 MEI cause 11; `docs/19` §4.4; `docs/29` §1; wrapper line 60). |
| `dbg_addr` | input | logic [4:0] | Architectural register-file debug read index in every state (`docs/18` §3.3; `docs/12` M-mode contract). |
| `avm_address` | output | logic [31:0] | Byte address, 8-byte-word aligned (`addr & ~7`); fetch half selected by `addr[2:0]` (`docs/12`; `docs/18` §4; harness address assertion). |
| `avm_read` | output | logic | Read command (`hw.tcl`; `docs/12`; `docs/18` §4). |
| `avm_write` | output | logic | Write command (`hw.tcl`; `docs/12`; `docs/18` §4). |
| `avm_writedata` | output | logic [63:0] | Store data shifted into its byte lanes (`docs/12`; `docs/18` §4; harness write model). |
| `avm_byteenable` | output | logic [7:0] | Contiguous lane mask shifted by `addr[2:0]`; fetch 4-byte masks `0x0F` (addr bit 2 = 0) / `0xF0` (addr bit 2 = 1) (`docs/12`; harness masks; `src/memory_unit.spade`). |
| `halt` | output | logic | Legacy compatibility port, constant `0` (`docs/18` §3.3/§9; `docs/12` M-mode contract; harness `assert_legacy_inactive`). |
| `halt_reason` | output | logic [2:0] | Legacy compatibility port, constant `0` (`HaltReason::None` index 0; `docs/18` §3.3/§9). |
| `halt_pc` | output | logic [63:0] | Legacy compatibility port, constant `0` (`docs/18` §3.3/§9). |
| `dbg_value` | output | logic [63:0] | Combinational read of `x[dbg_addr]`, with `x0 = 0`, in every state (`docs/18` §3.3; `docs/12`; harness `read_register`). |

The alias module `ingrid_svc_spade_alias.sv` supplies a logic-free wrapper
named `ingrid_spade_core` that instantiates `ingrid_svc_core`. It is used
only inside the SV-core variant bundles (§4) and is never compiled beside the
generated Spade core definition. The exact port order of `ingrid_svc_core`
is kept identical to the generated module port order above.

Clock-domain crossing and the release synchronizer remain outside the core:
`platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv` owns the
40/50 MHz handshake and the sticky `core_release` synchronizer, and the
interrupt CDC owners (mailbox IRQ clock crosser, UART in the 40 MHz domain)
remain unchanged (`docs/12`; `docs/18` §1; `docs/19` §4.4; `docs/29` §1).

## 2. Declared contracts, sources, and verification

A contract is in the table below if it is explicitly declared in the §2
specification, docs/12, docs/18, docs/19 §5, docs/27, docs/29, the Platform
Designer metadata, or asserted by the existing Cocotb benches and harness.
"Verified" names reference suites/tops where the behavior is or will be
checked (internal suites are `sim/test/sv_core/*`, registered in
`sv_core_tests`; black-box suites reuse the existing names).

### 2.1 Avalon-MM boundary (`ingrid_spade_core_hw.tcl` lines 57–79; `docs/12`; `docs/18` §4; `sim/test/spade_core_harness.py`)

| Contract | Source | How verified |
|---|---|---|
| `addressUnits SYMBOLS`, `bitsPerSymbol 8`, 64-bit data, 8 byte lanes, `readLatency 0` with `readdatavalid` variable latency, `maximumPendingReadTransactions 1`, `maximumPendingWriteTransactions 0`, no bursts, `doStreamReads/Writes false`, `linewrapBursts false`, `waitrequestAllowance 0` | `hw.tcl`; `docs/12` Avalon-MM host; `docs/18` §4 | Port widths/directions in RTL; `test_ingrid_spade_core` timing variations + harness assertions on command, address, byte mask; SV SVA command checks; differential command-log comparator. |
| The core issues **at most one command at a time** and waits for its response before the next one | `docs/18` §4; harness §step `assert not command while pending` | Harness assertions in all black-box suites; internal SVA `at-most-one-outstanding`; differential. |
| Command (`address`, `read`, `write`, `writedata`, `byteenable`) stays stable while `waitrequest` is high | `docs/12` Avalon-MM host; `docs/18` §4; harness lines 607–613 | Harness asserts command equality across stalled cycles in all program tests; internal SVA stability. |
| Read response may arrive on the acceptance edge itself or on any later edge; writes complete on acceptance | `docs/12`; `docs/18` §4; harness `Timing variations` (latency 0,1,2,3,5) | `test_ingrid_spade_core::timing_variations_converge_to_the_same_state`; interrupt suits with latency 0/1/2/3/4/5/6; internal bus SVA; differential timing matrix. |
| No speculative or prefetch accesses: every fetch is on the architectural path, every data access belongs to a non-faulting load/store | `docs/12` precise-retirement; `docs/18` §4; `docs/18` §10 | Trap suites assert no forbidden data command (`0x300`) and trap-loop command logs; SV SVA no-command-in-WFI/reset/trap; differential ordered commands. |
| Fetch selects the 32-bit half by PC bit 2 (`byteenable` 0x0F/0xF0), reads little-endian byte lanes, stores shift data/lane mask, and `avm_address` is byte address `addr & ~7` | `docs/12` Avalon-MM host; `src/memory_unit.spade`; harness `address % 8` assertion | `test_ingrid_spade_core::store_all_widths_lanes`, `load_all_widths_lanes_and_extensions`, `jl_links_and_fetch_halves`, `fence_completes_without_data_traffic`; all harness runs check word-aligned address; internal unit/SVA byteenable shift rule. |
| No bus-error reporting exists; interconnect decode/timeout errors are invisible to the core | `docs/12` completion contract; `docs/18` §1 | No error port in RTL; documented limitation. |
| Reset suppresses bus commands while `rst` is high; any in-flight response across reset is ignored | `docs/12` Reset contract; `docs/18` §4/§8; harness reset drops pending | `test_ingrid_spade_core::reset_discards_outstanding_read_and_restarts`, same reset during WFI; internal reset SVA and stale-response test. |

### 2.2 ISA and decode legality (docs/12; docs/18 §1/§5/§7/§9; docs/19 §5; docs/27; `src/decode.spade`)

| Contract | Source | How verified |
|---|---|---|
| RV64I base integer instructions and RV64 word operations with 32-bit sign extension | `docs/12` intro; `src/decode.spade`; `src/alu.spade` | Existing `test_ingrid_spade_core` (all arithmetic/logic/shift/branch/jump/LUI/AUIPC/load/store/x0 lanes) plus `test_spade_core_reference` QEMU differential; internal decode/ALU tests. |
| RV64M multiply/divide incl. W forms and required sign extension, divide-by-zero, signed overflow | `docs/27`; `src/decode.spade`; `src/multiplier.spade`; `src/divider.spade` | Existing `test_ingrid_spade_core` M tests (`rv64_multiply_results_commit_through_core`, `rv64_divide_and_remainder_commit_through_core`); internal `test_svc_mul`, `test_svc_div` corners/random; differential corpus. |
| Eight machine CSRs with docs/18 §5 reset/WARL/read-write behavior, live combinational `mip`, and supported zero-source/`rd=x0` rules | `docs/18` §5–§6; `src/csr.spade`; `sim/ref/reference.py` model | Existing `test_spade_csr`, `test_ingrid_spade_traps::csr_*`, `test_ingrid_spade_wfi` mip checks; internal `test_svc_csr` model cross-check. |
| Zicsr six instructions, MRET, ECALL, EBREAK, WFI (`0x10500073`), exact System encodings, illegal for SRET/hints/FENCE.I/reserved encodings | `docs/18` §1/§5/§7; `docs/19` §5; `src/decode.spade` | Existing decode/trap/WFI suites; internal decode oracle over `sim/ref/riscv_opcodes` + 100k+ random words; black-box illegal-encoding bench. |
| FENCE (funct3=0) no-op with no bus traffic; FENCE.I and unsupported encodings trap cause 2 with `mtval = {32'b0, instr}` | `docs/12` FENCE; `docs/18` §7/§8; `src/decode.spade` | Existing `fence_completes_without_data_traffic`; `illegal_encodings_trap_with_zero_extended_instruction_mtval`; internal decode. |
| Match the Spade decoder's legality edge cases exactly (funct7/funct3/funct6 whitelists, CSR immediate zimm, LUI rs1 zeroing, flags describe encoding) | `src/decode.spade`; `docs/18` §1; `sim/test/test_spade_decode.py` | Internal `test_svc_decode` uses the same oracle (`sim.ref.reference.EXPECTED_CONTROL` / `SUPPORTED`) and explicit random word fallback; black-box trap tests. |

### 2.3 Physical-range, alignment, and precise completion (completion contract at top of `src/main.spade`; docs/12 precise-retirement; docs/18 §7)

| Contract | Source | How verified |
|---|---|---|
| 32-bit physical fetch/data space and 4-byte fetch alignment checked before any bus command; fetch traps 0 misaligned / 1 range with `mtval = pc` for fetch-side | `src/main.spade`; `docs/12`; `docs/18` §7 | Fetch trap-loop logs (`reset_pc_zero...`, `mtvec_invalid...`); internal boundary checks; differential. |
| Taken branch/JAL/JALR target check on the branch itself: alignment cause 0 then range cause 1; bad target writes no link register/PC; `mtval` full offending target | `docs/12` item 2; `docs/18` §7 | `branch_and_jump_target_misaligned_cause0_no_link`, `branch_and_jump_target_out_of_range_cause1_no_link`; internal execute/commit checks. |
| `pc+4` servability checked using a 65-bit sum before commit for ALU/M/FENCE/load/store/untaken branch/CSR/WFI/MDU; overflow traps cause 1 `mtval = pc+4` | `src/main.spade` (`pc_sum: uint<65>`); `docs/12` item 3; `docs/18` §7 | `next_pc_overflow_traps_cause1_before_commit` covers all listed classes; `wfi_with_out_of_range_pc_plus_four_traps_cause1`; internal 65-bit sum unit/probe. |
| JAL/JALR link keeps full 64-bit `pc+4` (`0x1_0000_0000` at `0xFFFFFFFC`), while target must stay 32-bit servable; JALR clears bit 0 before checks and `mtval` is the cleared target | `docs/12` item 2; `docs/18` §7; `src/main.spade` lines 260–269 | `jump_at_top_of_memory_keeps_full_link`, `jalr_clears_bit_zero`, `jalr` trap tests; internal ALU/execute checks. |
| Loads/stores naturally aligned and in 32-bit space: out-of-range traps cause 5/7 in DataRequest with no bus command; misaligned in-range traps cause 4/6 with no bus command; `mtval` full effective address | `docs/12` item 4; `docs/18` §7–§8 | `misaligned_loads_and_stores_cause4_and_cause6_no_bus_command`, `out_of_range_loads_and_stores_cause5_and_cause7_no_bus_command`; internal memory request precheck SVA. |
| A faulting instruction writes nothing and does not advance PC; taken-branch bad target writes no link; trap edge atomically writes CSRs and redirects PC; no architectural store/rd/link side effect | `docs/12` precise-retirement item 5; `docs/18` §4/§7/§8 | All trap tests assert destination/link/store/CSR sentinels and no forbidden writes/commands; internal precise-trap no-writeback probes/SVA. |
| Cause and `mtval` encodings and per-stage priority follow `src/main.spade`: FetchRequest interrupt > misaligned 0 > range 1 > issue; Execute illegal 2 > ECALL 11 > EBREAK 3 > MRET target 0/1 > CSR illegal 2 vs next-PC 1 > WFI pc+4 range 1; Compute taken target 0/1 vs untaken/ALU/M/FENCE/load/store next-PC 1; MDU request next-PC 1; DataRequest 5/7; DataResponse 4/6; trap entry updates | `src/main.spade` lines 346–488; `docs/18` §7 table/priority list | Existing trap suites check every reachable synchronous cause; internal trap selection unit tests / core probes check priority combinations; differential fault corpus. |
| MRET commits only valid `mepc` target (masked on writes), redirects to `mepc`, no rd/link write, and applies MRET `mstatus` update only on success; trap at MRET uses normal trap entry updates | `docs/18` §5.2/§7; `src/main.spade` | `mret_returns_to_continued_program_and_restores_mstatus`, `mret_out_of_range_target_traps_cause1_without_mret_update`; internal CSR/core tests. |
| Interrupts level-sensitive, sampled only at instruction boundary before next fetch (no fetch issued on trap edge), interrupt loses to synchronous exception from current instruction; no transaction abandoned mid-flight | `docs/18` §6/§7; `docs/12` M-mode contract | Interrupt suite `interrupt_sampled_at_fetchrequest_boundary_no_fetch_issued`, `held_irq_sync_trap_wins_over_pending_interrupt`, state-targeted held/deasserted schedules; internal boundary priority SVA/probes. |
| Priority and `mip`/`mie`/`mstatus` semantics: `mip` live bits 3/7/11; `mie` bits 3/7/11; global `mstatus.MIE`; priority external (11) > software (3) > timer (7); `mcause = bit63|cause`; `mepc = boundary PC`, `mtval=0`; trap entry clears MIE/sets MPIE=old MIE; MRET restores; CSR/mie/status writes effective next boundary | `docs/18` §5/§6; `docs/29` §1; `src/csr.spade` | Existing `test_spade_csr`, `test_ingrid_spade_interrupts::*` matrices/priority; `mip_live...`; internal CSR/core tests; differential held IRQ corpus. |
| WFI exact semantics: decode, `pc+4` range check first, enter wait with no bus activity, wake on `(mie & mip) != 0` not gated by `mstatus.MIE`, wake with MIE set takes trap `mepc = pc+4`, `mcause = interrupt_cause`, `mtval=0`, wake with MIE clear resumes at `pc+4` with pending interrupt still pending; reset during wait; already-pending enabled completes immediately | `docs/19` §5; `src/main.spade` lines 35–48, 441–446, 570 | Existing `test_ingrid_spade_wfi` all cases; WFI-related interrupt tests (`held_irq_during_mdu`, `deferred`); internal WFI quiescence/wake probes; system-level UART/CLINT IRQ suites. |

### 2.4 Reset and simulation convention (docs/12 Reset contract; docs/18 §8/§9)

| Contract | Source | How verified |
|---|---|---|
| Synchronous active-high reset: PC=0, state boundary, register file all-zero, CSRs reset docs/18 §5 (`mstatus=0x1800`); no bus command while `rst` high; stale response ignored; fetch from address 0 on first clock after reset deasserts | `docs/12` Reset; `docs/18` §5/§8; `src/main.spade`; harness | `reset_fetches_from_zero`, `reset_discards_outstanding_read_and_restarts`, `reset_legacy_outputs_and_reset_pc_zero_trap_loop`, `reset_during_wait_returns_to_fetchrequest_pc_zero`; internal reset tests; differential reset scenario. |
| Legacy halt/reason/PC ports inactive every cycle including reset/trap (`0`/None/`0`); no halt instruction; completion in benches is accepted mailbox store (default 0x000007F0 directed; 0x27F0 QEMU differential) | `docs/18` §3.3/§9; `docs/12`; harness mailbox logic | Harness checks legacy inactive and stops on mailbox; `test_ingrid_spade_core`, `test_spade_core_reference`; internal SVA constant ports. |
| `dbg_addr`/`dbg_value` asynchronous architectural register-file read in every state, x0=0 | `docs/18` §3.3; `docs/12`; harness `read_register`; `src/regfile.spade` | Harness reads registers at mailbox (including trap tests) and reset checks; internal regfile test all states/ports. |
| Core lives in core clock domain; CDC/release synchronizer unchanged in wrapper | `docs/12` GHRD integration; `docs/29` §1; wrapper `.sv` | Boundary ports only; wrapper itself unchanged in SV-core variant bundle; system-level SV-core variants use same wrapper. |

## 3. Stale-doc discrepancies and free vs constrained behavior

### 3.1 Doc versus current RTL/tcl/benches discrepancies recorded

Where docs disagree with current RTL/Platform Designer metadata/benches,
current RTL/tcl/benches are authoritative (`AGENTS.md` §"Doc vs RTL
conflicts"). Discrepancies found in this pass:

1. **`docs/12-spade-workspace.md` GHRD integration paragraph** (lines 115–117)
   says the wrapper exposes a separate `irq_timer` conduit and **ties
   `irq_software` low**. Current `ingrid_spade_core_wrapper.sv` has explicit
   `irq_software` and `irq_timer` inputs wired from `ingrid_clint` (wrapper
   lines 29–30, 98–99), and `ingrid_spade_core_hw.tcl` exposes both
   `irq_software` and `irq_timer` conduits (lines 111–123). `docs/29` §1
   confirms both interrupts arrive from the CLINT in the core clock domain
   without CDC. The stale text predates CLINT integration; the wrapper is
   authoritative.
2. **`docs/12` intro/scope and `docs/18` §1 scope bullets omit RV64M** (they
   say M-extension is out of scope / unsupported). Current `src/decode.spade`,
   `src/multiplier.spade`, `src/divider.spade`, `docs/27-rv64-m-extension.md`,
   and both core arithmetic suites implement and verify RV64M including W
   forms. docs/18 §1 is especially stale: it excludes "M/A/F/D/C extensions"
   while the same repo has docs/27 and RV64M decode/units. Current sources
   are authoritative; RV64M is in scope of the SV core.
3. **`docs/18` §1 WFI exclusion bullet** says WFI is out of scope, then has an
   inline update saying WFI is implemented per docs/19 §5. `docs/19` §5 and
   current `src/decode.spade`/`src/main.spade` are authoritative: WFI
   (`0x10500073`) is implemented and has a dedicated `Wait` state.
4. **`docs/18` §2–§4 architecture narration** still describes the older
   adapter with data-over-fetch arbitration/response buffering and lists only
   six core states (`FetchRequest, FetchResponse, Execute, Compute, DataRequest,
   DataResponse`) plus no Wait/Mdu states. Current `src/main.spade` includes
   `Wait`, `MduRequest`, `MduResponse` (appended indices) and current
   `src/memory_unit.spade` has the documented `Rv` adapter; the authoritative
   behavioral contract in docs/18 §4 and §7 is the port/bus behavior, not the
   narration. The SV core follows §2/§3/§4 observable rules, with internal
   structure explicitly free.
5. **`docs/12` "Reset contract" narration** describes clearing an internal
   adapter controller/response buffers and calls out only slave responsibility
   for outstanding responses; docs/18 §4 and harness show the core (SV) is
   always ready for responses and accepts any response in the matching wait
   state while reset discards an in-flight response (harness drops pending at
   reset). Treat reset as synchronous core reset that ignores stale responses
   and issues no command; external memory still owns discarding/draining
   responses across reset.
6. **`docs/12` project layout and Avalon host narration** lists only some
   modules (omits multiplier, divider, CLINT/timer/uart sources) and describes
   the old adapter's "remember whether accepted read is fetch or load" / data
   arbitration internals; current source files are authoritative.
   `docs/12` also says the core "does not implement ... M/A/F/D/C extensions"
   (point 2) and says `docs/18` is normative while docs/18 itself has stale
   bullets (point 3/4).
7. **`docs/18` §10 archived-twin claim** says archived SV twin remains buildable
   and historical differential stays outside active claims; per master
   preflight `rtl/archive/spade_sv/` is the old 1:1 twin without traps/CSRs/M
   and is out of date/off-limits. `docs/18` §1–§2 component ownership also
   predates CLINT/UART/mailbox additions described in docs/29/19. Current
   benches and master instructions mark it out of scope; it is not used here.
8. **`docs/18` §10.3 interrupt schedule text** describes deterministic
   schedules targeted by bench timings; with a from-scratch SV core, some
   assertions are Spade-cycle-timing-specific rather than port contracts
   (see §4 triage when encountered). The declared contract is the level/
   sampling/precedence behavior, not exact cycle offsets.
9. **`docs/12` says `FENCE.I` is unsupported; docs/18 says WFI exception;
   docs/19 §5 says WFI implemented.** WFI is current; FENCE.I remains illegal
   (docs/27/decoder).

### 3.2 Free vs constrained observable behavior

`§2` leaves internal structure and cycle counts to the implementer while
declaring the port/bus/ISA/reset/trap contracts above. This table separates
what the SV core may legitimately differ in from what it may not.

| Behavior | SV core may differ? | Constraint / notes |
|---|---|---|
| Internal FSM state names/encoding, number of states, split/merged Execute/Compute or extra setup/idle states, pipeline registers | **Free** | Must satisfy all constraints in §1–§2; no observable port contract may be broken. Document deviations in §4. |
| Instruction latency / cycle counts per instruction, IPC/CPI, total cycles to mailbox | **Free** | Architectural state and command sequence must match; differential records cycle counts for both cores only as CPI comparison, not assertion of equality. |
| Idle cycles between Avalon commands, response-buffer placement, registered command latency | **Free** (within command rules) | At most one outstanding command; command/payload stable while `waitrequest`; no command on trap edge, WFI wait, reset, FENCE, misaligned/out-of-range access; no speculative/prefetch; response may be same-edge/any later edge and exactly one response per read. |
| Number/order of internal MDU pipeline stages, MDU unit latency, divider fast-path handling | **Free** (except documented W form iteration choice §4) | Results must follow RV64M definitions; request/response protocol; reset mid-op clears; core traps precise; W=32 vs 64-bit=64 iterations chosen by implementation brief (§3), not §2. |
| Register-file implementation style (flops vs replicated MLAB array + valid mask) and synthesis resources | **Free** | Same architectural behavior: synchronous write, three asynchronous reads, x0 zero, reset reads all-zero, read-during-write semantics. Style choice documented in §4 for fair synthesis comparison. |
| Internal register numbering/bit-width helper representation, CSRs stored representation (except observable read value) | **Free** | Architectural values via `dbg_value`/CSR reads/trap behavior fixed. |
| Timing of trap handler fetch relative to trap edge (cycles) | **Free** | Trap edge itself writes CSRs/redirects PC/no bus command; next fetch begins after; handler fetch address/sequence fixed. |
| Cycle schedule of interrupts as long as sampling boundary/precedence/level semantics held | **Free** (levels must be held to boundary) | Spade-specific cycle-offset assertions in existing interrupt benches are handled in §4 triage; never weaken Spade suite. |
| Exact synthesis Fmax/resource count/ramstyle winner | **Free** (implementation quality choice) | Report both regfile styles; default picks winner after synthesis check (§4). |
| Exact `dbg_value` during reset? | **Constrained** | All-zero registers after reset; asynchronous read of x0=0 always; no unknown/stale data observed. |
| Port names/types/widths/order/directions and alias module boundary | **Constrained** | §1 exact; alias logic-free. |
| Clock-domain crossing/release synchronizer ownership and CDC | **Constrained** | Remains in unchanged wrapper/system bundle; core input is core clock domain only. |
| ISA legality, architectural results, trapping causes/tval/mepc/mstatus/mcause/mie/mip, reset values, legacy halt constants, WFI wake rules, mailbox completion convention | **Constrained** | §2 above and existing benches; no silent extensions/hidden halt/extra architectural state. |
| Avalon address/byteenable/writedata little-endian lane rules, fetch half selection, command order/contents | **Constrained** | Same command sequence as Spade at architectural level in differential; exact byte lanes/data behavior fixed by benches/memory model. |
| Cycle counts in Spade-specific interrupt replay schedules | **Not part of §2 contract** | Triage failures as SV bug (fix RTL) or Spade-timing-only assertion (never weaken Spade; add SV-specific equivalent checking same declared contract, document each case in §4). |
| Final memory contents / register state / mailbox completion | **Constrained** | Identical architectural result to Spade/QEMU reference under differential comparator (§4 B). |

### 3.3 Milestone 2 skeleton and Quartus canary status

The plumbing skeleton lives at commit after `006ab55`: `rtl/sv_core/ingrid_svc_pkg.sv`,
`ingrid_svc_decode.sv`, placeholder RTL module interfaces, `ingrid_svc_core`
with the exact §1 port boundary and safe idle outputs, and the logic-free
`ingrid_svc_spade_alias.sv` (`ingrid_spade_core` wrapper). Sim plumbing:
Bender targets + `build.py` filesets + `SimConfig.sv_core_tests` + `ingrid test
sv-core` (`test-sv-core-{verilator,questa}` aliases); dotted module path
(`sim/test/sv_core/test_svc_decode.py`) is handled by `SimConfig.test_path`.

Quartus canary (Quartus Prime Lite 25.1std.0 Build 1129, family Cyclone V,
device `5CSEBA6U23I7`, standalone `quartus_map ingrid_svc_core
--analysis_and_elaboration` with the ordered `rtl/sv_core` files and package
first) completed with **0 errors** (5 warnings: `unique/priority case complete`
and wide case completeness in decode) after fixing the enum literal-width
form (implicit declaration-order encoding, matching `sim/ref/reference.py`).
This proves the chosen constructs elaborate under Quartus; it is not a
functional or synthesis-quality check. The trivial opt-in test
`test_svc_decode.addi_decodes_as_alu` passed under Verilator 5.054.

---