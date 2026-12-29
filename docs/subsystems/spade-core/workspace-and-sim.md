# Spade workspace and simulation path

The repository root is the Swim project. `ingrid_spade_core` is a sequential
RV64IM M-mode core connecting fetch, decoder, register file, registered ALU,
RV64M multiplier/divider (`src/multiplier.spade`, `src/divider.spade`),
machine CSR block (`src/csr.spade`), and the Avalon memory adapter
(`src/memory_unit.spade`), alongside core-domain peripherals `src/uart.spade`
and `src/clint.spade`. It implements the unprivileged RV64I base integer set,
all 13 RV64M multiply/divide instructions ([RV64M](rv64m-extension.md)),
genuine `WFI` ([HPS Boot Handoff](../../features/hps-boot-handoff.md)), and
the single-hart M-mode trap/interrupt MVP specified in
[M-mode Traps](m-mode-traps.md): eight machine CSRs, the six Zicsr operations,
MRET, the documented synchronous trap causes, and the three level-sensitive
interrupt inputs (`irq_external`, `irq_software`, `irq_timer`). It does not
implement S/U modes, delegation, VM, PMP, caches, Linux, A/F/D/C extensions,
or `FENCE.I`. After reset the core begins in M-mode fetching at byte address
zero. For a visual guided walkthrough of the core and its modules, see
[Ingrid Core Overview](../../core-overview/index.md).

## M-mode execution-environment contract

The normative contract is [docs/18-m-mode-trap-mvp.md](m-mode-traps.md);
the summary here is orientation, not a substitute. EBREAK, ECALL and all
implemented fault conditions enter the machine trap handler instead of
halting. There is no architectural halt instruction or halt-on-fault state.
The legacy `halt`, `halt_reason` and `halt_pc` core ports are retained only
so existing GHRD/archived wrappers elaborate; they are inactive
(`halt=false`, `halt_reason=None`, `halt_pc=0`) in every cycle. `dbg_addr`/
`dbg_value` remains an asynchronous register-file read port (x0 reads zero)
usable in every state.

- Synchronous causes: instruction address misaligned (0), instruction
  access fault (1), illegal instruction (2), breakpoint/EBREAK (3), load
  address misaligned (4), load access fault (5), store address misaligned
  (6), store access fault (7), machine ECALL (11); `mcause`, `mepc` and
  `mtval` follow the table in docs/18 §7.
- Interrupts: `irq_software` (MSI, code 3), `irq_timer` (MTI, code 7) and
  `irq_external` (MEI, code 11) are synchronous active-high level pending
  inputs sampled only at the `FetchRequest` boundary; priority is MEI >
  MSI > MTI, gated by `mstatus.MIE` and the matching `mie` bit. CDC belongs
  outside the core. Synchronous exceptions from the current instruction win
  over a pending interrupt; no transaction is abandoned mid-flight.
- CSRs: `mstatus` (MPP fixed M, MIE/MPIE only), `mie` (bits 3/7/11), `mtvec`
  (direct/vectored with mode 2/3 coerced to direct), `mscratch`, `mepc`,
  `mcause`, `mtval`, and read-only live `mip` (bits 3/7/11). Any other CSR
  address/op is an illegal-instruction trap. `mret` restores `MIE=MPIE`,
  sets `MPIE=1`, and resumes from `mepc` after validating its target.
- Completion for simulation/tests uses the accepted-store mailbox convention
  in docs/18 §9 (default `sd x0, 0x7F0(x0)` for directed tests; `0x27F0` in
  the QEMU differential ELF data segment); EBREAK/ECALL are never treated as
  successful terminal instructions.

### Precise-retirement contract

An instruction commits its register write, memory write and PC update
together, and only if everything it needs is servable:

1. It must decode to an implemented RV64I/Zicsr/MRET operation (or raise the
   documented illegal/ECALL/EBREAK synchronous trap).
2. A taken branch or jump target must be 4-byte aligned and inside the
   32-bit physical address space, checked on the branch/jump itself; a bad
   target writes no link register and moves no PC. JAL/JALR links keep the
   full 64-bit `pc+4` (including `0x1_0000_0000` at `0xFFFFFFFC`).
