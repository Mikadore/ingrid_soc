# Spade workspace and simulation path

The repository root is the Swim project. `ingrid_spade_core` is a sequential
RV64I core connecting fetch, decoder, register file, ALU and the Avalon
memory adapter. It implements the unprivileged RV64I base integer
instruction set (no M, no CSRs, no FENCE.I, no C; compressed and
privileged extensions are explicit non-goals) with a halt-on-fault
execution environment instead of architectural traps. After reset the core
begins fetching at byte address zero. The three interrupt inputs are
currently ignored. A first short controlled program run on the DE10-Nano
through the GHRD bring-up controls is documented in
[docs/15-core-program-bringup.md](15-core-program-bringup.md); the unit,
ISA-contract, and differential claims below are checked by simulation only
and do not constitute general hardware validation.

## Execution-environment contract (halt on fault)

There is no privileged mode, no CSRs, and no trap handling in this core.
Instead of raising exceptions, the core *stops* on any condition it cannot
complete architecturally, and exposes the reason on its ports:

- `halt`: high while the core is stopped (latched until reset),
- `halt_reason`: a 3-bit `HaltReason` index (declaration order in
  `src/common.spade`; `sim/ref/reference.py` documents the mapping):
  `0` running, `1` illegal/unsupported instruction, `2` ECALL,
  `3` EBREAK, `4` bad branch/jump target, `5` un-servable next
  sequential PC, `6` misaligned or out-of-range data access, `7` fetch
  fault (defensive; unreachable with the checks below),
- `halt_pc`: the PC of the instruction that faulted or stopped the
  machine,
- `dbg_addr`/`dbg_value`: an asynchronous read port of the architectural
  register file (x0 reads as zero), so a testbench or debugger can
  observe register state in any state, including after a halt.

ECALL and EBREAK are *stops*, not traps: they terminate execution with
their own reasons and the faulting PC so an outer environment (testbench,
later monitor) can inspect the machine. MRET, CSR operations, WFI,
FENCE.I and every other unimplemented encoding stop with reason
`IllegalInstruction`.

### Completion contract

An instruction commits its register write and its PC update together, and
only if everything it needs is servable:

1. The instruction must decode to an implemented RV64I operation.
2. A taken branch or a jump target must be 4-byte aligned (RV64I has no C
   extension) and inside the 32-bit physical address space. The check
   happens on the jump/branch itself: **the link register is not written
   and the PC does not move when the target is bad**. (The earlier MVP
   wrote the link first and faulted on the following fetch.)
3. The next sequential fetch address (PC+4) must also be servable, so an
   instruction never commits at a PC from which the core could not
   continue. PC+4 is computed as a full 64-bit value — a JAL at
   `0xFFFFFFFC` writes the link `0x1_0000_0000` — and the *fetch* side is
   separately constrained to the 32-bit bus; architectural values are
   never silently truncated.
4. Loads and stores must be naturally aligned for their access size and
   inside the physical address space. Misaligned or out-of-range accesses
   never issue a bus command.

On any violation the core enters `Halt` with the reason latched and the
PC held at the faulting instruction; no register write, no memory write
and no PC change has occurred for that instruction. Fault ordering at
execute time is: decode/system faults, then target faults, then
next-sequential-PC faults, then (for loads/stores) data-access faults
detected after the execute-time checks.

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
claimed. FENCE.I (Zifencei) is unsupported and halts as illegal.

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
core-release input, and the `debug` conduit described above; the wrapper
ties the IRQ inputs low. In the saved system the master connects to
`onchip_memory2_0.s2` (64-bit data port of the dual-port 128 KiB
on-chip RAM), the shell is clocked by the 40 MHz `core_pll.outclk0`,
and the HPS path remains `mm_bridge_0.m0 -> onchip_memory2_0.s1` at
50 MHz. Platform Designer generates handshake Avalon clock crossings for
the core's command and response paths.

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
in [docs/15-core-program-bringup.md](15-core-program-bringup.md).

### Reset contract

- Reset is synchronous, active-high; the reset PC is 0. Execution starts
  on the first clock after reset deasserts: the core immediately fetches
  address 0.
- Reset suppresses bus commands and clears the adapter's controller and
  response buffers. The interface has no transaction IDs and no
  cancellation, so the memory system must discard or drain any
  outstanding read response across reset; a stale response arriving
  after reset would otherwise be attributed to the wrong transaction.
- Register file, PC, instruction and halt reason all reset; a committed
  RAM write from before the reset stays (RAM behavior).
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
[`ingrid_spade.code-workspace`](../ingrid_spade.code-workspace) predates that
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
[docs/15-core-program-bringup.md](15-core-program-bringup.md). The suites run
identically under both simulators:
`uv run ingrid test spade --sim verilator|questa`.

Directed coverage (`sim/test/test_ingrid_spade_core.py`, 31 benches):

- every RV64I instruction family as small programs, with results observed
  through the core's debug register port and the memory image: arithmetic,
  logic, comparison and shift operations on comparison-boundary values
  (0, ±1, min/max signed, all-ones), immediate boundaries (0, +2047,
  −2048, shift amounts 0/31/63 and the RV64 word variants), RV64 word
  operations with their sign extension, LUI/AUIPC (including PC-relative
  values after a jump), all six branches taken and not taken on signed and
  unsigned boundary values (and a bounded countdown loop with the maximum
  forward branch offset), JAL/JALR link values, the JALR bit-zero rule,
  loads and stores of every width at every byte lane with sign/zero
  extension, x0 semantics through every writing instruction, and both
  halves of a 64-bit fetch word;
- the fault contract: JAL/JALR/branch targets out of range or misaligned
  (no link write, no PC change, no bus write), next-sequential-PC
  overflow at the top of the 32-bit space (instruction does not commit),
  full-64-bit link preservation for a jump at that boundary, misaligned
  loads/stores of every width (no bus command issued), out-of-range data
  addresses, ECALL/EBREAK stopping with reason and PC, and 17
  unsupported/privileged/reserved encodings halting as illegal with no
  side effects;
- Avalon timing: the same program converges to the identical architectural
  state under read latencies 0/1/2/3/5 and several deterministic
  waitrequest-stall patterns (the model also asserts command stability
  during stalls and no new command while a read response is pending),
  plus reset with an outstanding read response and the reset-PC/quiet
  outputs contract.

Differential reference coverage (`sim/test/test_spade_core_reference.py`):
eight seeded random RV64I programs (~100–150 instructions each; ALU ops,
loads/stores through pointer registers, forward branches, bounded loops,
single-level JAL/JALR calls, FENCE) run on the core and on the independent
QEMU user-mode reference, pinned in `sim/ref/qemu_reference.py` (verified
builds 11.1.3/11.2.0; re-pinning documented there). Per program the bench
compares every architectural register after the program body, the full
register dump the program stores to memory (cross-checking store lanes and
the debug read path), and the halt reason/PC at the ECALL. The tests skip
themselves with a logged reason when the pinned emulator is unavailable.

Unit-level suites back the components: the decoder is checked against the
vendored, pinned riscv-opcodes excerpt (see `sim/ref/README.md`), and the
ALU, register file, and Avalon adapter have their own benches
(`test_spade_alu`, `test_spade_regfile`, `test_spade_memory`).

Remaining limits: this is not ISA certification (no compliance suite was
run; the official riscv-tests binaries require CSR instructions this core
does not implement), no interrupt behavior, no caches, no bus-error
detection. Hardware validation is limited to the first controlled short
program run documented in
[docs/15-core-program-bringup.md](15-core-program-bringup.md); it does not
establish general RV64I correctness on hardware.
