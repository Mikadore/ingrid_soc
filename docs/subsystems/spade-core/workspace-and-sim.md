# Spade workspace and simulation path

The repository root is the Swim project. `ingrid_spade_core` is a sequential
**RV64IMACSU + `Zicsr` + `Zicntr` + `Zihpm` (0-mapped) + `Zifencei` + `Zba` +
`Zbb` + `Zbs` + `Zcb` + `Zicbom` + `Zicbop` + `Zicboz` + `Zicond` +
`Zihintntl` + `Zihintpause` + `Zimop` + `Zcmop` + `Sstc` + `Svpbmt`** M/S/U-mode
core with **integrated Bare/Sv39 MMU**
(`src/mmu.spade`, 16-entry TLB, `SFENCE.VMA`) connecting fetch,
decompressor (`src/decompress.spade`), decoder (`src/decode.spade`), register
file, registered ALU (`src/alu.spade`), bitmanip unit (`src/bitmanip.spade`),
RV64M multiplier/divider (`src/multiplier.spade`, `src/divider.spade`),
M/S/U/PMP/counter CSR block (`src/csr.spade`, `src/pmp.spade`), and the Avalon
memory adapter (`src/memory_unit.spade`), alongside core-domain peripherals
`src/uart.spade`, `src/clint.spade`, `src/plic.spade`, and the 16 KiB DDR3
unified L1 cache `src/cache_l1_v0.spade`. The shared Avalon-MM signal bundles and helpers for
Ingrid's current single-beat, byte-enabled, explicit-`readdatavalid`,
`waitrequestAllowance = 0` traffic subset live in `src/avalon_mm.spade`; the
memory adapter, core, UART, CLINT, L1 cache, and adapter test top all use it
without changing their exported flat HDL ports. It implements the unprivileged
RV64IMAC base + bitmanip/compressed/cache/hint/MOP + `Sstc`/`Svpbmt` extensions, genuine `WFI`
([HPS Boot Handoff](../../features/hps-boot-handoff.md)), Machine/Supervisor/User
privilege modes with 8-entry PMP (`pmpcfg0`/`pmpaddr0..7`), and 132 CSRs (45
M/S/PMP/`Zicntr`/`Sstc`/envcfg CSRs + 87 hardwired-zero `Zihpm` v0 CSRs, with
`csr[11:10] == 2'b11` read-only write-trap enforcement), the six Zicsr
operations, `MRET`/`SRET`, the documented synchronous trap causes, and the three
level-sensitive interrupt inputs (`irq_external`, `irq_software`, `irq_timer`).
It does not implement virtual memory / MMU, F/D extensions, or Linux
(DDR3 is backed by the 16 KiB direct-mapped write-through `ingrid_cache_l1_v0`
and `Zifencei` `FENCE.I` + `Zicbom` `cbo.{inval,clean,flush}` are implemented
via the platform wrapper + L1 cache; see
[DDR3 & L1 Cache](../../features/ddr3-and-l1-cache.md)). After reset the core
begins in M-mode fetching at byte address zero. For a visual guided walkthrough
of the core and its modules, see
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
- CSRs: `mstatus` (`MPP` M/U WARL, `MIE`/`MPIE`), `misa` (`0x301` =
  `0x8000_0000_0010_1100`, MRW with writes ignored), `mie` (bits 3/7/11),
  `mtvec` (direct/vectored with mode 2/3 coerced to direct), `mscratch`,
  `mepc`, `mcause`, `mtval`, read-only live `mip` (bits 3/7/11), MRO Machine
  Information CSRs (`0xF11` `mvendorid = 0`, `0xF12` `marchid = 0`, `0xF13`
  `mimpid = 0x0000_0000_0001_0000`, `0xF14` `mhartid = 0`, `0xF15`
  `mconfigptr = 0`), and `pmpcfg0`/`pmpaddr0..7` (8 entries). Any unsupported
  CSR address/op, U-mode access to an M-mode CSR, or write attempt to a
  read-only CSR (`csr[11:10] == 2'b11 && write_enabled`) traps as Illegal
  Instruction (cause 2). `mret` restores privilege from `MPP` and `MIE=MPIE`,
  sets `MPIE=1` and `MPP=U`, and resumes from `mepc` after validating its
  target. See [CSR & Traps](../../core-overview/csr-and-traps.md).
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