3. ALU/FENCE/CSR/load/store/untaken-branch next sequential PC (`PC+4`) must
   be servable in the 32-bit physical space; failure traps before any side
   effect, so an instruction never commits at a PC from which the core
   cannot continue.
4. Loads/stores must be naturally aligned and inside the 32-bit physical
   space. Out-of-range accesses trap in `DataRequest` without a request;
   misaligned in-range accesses take the adapter's local fault and emit no
   Avalon command.
5. On any trap the faulting instruction leaves no register/link/store/PC
   side effect; the trap edge atomically updates the CSRs and PC and issues
   no Avalon command. No transaction is lost or duplicated across stalls,
   delayed/same-edge responses, or trap consumption.

What the core cannot detect: the Avalon-MM interface has no bus-error or
response-status signal, so a bus master timeout, an unwritable slave, or
an address-decode mismatch on the interconnect is invisible to the core —
such failures are out of the core's observable contract and belong to the
system integration (documented further in the Avalon section below).

### FENCE

`FENCE` (funct3=0) completes like a plain instruction and issues no bustraffic. Justification from the actual memory contract: the core issues
at most one Avalon command at a time and always waits for its response
before starting anything else, so there is no reordering for FENCE to
enforce; a command's acceptance on the bus *is* its commit point, and
read data is only consumed after `readdatavalid`. The guarantee this core
therefore provides is: every command issued before the FENCE has been
accepted *and responded to* on the same Avalon interface before any later
command. Anything stronger (draining endpoint FIFOs, interrupt ordering,
cross-interface ordering) depends on the connected endpoint and is not
claimed. FENCE.I (Zifencei) is unsupported and traps as illegal instruction
(cause 2).

### Standalone memory adapter

`src/memory_unit.spade` remains usable on its own: its fetch/data requests
use `std::rv::Rv`, it captures one request while idle, gives data requests
priority, and backpressures the other request until the outstanding
transaction and its response are complete. Sustained data traffic may
starve fetches; producers must hold a valid payload until the handshake.
`MemoryOp::None` and misaligned addresses return a local fault without a
bus command. It assumes the addressed slave supports the required byte
enables; the adapter tests alone do not establish core execution or
hardware behavior.

### GHRD integration

The DE10-Nano GHRD baseline instantiates the shell through a small
Platform Designer wrapper (`platform/ghrd/ip/ingrid_spade_core/`). The
component metadata exposes `clk`, active-high `reset`, the `avm`
Avalon-MM master, the `status` basic conduit (halt, reason, PC, and
core-released indication), a `control` conduit carrying the sticky
core-release input, the `debug` conduit described above, a 2-bit
`irq_external` interrupt receiver vector, and the separate `irq_timer`
conduit. The wrapper reduces `irq_external` to the core's scalar input and
ties `irq_software` low. In the saved system the master connects to
`onchip_memory2_0.s2` (64-bit data port of the dual-port 128 KiB on-chip
RAM), `ingrid_mailbox.s0` at `0x20000`, and the Avalon-MM UART `s0` at
`0x20100`; the shell is clocked by the 40 MHz `core_pll.outclk0`, the
mailbox is on 50 MHz `clk_0` with its interrupt crossing through the QSys
IRQ clock crosser, the UART is on the 40 MHz core clock, and the HPS path
remains `mm_bridge_0.m0 -> onchip_memory2_0.s1` at 50 MHz. Platform Designer
generates handshake Avalon clock crossings for the core's command and
response paths. Firmware identifies external IRQ sources from the mailbox
and UART registers and services all pending sources; see
[docs/23-uart.md](../../features/fabric-uart.md) for the UART/IRQ contract.

The wrapper holds the core in synchronous reset while its 50 MHz
`core_release` input is low, synchronizing the sticky release level into
the 40 MHz domain through a two-flop synchronizer. On the first core clock
edge where `halt` is observed, the wrapper latches `halt_reason` and
`halt_pc` together with a `halt` flag so the multi-bit payload is stable
before crossing to the HPS domain. The small `ingrid_bringup` Platform
Designer component on the 50 MHz `clk_0` domain connects to
`mm_bridge_0.m0` at `0x00007000–0x0000701f` (HPS physical
`0xff207000–0xff20701f`) and exposes:

