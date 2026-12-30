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
## 4. Microarchitecture, FSM, and verification results

This section records the implemented structure. §5 records deviations from
the recommended skeleton; §6 records the executed verification. The reference
material list in §1 was consulted only as behavioral documentation; the RTL
under `rtl/sv_core/` is original and does not copy `rtl/archive/spade_sv/`.

### 4.1 Modules and typed representation

| Module/file | Responsibility / structure |
|---|---|
| `ingrid_svc_pkg.sv` | Package with typed enums (`alu_op_e`, `mul_op_e`, `div_op_e`, `mem_op_e`, `branch_op_e`, `sys_op_e`, `kind_e`, address/operand selects, FSM `state_e`) encoded in declaration order exactly matching `sim/ref/reference.py` numeric constants; packed `uop_t` bundle; trap/interrupt/CSR constants; combinational immediate/fetch/lane helper functions. Package constants carry a Verilator unused-parameter lint waiver only because partial top compilations do not reference every exposed constant. |
| `ingrid_svc_decode.sv` | Purely combinational whitelist decoder. All nested `priority case` arms carry explicit defaults (Verilator evaluates unmatched `priority case` arms as runtime assertions). Exact SYSTEM funct3=000 encodings, FENCE funct3=0 only, OP/OP-32 RV64M whitelists including reserved OP-32 M-space funct3 illegal. `uop_t` fields carry raw encoded register fields plus zero-extended zimm/shift immediates as documented in `ingrid_svc_pkg`. |
| `ingrid_svc_regfile.sv` | 32 x 64 register file: synchronous write on the rising edge, three independent asynchronous read ports (`rs1`, `rs2`, `dbg_addr`), hardwired x0 and reset reads-zero behavior. Parameter `REGFILE_STYLE` selects `"flops"` (reset flop array) or `"mlab"` (three replicated synchronous-write/asynchronous-read arrays with `(* ramstyle = "MLAB, no_rw_check" *)`; a 31-bit written-since-reset mask maps x1..x31 to bits 0..30 and masks unwritten/x0 reads). Core instantiates the synthesis winner `"mlab"` (§4.6). |
| `ingrid_svc_alu.sv` | Shared 65-bit adder/subtractor with W-op preconditioning for ADD/SUB/ADDW/SUBW/SLT/SLTU; one barrel shifter for SLL/SRL/SRA and preconditioned/sign-extended SLLW/SRLW/SRAW; bitwise logic; separate branch comparator datapath; separate PC+imm adder and separate 65-bit PC+4 adder. Branch/JAL target validation uses `pc_plus_imm` outside the ALU result path; JALR target uses ALU `rs1+imm` with bit 0 cleared. |
| `ingrid_svc_mul.sv` | `(* multstyle = "dsp" *)` pipelined signed 65 x 65 multiplier. Operands are sign/zero extended per `MUL/MULH/MULHU/MULHSU/MULW`; register stages s0 capture, s1 product register and response register allow Cyclone V DSP inference. Response latency is 2 edges after request acceptance. One request slot; `request_ready` accepts idle or consumed-response cycles; response valid/result hold under backpressure; reset clears all state. |
| `ingrid_svc_div.sv` | Iterative radix-2 restoring divider. Magnitude normalization/negation handles signed DIV/REM and W forms; quotient/remainder select according to instruction. Normal operations execute 32 iterations for W forms and 64 for 64-bit forms; divide-by-zero and signed overflow use a zero-iteration fast path entering `DIV_RESP` immediately after acceptance. One request slot, result held under backpressure, reset clears mid-operation. Restoring invariant proves the stored remainder fits 64 bits; the 65-bit `shifted_remainder_v` internal width is retained for the pre-subtraction comparison. |
| `ingrid_svc_csr.sv` | Eight machine CSR registers with combinational query outputs and clocked updates priority `rst > trap_valid > mret_valid > csr_commit`. Query outputs expose all CSR values for internal tests; core connects the needed query outputs and intentionally leaves other query wires unused under a targeted lint waiver. `mip` is a live combinational view of the three synchronous IRQ inputs. Trap entry writes pre-trap CSR values, MRET updates `mstatus` only on a valid aligned/in-range `mepc`, CSR commit applies WARL masks/zero-source/x0 rules and commits only when checked and accepted. Enabled-pending interrupt priority is external (11) > software (3) > timer (7); vectored `mtvec` applies only when `mcause[63]` is set. |
| `ingrid_svc_core.sv` | Integration FSM with registered state/transactions/Avalon outputs, exact §1 boundary ports, a single combinational trap-selection block and a combinational next-state block, sequential edge update, guarded SVA (`ifndef SYNTHESIS`, `translate_off`/`translate_on`). Legacy halt/reason/PC outputs are constants 0. |
| `ingrid_svc_spade_alias.sv` | Logic-free alias named `ingrid_spade_core` instantiating `ingrid_svc_core`; used only inside SV-core variant bundles and never compiled beside the generated Spade core. Verilator DECLFILENAME waiver is intentional for the alias filename. |

