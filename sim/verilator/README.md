# Verilator HPS-to-Fabric Simulation Harness

Portable open-source Verilator RTL top and standalone C++20 HPS-side harness for
running the real Rust `ingrid-hps` library and CLI against the Ingrid RV64
fabric (Spade core wrapper + `ingrid_cache_l1_v0`, bring-up/warm-restart
controller with 4-bit drain stages, `ingrid_cache_ctrl`, mailbox, UART, CLINT,
PLIC, HDMI CSR/Cell Framebuffer shell, 32 KiB shared BRAM, and shared 64 MiB
behavioral DDR3 SDRAM model) without proprietary Quartus simulation IP.

An opt-in **Spike (`riscv-isa-sim` / `libriscv`) tandem lockstep addon**
(`hps-sim-cosim`) replays every committed RTL instruction and trap on the
reference model and compares the architectural outcome; see
[Spike Tandem Lockstep Co-Simulation](#spike-tandem-lockstep-co-simulation-hps-sim-cosim)
below. The baseline harness never requires Spike.

## Files

- `ingrid_fabric_sim_top.sv`: Portable SystemVerilog top-level exposing the
  same HPS-facing Avalon-MM slave ports and direct 256-bit `avm_ddr_*` master
  as `soc_system.qsys`:
  - `bu_*` (`ingrid_bringup`, `clk_hps`, 64 B, `readLatency=1`, 4-bit Gray `drain_stage_gray`)
  - `mbox_*` (`ingrid_mailbox.s1`, `clk_hps`, 256 B, `readLatency=1`)
  - `cache_*` (`ingrid_cache_ctrl.s1`, `clk_hps`, 256 B, `readLatency=1`)
  - `bram_s1_*` (32 KiB dual-port BRAM HPS port, `clk_hps`, `readLatency=1`)
  - `avm_ddr_*` (256-bit direct DDR master exported to C++ `DdrMemoryModel`,
    hardware-bounded to `27'h180_0000..27'h19F_FFFF`, `burstcount = 1`)
  - `uart_rx` / `uart_tx`, `dbg_addr` / `dbg_value`, and interrupt/soft-reset
    observation outputs.
  - Core-side Avalon-MM interconnect routes `0x0000_0000..0x0000_7FFF` (32 KiB
    BRAM `s2`) and `0x0002_0000..0x0002_00FF` (`ingrid_mailbox.s0`) through a
    2-clock `clk_core` <-> `clk_hps` toggle-handshake bridge, and routes
    `0x0002_0100..0x0002_01FF` (`ingrid_uart_wrapper`),
    `0x0002_0200..0x0002_02FF` (`ingrid_clint_wrapper`),
    `0x0002_0300..0x0002_03FF` (`ingrid_cache_ctrl.s0`),
    `0x0002_0400..0x0002_04FF` (`ingrid_hdmi_wrapper.s_ctrl`),
    `0x0002_8000..0x0002_FFFF` (`ingrid_hdmi_wrapper.s_fb`, 32 KiB Cell RAM),
    and `0x0C00_0000..0x0C3F_FFFF` (`ingrid_plic_wrapper.s0`) directly in
    `clk_core` (latency-0 except the HDMI Cell RAM's latency-1 read path).
  - BRAM and DDR contents persist across both warm core restarts and hard
    `base_reset`. The core-side bridge, `ingrid_cache_l1_v0`, and 3-FF
    `mailbox_irq` synchronizer are reset only by hard `base_reset`, matching
    the real `soc_system.qsys` invariant.
  - The 32 KiB BRAM is a byte-addressed `logic [7:0] bram_mem [0:32767]` so the
    Spike addon can use it directly as `addr_to_mem` backing storage (identical
    s1/s2 Avalon byte-enable semantics).
  - The `rvfi_*` outputs export the RVFI-lite commit/trap tap from the Spade
    core (see the co-simulation section below); the `cosim_*` outputs expose
    simulation-only HDMI/PLIC bus, pre-edge read-data, state, and IRQ
    observations. Both groups are pure hierarchical fan-out; neither feeds a
    functional datapath or the QSys wrapper boundary.
- `sim_protocol.hpp`: C++20 (`constexpr`, `enum class`, `std::span`,
  `std::array`) little-endian binary IPC framing definitions shared with
  `hps/ingrid-hps/src/sim/protocol.rs`.
- `ingrid_fabric_sim.cpp`: Standalone C++20 Verilator server binary modeling
  the HPS-facing bus, dual clocks, `uio_pdrv_genirq` level-sensitive IRQ
  semantics, and UART serial bridge over an `AF_UNIX` `SOCK_STREAM` socket.
  Uses `{fmt}` (`fmt::print` / `fmt::format`) exclusively for diagnostics — no
  `<iostream>`, `std::cout`, or `std::cerr`.
- `spike_cosim.hpp` / `spike_cosim.cpp`: Opt-in Spike (`riscv-isa-sim` /
  `libriscv`) tandem lockstep checker. The header exposes no Spike types; the
  `.cpp` is the only translation unit that includes the pinned Spike headers
  (through `SYSTEM` include directories) and is compiled only with
  `-DINGRID_SIM_COSIM=ON`.
- `CMakeLists.txt`: CMake (Ninja generator) build definition enforcing C++20
  (`CMAKE_CXX_STANDARD 20`, `CMAKE_CXX_EXTENSIONS OFF`,
  `CMAKE_EXPORT_COMPILE_COMMANDS ON`). Uses Verilator's
  `verilator-config.cmake` (`find_package(verilator REQUIRED)` + `verilate(...)`)
  to build Verilated RTL into a separate `ingrid_fabric_rtl` static library
  whose include paths are exported as `SYSTEM`, isolating our `ingrid_fabric_sim`
  executable under strict `-Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror`.
  Optional `-DINGRID_SIM_TRACE=ON` enables VCD waveform dumping (`TRACE_VCD` /
  `VM_TRACE=1`). Optional `-DINGRID_SIM_COSIM=ON -DINGRID_SPIKE_PREFIX=<dir>`
  adds the Spike lockstep addon (default `OFF`, zero Spike dependency).
- `conanfile.txt` and `conan.lock`: Pinned Conan 2 dependency manifest and
  lockfile providing `{fmt}` (`fmt/12.2.1`) via `CMakeDeps`, `CMakeToolchain`,
  and `cmake_layout`.

## Architecture UML & Socket IPC Sequence

### C++20 `ingrid_fabric_sim` ↔ Rust `SimBackend` Class Diagram

```mermaid
classDiagram
    class SimBackend {
        <<Rust ingrid-hps>>
        -client SimClient
        -clock_cfg SimClockConfig
        +connect(socket_path) SimBackend
        +open_bram() Mmio
        +open_ddr() Ddr
        +open_mailbox() Mailbox
        +open_cache_ctrl() CacheCtrl
        +open_bringup() BringupControl
        +open_uio_irq(name) SimIrqWaiter
    }

    class SimClient {
        <<AF_UNIX SOCK_STREAM>>
        +ping() SimPingInfo
        +read(space, off, width) u32
        +write(space, off, width, val) void
        +step_ns(ns) u64
        +irq_set_enable(en) void
        +irq_wait(timeout_ns) u32
        +uart_take_tx() Vec~u8~
        +uart_push_rx(bytes) void
    }

    class SimProtocol {
        <<ISIM v1 LE wire framing>>
        +RequestHeader req_32B
        +ResponseHeader rsp_24B
        +Opcode op_1_to_20
        +Space BRAM_MBOX_BRINGUP_DDR_CACHE
        +Status OK_INVALID_OOB_TIMEOUT_NA
    }

    class FabricSimulator {
        <<C++20 ingrid_fabric_sim.cpp>>
        -opts SimOptions
        -ddr DdrMemoryModel
        -dut Vingrid_fabric_sim_top
        -irq_available bool
        -irq_enabled bool
        -irq_count u32
        -uart_tx_buf Vec~u8~
        -uart_rx_buf Deque~u8~
        +serve_socket(path) void
        +handle_request(req) Response
        +step_ns(ns) void
        +bus_read(space, off, width) u32
        +bus_write(space, off, width, val) void
    }

    class DdrMemoryModel {
        <<C++20 64 MiB SDRAM model>>
        -wait_cycles u32
        -read_latency u32
        -pending PendingRead
        -stats Stats
        +read_bytes(off, out) void
        +write_bytes(off, data) void
        +tick_avm_ddr(dut) void
    }

    class Vingrid_fabric_sim_top {
        <<Verilated RTL>>
        +core_wrapper ingrid_spade_core_wrapper
        +l1_cache ingrid_cache_l1_v0
        +bringup ingrid_bringup
        +mailbox ingrid_mailbox
        +cache_ctrl ingrid_cache_ctrl
        +periph uart_clint_plic
        +bram dual_port_32KiB
    }

    SimBackend --> SimClient
    SimClient ..> SimProtocol : encodes/decodes
    FabricSimulator ..> SimProtocol : encodes/decodes
    FabricSimulator --> DdrMemoryModel
    FabricSimulator --> Vingrid_fabric_sim_top
    DdrMemoryModel <--> Vingrid_fabric_sim_top : avm_ddr 256-bit WORDS
```

### Socket IPC, Dual-Clock Stepping, Level-IRQ & UART Flow

```mermaid
sequenceDiagram
    participant RS as Rust SimBackend / SimClient
    participant SIM as C++20 FabricSimulator
    participant DDR as DdrMemoryModel (64 MiB)
    participant RTL as Verilated ingrid_fabric_sim_top

    RS->>SIM: OP_LOAD_DDR (offset, bytes)
    SIM->>DDR: Write 64 MiB backing buffer directly
    SIM-->>RS: STATUS_OK

    RS->>SIM: OP_WRITE (Space::BRINGUP / MBOX, offset, val)
    SIM->>RTL: Drive Avalon-MM s1 signals, tick clk_hps (50 MHz) + clk_core
    SIM-->>RS: STATUS_OK

    RS->>SIM: OP_IRQ_SET_ENABLE (1) + OP_IRQ_WAIT (deadline_ns)
    loop Until mailbox_hps_irq == 1 or timeout
        SIM->>RTL: Advance dual-clock scheduler (clk_hps 20 ns, clk_core phase-offset)
        RTL->>DDR: 256-bit avm_ddr read/write beats (configurable wait & latency)
        RTL-->>SIM: Serial uart_tx bit sampling -> uart_tx_buf
    end
    Note over SIM: Active-high mailbox_hps_irq -> irq_count++, mask irq_enabled (IRQ_DISABLE_UNLAZY)
    SIM-->>RS: STATUS_OK (irq_count)

    RS->>SIM: OP_WRITE (MBOX HPS_NOTIFY W1C) + OP_READ (readback)
    SIM->>RTL: Clear hps_pending on clk_hps
    SIM-->>RS: STATUS_OK

    RS->>SIM: OP_UART_TAKE_TX / OP_UART_PUSH_RX
    SIM-->>RS: Drained TX bytes / enqueued RX bytes
```

## Build, Lint, and Test

All Conan 2 dependency resolution, CMake configuration, Verilator code
generation, and C++ linting are orchestrated through the repository's top-level
Python/Ninja build graph:

```bash
uv run ingrid build hps-sim   # Conan + CMake/Ninja + Verilator -> build/sim/verilator-hps/ingrid_fabric_sim
uv run ingrid lint cpp        # clang-tidy (.clang-tidy) + clang-format (.clang-format) + optional cppcheck
uv run ingrid test hps-sim    # End-to-end Rust ingrid-hps & CLI integration tests against the simulator
```

The optional Spike addon is built and tested separately (see below):

```bash
toolchain/install-spike.sh                 # once: pinned riscv-isa-sim -> toolchain/spike-<pin>
uv run ingrid build hps-sim-cosim          # -> build/sim/verilator-hps-cosim/ingrid_fabric_sim
uv run ingrid test hps-sim-cosim           # same Rust E2E suites with --cosim + stats assertions
```

C++ code in this directory must satisfy:

- **Standard**: ISO C++20 (`-std=c++20`, no GNU extensions).
- **Formatting / I/O**: `{fmt}` (`fmt::print` / `fmt::format`) rather than
  `<iostream>` / `std::cout` / `std::cerr`.
- **Warnings & static analysis**: Zero warnings under
  `-Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror`, zero diagnostics
  under `clang-tidy` (repo-root `.clang-tidy`, `WarningsAsErrors: '*'` using
  `build/sim/verilator-hps/compile_commands.json`), zero formatting diffs under
  `clang-format --dry-run --Werror` (repo-root `.clang-format`), and clean
  `cppcheck` when installed.

## Hardware Modeling

- **Dual-clock scheduler**: `clk_hps` runs at 50 MHz (20 ns period); `clk_core`
  runs at `--core-hz` (default `INGRID_CORE_CLOCK_HZ` from
  `build/generated/ingrid_platform.h`) with `--core-phase-ps` offset (default
  `3000` ps) so every cross-clock transaction exercises real two-clock CDC.
- **HPS Avalon-MM master**: Validates space bounds (`BRAM=0x8000`,
  `MBOX=0x100`, `BRINGUP=0x40`, `CACHE_CTRL=0x100`, `DDR=0x0400_0000`) and
  natural alignment (`1`/`2`/`4`-byte widths), drives byte enables and shifted
  write lanes on `clk_hps` low phase, ticks one rising edge, captures
  `readLatency=1` read data, and idles the bus.
- **Shared 64 MiB behavioral `DdrMemoryModel`**: Services both HPS-side
  `Space::Ddr` / `LoadDdr` / `ReadDdr` and core-side 256-bit `avm_ddr_*`
  transactions (`0x0180_0000..0x019F_FFFF`, `burstcount == 1`), flagging any
  out-of-window address, illegal burstcount, or Avalon command instability
  under waitrequest. Supports configurable waitrequest stalls
  (`--ddr-wait-cycles`) and latency-0 / latency-N read responses
  (`--ddr-read-latency` and runtime `OP_SET_DDR_CONFIG`).
- **Linux `uio_pdrv_genirq` IRQ model**: Tracks `irq_available`, `irq_enabled`,
  and monotonic `irq_count`. On each `clk_hps` posedge (and immediately upon
  `OP_IRQ_SET_ENABLE(1)` if `mailbox_hps_irq` is already high), an enabled
  active-high `mailbox_hps_irq` increments `irq_count` and immediately masks
  `irq_enabled` (`IRQ_DISABLE_UNLAZY`). `OP_SET_IRQ_AVAILABLE(0)` simulates
  `UIO_IRQ_NONE`, causing `OP_IRQ_SET_ENABLE` and `OP_IRQ_WAIT` to return
  `STATUS_IRQ_NOT_AVAILABLE`.
- **UART serial bridge**: Counts `INGRID_UART_BAUD_DIVISOR *
  INGRID_UART_OVERSAMPLE` `clk_core` cycles per 8N1 bit, decoding `uart_tx`
  into a host queue (`OP_UART_TAKE_TX`) and serializing host bytes
  (`OP_UART_PUSH_RX`) onto `uart_rx`.

## CLI Usage

```text
ingrid_fabric_sim --socket <PATH> [--bootloader <BIN_PATH>]
                  [--core-hz <HZ>] [--core-phase-ps <PS>]
                  [--ddr-wait-cycles <N>] [--ddr-read-latency <N>]
                  [--trace <VCD_PATH>]
                  [--cosim] [--cosim-trace <PATH>]
                  [--cosim-inject-mismatch <rd|next-pc|trap-cause>]
```

The simulator resets the fabric and preloads `--bootloader` before binding
`--socket`, then accepts sequential client connections until `OP_SHUTDOWN` or
`SIGINT`/`SIGTERM`, unlinking the socket on exit.

## Binary IPC Protocol

All fields are little-endian with `magic = 0x4953494D` (`"ISIM"`), `version = 1`.

- **Request** (32 B header + optional payload):
  `u32 magic`, `u16 version`, `u16 opcode`, `u32 space`, `u32 width_or_len`,
  `u64 arg0`, `u64 arg1`.
  Only `OP_LOAD_BRAM` (12), `OP_UART_PUSH_RX` (14), and `OP_LOAD_DDR` (17)
  carry `width_or_len` trailing request bytes.
- **Response** (24 B header + optional payload):
  `u32 magic`, `u16 status`, `u16 reserved`, `u32 data_len`, `u32 extra`,
  `u64 value`.
  `OP_UART_TAKE_TX` (13), `OP_READ_DDR` (18) and `OP_GET_COSIM_STATS` (21)
  carry `data_len` trailing response bytes.
- **Status codes**: `0=OK`, `1=INVALID_ARG`, `2=OUT_OF_BOUNDS`,
  `3=IRQ_TIMEOUT`, `4=IRQ_NOT_AVAILABLE`, `5=INTERNAL_ERROR`.
- **Spaces**: `0=BRAM`, `1=MBOX`, `2=BRINGUP`, `3=DDR`, `4=CACHE_CTRL`.
- **Opcodes**: `1=PING`, `2=READ`, `3=WRITE`, `4=STEP_NS`, `5=GET_TIME_NS`,
  `6=IRQ_OPEN`, `7=IRQ_SET_ENABLE`, `8=IRQ_WAIT`, `9=IRQ_INFO`,
  `10=SET_IRQ_AVAILABLE`, `11=RESET` (`space=1` reloads `--bootloader`),
  `12=LOAD_BRAM`, `13=UART_TAKE_TX`, `14=UART_PUSH_RX`, `15=DBG_READ_REG`,
  `16=SHUTDOWN`, `17=LOAD_DDR`, `18=READ_DDR`, `19=SET_DDR_CONFIG`,
  `20=GET_DDR_STATS`, `21=GET_COSIM_STATS` (additive: `value` = committed
  instructions, `extra` = mismatches, `reserved` bit 0 = addon active, payload
  `u64 traps`, `u64 interrupts`, `u64 MMIO reads`; always OK, zeros on
  baselines built without the addon).

## Spike Tandem Lockstep Co-Simulation (`hps-sim-cosim`)

An optional addon replays every committed RTL instruction/trap on
[Spike](https://github.com/riscv-software-src/riscv-isa-sim) (`libriscv`) and
fails the run on any architectural divergence. It is layered on top of the
baseline harness: the same sources are configured a second time into
`build/sim/verilator-hps-cosim/` with `-DINGRID_SIM_COSIM=ON`, so the baseline
binary, Ninja edges, and `compile_commands.json` are never disturbed and
machines without Spike simply see the addon targets blocked.

### Installing Spike

`toolchain/install-spike.sh` builds the pinned upstream commit
`7d673bdd2582a39e39d128167c80d0e068124f5d` (with its pinned
`berkeley-softfloat-3` submodule) into `toolchain/spike-<pin12>/`:

```bash
toolchain/install-spike.sh                 # default toolchain/spike-<pin12>
toolchain/install-spike.sh --prefix /opt/spike --jobs 8
```

It installs `bin/spike`, `include/riscv/*.h` (plus the configure-generated
`config.h`, which upstream's `make install` omits) and the static archives the
C++ target links (`libriscv.a`, `libdisasm.a`, `libsoftfloat.a`, `libfdt.a`).
`toolchain/Containerfile.oss` installs the identical pin to `/opt/spike`.
Discovery is the normal tool resolver (`ToolId.SPIKE`, repository glob
`toolchain/spike-*/bin/spike`, `--tool spike=<prefix>/bin/spike`,
`INGRID_TOOL_SPIKE`); the CMake prefix is derived from the resolved executable,
and `ingrid doctor --target hps` reports it as an optional tool. Absence never
fails baseline `hps-sim`, `test hps-sim`, or `lint cpp`.

### Running it

```bash
uv run ingrid build hps-sim-cosim
uv run ingrid test hps-sim-cosim
```

`test hps-sim-cosim` runs the *same* Rust suites (`verilator_e2e`,
`verilator_cli_e2e`) with `INGRID_SIM_COSIM=1` and
`INGRID_SIM_EXTRA_ARGS=--cosim`, so every firmware image (`bootloader.bin`,
`payload.bin`, `uart-payload.bin`, `ddr-proof.bin`, `kernel.bin`,
`kernel-opensbi.bin`, `build/opensbi/fw_jump.bin`, `ingrid.dtb`) is booted
under lockstep checking, including the triple-stage OpenSBI → S-mode Sv39 Zig
kernel → PLIC IPC/UART path. Each simulator run asserts, via
`OP_GET_COSIM_STATS`, that the addon stayed active, that
`committed_insns > 0`, and that `mismatches == 0`.

### RVFI-lite commit/trap tap

`src/main.spade` exports a simulation-only observation bundle from
`ingrid_spade_core` (`rvfi_valid`, `rvfi_trap`, `rvfi_intr`, `rvfi_pc`,
`rvfi_next_pc`, `rvfi_insn`, `rvfi_insn_len`, `rvfi_rd_*`, `rvfi_priv`,
`rvfi_cause/tval/epc`, `rvfi_trap_to_s`, `rvfi_mem_*`,
`rvfi_fetch_addr`/`rvfi_fetch_addr_plus_2`, live CLINT `rvfi_mtime`, and a live
`rvfi_csr_*` snapshot for `mstatus`, `mtvec`, `mepc`, `mcause`, `mtval`, `mie`,
`mip`, delegation/counter-enable CSRs, `envcfg`, `stvec`, `sscratch`, `sepc`,
`scause`, `stval`, `stimecmp`, `satp`, `pmpcfg0`, and `pmpaddr0..7`). Everything except
the two fetch-PA history registers is direct fan-out of existing architectural
state; `fetch_pa_r`/`fetch_pa_plus_2_r` are observation-only registers with no
functional consumers, recorded so a 32-bit instruction straddling a Sv39 page
boundary reports the actual low/high physical fetch addresses rather than a
shared data-PA register or `pa + 2`. `ingrid_spade_core_wrapper` intentionally
leaves the bundle unconnected (a Verilator-only `PINMISSING` lint pragma
documents it, and `ingrid_spade_core_hw.tcl` is unchanged), so Quartus trims
the observation bundle and the QSys/core wrapper interface is unchanged.
`ingrid_fabric_sim_top.sv` taps it hierarchically and exports plain `rvfi_*`
top-level ports. The harness samples the event identity *before* the retiring
`clk_core` edge and the CSR/privilege snapshot *after* it (post-commit
values).

### What is checked, synchronised, or injected

- **Instructions**: `pc`, `next_pc`, raw instruction word + length (re-read from
  the shared memory at the translated `rvfi_fetch_addr` /
  `rvfi_fetch_addr_plus_2` physical addresses), privilege before/after, `rd`
  write enable/index/value (including a whole-register-file diff so unexpected
  writes fail), and the CSR snapshot above.
- **Synchronous exceptions**: Spike raises them itself (no injection); cause,
  `tval`, `epc`, trap-delegation target (M vs S), and the vector target must
  match exactly.
- **Asynchronous interrupts**: the pending level is fed to Spike's `mip` at each
  instruction boundary, and the RTL's committed interrupt cause is injected on
  that boundary so Spike takes the identical trap at the identical PC
  (`mepc`/`mcause`/`mstatus`/`scause`/`sepc` are then compared). A WFI woken by
  a taken interrupt is replayed as "retire WFI, then take the interrupt at
  `pc+4`", matching the RTL's `Wait`-state sequencing.
- **Legacy MMIO reads** (`0x0002_0000..0x0002_03FF` mailbox/UART/CLINT/
  cache_ctrl): answered with the value the RTL actually loaded, so Spike still
  validates decode/alignment/privilege and writes the same `rd`.
- **HDMI CSR, PLL reconfig, Video Font RAM, and Cell Framebuffer shadow**
  (`0x0002_0400..0x0002_05FF` CSRs, `0x0002_0600..0x0002_06FF` behavioral
  `altera_pll_reconfig`, `0x0002_4000..0x0002_4FFF` 4 KiB Font RAM, and
  `0x0002_8000..0x0002_FFFF` 32 KiB Cell RAM): an independent C++ shadow models
  the exact 512-byte RTL CSR map (including dynamic `GEOMETRY`,
  `MODE_TIMING_H/V`, `MODE_CONFIG`, `MODE_PRESET` 0..4, and `CAPS=0x7D0001`),
  hard/soft-reset policy, byte-enable/palette merge rules, `pll_locked_sync`-gated
  VSYNC commit toggle/rearm handshake, frozen ADV7513 I2C mode CDC handshake,
  frame counter, HPD/VSYNC/commit IRQ state, behavioral PLL reconfig registers
  and relock countdown, and both 4 KiB Font RAM (initialized from the canonical
  `pybuild/hdmi_font.py` table) and 32 KiB Cell RAM port-A latency-1
  read-before-write paths. Pre-edge raw bus read data (including un-gated
  `ingrid_hdmi_ctrl`/`hdmi_pll_reconfig` readback) and
  `waitrequest`/`readdatavalid` are checked against the shadow; post-edge
  register/state/IRQ values are compared every core cycle. Accepted reads are
  correlated at retirement and supplied to Spike as exact-address/length
  override values from the shadow (not blanket-trusted RTL `mem_rdata`);
  accepted writes are correlated by address/byte-enable/data. Warm restart
  preserves display/mode CSRs, palette, PLL state, Font RAM, and Cell RAM while
  clearing IRQ registers, and the shadow follows the same soft-reset path.
- **PLIC shadow** (`0x0C00_0000..0x0C3F_FFFF`): an independent C++ shadow of
  all priorities, per-context enables/thresholds, claimed gates, and both
  context IRQ outputs. Accepted bus commands are observed at the PLIC slave
  boundary; pre-edge raw read data (including per-32-bit-lane byte-enable
  isolation) is checked against the shadow before edge update; writes and
  claim/complete side effects are applied exactly once at bus acceptance (not
  at RVFI retirement); post-edge state and interrupt outputs are compared
  against hierarchical RTL observations every cycle. At retirement, loads use
  an exact-address/length override assembled from the shadow accepted-read
  record and stores are matched against the accepted bus write record.
  Wrapper warm-restart barrier reads (`u_wrapper.bus_gated`) are excluded from
  guest transaction tracking. AMOs to HDMI/PLIC still trap as store/AMO access
  faults without issuing bus traffic.
- **Timing-dependent counters** (`mcycle`, `cycle`, `time`, `minstret`,
  `instret`): reads are pre-seeded with the RTL value; the counters themselves
  are not compared (the RTL counts cycles, Spike models CPI 1).
- **Atomics**: the RTL cache is write-through and updates write hits, so an AMO
  store has already reached the shared DDR/BRAM model when the commit is
  replayed. The checker restores the pre-AMO bytes reported by the tap, lets
  Spike perform the read-modify-write, and then verifies Spike's post-state
  equals the RTL's.
- **Memory**: `simif_t::addr_to_mem` points directly at the authoritative 32 KiB
  BRAM byte array and the 64 MiB `DdrMemoryModel` storage (no shadow copies), so
  HPS `LOAD_BRAM`/`LOAD_DDR`, core stores, and Spike all observe the same bytes.
- **Reset / warm restart**: a low→high transition of `core_released` resets
  Spike to PC=0 M-mode using the RTL's own reset CSR image (verified field by
  field), while BRAM/DDR contents persist exactly like the hardware. The
  HDMI/PLIC shadows are attached before the initial hard reset and advance on
  every `clk_core` edge (including bootloader preload while the core is held),
  so they track the RTL reset/soft-reset/IRQ/commit behavior from time zero
  without seeded post-reset state.

### Documented platform/WARL reconciliations

These are intentional differences between the RTL's implemented subset and
upstream Spike; everything else is compared strictly.

| Area | Ingrid RTL | Spike | Reconciliation |
| --- | --- | --- | --- |
| `satp` | Bare (`0`) + Sv39 (`8`), `ASIDLEN=0`, 44-bit PPN (`0xF0000FFFFFFFFFFF` mask); unsupported mode writes preserve the whole old value | configured with `max_vaddr_bits=39` and ASID implementation disabled; unsupported-mode writes preserve only the old mode field | valid Bare/Sv39 values are compared strictly; unsupported-mode writes restore the full old `satp` and flush the TLB (matches RTL whole-value preservation) |
| `misa` | fixed `0x8000_0000_0014_1105` (`B` bit clear); writes legally ignored | includes `B` for Zba/Zbb/Zbs (`0x...1107`); implements writable `misa` bits | every read is checked against the exact RTL constant and Spike's own fixed value; writeback is reconciled; legal `misa` writes are restored to Spike's initial value |
| `mvendorid`/`marchid`/`mimpid`/`mhartid`/`mconfigptr` | `0`/`0`/`0x10000`/`0`/`0` | `0`/`5`/`0`/`0`/`0` (fixed) | exact RTL constant checked, Spike's own fixed read checked, then writeback reconciled |
| unimplemented CSR numbers | only the 132 implemented CSRs exist (incl. Sstc `stimecmp` `0x14D`); everything else traps illegal | instantiates 64 PMP slots, debug triggers, and other extra CSRs that read 0/ignore writes | Spike's CSR map is pruned after every reset to exactly the RTL implemented set, so illegal-instruction traps match |
| `medeleg` bit 0 | writable (`val & 0xB3FF`) | hardwired 0 (IALIGN=16) | compared with mask `0xB3FE`; readback checks all implemented bits plus RTL allowed mask and reconciles only bit 0 |
| `mstatus` | SIE/SPIE/SPP/MIE/MPIE/MPP, MPRV/SUM/MXR/TVM/TW/TSR, fixed SXL/UXL (`mask 0x0000_000A_007E_19AA`) | full `mstatus` including FS/XS/SD | unsupported Spike bits are cleared after every step (including traps/MRET/SRET); implemented fields and `sstatus` (`mask 0x0000_0002_000C_0122`) are compared strictly and readbacks reconciled on unimplemented bits |
| `mie`/`mip`/`mideleg`/`mcounteren`/`scounteren`/`mcountinhibit` | WARL masks `mie=0xAAA`, `mideleg=0x222`, `mcounteren=scounteren=0x7`, `mcountinhibit=0x5` | wider masks | writes are normalized to the RTL mask on Spike; reads compare the implemented bits strictly before reconciling `rd` |
| `menvcfg`/`senvcfg` | `senvcfg` implements `CBIE[5:4]` (`2'b10 -> 00`), `CBCFE[6]`, `CBZE[7]` (`0xF0`); `menvcfg` additionally implements `PBMTE[62]` (Svpbmt) and `STCE[63]` (Sstc) (`0xC000_0000_0000_00F0`); FIOM/ADUE and other bits hardwired 0 | full Zicbom/Svpbmt/Sstc envcfg model (incl. FIOM) | writes are normalized to the exact RTL mask per CSR; `PBMTE`, `STCE`, `CBIE`, `CBCFE`, `CBZE`, and `stimecmp` (`0x14D`) are checked strictly, with `time` synced from `rvfi_mtime` on every commit so Sstc `STIP` matches RTL |
| Zihpm (`mhpmevent3..31`, `mhpmcounter3..31`, `hpmcounter3..31`) | hardwired zero (RAZ/WI in M; counters illegal in S/U unless enabled, which stays zero) | real HPM CSRs | every HPM CSR write is forced back to zero after the instruction; every read must return zero and is reconciled; privilege/legality still come from Spike |
| `pmpcfg0`/`pmpaddr0..7` | 8 regions, 4-byte granule, `pmpcfg0` only; `pmpaddr` stores 30-bit PA (`[31:2]`), upper bits RAZ/WI | up to 64 regions; 54-bit `pmpaddr`; NAPOT read sets upper bits | extras pruned from CSR map; `pmpcfg0` compared full; `pmpaddr` compared on 30 implemented bits and readback reconciles upper bits |
| out-of-window 32-bit access | read 0 / write dropped + `ERR_UNMAPPED` | would fault | modelled as read-zero/dropped-write (verified firmware probes `0x8400_0000`) |
| PA above 32 bits | core raises an access fault | — | `mmio_load`/`mmio_store` return false so Spike faults identically |
| `wfi` | retires/branches only when a pending interrupt wakes it | `wfi_as_nop` | WFI retire/trap sequencing replayed explicitly (above) |

### Diagnostics and the negative self-test

On divergence the checker prints (and appends to `--cosim-trace`) the cycle,
commit index, PC, raw instruction, kind, and each differing field
(`rd`/`next_pc`/trap cause/`epc`/`tval`/CSR), followed by a ring buffer of the
last 24 commits. The simulator then answers every functional IPC opcode with
`Status::InternalError` (status/shutdown queries stay available), reports
`mismatches` through `OP_GET_COSIM_STATS`, and exits non-zero. A clean shutdown
prints a `spike-cosim: committed=... traps=... interrupts=... mmio_reads=...
mismatches=...` summary.

`--cosim-inject-mismatch <rd|next-pc|trap-cause>` perturbs exactly one RVFI
observation handed to Spike (never the RTL), simulating a buggy commit tap. It
is used by `e2e_cosim_detects_injected_architectural_divergence`, which proves
the checker catches the injected divergence, returns `INTERNAL_ERROR`, reports
`mismatches > 0`, and exits non-zero with diagnostics.

## Verification Boundary

This simulator verifies the RV64 Spade core (including Bare/Sv39 translation,
traps, interrupts, PMP, and atomics), firmware (`bootloader.bin`,
`payload.bin`, `uart-payload.bin`, `ddr-proof.bin`, `kernel.bin`,
`kernel-opensbi.bin`, OpenSBI `fw_jump.bin` + `ingrid.dtb`),
`ingrid_bringup` warm-restart protocol, `ingrid_mailbox`, `ingrid_uart`,
`ingrid_clint`, `ingrid_plic` (context config, claim/complete, S-mode external
interrupts), `ingrid_hdmi` variable-mode CSR/PLL/Font RAM/Cell RAM semantics and warm-restart
preservation, Svpbmt v1.0 (`menvcfg.PBMTE`) + Sstc v1.0 (`stimecmp` / direct
`STIP`), shared BRAM, the DDR cache maintenance path, and the Rust
`ingrid-hps` protocol/CLI logic over the HAL. With `--cosim`, every retired
instruction and trap is additionally checked against the Spike reference
model, with independent HDMI/PLIC shadow models synchronized at bus acceptance
and checked against hierarchical RTL observations. Hard ARM HPS bridges, Linux
kernel UIO/GIC/DTB integration, Quartus synthesis/Fmax closure, and DE10-Nano
board pins remain hardware-only checks; this flow does not program hardware or
write to an SD card.