| Offset | HPS physical | Register | Access/reset | Behavior |
|---:|---:|---|---|---|
| `0x00` | `0xff207000` | `CONTROL` | W1S / `0` | bit 0 `CORE_RELEASE`: write 1 sets; write 0 ignored; sticky until FPGA/base reset |
| `0x04` | `0xff207004` | `STATUS` | RO / `0` | bit 0 `HALTED` (synchronized latch), bit 1 `CORE_RELEASED` (core reset deasserted) |
| `0x08` | `0xff207008` | `HALT_REASON` | RO / `0` | bits [2:0] captured `HaltReason` index (`Ebreak` = 3) |
| `0x0c` | `0xff20700c` | `HALT_PC_LO` | RO / `0` | low 32 bits of coherent captured halt PC |
| `0x10` | `0xff207010` | `HALT_PC_HI` | RO / `0` | high 32 bits of coherent captured halt PC |

Unmapped offsets read 0 and ignore writes. The status payload is held
stable by the core-domain wrapper; the bringup block synchronizes the
halt indication through two flops and waits one extra 50 MHz cycle before
capturing reason/PC, so the captured register triple is coherent. The
generated map confirms the 32-byte window does not overlap ILC
(`0x6000–0x60ff`) or any other HPS slave. With `CONTROL.CORE_RELEASE`
reset to 0 at configuration, the core stays off the Avalon bus while the
HPS bridge and RAM remain accessible; the HPS writes the program and
result-area sentinels, verifies them, and then releases the core. The
RAM's fabric-side contents are not initialized by the saved system.

The first controlled program run through these controls is documented
in [docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md). That board
run and its EBREAK-halt success contract are historical: under the M-mode
trap MVP the core's legacy halt status stays inactive, so the current
`sw/rv64-bringup/program.S` signals simulation completion with the mailbox
store at `0x7F0` and parks in a self-loop (the bring-up integration bench
observes that mailbox and asserts the legacy status registers stay 0). This
simulation/toolchain compatibility update has not been re-run on the board.

### Reset contract

- Reset is synchronous, active-high; the reset PC is 0. Execution starts
  on the first clock after reset deasserts: the core immediately fetches
  address 0.
- Reset suppresses bus commands and clears the adapter's controller and
  response buffers. The interface has no transaction IDs and no
  cancellation, so the memory system must discard or drain any
  outstanding read response across reset; a stale response arriving
  after reset would otherwise be attributed to the wrong transaction.
- Register file, PC, instruction and machine CSRs reset to the values in
  docs/18 §5 (M-mode, `mstatus=0x1800`, MIE=0); a committed RAM write from
  before the reset stays (RAM behavior). Legacy halt outputs stay inactive.
- In the GHRD bring-up path, FPGA configuration holds the core in reset
  through the wrapper's synchronized release input (`CONTROL` reset
  value 0); no Avalon request exists before the first release. The release
  bit is write-one-to-set and stays set until FPGA/base reset, so the HPS
  cannot assert a core-only reset during a running program. Do not rely on
  the generated handshake clock crosser to drop an outstanding transaction
  on a partial reset: cocotb simulation of the generated 139-bit crosser
  (`sim/test/test_ghrd_clock_crosser_reset.py`) shows that resetting only
  the destination side re-presents a pending token after release, and
  resetting only the source side after consumption creates a phantom zero
  token; asserting both sides together clears the buffered token. Repeat
  board runs therefore use a fresh FPGA configuration rather than an
  in-flight HPS reset.

### Avalon-MM host

The port prefix is `avm_`. The core host has a 32-bit byte address
(`ADDR_WIDTH`, independent of XLEN), 64-bit read and write data, and
eight byte enables. Use one command at a time and
`waitrequestAllowance=0`. A command transfers on the rising edge where
`read` or `write` is asserted and `waitrequest` is low. Hold the command
and payload together while stalled. Sample each read result when
`readdatavalid` is high; the profile uses single beats and has no
separate write response. Read latency may be zero (same edge as command
acceptance) or any number of cycles. Every request receives exactly one
response, including stores after Avalon accepts them.