Internal flat-port DUT tops under `sim/sv_core/` isolate decode, ALU, both
regfile styles, multiplier, divider, CSR and a hierarchical probe wrapper of
core internals. The existing black-box benches (`sim/test/test_ingrid_spade_*.py`
and `sim/test/test_spade_core_reference.py`) are registered against
`ingrid_svc_core`; they were not modified to weaken assertions.

### 4.2 Core FSM and cycle behavior

FSM state names and transitions are explicit. `Execute` and `Compute` are
merged into `ST_EXECUTE`; the §3 recommended skeleton names are otherwise
kept. Registered normal outputs are normally driven from registers and
combinationally suppressed while `rst` is high (`rst ? 0 : q`) so reset also
suppresses commands before the first reset clock edge.

| State | Actions / outgoing behavior |
|---|---|
| `ST_BOUNDARY` | Instruction boundary. If an interrupt is pending and enabled (`mstatus.MIE && (mie & mip) != 0`), trap selection writes CSR state and redirects PC to `trap_target`; no bus command is asserted. Otherwise, if `rst` is low, transition to `ST_FETCH`. |
| `ST_FETCH` | Validate PC alignment (cause 0) and 32-bit physical range (cause 1) before any command, with `mtval = pc`. On trap, redirect boundary with no command; else register an 8-byte-aligned fetch command (`read=1`, byteenable `0x0F` when `pc[2]=0`, `0xF0` when `pc[2]=1`) and transition `ST_FETCH_WAIT`. |
| `ST_FETCH_WAIT` | Command payload holds through `avm_waitrequest`. When accepted, the read data half selected by `pc[2]` is captured if `avm_readdatavalid` is present on the acceptance edge; otherwise wait for subsequent `avm_readdatavalid` edges and capture into `instruction_q`. Transition to `ST_DECODE` after captured instruction. |
| `ST_DECODE` | Latch decoded `uop_t` and asynchronous regfile reads `rs1`/`rs2`; transition to `ST_EXECUTE`. No bus command. |
| `ST_EXECUTE` | Trap selection (priority in §4.4) or commit/writeback. CSR commit commits CSR changes and writes CSR read value to `rd` if non-x0; MRET redirects to mepc; ALU jumps/branches update PC/target and write link/alu result; load/store transition to `ST_MEM`; MUL/DIV transition to `ST_MDU_REQ`; WFI transitions to `ST_WFI`; non-taken sequential classes advance PC to `pc+4`. Faulting instruction writes nothing and does not advance PC. |
| `ST_MEM` | Validate 32-bit address range first (causes 5/7) then natural alignment within range (causes 4/6), with full 64-bit effective `mtval`. On trap redirect boundary with no command; else transition `ST_MEM_ISSUE`. |
| `ST_MEM_ISSUE` | Register one aligned data command, with shifted byte-enable mask and shifted store data for stores; transition `ST_MEM_WAIT`. |
| `ST_MEM_WAIT` | Hold registered command under `avm_waitrequest`. Accept writes and latch `mem_store_accepted_q`; accept loads and latch `avm_readdatavalid` data into `mem_rsp_data_q`/`mem_rsp_valid_q`, allowing response on acceptance edge or later. A one-cycle completion latch retires to `ST_BOUNDARY` on the cycle after completion; loads write back lane-extended data (`rd != x0`) on retirement. |
| `ST_MDU_REQ` | Check 65-bit `pc+4` range before launching request. Trap cause 1 with `mtval = pc+4` and no request if overflow; otherwise assert MUL/DIV request until accepted, then transition `ST_MDU_RESP`. |
| `ST_MDU_RESP` | Wait for selected MDU `response_valid`; on result, retire to boundary, advance PC to `pc+4` and write `rd` if non-x0. No bus commands. |
| `ST_WFI` | No commands, no writeback, no trap-commit while waiting. Wake when `(csr_mie & csr_mip) != 0` independent of global `mstatus.MIE`. With global MIE set, wake takes interrupt trap cause (`bit63 | code`), `mepc = pc+4`, `mtval = 0`, redirect boundary; with MIE clear, wake resumes boundary at `pc+4` without trap updates and interrupt remains pending. Reset during wait returns boundary PC=0. |

