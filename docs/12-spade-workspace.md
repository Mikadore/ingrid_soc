# Spade workspace and simulation path

The repository root is the Swim project. `ingrid_spade_core` is a sequential
RV64 core MVP connecting fetch, decoder, register file, ALU and the Avalon
memory adapter. It begins fetching at byte address zero after reset. It is not
a complete or hardware-validated core; the three interrupt inputs are currently
ignored.

The controller executes one instruction at a time. ALU operations, aligned
loads and stores, branches, jumps, and FENCE are connected. Unsupported or
system instructions (including EBREAK), misaligned accesses, and addresses
outside the 32-bit physical bus halt the core until reset. There are no
architectural traps, CSRs, interrupts, bus error reporting, or halt output.
FENCE is a no-op because the core issues only one request at a time. A
misaligned or out-of-range jump target is detected on the subsequent fetch;
the link register may already have been written. This is not precise RISC-V
exception behavior.

A programmed GHRD design incorporating this version will start fetching and
may write RAM after reset. Do not treat it as an inactive shell. No board
programming or hardware validation is implied by the unit tests.

## Avalon-MM host

The port prefix is `avm_`. The core host has a 32-bit byte
address, 64-bit read and write data, and eight byte enables. Use one command
at a time and `waitrequestAllowance=0`. A command transfers on the rising
edge where `read` or `write` is asserted and `waitrequest` is low. Hold the
command and payload together while stalled. Sample each read result when
`readdatavalid` is high. The profile uses single beats and has no separate
write response.

One Avalon-MM master can serve both instruction fetches and data accesses.
The core must arbitrate them before driving `avm_`: it issues one command,
keeps the other request pending or stalled, and remembers whether an accepted
read response belongs to a fetch or a load. This serializes simultaneous
fetch/data requests; it does not provide two independent same-cycle memory
transactions. The sequential core uses the memory adapter described below.

## Standalone Spade memory adapter MVP

`src/memory_unit.spade` implements a separate 64-bit-data, 32-bit-byte-address
adapter. Its fetch and data requests use `std::rv::Rv`. It captures one
request while idle, gives data requests priority, and backpressures the other
request until the outstanding transaction and its response are complete.
Sustained data traffic may starve fetches. The producer must hold a valid
payload stable until its ready/valid handshake.

The adapter issues single-beat Avalon commands and holds their fields during
`waitrequest`. It accepts a read response either with command acceptance or
later, using `readdatavalid`; the response is buffered until its consumer is
ready. Every request receives one response, including a store after Avalon
accepts it. There is no separate Avalon write response or bus-error input.
Aligned LB/LBU/LH/LHU/LW/LWU/LD and SB/SH/SW/SD use little-endian lanes;
signed loads are extended to 64 bits. Fetches select a 32-bit half-word.
Misaligned accesses and `MemoryOp::None` return a local fault without issuing a
command; mapping these faults to architectural traps is future core work.

Reset clears the controller and response buffers and suppresses new commands.
The system must reset or drain the slave/interconnect so an old outstanding
read response cannot arrive after reset; the interface has no transaction ID
or cancellation mechanism. The adapter assumes the addressed slave supports
the required byte enables and has not been validated against the GHRD RAM or
peripherals. The adapter tests alone do not establish core execution or hardware behavior.

The 64-bit host drives an 8-byte-aligned bus address. Byte enables select
the desired lanes on stores and subword reads. For a 32-bit instruction
fetch, use the PC's bit 2 to select the low or high half of the 64-bit
read result. When implementing the core, retain whether each outstanding
read is a fetch or a load so the result reaches the right consumer.

The host can connect through Platform Designer to an Avalon-MM memory slave.
Candidates include the reference shared RAM wrapper in
[docs/11-dpram.md](11-dpram.md) and Quartus On-Chip Memory IP. The selected
implementation must match the host's clock, width, byte-enable, latency, and
collision contract; no RAM implementation is mandated by this interface.
The core now drives `avm_read` and `avm_write` while executing.

The DE10-Nano GHRD baseline now instantiates the shell through a small
Platform Designer wrapper (`platform/ghrd/ip/ingrid_spade_core/`). The
component metadata exposes `clk`, active-high `reset`, and the `avm`
Avalon-MM master; the wrapper ties `irq_software`, `irq_timer`, and
`irq_external` low. In the saved system the master connects to
`onchip_memory2_0.s2`, the shell is clocked/reset by `clk_0`, and the HPS
path remains `mm_bridge_0.m0 -> onchip_memory2_0.s1`. The earlier integration
was checked with an idle shell; the active core has not been validated against
this RAM contract or on the board.

## Project layout

```text
swim.toml          Swim project file + pinned Spade compiler revision
swim.lock          resolved Spade compiler revision
src/main.spade     sequential core controller and module connections
src/alu.spade      combinational RV64 ALU entity
src/regfile.spade  generic synchronous-write, dual-read register file
                   (src/ is Swim's Spade-module area; each module directory
                   has a main.spade, while the root module can contain files)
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

The Spade Cocotb suite exercises the core using small programs against a
stalling Avalon memory model, alongside individual ALU, register-file, decode,
and memory-adapter tests. Program tests check arithmetic, load/store, branches,
jumps, word operations, and a misaligned store. These are limited functional
simulations, not ISA certification or DE10-Nano hardware verification.