One Avalon-MM master serves both instruction fetches and data accesses.
The core serializes them (one request in flight; data wins a simultaneous
request) and remembers whether an accepted read is a fetch or a load.

Byte lanes are little-endian: the low three address bits select lanes
within the 64-bit bus word, byte enables are shifted accordingly, and
sub-word loads are extended (sign or zero, per the ISA). Instruction
fetches select the 32-bit half of the 64-bit word with PC bit 2, so both
halves of a bus word are fetchable.

There is no bus-error input; see the completion contract for what the
core can and cannot detect. Addresses beyond the connected slave's decode
(e.g. beyond the 128 KiB GHRD RAM) are undefined at the interconnect —
the core only guarantees its own accesses stay in the 32-bit space.

## Project layout

```text
swim.toml          Swim project file + pinned Spade compiler revision
swim.lock          resolved Spade compiler revision
src/main.spade     sequential core controller and module connections
src/alu.spade      combinational RV64 ALU entity
src/csr.spade      machine CSR block + trap/MRET bookkeeping (M-mode MVP)
src/regfile.spade  generic synchronous-write, triple-read register file
                   (third port is the debug observation interface)
src/decode.spade   RV64 decoder (reference-backed Cocotb suite)
src/memory_unit.spade Avalon-MM adapter (fetch/data serialization)
build/spade.sv     generated SystemVerilog (ignored, disposable; see below)
```

The reusable CLI, typed project configuration, and Ninja graph remain in
`pybuild`, driven by the root `build.py` description. That graph runs Swim at
the repository root, then Bender emits the ordered source list for the
generated SystemVerilog, then the existing Cocotb runner builds and runs the
requested simulator. The Spade suite is opt-in and does not add the shell to
the default smoke suite.

## Editor setup

The Spade language server works when the repository root is opened as a
normal VS Code folder: `swim.toml` sits at the root, so the LSP finds the
Swim project without any workspace file or proxy workaround. (The earlier
root `swim.toml` symlink that routed the LSP at a nested project is gone;
the nested project no longer exists. The tracked
`ingrid_spade.code-workspace` still references that removed layout -- see
"Editor workspace" below.)
For the language server binary, install the pinned Swim release from
Codeberg once (`toolchain/install-swim.sh`); Swim places
`spade-language-server` in the (ignored) `build/` directory when it first
compiles the project, and the VS Code Spade extension just needs it on
`PATH` or configured to that path.

## Editor workspace

The repository root IS the Swim project (`swim.toml` at the root, Spade
sources under `src/`), so opening the repository folder gives the language
server the right root by itself. The tracked
[`ingrid_spade.code-workspace`](../../../ingrid_spade.code-workspace) predates that
layout: its first folder still points at the removed `src/spade` project, so
it only works as an extra editor window on the repository (the second
folder). Use it only if you want the two-folder view; it is not required.

## Commands

Install the pinned Swim release from Codeberg once (requires Cargo):

```bash
toolchain/install-swim.sh
```

Build the Spade module or run its Cocotb smoke under Verilator:

```bash
uv run ingrid build spade
uv run ingrid test spade --sim verilator
```

Questa uses the same test module when its license environment is configured:

```bash
uv run ingrid test spade --sim questa
```

The generated top for the platform shell is `ingrid_spade_core`. The same
generated file also contains the standalone ALU and RV64 register-file test
tops. Swim writes `build/spade.sv`; this path is ignored by Git and regenerated
by the build edge. `build/hdl/ingrid_spade_core.f` is the Bender source list
used by the Cocotb suite. Neither output should be edited by hand.

**`swim clean` caveat:** because the Swim project's `build/` output IS the
repository's shared `build/` directory, `swim clean` deletes everything in
it — the generated Ninja graph, installed tools, fetched sources, and all
other build outputs. There are no output-path collisions (Swim writes only
its own files at the top of `build/` — `spade.sv`, `spade.spmir`,
`items.ron`, `libraries.json`, `spadec`, `state.bincode`, `compiler_hash`,
`swim.log` — and its own `build/spade/` + `build/spade-language-server/`
directories), but treat `swim clean` as a deliberate reset, not routine
cleanup: the next ingrid command regenerates `build/build.ninja` from
`build.py` + `pybuild/` automatically.