```mermaid
stateDiagram-v2
    [*] --> ST_BOUNDARY : rst
    ST_BOUNDARY --> ST_BOUNDARY : "IRQ pending & MIE (trap)"
    ST_BOUNDARY --> ST_FETCH : "no IRQ"
    ST_FETCH --> ST_BOUNDARY : "PC misaligned / range trap"
    ST_FETCH --> ST_FETCH_WAIT : "register fetch read"
    ST_FETCH_WAIT --> ST_FETCH_WAIT : "waitrequest or awaiting readdatavalid"
    ST_FETCH_WAIT --> ST_DECODE : "instruction captured"
    ST_DECODE --> ST_EXECUTE : "latch uop, rs1, rs2"
    ST_EXECUTE --> ST_BOUNDARY : "ALU / FENCE / Branch / Jump / CSR / MRET / sync trap"
    ST_EXECUTE --> ST_MEM : "Load / Store"
    ST_EXECUTE --> ST_MDU_REQ : "MUL / DIV"
    ST_EXECUTE --> ST_WFI : "WFI (pc+4 ok)"
    ST_MEM --> ST_BOUNDARY : "addr range / align trap"
    ST_MEM --> ST_MEM_ISSUE : "addr valid"
    ST_MEM_ISSUE --> ST_MEM_WAIT : "register data read/write"
    ST_MEM_WAIT --> ST_MEM_WAIT : "stall / await response / latch completion"
    ST_MEM_WAIT --> ST_BOUNDARY : "completion cycle (retire + load wb)"
    ST_MDU_REQ --> ST_BOUNDARY : "pc+4 range trap"
    ST_MDU_REQ --> ST_MDU_REQ : "await MDU ready"
    ST_MDU_REQ --> ST_MDU_RESP : "MDU request accepted"
    ST_MDU_RESP --> ST_MDU_RESP : "await MDU response_valid"
    ST_MDU_RESP --> ST_BOUNDARY : "MDU result writeback"
    ST_WFI --> ST_WFI : "(mie & mip) == 0"
    ST_WFI --> ST_BOUNDARY : "wake (trap if MIE else resume pc+4)"
```

Per-instruction cycle count table (`W_f` = fetch `waitrequest` stall cycles,
`L_f` = fetch read-response cycles after acceptance edge with `L_f = 0` for
same-edge response, `W_m` = data `waitrequest` stall cycles, `L_m` = load
read-response cycles after acceptance edge, `W_wfi` = idle cycles spent waiting
in `ST_WFI` before `(mie & mip) != 0`):