### FENCE and FENCE.I (`Zifencei`)

`FENCE` (`funct3 = 000`) holds `order_req` until the platform wrapper completes
the six low-bus write-commit barrier reads and drains all dirty Cyclone V DDR
banks (`order_ack`), guaranteeing prior posted writes across low-bus clock
crossers and multi-bank SDRAM are visible before subsequent operations.
`FENCE.I` (`Zifencei` v2.0, `funct3 = 001`, `imm12`/`rs1`/`rd` ignored, legal
in M/S/U) asserts both `order_req` and `fence_i_req`, running the same six
low-bus barriers and DDR dirty-bank drain followed by a 1-cycle unified L1
invalidation (`ingrid_cache_l1_v0` `inval_req`/`inval_ack`), and clears the
core-local `Zalrsc` reservation on commit so self-modifying code in both BRAM
and DDR3 executes coherently.

### Standalone memory adapter

`src/memory_unit.spade` remains usable on its own: its fetch/data requests
use `std::rv::Rv`, it captures one request while idle, gives data requests
priority, and backpressures the other request until the outstanding
transaction and its response are complete. Sustained data traffic may
starve fetches; producers must hold a valid payload until the handshake.
`MemoryOp::None` and misaligned addresses return a local fault without a
bus command. It uses `AvalonMasterMM<64, 32>` from `src/avalon_mm.spade` and
assumes the addressed slave supports the required byte enables; the adapter
tests alone do not establish core execution or hardware behavior. The shared
types are not a complete Avalon-MM model: address units, reset behavior,
latency, pending-transaction limits, byte-lane semantics, and register grids
remain separate endpoint/interconnect contracts.

### GHRD integration

The DE10-Nano GHRD baseline instantiates the shell and its embedded Spade
unified L1 cache (`src/cache_l1_v0.spade`, `ingrid_cache_l1_v0`) through a Platform
Designer wrapper (`platform/ghrd/ip/ingrid_spade_core/`). The component
metadata exposes `clk`, active-high `reset`, the `avm` 64-bit low-bus Avalon-MM
master, the `avm_ddr` 256-bit WORDS DDR3 Avalon-MM master, the `status` conduit
(halt, reason, PC, core-released, `drain_ack`, `reset_ack`, and registered
Gray-coded `drain_stage_gray[3:0]`), the `control` conduit (`core_release`,
`restart_req`, `reset_phase_go`), the `maint` conduit to `ingrid_cache_ctrl`
(`drain_req`/`inval_req`/`drain_done`/`inval_done`/`busy`/`err_protocol`/`err_unmapped`),
point-to-point `uart_soft_reset`, `clint_soft_reset`,
`cache_ctrl_soft_reset`, and `plic_soft_reset` conduits (all driven from
registered `periph_soft_rst` to satisfy QSys 1-to-1 conduit rules), the `debug`
conduit described above, `irq_m_external` / `irq_s_external` conduits from
`ingrid_plic`, and separate `irq_software` / `irq_timer` conduits from
`ingrid_clint`. In the saved system:

- `avm` connects to `onchip_memory2_0.s2` (64-bit data port of the dual-port
  **32 KiB** on-chip BRAM at `0x0000_0000..0x0000_7FFF`), `ingrid_mailbox.s0`
  at `0x20000`, `ingrid_uart.s0` at `0x20100`, `ingrid_clint.s0` at `0x20200`,
  `ingrid_cache_ctrl.s0` at `0x20300`, and `ingrid_plic.s0` at `0x0C00_0000`.
- `avm_ddr` connects directly 1:1 to `hps_0.f2h_sdram0_data` (256-bit WORDS,
  `f2h_sdram0_clock = core_pll.outclk0`, `avm_ddr_burstcount = 1`), mapping
  core `0x8000_0000..0x83FF_FFFF` to HPS physical `0x3000_0000..0x33FF_FFFF`
  (64 MiB) via `{6'b001100, cache_ddr_address[25:5]}`.
- Any other 32-bit address is intercepted locally inside the wrapper before
  reaching either bus (`ERR_UNMAPPED`, reads return `0`, writes ignored).