## Verification scope

All core instruction results in this section are simulation results
(Verilator 5.054 and Questa-Altera Starter 2025.2 under the generated Ninja
graph). Bring-up integration/CDC coverage was added in
`sim/test/test_ingrid_bringup.py`, `sim/test/test_ingrid_bringup_core.py`,
and `sim/test/test_ghrd_clock_crosser_reset.py`; the first controlled
DE10-Nano hardware run is in
[docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md). The suites run
identically under both simulators:
`uv run ingrid test spade --sim verilator|questa`.

Directed coverage is split across the updated core suite
(`sim/test/test_ingrid_spade_core.py`, 21 benches using mailbox completion)
and the M-mode suites (`test_ingrid_spade_traps.py`, 19 benches;
`test_ingrid_spade_interrupts.py`, 12 benches):

- `test_ingrid_spade_core.py` preserves every RV64I instruction family,
  operand/writeback alignment across the extra `Compute` cycle, boundary
  arithmetic/shifts/branches/JAL/JALR/link values, load/store widths and
  byte lanes, x0 semantics, both fetch halves, FENCE, Avalon latency/stall
  convergence, reset with an outstanding response and reset trap-loop
  behavior;
- `test_ingrid_spade_traps.py` covers every black-box reachable synchronous
  trap cause (misaligned/out-of-range branch/jump targets, next-PC overflow,
  illegal encodings/CSRs, ECALL, EBREAK, misaligned/out-of-range load/store)
  with `mcause`/`mepc`/`mtval`, handler redirect, no forbidden bus command or
  side effect, `mtvec` direct/vectored synchronous base behavior, MRET
  restore/return and handler-returning programs; defensive unreachable fetch
  paths are documented as such;
- `test_ingrid_spade_interrupts.py` covers all three IRQ sources, global
  `mstatus.MIE`/per-source `mie` matrices, simultaneous priority (external >
  software > timer), FetchRequest-only sampling, held vs deasserted levels,
  arrival across fetch/data wait states and `waitrequest` stalls/delayed/
  same-edge responses, synchronous-trap priority, no lost/duplicated
  commands, and MRET/CSR enable transitions;
- `test_spade_csr.py` (10 benches) is the standalone `ingrid_spade_csr_dut`
  component suite for resets, all eight CSRs/WARL masks, all six Zicsr ops and
  x0/zero-source rules, illegal accesses, live RO/WI `mip`, pending priority,
  direct/vectored/wrap trap targets, trap entry/MRET and request priority.

Differential reference coverage (`sim/test/test_spade_core_reference.py`):
eight seeded random RV64I programs run on the core and on the independent
QEMU user-mode reference (pinned builds 11.1.3/11.2.0). Per program the bench
compares every architectural register, the dump region, and the mailbox
completion stop at `0x27F0`; QEMU still exits via its process ECALL after the
store while the core stops at the mailbox. The tests skip with a logged reason
when the pinned emulator is unavailable. QEMU system-mode is not used as a
privileged reference; M-mode expectations are independent directed
expected-state tests.

Unit-level suites back the components: the decoder is checked against the
vendored, pinned riscv-opcodes excerpt (see `sim/ref/README.md`), and the
ALU, register file, CSR block, and Avalon adapter have their own benches
(`test_spade_alu`, `test_spade_regfile`, `test_spade_csr`,
`test_spade_memory`). All active `spade_tests` pass under Verilator 5.054 and
Questa-Altera Starter 2025.2; `uv run pytest` passes (3 host skips).

Remaining limits: this is not ISA certification (no compliance suite was
run), no S/U mode/delegation/VM/PMP/caches/Linux, no bus-error detection,
only the documented eight-CSR subset and no full interrupt controller or
NMI. Hardware validation is limited to the historical short program run in
[docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md); the M-mode
MVP was verified in simulation only, and the board bring-up firmware/test
completion change was not re-run on hardware. The opt-in archived SV-twin
comparison remains historical and is not expected behaviorally green under
the trap MVP.