| Instruction class / path | State sequence (`ST_BOUNDARY` to next `ST_BOUNDARY`) | Cycles (zero stall, `L=0`) | Formula with bus/wait latency |
|---|---|---:|---|
| Boundary interrupt | `BOUNDARY` (trap edge) | 1 | `1` |
| Fetch trap (cause 0 / 1) | `BOUNDARY -> FETCH` | 2 | `2` |
| ALU / FENCE / Branch / JAL / JALR / CSR / MRET (non-faulting) | `BOUNDARY -> FETCH -> FETCH_WAIT -> DECODE -> EXECUTE` | 5 | `5 + W_f + L_f` |
| Execute synchronous trap (illegal, ECALL, EBREAK, bad target, CSR illegal, seq `pc+4` overflow) | `BOUNDARY -> FETCH -> FETCH_WAIT -> DECODE -> EXECUTE` | 5 | `5 + W_f + L_f` |
| Load/Store address trap (cause 4/5/6/7) | `... -> EXECUTE -> MEM` | 6 | `6 + W_f + L_f` |
| MDU `pc+4` overflow trap (cause 1) | `... -> EXECUTE -> MDU_REQ` | 6 | `6 + W_f + L_f` |
| Load (non-faulting) | `... -> EXECUTE -> MEM -> MEM_ISSUE -> MEM_WAIT (accept+rsp) -> MEM_WAIT (retire)` | 9 | `9 + W_f + L_f + W_m + L_m` |
| Store (non-faulting) | `... -> EXECUTE -> MEM -> MEM_ISSUE -> MEM_WAIT (accept) -> MEM_WAIT (retire)` | 9 | `9 + W_f + L_f + W_m` |
| RV64M Multiply (`MUL*`) | `... -> EXECUTE -> MDU_REQ -> MDU_RESP (3 cycles)` | 9 | `9 + W_f + L_f` |
| RV64M Divide/Rem fast path (div-by-0 or signed overflow) | `... -> EXECUTE -> MDU_REQ -> MDU_RESP (1 cycle)` | 7 | `7 + W_f + L_f` |
| RV64M Divide/Rem W forms (`DIVW/DIVUW/REMW/REMUW`, normal) | `... -> EXECUTE -> MDU_REQ -> MDU_RESP (32 calc + 1 resp)` | 39 | `39 + W_f + L_f` |
| RV64M Divide/Rem 64-bit forms (`DIV/DIVU/REM/REMU`, normal) | `... -> EXECUTE -> MDU_REQ -> MDU_RESP (64 calc + 1 resp)` | 71 | `71 + W_f + L_f` |
| WFI (non-faulting) | `... -> EXECUTE -> WFI (W_wfi idle + 1 wake)` | 6 (`W_wfi = 0`) | `6 + W_f + L_f + W_wfi` |

Cycle latency is intentionally free per §2/§3 and is not asserted equal to
Spade CPI.

### 4.3 Bus sequencing, command stability, and reset

One instruction is in flight. The core owns one single-outstanding Avalon-MM
command slot; fetch and data commands never overlap because the sequencer
reaches one command state at a time. Command payload is registered and copied
unchanged on every stalled edge while `avm_waitrequest` is high. No command is
issued from trap selection, WFI wait, reset, FENCE (no-op), or a faulting
load/store/branch/MDU overflow. No speculative prefetch exists: every fetch is
on the architectural path and data commands are issued only after `ST_MEM`
validation.

Read latency contract: a read response may arrive on the acceptance edge
(`avm_readdatavalid` seen while accepted) or any later edge; the second wait
branch captures late responses and clears command registered outputs. Writes
complete on acceptance. Read-during-write and memory collision are owned by
the external Avalon memory/target as documented in §2; `sim/ref` memory model
uses the same lane/address contract. The command register is reset to zero and
SVA checks at-most-one command, reset suppression, WFI quiescence, stall
stability and no-command-on-trap-redirect.

### 4.4 Trap and interrupt selection priority

Trap selection is one combinational block driven by current state and
instruction/uop plus CSR queries. Priority from top to bottom at each stage:

1. **Reset**: synchronous edge reset has highest priority for state, PC,
   transactions, regfile and CSRs. Outputs are also combinationally
   reset-gated while `rst` is high.
2. **Boundary interrupt**: at `ST_BOUNDARY`, enabled pending interrupt beats
   starting fetch; trap writes architectural boundary PC to `mepc`, cause
   `mcause[63]|code`, `mtval=0`, clears MIE/sets MPIE via trap entry and redirects
   to pre-trap vectored/direct target with no bus command.
3. **Fetch**: misaligned PC cause 0 before physical out-of-range cause 1;
   `mtval=pc`, no command.
