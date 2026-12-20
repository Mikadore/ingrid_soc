# Ingrid SoC next-stage sprint plan

**Goal.** Give the future Spade RV64 core a defined slot in a SystemVerilog SoC
shell, and prove that the shell can talk to Linux on the DE10-Nano while a
replaceable test module occupies that slot. The project is for learning chip
design. Mikadore owns the processor design and implementation in Spade and can
work on it as the HPS platform, shell, and tools evolve around the interface.

This document records the plan before delegation. Track names identify areas of
ownership. Assignees, exact signal names, and device-specific choices are open
for review. The board demonstration depends on the available hardware routes
and a separate, explicit programming session.

## Starting point

- The [SD-image PR](https://github.com/Mikadore/ingrid_soc/pull/1) is merged and
  Mikadore reports the board is up on the new image. Record the running image,
  kernel, and boot evidence so the older status in the
  [HPS notes](05-hps-linux-notes.md) can be updated precisely.
- The existing [SystemVerilog RV64 work](07-rv64-architecture.md) is a reference
  and a set of smoke targets. Its single-cycle memory assumption conflicts with
  synchronous RAM, and machine-mode CSRs, traps, and interrupts remain open.
- The [Platform Designer Tcl](../platform/hps_minimal.tcl) is a skeleton and the
  [Zig program](../sw/deploy/src/main.zig) is a cross-build smoke target.
  `qsys-hps-revision-1` stays blocked until the board facts are confirmed.
- The [Avalon-MM spike](https://github.com/Mikadore/ingrid_soc/pull/2) is merged.
  Its Questa tests against generated Altera IP and its separate backpressure and
  variable latency tests against a handwritten model were independently re-run
  during integration (10/10 pass), and its generated vendor artifacts now
  regenerate from the checked-in Tcl into `build/avalon_mm/gen/`.

## System boundaries

```text
 ARM Linux / Zig
   |  MMIO over a confirmed HPS-to-fabric bridge
   |  FPGA-to-HPS interrupt return path
 DE10-Nano HPS + Platform Designer interconnect
   |  documented Avalon-MM profile, clock/reset, interrupt wiring
 SystemVerilog SoC shell
   +-- ID/status and two-way interrupt mailbox
   +-- inferred dual-port block RAM
   +-- core adapter and stable slot
          |  instruction/data request-response, core interrupt inputs
          +-- replaceable smoke module, then Mikadore's Spade RV64 core
```

Use Avalon-MM for the initial Platform Designer and SoC peripheral boundary.
Keep the core-side interface protocol-neutral so the core can be developed with
a small memory model and instantiated through an SV wrapper. Preserve the
existing AXI smoke targets. The HPS-facing window should expose a small set of
control and status registers plus a BRAM window if the platform permits it.
UART0 is an observable output path for the smoke demo. Its connection and
ownership are decisions for the platform track.

### Core slot contract, draft v0

These are proposed semantics for the interface review. A SystemVerilog wrapper
would own the stable module ports and map the compiler-generated Spade ports.
The placeholder and future core would each use that boundary.

| Group | Proposed contract |
| --- | --- |
| Clock and reset | One fabric clock at the slot. Start with a synchronous active-high slot reset. The shell handles vendor reset polarity and any clock crossing. A core reset vector is an explicit build input whose address follows the confirmed map. |
| Widths | RV64 architectural `XLEN=64`, instruction `INSTR_WIDTH=32`, independently configurable physical byte `ADDR_WIDTH` with 32 as the initial candidate. A physical port must receive a checked address. The contract must define how the core handles unrepresentable addresses before they reach the port. |
| Instruction port | Core sends `req_valid` and a byte address, shell supplies `req_ready`. Shell returns one 32-bit instruction or a fault on the response handshake. The first profile assumes 4-byte aligned instruction fetches. |
| Data port | Core sends `req_valid`, byte address, read/write, access size, 64-bit write data, and eight byte strobes. Shell returns data or a fault for reads and a completion or fault for writes. Agree byte order, lane placement, and support for 1, 2, 4, and 8 byte accesses before freezing the port. Start with naturally aligned accesses and no split transactions. |
| Timing | Each port allows one outstanding request. A request transfers when `valid` and `ready` are sampled together. Hold `valid` and payload stable until acceptance on both request and response channels. Response appears one or more cycles after acceptance and can be stalled. The shell owns arbitration and synchronous RAM turnaround. Reset clears outstanding protocol state on both sides. Memory writes already committed are retained. |
| Core interrupts | Active-high level inputs for machine software, timer, and external interrupts are the starting proposal. Only the external mailbox interrupt needs a live source for the board demo. Unused sources are tied inactive. Pending conditions stay asserted until the owning peripheral is acknowledged, with masking and trap handling left to the user's core. |

The draft assumes an inferred true dual-port RAM, with one port on the core
side and the other accessed by the HPS through the adapter. The core side
arbitrates between fetch and data. For initial program and test-data loading,
propose holding the slot in reset while the HPS writes RAM. Define permission
while the slot is running, and specify how simultaneous accesses to the same
word are prevented or handled before enabling shared writes. Record the
synthesized memory type and test byte lanes, latency, and the agreed collision
policy. Treat any additional clock domain and any width converter as a named
part of the integration contract.

At the HPS-facing boundary, start with single-beat Avalon-MM. Record the
actual address units, data width, byte enables, wait-state and read-response
timing, and error behavior. Define two independent interrupt paths:

| Path | Proposed smoke transaction | Evidence needed |
| --- | --- | --- |
| HPS to slot | A Linux MMIO write posts a fabric mailbox event, which asserts the slot's external interrupt until acknowledged. | Confirm decode and byte enables, level and acknowledgment semantics, and how the placeholder shows it received the event. An HPS-generated interrupt line is an option if confirmed. |
| Slot to HPS | The placeholder writes a status or reply event. The fabric asserts a confirmed FPGA-to-HPS interrupt. Linux wakes through UIO, acknowledges the source and rearms delivery. | Confirm the Platform Designer interrupt export, DT binding, kernel delivery, source clear, and a second successful interrupt. |

The preferred placeholder is a small deterministic traffic generator with
a recognizable signature. Have it exercise a fetch response or data load,
acknowledge the incoming event, and send a reply. This provides a concrete
test of the slot while leaving room to substitute a simpler counter or
hello-world module. Output should appear through the chosen UART0 route.

## Workstreams and first reviewable deliverables

### A. Repository layout and build definition

**First deliverable.** An early mechanical layout PR with a path inventory
and equivalent existing smoke flows. A follow-up PR may extract the concrete
project definition if that keeps the path move easy to review.

```text
ingrid_project.py   # proposed root entry point for the typed project declaration
src/
  ingrid_soc/       # CLI, reusable models, Ninja generation, tool discovery
  rtl/              # SystemVerilog shell, reference core, portable RTL
  spade/            # workspace for the user's core and experiments
  sim/              # project-specific cocotb tests and fixtures
  deploy/           # HPS Zig sources and build helper, with shallow nesting
  firmware/         # bare-metal sources and their build helpers
platform/           # Platform Designer inputs
quartus/            # board pins, timing and Quartus inputs
image/              # Linux image inputs
tests/              # Python build-system tests
build/              # generated files, including Spade and vendor outputs
```

1. Inventory path consumers in `Bender.yml`, Ninja inputs, the cocotb runner,
   scripts, test fixtures, and docs. Move the sources with their callers in
   the same PR. Update the path guidance in `AGENTS.md` in that PR.
2. Reuse the current typed models where possible. Move concrete Ingrid choices
   out of package defaults and global tables into a root declaration such as
   `ingrid_project.py`. It should be easy to find and edit like a Dockerfile,
   with dataclasses or typed Python classes for board, source sets, targets,
   tools, and generated maps. Keep the Zig target and local TOML overrides.
3. Keep the CLI and Ninja generator consuming the typed model. Bender remains
   the ordered HDL source-set authority, and Python's graph references those
   targets. Document one working example of declaring a source set and target.

**Handoff.** Publish old-to-new paths before touching shared files. The layout
PR lands early so implementation branches can rebase once. Acceptance checks
are `uv run pytest`, `uv run ingrid test`, `uv run ingrid build firmware`, the
Zig host/native smoke, and an inspection of the image and SoC graph targets.
Update repository guidance for the Spade direction in the appropriate boundary
PR so the existing SV reference and future Spade implementation are explicit.

### B. HPS and Platform Designer baseline

**First deliverable.** An evidence table for a pinned DE10-Nano Golden Hardware
Reference Design (GHRD), the installed Quartus release, and the running board.
Each row should record the source and observed value or an explicit unknown.

1. Record the GHRD revision and board variant. Inventory the HPS IP, DDR and
   pin settings, handoff expectations, clock/reset domains, bridge interfaces,
   exported interrupt lines, and decoded address ranges. Confirm that the HPS
   settings fit the boot stack used by the source-built image.
2. Evaluate the lightweight HPS-to-FPGA bridge for control and the first RAM
   window. Decide if another bridge is needed from width, reach, and ownership
   requirements. Verify both mailbox routes independently. Only enable the
   interfaces the baseline actually uses.
3. Confirm the HPS UART0 routing and current Linux console ownership in the
   GHRD and the running device tree. If agreed, Linux can forward mailbox data
   to its existing UART0 console as a first demo. Label it as forwarded output.
   A direct fabric access route requires evidence that it exists and that the
   UART can have a single owner or a defined ownership handoff.
4. Choose reviewable Platform Designer inputs. Use checked-in Tcl or a
   reviewed `.qsys` source with a reproducible GUI-to-source procedure. Generate
   HDL, reports, and handoff artifacts under `build/` through Ninja. Validate
   the generated map against the declared logical windows. Replace the skeleton
   and update the decision only when the necessary facts are confirmed.

**Handoff.** Provide the shell owner with the exported Avalon profile,
clock/reset requirements, and verified wiring. Provide the Zig owner with the
HPS-visible ranges, interrupt and DT details, and compatible bitstream and
handoff outputs. Acceptance requires a repeatable generator run and Quartus
synthesis report, with hardware results recorded separately.

### C. Core interface and SystemVerilog shell

**First deliverable.** A v0 contract review with Mikadore, plus a small
testbench showing how a substitute module occupies the slot independent of HPS.

1. Freeze a first set of signal names and timing rules from the draft above.
   Agree the reset and memory ownership protocol with the platform and
   verification owners. Define the logical ID, status, mailbox, and BRAM
   windows before picking physical HPS addresses.
2. Build the SV slot wrapper, small Avalon peripheral, RAM adapter, and
   placeholder. Use inferred RAM. Expose a deterministic event and reply so
   cocotb and Zig can check the same behavior. Keep the target usable with a
   testbench HPS substitute until Platform Designer wiring is ready.
3. Offer a small Spade integration example for the stable slot once Mikadore
   chooses the initial project/toolchain shape. Prove the emitted HDL ports
   through the existing Ninja, Bender, and simulator paths. Keep generated
   files under `build/`. The example can be the placeholder; the processor
   remains Mikadore's design. See [Spade's Verilog interoperability guide](https://docs.spade-lang.org/external_verilog.html).

**Handoff.** Provide a versioned port and register contract with a simulated
reference transaction. Acceptance requires that the placeholder can be swapped
for a second small implementation without changing bridge wiring, and that
reads and writes finish correctly with synchronous RAM and response stalls.

### D. Zig deployment and board access

**First deliverable.** A read-only capability report and a host-testable Zig
prototype with discovery, register access, and a dry-run deployment plan.

1. Inventory the board's kernel, device tree, FPGA manager, bridges, firmware
   loading and overlay support, serial console, and UIO devices. Prove which
   runtime loading interface is present. `CONFIG_CONFIGFS_FS` in the image
   fragment alone does not establish a device-tree overlay loader.
2. Build UIO discovery from stable device and map identity, bounded MMIO, and
   interrupt wait, source clear, and rearm. Supply test fixtures for device
   discovery and errors while the board address map is being confirmed.
3. Stage compatible pairs of bitstream and hardware description if the chosen
   loader needs both. Define an explicit apply flow with quiesce, bridge and
   driver handling, reopen, device ID check, and recovery to a known-good
   image. Start with full fabric reload without an HPS reboot if the confirmed
   platform supports it. Partial reconfiguration is a future decision. Keep
   UIO for data and interrupt access. Use the actual FPGA programming backend
   found on the running image. See the [Linux FPGA-region documentation](https://docs.kernel.org/driver-api/fpga/fpga-region.html).

**Handoff.** Supply the exact board runbook and log format to the integration
owner. Acceptance requires native and HPS cross-builds, dry-run output that
identifies staged artifacts, and a manual proof that communication resumes
after a second explicit load. Builds and automated tests never flash SD cards
or program the FPGA. Machine-local credentials stay outside source control.

### E. Cocotb verification and shared constants

**First deliverable.** A test matrix and a thin Avalon harness integrated into
the existing test graph, with portable and generated-vendor-IP results reported
separately.

1. [PR #2](https://github.com/Mikadore/ingrid_soc/pull/2) is merged; reuse its
   tests and generation sources where applicable. Keep regenerated vendor HDL
   under `build/` for the maintained
   flow. Start with `cocotbext-avalon` for single-beat traffic. Add explicit
   monitors for any response or reset behavior its tested BFM does not cover.
2. Run portable shell tests on Verilator and, where available, Questa. Check
   wait states, delayed read-valid, byte enables, reset and timeout behavior,
   bad offsets, dual-port RAM arbitration and lane ordering, and mailbox
   send, receive, clear, and repeat. Add a Questa target for generated IP.
   Record a license blocker if applicable. Give each simulator and target its
   own result and artifact path.
3. Agree one declaration for logical addresses, offsets, masks, and other
   constants needed across SV, Zig, Spade, and cocotb. Generate only the
   consumers a target uses. Check confirmed HPS physical mappings and IRQs
   against Platform Designer output so DT and host constants cannot silently
   drift. Keep Bender's ordering explicit for generated SV packages.
4. Write a separate CSR-generation feasibility card. Demonstrate a small
   generated Spade definition and matching software-visible constants only
   after Mikadore chooses a useful example. Treat RISC-V architectural CSRs
   separately from SoC MMIO fields. The feasibility work does not gate the
   shell, and the user's CSR implementation stays part of the processor work.

**Handoff.** Supply a common smoke transaction and expected observations for
the board runbook. Acceptance requires repeatable results from `ingrid test`
for the portable suite and a separately reported Questa result or blocker for
vendor IP. Include functional checks beyond lint and record which RTL was
actually exercised.

## Sequencing and integration review

| Gate | Can start in parallel | Evidence to advance |
| --- | --- | --- |
| 1. Establish inputs | A inventories paths. B gathers GHRD and board facts. C drafts the slot. D inventories runtime capabilities and builds host fixtures. E reuses the merged Avalon spike flows. | Review the v0 slot and test transaction with Mikadore, record the path migration, and list confirmed platform facts and remaining unknowns. |
| 2. Verify the shell | A lands the layout and the code branches rebase. C and E build against a simulated host. D builds against a mock device. B generates the vendor platform once its facts are settled. | Cocotb exercises the slot, mailbox, and RAM. The build flows still pass. The generated system's wiring, address map, and handoff agree with the shell contract. |
| 3. Integrate and demonstrate | B supplies a compatible image and hardware description. D and E use the same test transaction after an explicit board load. | Linux reads the design ID, exchanges mailbox data, tests the confirmed interrupt paths, and produces recognizable UART0 output. Repeat after reloading the fabric, record the recovery outcome, and report any hardware route still blocked. |

Plan for at least three agents when delegation begins. A three-agent split
could give one agent B, one C plus the interface tests in E, and one D plus the
host verification pieces of E. A can be landed as an early independent PR or
owned by an additional agent if available. Name an integration owner at
delegation time to coordinate contract changes and acceptance. Give each PR
one reviewable scope, use `codex/` branches for new work, and rebase onto the
latest base per [project guidance](../AGENTS.md).

The integration report should include the source commit, artifact identity,
board/kernel/DT identity, tested addresses and IRQ routes, serial output, and
the result of load, communication, and reload. A report should distinguish
the user's existing boot observation, simulation, Quartus synthesis, and new
board observations. A blocked board gate leaves a tested shell and an explicit
list of missing evidence.

## Decisions to take into delegation

| Decision | Proposed owner for review | Needed before |
| --- | --- | --- |
| Layout names and project-definition entry point | A with Mikadore | Source move and typed config extraction |
| Slot widths, transactions, reset and RAM ownership | C with Mikadore, B and E | Publishing v0 and implementing the adapter |
| GHRD revision, HPS parameters, pinout, bridge setup, map and IRQ routes | B with D | Resolving `qsys-hps-revision-1` and advertising board capabilities |
| UART0 ownership and first observable output path | B with D and Mikadore | UART smoke runbook |
| Runtime loading backend and recovery artifact | D with B | First live reconfiguration |
| Spade project shape and CSR-generation experiment | Mikadore with A and E | Spade example and any CSR generator implementation |

After the shell milestone, Mikadore can use the same slot to bring up the
Spade RV64I core, including RV64 word operations, then add minimal machine mode
with CSRs, exceptions, trap return, and software, timer, and external
interrupts. Cocotb program tests and architectural observations can establish
execution and interrupt behavior independently of Linux on the HPS. Caches,
additional privilege modes, and RISC-V Linux remain roadmap topics.
