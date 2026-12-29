# Ingrid SoC next-stage sprint plan

**Goal.** Use the verified HPS/GHRD shell as the platform baseline and develop
a new RV64 core primarily under `src/`, either in Spade or in SystemVerilog
with a Spade wrapper. There is no current core: `rtl/ingrid/` is reference
material and `rtl/` is a reusable component library. The new core uses
Avalon-MM for its memory/peripheral boundary.

This document records the plan before delegation. Track names identify areas of
ownership. Assignees, exact signal names, and device-specific choices are open
for review. The board demonstration depends on the available hardware routes
and a separate, explicit programming session.

## Starting point

- [PR #25](https://github.com/Mikadore/ingrid_soc/pull/25) is merged. The
  source-built Debian image boots on the board, and the reviewed GHRD has
  passed its Quartus build and HPS-to-fabric SYSID/LED smoke test.
- The existing [SystemVerilog RV64 work](07-rv64-architecture.md) is reference
  material and supplies smoke targets; it is not the core to extend. The
  inactive `src/main.spade` shell is an interface stub, not a core.
- The Rust HPS CLI has a GHRD-specific `/dev/mem` smoke path. UIO support exists
  in the kernel, but no UIO device is currently bound on the board.
- The GHRD remains the stable HPS baseline. New Ingrid address and IRQ
  assignments must come from the generated Platform Designer map; do not
  revisit the confirmed HPS/DDR setup or invent new physical mappings.
- The [Avalon-MM spike](https://github.com/Mikadore/ingrid_soc/pull/2) is merged.
  Its Questa tests against generated Altera IP and its separate backpressure and
  variable latency tests against a handwritten model were independently re-run
  during integration (10/10 pass), and its generated vendor artifacts now
  regenerate from the checked-in Tcl into `build/avalon_mm/gen/`.

## System boundaries

```text
 ARM Linux / Rust HPS library + CLI
   |  UIO-backed access to declared FPGA regions
 DE10-Nano HPS + Platform Designer interconnect
   |  Avalon-MM slave regions, clocks/resets, confirmed IRQ wiring
 FPGA fabric
   +-- control/status endpoint and optional mailbox
   +-- Avalon-MM memory slave (Quartus IP or portable model)
   +-- new core under src/
          +-- one Avalon-MM master arbitrating instruction/data requests
```

Keep the core's Avalon-MM master independent of the selected memory
implementation. A single master can serve instruction fetch and data access
through arbitration: it presents one command at a time, preserves the other
request while stalled, and routes each read response to its source. It cannot
issue independent instruction and data commands simultaneously on that one
interface. Preserve the existing AXI smoke targets. The HPS-facing window
should expose declared control/status regions and a RAM window if the selected
platform provides one. UART0 is the Linux diagnostic console, not an assumed
core output path.

### Core Avalon-MM contract, draft v0

`src/main.spade` is an idle shell and only documents candidate ports. There is
no core-slot implementation to carry forward. These semantics are the initial
contract for the new core and its Avalon-MM master.

| Group | Proposed contract |
| --- | --- |
| Clock and reset | One fabric clock at the slot. Start with a synchronous active-high slot reset. The shell handles vendor reset polarity and any clock crossing. A core reset vector is an explicit build input whose address follows the confirmed map. |
| Widths | RV64 architectural `XLEN=64`, instruction `INSTR_WIDTH=32`, independently configurable physical byte `ADDR_WIDTH`; 32-bit addresses and 64-bit data are the current shell profile. Check addresses before transactions reach the bus. |
| Avalon-MM host | One core master drives address, `read`/`write`, write data, and byte enables. The memory/peripheral is a slave. Start with single-beat accesses and `waitrequestAllowance=0`; hold command and payload stable while `waitrequest` stalls it. |
| Fetch/data arbitration | Fetch and data requests are internal core sources feeding the one Avalon-MM master. If both are pending, select one according to an explicit priority/fairness rule and hold the other. Track the type/address of each accepted read so `readdatavalid` is delivered to the correct consumer. The initial profile will define whether another command may be accepted while a read response is outstanding. |
| Data semantics | Define byte order, byte-enable lane placement, access sizes, alignment, and address errors. The current shell has 64-bit data and eight byte enables; 32-bit instruction fetch uses `address[2]` to select a half of a 64-bit read. |
| Reset and response | Define reset behavior for pending commands/responses and the selected memory's read latency. Writes commit on Avalon-MM command acceptance unless the selected slave contract says otherwise. Do not promise same-cycle fetch and load completion through one master. |
| Core interrupts | Active-high level inputs for machine software, timer, and external interrupts are the starting proposal. Only the external mailbox interrupt needs a live source for the board demo. Unused sources are tied inactive. Pending conditions stay asserted until the owning peripheral is acknowledged, with masking and trap handling left to the user's core. |

The RAM choice is open. The portable inferred implementation under
`rtl/ingrid/` is reference material; Quartus On-Chip Memory IP is also a valid
candidate behind the same Avalon-MM boundary. If the HPS and core share a
memory, define its port/clock arrangement and the policy for same-word
collisions, byte writes, and loading while the core runs. Record the generated
memory configuration and verify its actual read latency and collision
behavior. Treat any extra clock domain or width converter as part of the
integration contract.

At the HPS-facing boundary, start with single-beat Avalon-MM. Record the
actual address units, data width, byte enables, wait-state and read-response
timing, and error behavior. Define two independent interrupt paths:

| Path | Proposed smoke transaction | Evidence needed |
| --- | --- | --- |
| HPS to fabric | A Linux MMIO write posts a fabric mailbox event, which can later assert the core's external interrupt until acknowledged. | Confirm decode and byte enables, level and acknowledgment semantics, and the new core's response. An HPS-generated interrupt line is an option if confirmed. |
| Fabric to HPS | A peripheral or core writes a status/reply event. The fabric asserts a confirmed FPGA-to-HPS interrupt. Linux wakes through UIO, acknowledges the source and rearms delivery. | Confirm the Platform Designer interrupt export, DT binding, kernel delivery, source clear, and a second successful interrupt. |

The first core test should use a deterministic memory-slave model and a
recognizable instruction/data transaction. A small traffic generator or
control/status peripheral may be added when needed for board-level observation;
it is a test component, not a pre-existing core.

## Workstreams and first reviewable deliverables

### A. Repository layout and build definition

**Status: established.** Python and Ninja own the build graph, Bender orders
the HDL source sets, and the repository root is the Swim project. Spade
modules live under `src/`; reusable RTL components live under `rtl/`. No
mechanical layout move is needed for the new core. See [project guidance](../../../AGENTS.md).

### B. HPS and Platform Designer baseline

**Status: established for the reference GHRD.** Its checked-in Platform
Designer source, Quartus build, generated handoff/map, and board HPS-to-fabric
smoke are recorded in [docs/14-ghrd-build.md](../../subsystems/platform-designer/ghrd-baseline.md). Keep that
reviewed HPS/DDR setup unchanged while adding new Ingrid fabric endpoints.
Assign their addresses and IRQs from generated Platform Designer output.

### C. New core and Avalon-MM integration

**First deliverable.** Review the new core's single-master Avalon-MM contract
and simulate fetch/data arbitration against a memory-slave model.

1. Define command timing, response latency, widths, access sizes, reset, and
   arbitration. A single master accepts one external command at a time; when
   fetch and data requests coincide, the other stays pending until selected.
2. Develop the new core primarily under `src/`, as Spade or SystemVerilog
   with a Spade wrapper. Keep `rtl/ingrid/` as reference and regression
   material. Use a testbench memory slave first; add a temporary
   control/status peripheral only if needed to exercise a new fabric window.
3. Keep the core-facing Avalon-MM interface independent of RAM implementation.
   Compare the reference inferred memory and Quartus On-Chip Memory IP as
   system-level targets. Use cocotb against a behavioral slave model, then
   verify the selected Quartus implementation in generated RTL and on the
   DE10-Nano.

**Handoff.** Provide a versioned Avalon-MM profile and simulated
instruction/data transactions through the one master. Acceptance requires
correct arbitration, response routing, stalls, and the selected memory
latency; simultaneous instruction/data requests must be serialized or the
interface must be expanded deliberately.

### D. HPS deployment and board access (Rust CLI; Zig firmware)

**Status and next step.** The kernel includes UIO and `uio_pdrv_genirq`, but
the currently booted board image has no bound UIO devices. The first-pass
Rust `hps/ingrid-hps` library and `ingrid-hps bram` playground now implement bounded
`/dev/uioN` mapping and MMIO access; the GHRD BRAM DT node and bootarg
(`uio_pdrv_genirq.of_id=uio_pdrv_genirq`) are tracked in
`image/kernel-de10-nano-uio-bram.patch` and `build.py`, but still need a
board rebuild/boot check. The temporary GHRD commands use `/dev/mem` for the
existing SYSID/LED path. Mainline 6.18 has no
`/sys/kernel/config/device-tree/overlays` endpoint, so the node enters through
the base DTB; a runtime overlay path would need additional kernel support.

1. Build the updated DTB/boot files and verify the UIO binding on the board
   (`/sys/class/uio/uio0` name `ghrd-bram`, physical
   `0xff220000–0xff23ffff`) before relying on it. File-backed host tests do
   not replace this hardware check.
2. Interrupt wait, source clear, and rearm remain later work when a confirmed
   fabric-to-HPS IRQ is assigned; the first pass has no interrupt support.
3. Keep bitstream loading and runtime recovery as later daemon work. Any
   programming or board boot stays an explicit operator action, never a build
   or test side effect. Once the core runs, define a shared-RAM ownership /
   collision policy for concurrent HPS and core access.

### E. Cocotb verification and shared constants

**First deliverable.** A test matrix and a thin Avalon harness integrated into
the existing test graph, with portable and generated-vendor-IP results reported
separately.

1. [PR #2](https://github.com/Mikadore/ingrid_soc/pull/2) is merged; reuse its
   tests and generation sources where applicable. Keep regenerated vendor HDL
   under `build/` for the maintained
   flow. Start with `cocotbext-avalon` for single-beat traffic. Add explicit
   monitors for any response or reset behavior its tested BFM does not cover.
2. Run core-boundary and shell tests on Verilator and, where available,
   Questa. Check wait states, delayed read-valid, byte enables, reset and
   timeout behavior, bad offsets, the selected RAM's port arbitration and
   lane ordering, and mailbox send, receive, clear, and repeat. Add a Questa
   target for generated IP when the Quartus memory option is selected.
   Record a license blocker if applicable. Give each simulator and target its
   own result and artifact path.
3. Agree one declaration for logical addresses, offsets, masks, and other
   constants needed across SV, Zig firmware, Rust HPS, Spade, and cocotb. Generate only the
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
| 1. Establish interfaces | The HPS/GHRD baseline is already verified. C defines the one-master Avalon-MM profile; E prepares a slave model; D confirms the UIO binding path. | Review arbitration and response semantics, verify the existing GHRD map, and identify any new address/IRQ assignments from generated Platform Designer output. |
| 2. Verify the new core boundary | C and E implement the new core/test target and memory model. D adds a UIO-backed host test once a DT node is bound. | Cocotb covers fetch/data arbitration and the selected memory timing. The build flow emits the declared core and register map. |
| 3. Integrate and demonstrate | The new core and memory target are wired to the verified HPS/GHRD platform. UIO and the Rust HPS library/CLI use generated map data. | Linux reads the design ID, exchanges control/status data, and tests only confirmed IRQ paths. Repeat after an explicit fabric load and record recovery. |

With the HPS shell milestone complete, secondary tasks can be delegated while
the core design and Avalon-MM contract stay under Mikadore's ownership.
Bounded tasks include UIO device-tree plumbing, Quartus memory-IP experiments,
and independent verification. Give each PR one reviewable scope, use `codex/`
branches for new work, and rebase onto the latest base per
[project guidance](../../../AGENTS.md).

The integration report should include the source commit, artifact identity,
board/kernel/DT identity, tested addresses and IRQ routes, SSH availability, and
the result of load, communication, and reload. A report should distinguish
the user's existing boot observation, simulation, Quartus synthesis, and new
board observations. A blocked board gate leaves a tested shell and an explicit
list of missing evidence.

## Decisions to take into delegation

| Decision | Proposed owner for review | Needed before |
| --- | --- | --- |
| Avalon-MM host widths, arbitration, reset, and response profile | Mikadore with E | Implementing the new core and memory adapter |
| RAM implementation and behavior (Quartus IP or inferred) | Mikadore with B and E | Integrating a board memory target |
| New fabric address/IRQ assignments | B with D, from generated Platform Designer output | Adding DT/UIO descriptions and HPS constants |
| UIO DT delivery path | D with B | Binding a userspace map on the board |
| Spade versus SystemVerilog core organization | Mikadore | Starting the new core implementation |

The HPS shell milestone is complete. Mikadore can now develop the new RV64I
core in `src/`, including RV64 word operations, against the Avalon-MM
interface, then add minimal machine mode with CSRs, exceptions, trap return,
and software, timer, and external interrupts. Cocotb program tests can
establish execution independently of Linux on the HPS. Caches, additional
privilege modes, and RISC-V Linux remain roadmap topics.