4. **Execute synchronous exceptions**: illegal/dead instruction cause 2
   (`mtval={32'b0,instr}`) > ECALL cause 11 (`mtval=0`) > EBREAK cause 3
   (`mtval=0`) > MRET target alignment cause 0/range cause 1 (bad target no
   `mstatus` update) > CSR illegal encoding/address cause 2 vs CSR `pc+4`
   access overflow cause1 > WFI `pc+4` overflow cause1 > taken branch/JAL/JALR
   target alignment/range cause0/1 (bad target writes no link) > untaken
   branch/ALU/FENCE/load/store sequential `pc+4` range cause1. `pc+4` check is
   computed in 65 bits so `0xFFFFFFFFFFFFFFFC+4` traps cause1 with `mtval=0x1_0000_0000`.
5. **Memory validation**: out-of-range memory cause 5 (load)/7
   (store) beats in-range misalignment cause 4/6; full effective address in
   `mtval`; no command on trap edge; store/load destination untouched.
6. **MDU request**: `pc+4` 65-bit overflow cause1 occurs before request launch;
   `mtval=pc+4`; no request is accepted.
7. **WFI wake**: `mstatus.MIE` set selects interrupt trap cause; `MIE` clear
   resumes without trap updates; `pc+4` overflow checked before entering wait.
8. **Interrupt priority when multiple pending enabled**: external cause bit|11 >
   software bit|3 > timer bit|7. `mip` live bits 3/7/11, `mie` bits store
   masked to those positions; `mstatus` reset/WARL/trap/MRET semantics follow
   docs/18 §5; `mepc` masked to 64-bit address mask; vector offset applies only
   for interrupt bit63.

### 4.5 MDU latencies and backpressure

- **MUL**: accepted request registers `s0` on the acceptance edge, computes and
  registers `product_q` (`s1`) on the next edge, and asserts `response_valid`
  with `response_result` two edges after acceptance (3 total cycles from
  acceptance to retirement across `ST_MDU_RESP`). Backpressure holds valid and
  result stable and suppresses new acceptance until consumed. Reset clears
  pipelines.
- **DIV**: divide-by-zero/signed-overflow fast path returns
  `response_valid` immediately in `DIV_RESP` after acceptance (zero `DIV_CALC`
  iterations); normalized 64-bit operations execute 32 (W forms) or 64
  (64-bit forms) radix-2 iterations and hold response under backpressure.
  Reset clears mid-operation. Iteration counts and all 8 RV64M divide/remainder
  operations are checked in `sv_core.test_svc_div`.
- **Core MDU sequencing**: ST_MDU_REQ checks overflow, then holds request until
  acceptance; ST_MDU_RESP waits for selected unit response. MDU request valid
  is suppressed during reset and when overflow.

### 4.6 Register-file style synthesis comparison and default

Both styles were synthesized as standalone wrappers (`build/canary/regfile_flops`
and `regfile_mlab`) with Quartus Prime Lite 25.1std.0 Build 1129, Cyclone V
`5CSEBA6U23I7` (`quartus_map` Analysis & Synthesis; estimates before fit, not
physical hardware claims). `ingrid_svc_regfile_dut` verifies identical
architectural behavior for both styles.

| Resource (standalone wrapper) | `flops` style | `mlab` style |
|---|---:|---:|
| Estimate of ALMs needed | 2552 | **216** |
| Combinational ALUTs (logic) | 2354 | **264** |
| Memory ALUTs (MLAB) | 0 | 192 |
| Dedicated logic registers | 1984 | **31** |
| Total MLAB memory bits | 0 | 6144 |
| Total block memory bits | 0 | 0 |
| DSP blocks | 0 | 0 |
| Logic cells reported in map log | 4338 | 264 |

**Winner/default**: replicated MLAB style wins clearly on both ALM/logic
utilisation and register count, while the 31-bit written-since-reset mask
preserves reset-read-zero semantics without resetting inferred memories. Default
instantiation in `ingrid_svc_core` is `#(.REGFILE_STYLE("mlab"))`;
`REGFILE_STYLE` remains parameterized so the `"flops"` alternative is covered by
internal tests and documented as the comparison loser. Synthesis reports are in
`build/canary/regfile_{flops,mlab}/output_files/*.map.rpt` (generated outputs,
not repository source).

### 4.7 Synthesis and lint results