The shell, `ingrid_cache_l1_v0`, UART, CLINT, and `ingrid_cache_ctrl.s0` run on
`core_pll.outclk0` (80 MHz default from `PlatformMapConfig.core_clock_hz` in
`build.py`), while the mailbox, shared BRAM, and `ingrid_cache_ctrl.s1` run on
50 MHz `clk_0`; Platform Designer generates handshake Avalon clock crossings
for the core's command and response paths to BRAM and mailbox, and a single
`clk_0`→`core_pll` IRQ clock crosser for the mailbox's core-facing interrupt.
`ingrid_mailbox.irq_hps` connects directly to `hps_0.f2h_irq0[3]` (GIC SPI
`43`, active-high level `4`). Firmware identifies external IRQ sources from the
mailbox and UART registers and services all pending sources; see
[DDR3 Main Memory & Unified L1 Cache](../../features/ddr3-and-l1-cache.md),
[docs/23-uart.md](../../features/fabric-uart.md), and
[Platform Wrapper and Bus](../../core-overview/platform-wrapper-and-bus.md).

The wrapper holds the core in synchronous reset while its 50 MHz
`core_release` input is low (or during a warm restart's reset/hold phase),
synchronizing `core_release` and `restart_req` via 2-FF synchronizers and
`reset_phase_go` via a 3-FF synchronizer plus 2 hold cycles. On the first core
clock edge where `halt` is observed, the wrapper latches `halt_reason` and
`halt_pc` together with a `halt` flag so the multi-bit payload is stable
before crossing to the HPS domain. The `ingrid_bringup` Platform Designer
component on the 50 MHz `clk_0` domain connects to `mm_bridge_0.m0` at
`0x00007000–0x0000703f` (HPS physical `0xff207000–0xff20703f`, 64 bytes) and
exposes 9 registers (`CONTROL`, `STATUS`, `HALT_REASON`, `HALT_PC_LO`,
`HALT_PC_HI`, `RESTART_CTRL`, `RESTART_STATUS`, `RESTART_TIMEOUT`, and
`RESTART_EPOCH` — see the generated
[Platform Map](../../architecture/generated-platform-map.md) and
[Platform Wrapper and Bus](../../core-overview/platform-wrapper-and-bus.md)).
Unmapped offsets read 0 and ignore writes. The generated map confirms the
64-byte window does not overlap ILC (`0x6000–0x60ff`) or `ingrid_mailbox`
(`0x8000–0x80ff`). With `CONTROL.CORE_RELEASE` reset to 0 at configuration,
the core stays off the Avalon bus while the HPS bridge and RAM remain
accessible.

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
- **Partial clock-crosser reset hazard and warm-restart quiesce contract:**
  Cocotb simulation of the generated 139-bit handshake clock crosser
  (`sim/test/test_ghrd_clock_crosser_reset.py`) proved that resetting only one
  side corrupts toggle parity (re-presenting a pending token or injecting a
  phantom zero token). For repeatable **HPS-requested warm core restart**,
  `mm_interconnect_0`, `onchip_memory2_0`, `ingrid_cache_l1_v0`, and
  `f2h_sdram0` are therefore **never** soft-reset. Instead, `ingrid_bringup`
  drives a synchronized quiesce handshake: the wrapper stops forwarding new
  core commands while preserving Avalon command stability (`waitrequest`),
  waits for any in-flight core read response, executes **6 sequential
  side-effect-free low-bus barrier reads** (`BRAM 0x0`, `MBOX ID 0x20000`,
  `UART STATUS 0x20108`, `CLINT MSIP 0x20200`, `CACHE_CTRL ID 0x20300`,
  `PLIC PENDING 0x0C00_1000`) to guarantee all prior posted writes have committed across
  the clock crossings, drains any dirty DDR3 banks via `dirty_bank_mask[7:0]` +
  `cache.drain`, and runs `cache.inval` before synchronously resetting the core,
  `ingrid_uart`, `ingrid_clint`, `ingrid_plic`, `ingrid_mailbox`, and
  `ingrid_cache_ctrl` (`soft_reset`).
  Only after reset completes does `ingrid_bringup` either park the core in
  reset (`AUTO_RESUME=0`) or release it to restart from PC `0x0000`
  (`AUTO_RESUME=1`). See
  [Platform Wrapper and Bus](../../core-overview/platform-wrapper-and-bus.md)
  and [DDR3 Main Memory & Unified L1 Cache](../../features/ddr3-and-l1-cache.md)
  for the full FSM, watchdog, and timeout-recovery contract. (Live DE10-Nano
  hardware verification of repeatable warm core restart — distinct from JTAG
  FPGA reconfiguration — is recorded in
  [31-hps-uio-irq-and-warm-restart-bringup.md](../../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md);
  stalled-target watchdog fault recovery and the extended DDR3 drain/inval
  stages are verified in RTL simulation.)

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

There is no bus-error input on the core itself; see the completion contract for
what the core can and cannot detect. Inside `ingrid_spade_core_wrapper`,
32-bit addresses outside the 32 KiB BRAM (`0x0000_0000..0x0000_7FFF`), the
low-bus peripheral/HDMI windows (`0x0002_0000..0x0002_03FF` mailbox/UART/
CLINT/cache_ctrl, `0x0002_0400..0x0002_05FF` HDMI control/mode CSRs,
`0x0002_0600..0x0002_06FF` HDMI PLL reconfig, `0x0002_4000..0x0002_4FFF`
4 KiB HDMI Font RAM, `0x0002_8000..0x0002_FFFF` 32 KiB HDMI Cell RAM), the PLIC window
(`0x0C00_0000..0x0C3F_FFFF`), and the 64 MiB DDR3 window
(`0x8000_0000..0x83FF_FFFF`) are intercepted locally before reaching either
bus — setting the sticky `ERR_UNMAPPED` diagnostic flag in
`ingrid_cache_ctrl`, returning `0` on reads, and ignoring writes.

## Project layout

```text
swim.toml             Swim project file + pinned Spade compiler revision
swim.lock             resolved Spade compiler revision
src/main.spade        sequential core controller and module connections
src/alu.spade         combinational RV64 ALU entity
src/multiplier.spade  RV64M iterative multiplier
src/divider.spade     RV64M restoring divider
src/avalon_mm.spade   shared Avalon-MM bundles and helpers
src/csr.spade         machine CSR block + trap/MRET bookkeeping (M-mode MVP)
src/pmp.spade         8-entry RV64 PMP matcher
src/regfile.spade     generic synchronous-write, triple-read register file
                      (third port is the debug observation interface)
src/decode.spade      RV64 decoder (reference-backed Cocotb suite)
src/memory_unit.spade Avalon-MM adapter (fetch/data serialization)
src/cache_l1_v0.spade 16 KiB direct-mapped write-through unified L1 DDR3 cache
src/uart.spade        core-domain Avalon-MM UART
src/clint.spade       core-domain Avalon-MM CLINT (MSIP, MTIME, MTIMECMP)
src/common.spade      shared bit/endianness/addressing helpers
build/spade.sv        generated SystemVerilog (ignored, disposable; see below)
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
the nested project no longer exists.)
For the language server binary, install the pinned Swim release from
Codeberg once (`toolchain/install-swim.sh`); Swim places
`spade-language-server` in the (ignored) `build/` directory when it first
compiles the project, and the VS Code Spade extension just needs it on
`PATH` or configured to that path.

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
used by the Cocotb suite. Neither output should be edited by hand. The
`SPADE_BUILD` edge invokes Swim through `pybuild.spade_ops`
(`--skip-surfer-plugin`) and reuses a cached pinned `spadec` binary from
`$INGRID_SPADE_CACHE_DIR` or the XDG cache (`~/.cache/ingrid/spade-compiler`)
so fresh worktrees skip the ~100s Rust compiler rebuild; set
`INGRID_SPADE_NO_CACHE=1` to force a from-source build.

### Spike tandem lockstep co-simulation (`hps-sim-cosim`)

`ingrid_spade_core` also exposes an RVFI-lite commit/trap observation bundle
(`rvfi_*`) used by the opt-in Spike (`riscv-isa-sim` / `libriscv`) tandem
checker in `sim/verilator`. The bundle fans out existing architectural state:
`rvfi_valid`/`rvfi_trap`/`rvfi_intr` identify what retired in the current
`clk_core` cycle, `rvfi_pc`/`rvfi_next_pc`/`rvfi_insn`/`rvfi_insn_len`/
`rvfi_rd_*`/`rvfi_priv`/`rvfi_cause`/`rvfi_tval`/`rvfi_epc`/`rvfi_trap_to_s`
describe it, `rvfi_mem_*` reports its data access, and a live `rvfi_csr_*`
snapshot exposes the architectural CSRs (`mstatus`, `mtvec`, `mepc`, `mcause`,
`mtval`, `mie`, `mip`, delegation/counter enables, `envcfg`, `stvec`,
`sscratch`, `sepc`, `scause`, `stval`, `stimecmp`, `satp`, `pmpcfg0`,
`pmpaddr0..7`) alongside the live CLINT `rvfi_mtime` input.
Two observation-only fetch-PA history registers (`rvfi_fetch_addr`,
`rvfi_fetch_addr_plus_2`) have no functional consumers and are trimmed with
the unconnected bundle; they preserve the real low/high physical fetch
addresses across Sv39 page-straddling 32-bit instruction fetches and traps.
`ingrid_spade_core_wrapper` leaves the bundle unconnected
(`ingrid_spade_core_hw.tcl` is unchanged), so the QSys/core wrapper interface
and synthesis boundary are unchanged and Quartus trims it. The Verilator HPS
top taps it hierarchically and re-exports it as `rvfi_*` top-level ports, plus
simulation-only `cosim_*` HDMI/PLIC bus/state/IRQ observations for the
independent C++ peripheral shadow models.

Install the pinned reference model and run the addon:

```bash
toolchain/install-spike.sh          # toolchain/spike-<pin> (libriscv + headers + spike)
uv run ingrid build hps-sim-cosim   # build/sim/verilator-hps-cosim/ingrid_fabric_sim
uv run ingrid test hps-sim-cosim    # same Rust E2E suites with --cosim + stats assertions
```

The baseline `uv run ingrid build hps-sim`, `uv run ingrid test hps-sim`, and
`uv run ingrid lint cpp` never require Spike: the addon is a separate build
directory, and its clang-tidy edge joins `lint cpp` only when Spike is present.
Every commit is replayed on Spike and compared for PC, next PC, raw
instruction (read at the translated fetch PA), `rd` writeback, privilege, trap
cause/`tval`/`epc`/delegation and the CSR snapshot. Legacy MMIO reads, timing
CSR reads, and level-sensitive interrupt sources are synchronised/injected
rather than compared, while HDMI (control/mode CSRs, PLL reconfig, 4 KiB
Video Font RAM, and 32 KiB Cell RAM) and PLIC are modeled by independent C++
shadows: their pre-edge bus/read data is checked against the model, PLIC
transactions/claim/complete take effect once at bus acceptance, post-edge
state/IRQs are compared with hierarchical RTL observations, and Spike
retirement replay uses exact-address/length overrides from the shadow.
Warm-restart wrapper barrier reads are excluded. Documented platform/WARL
reconciliations (Bare/Sv39 `satp` unsupported-mode preservation, `misa`/fixed
ID CSRs, `medeleg` bit 0, pruned unimplemented CSR numbers, masked/unimplemented
`mstatus` fields, 30-bit `pmpaddr`, `menvcfg` CBIE/CBCFE/CBZE/PBMTE/STCE and
`senvcfg` CBIE/CBCFE/CBZE WARL, Sstc `stimecmp` / direct `STIP` sync,
hardwired-zero Zihpm counters, out-of-window read-zero behaviour) are listed in
[`sim/verilator/README.md`](../../../sim/verilator/README.md). A negative
self-test (`--cosim-inject-mismatch`) proves the checker rejects an injected
architectural divergence.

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
- `test_spade_csr.py` (12 benches) is the standalone `ingrid_spade_csr_dut`
  component suite for resets, all machine trap/ISA/info CSRs (`0x301` `misa`,
  `0xF11`–`0xF15` MRO), WARL masks, all six Zicsr ops, `x0`/zero-source rules,
  read-only CSR write traps (`csr[11:10] == 2'b11`), privilege checks, live
  RO/WI `mip`, pending priority, direct/vectored/wrap trap targets, trap
  entry/`MRET`, and request priority.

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
run), no S-mode/delegation/VM/caches/Linux, no bus-error detection on the
core itself (unmapped 32-bit addresses are isolated inside the platform
wrapper), only the documented 23-CSR M-mode subset, and no full interrupt
controller or NMI. Hardware validation is limited to the historical short
program run in
[docs/15-core-program-bringup.md](../../history/bringup-log/15-core-program-bringup.md); the M-mode
MVP was verified in simulation only, and the board bring-up firmware/test
completion change was not re-run on hardware. The opt-in archived SV-twin
comparison remains historical and is not expected behaviorally green under
the trap MVP.