- **Verilator `-Wall` lint**: zero warnings/errors for `ingrid_svc_core` and
  `ingrid_spade_core` alias, and zero warnings/errors for every internal DUT
  top (`ingrid_svc_decode_dut`, `ingrid_svc_alu_dut`, `ingrid_svc_regfile_dut`,
  `ingrid_svc_mul_dut`, `ingrid_svc_div_dut`, `ingrid_svc_csr_dut`,
  `ingrid_svc_core_probe`) after replacing star imports with explicit imports,
  adding explicit `wire` net types, using bit-vector enum ports for Quartus
  parser compatibility and adding targeted lint waivers described in this
  section/§5.
- **Verilator compile/run**: Verilator 5.054-695-gbc9a26663, all 12 registered
  SV-core DUT edges (20 Ninja build steps including Bender fileset manifests)
  green with 100/100 Cocotb tests.
- **Questa**: Questa Altera Starter FPGA Edition 2025.1/2025.2 compiler and
  simulator (`vlog` 2025.2) passed all 12 registered SV-core DUT edges (20 Ninja
  build steps) with 100/100 Cocotb tests. The node-locked license was sourced
  via `toolchain/env-quartus.sh`; no license blocker remained. Errors count 0
  per edge; simulator warning count 2 per log is the vendor model warning
  counter, not compile errors.
- **Quartus standalone A&S of full `ingrid_svc_core`**: `quartus_map
  ingrid_svc_core` in `build/canary` succeeded with **0 errors** (74 warnings,
  dominated by intentional stuck-at-GND legacy `halt`/`halt_reason` output pins
  and stuck-low address lane bits; decode case completeness warning). Resource
  usage summary: estimate **2875 ALMs**, **4189 combinational ALUTs**, **192
  memory ALUTs**, **1505 dedicated logic registers**, **314 I/O pins**,
  **6144 MLAB memory bits**, **0 block memory bits**, **9 DSP blocks**; map log
  reported 4967 logic cells. This is Quartus standalone Analysis & Synthesis
  (no fit, timing/STA or hardware boot claim). System-level GHRD compile/STA is
  owned by Subagent B and was last verified on pre-lint commit `bbe32e9`; B was
  notified to rebase/rerun on final lint RTL commit.

## 5. Deviations, justified adaptations, and boundaries

1. **Execute/Compute merged (`ST_EXECUTE`)**: §3 recommended separate Compute
   state. The ALU/compare is combinational and committed in `ST_EXECUTE`; no
   observable contract in §1–§2 depends on internal state names. Explicitly
   allowed by §2/§3 free internal structure.
2. **Memory states split `ST_MEM` (validation), `ST_MEM_ISSUE`, `ST_MEM_WAIT`
   with a one-cycle completion latch**: validates before commanding and gives
   precise no-command trap edges; completion latch ensures same-edge response
   retirement occurs at the next boundary, preserving interrupt sampling at a
   clean instruction boundary without abandoning in-flight transactions. Cycle
   counts are free per §2.
3. **Combinational reset suppression on registered boundary outputs**: outputs
   are registered normally, but while `rst=1` assignment selects zero before
   the first reset edge (stronger than waiting for the synchronous reset edge)
   so no bus command/halt legacy values appear while reset is high. Synchronous
   reset still clears all state on the edge.
4. **Enum-valued module boundary ports encoded as raw bit vectors**: Questa
   requires explicit net types under `default_nettype`; Quartus parser rejects
   `input wire <typedef>` syntax. Internal package enums remain typed and
   explicit enum casts/aliases are made at module boundaries (`input ... logic
   [3:0] op`, `[2:0] branch_op`, `sys_op`, MDU request ops). Numeric encoding is
   identical to package declaration-order enums. Required only for port
   syntax, no architectural behavior change; internal unit DUTs expose typed
   or numeric signals for Python benches.
5. **Boundary width parameters fixed with no elaboration checks**: core module
   keeps `XLEN=64`, `INSTR_WIDTH=32`, `ADDR_WIDTH=32` parameters for internal
   declaration sizing; boundary ports remain literal §1 widths. Generate-time
   `$error` checks originally added were removed because Quartus Prime parser
   rejects them; non-default parameter instantiations are documented outside
   the supported §1 boundary rather than checked at elaboration.
6. **Separated branch/JAL target datapath**: adopted recommended separate
   PC+imm datapath (`pc_plus_imm` output of ALU used outside ALU result for
   branch/JAL) while JALR uses shared ALU addition masked bit0; satisfies §3
   recommendation and avoids branch target sharing the ALU writeback path.
7. **MDU implementation choices**: multiplier uses normalized 65 x 65 signed
   operands and a pipelined DSP-style product register (response 2 edges after
   acceptance; high product bits 129:128 are sign-extension-only and flagged
   with targeted lint waiver); divider uses a 65-bit shifted remainder for
   pre-subtraction comparison while storing 64-bit remainder by restoring
   invariant, and fast divide-by-zero/overflow returns immediate response with
   zero CALC iterations. W forms 32 iterations, 64-bit forms 64 iterations:
   matches implementation brief.
8. **Lint waivers are explicit and local**: `import` star removed; explicit
   imports and Verilator directives cover (a) exposed package constants unused
   in partial-top compilations, (b) unused CSR query wires that remain needed
   by internal CSR unit tests, (c) high sign bits of 130-bit multiplier product,
   (d) alias filename mismatch. No `casex`; no initial/vendor primitives;
   `default_nettype none` and explicit wire net types on every module port;
   `wire` restored via `default_nettype wire` at EOF.
9. **No Spade-timing-only assertion failures remained**: existing black-box
   suites (`test_ingrid_spade_core`, traps, interrupts, WFI, QEMU reference)
   passed unchanged on the final RTL. Earlier debug fixes were real RTL defects
   (missing SLL/SLLW shift datapath, missing nested decode defaults for
   reserved encodings, CSR 64-bit bit-test conditions) and are fixed in RTL;
   the Spade suites were never weakened. No SV-specific equivalent assertions
   were needed beyond core internals/probe tests; §2.4/§6 contract checks cover
   the same declared semantics if a timing-only assertion is later isolated.
10. **No vendor IP behind core contract**: memory remains external Avalon-MM
    target via harness/model; memory maps and memory itself are unchanged and
    owned by integration build. No vendor primitives or initial blocks are used
    in the SV core.

## 6. Executed verification at final lint commit `d6daa4d`

Commands were executed without hardware programming or SD-card operations.
Tool versions: Verilator 5.054-695-gbc9a26663, Questa Altera Starter / vlog
2025.2, Quartus Prime Lite 25.1std.0 Build 1129, QEMU qemu-riscv64 11.1.3
(cocotb QEMU test reports it), Python 3.12.16 `.venv` via `uv`.

### 6.1 Opt-in SV-core suite (Verilator and Questa)

`uv run ingrid test sv-core --sim verilator` and (after `source
toolchain/env-quartus.sh`) `uv run ingrid test sv-core --sim questa` both exited
0 with identical per-top summaries: **12/12 registered DUT test edges** (20
Ninja build steps including Bender filesets), **100/100 Cocotb tests**.

| DUT edge / suite | Tests | Verilator | Questa |
|---|---:|---|---|
| `sv_core.test_svc_decode` (`ingrid_svc_decode_dut`) | 9 | PASS 9 | PASS 9 |
| `sv_core.test_svc_alu` (`ingrid_svc_alu_dut`) | 3 | PASS 3 | PASS 3 |
| `sv_core.test_svc_regfile` (`ingrid_svc_regfile_dut`, both styles) | 1 | PASS 1 | PASS 1 |
| `sv_core.test_svc_mul` (`ingrid_svc_mul_dut`) | 2 | PASS 2 | PASS 2 |
| `sv_core.test_svc_div` (`ingrid_svc_div_dut`) | 2 | PASS 2 | PASS 2 |
| `sv_core.test_svc_csr` (`ingrid_svc_csr_dut`) | 10 | PASS 10 | PASS 10 |
| `sv_core.test_svc_core_internals` (`ingrid_svc_core_probe`) | 7 | PASS 7 | PASS 7 |
| `test_ingrid_spade_core` (`ingrid_svc_core`) | 23 | PASS 23 | PASS 23 |
| `test_ingrid_spade_traps` (`ingrid_svc_core`) | 19 | PASS 19 | PASS 19 |
| `test_ingrid_spade_interrupts` (`ingrid_svc_core`) | 13 | PASS 13 | PASS 13 |
| `test_ingrid_spade_wfi` (`ingrid_svc_core`) | 10 | PASS 10 | PASS 10 |
| `test_spade_core_reference` (QEMU differential against `ingrid_svc_core`) | 1 | PASS 1 | PASS 1 |
| **Total** | **100** | **100 PASS / 0 FAIL** | **100 PASS / 0 FAIL** |

Internal suite details:
- `test_svc_decode`: 9 tests including canonical encoding anchors, all supported
  mnemonics, seeded cases, legal/illegal boundary encodings, WFI decode,
  reserved OP/OP-32/FENCE/system encodings, x0 format-level semantics and
  **100,005** random raw words matched against an independent vendored
  riscv-opcodes fixed-pattern oracle and explicit `EXPECTED_CONTROL` semantic
  table (not the DUT implementation).
- `test_svc_alu`: all 15 ALU operations plus W sign-extension corners/random
  64-bit; separate PC+imm and 65-bit PC+4 adders; all branch comparator forms
  and independence from ALU.
- `test_svc_regfile`: identical architectural checks for both `flops` and
  `mlab` styles across reset, writes, x0, disabled writes, read ports and
  read-during-write visibility.
- `test_svc_mul`: MUL/MULH/MULHU/MULHSU/MULW boundaries/random; protocol hold
  under backpressure and reset mid-operation.
- `test_svc_div`: all 8 DIV/REM/DIVW/REMUW forms/corners/random; divide-by-zero
  and signed overflow fast path; exact 32/64 iteration counts; backpressure/
  reset.
- `test_svc_csr`: copied/adapted existing Spade CSR contract suite (10 tests):
  reset/WARL/masks/all eight CSRs/all six Zicsr operations, illegal ops/addresses,
  live `mip`, interrupt tables/priority, direct/vectored/wrap trap targets,
  trap-entry/MRET updates, commit priority and model cross-check.
- `test_svc_core_internals`: probe tests cover reset/bus sequencing transitions,
  illegal over pending IRQ with no trap command, CSR illegal vs pc+4 overflow,
  MDU request overflow before launch, fetch-invalid trap loop commands, WFI
  quiescence/wake-with-MIE/reset and wake with MIE clear independent of global
  MIE.
- Black-box suites: existing `test_ingrid_spade_core` (23), traps (19),
  interrupts (13), WFI (10), and QEMU reference (1) passed with no assertion
  weakening; test counts match the active Spade baseline documentation.

### 6.2 Default repository checks (must remain unchanged)

- `uv run pytest`: verified on `d6daa4d` in the RTL worktree (**182 passed, 4
  skipped** — the 4 skips are host-optional SD-image, `patch`, and unbuilt
  firmware checks); existing suite unchanged from baseline.
- `uv run ingrid test spade --sim verilator` and `uv run ingrid test smoke
  --sim verilator`: existing Spade and smoke suites remain active and exclude
  opt-in `sv_core_tests`; full integration regression results are recorded in
  `docs/31-sv-core-integration-and-comparison.md` §5.3.
- Lint clean verification: `verilator --lint-only -Wall --sv --top-module
  $top ...` zero warnings for core, alias and internal DUT tops.

### 6.3 Open issues/limitations

- Questa license is node-locked and expires 2027-11-29; current 2025.2 Starter
  run had no blocker. Questa compile and simulation warnings are vendor
  warnings (2 per sim log) not SV errors.
- Quartus standalone A&S is analysis & synthesis only; full GHRD FIT/STA/Fmax
  and differential CPI verification are recorded in
  `docs/31-sv-core-integration-and-comparison.md`. No DE10-Nano hardware boot
  claim is made.
- Internal module ports encode enum values as bit vectors to satisfy Quartus
  parser syntax; explicit casts retain enum semantics and were verified by unit
  suites in both simulators.
- No caches, privileged Linux execution features beyond tested M-mode CSR/trap/
  WFI/IRQ behavior; they remain roadmap items per AGENTS.md. No hardware/SD
  operations performed.
