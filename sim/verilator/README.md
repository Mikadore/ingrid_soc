# Verilator HPS-to-Fabric Simulation Harness

Portable open-source Verilator RTL top and standalone C++20 HPS-side harness for
running the real Rust `ingrid-hps` library and CLI against the Ingrid RV64
fabric (Spade core wrapper + `ingrid_cache_l1_v0`, bring-up/warm-restart
controller with 4-bit drain stages, `ingrid_cache_ctrl`, mailbox, UART, CLINT,
32 KiB shared BRAM, and shared 64 MiB behavioral DDR3 SDRAM model) without
proprietary Quartus simulation IP.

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
    `0x0002_0200..0x0002_02FF` (`ingrid_clint_wrapper`), and
    `0x0002_0300..0x0002_03FF` (`ingrid_cache_ctrl.s0`) directly in `clk_core`
    with latency-0 `readdatavalid`/`waitrequest`.
  - BRAM and DDR contents persist across both warm core restarts and hard
    `base_reset`. The core-side bridge, `ingrid_cache_l1_v0`, and 3-FF
    `mailbox_irq` synchronizer are reset only by hard `base_reset`, matching
    the real `soc_system.qsys` invariant.
- `sim_protocol.hpp`: C++20 (`constexpr`, `enum class`, `std::span`,
  `std::array`) little-endian binary IPC framing definitions shared with
  `hps/ingrid-hps/src/sim/protocol.rs`.
- `ingrid_fabric_sim.cpp`: Standalone C++20 Verilator server binary modeling
  the HPS-facing bus, dual clocks, `uio_pdrv_genirq` level-sensitive IRQ
  semantics, and UART serial bridge over an `AF_UNIX` `SOCK_STREAM` socket.
  Uses `{fmt}` (`fmt::print` / `fmt::format`) exclusively for diagnostics — no
  `<iostream>`, `std::cout`, or `std::cerr`.
- `CMakeLists.txt`: CMake (Ninja generator) build definition enforcing C++20
  (`CMAKE_CXX_STANDARD 20`, `CMAKE_CXX_EXTENSIONS OFF`,
  `CMAKE_EXPORT_COMPILE_COMMANDS ON`). Uses Verilator's
  `verilator-config.cmake` (`find_package(verilator REQUIRED)` + `verilate(...)`)
  to build Verilated RTL into a separate `ingrid_fabric_rtl` static library
  whose include paths are exported as `SYSTEM`, isolating our `ingrid_fabric_sim`
  executable under strict `-Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror`.
  Optional `-DINGRID_SIM_TRACE=ON` enables VCD waveform dumping (`TRACE_VCD` /
  `VM_TRACE=1`).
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
  Only `OP_UART_TAKE_TX` (13) and `OP_READ_DDR` (18) carry `data_len` trailing
  response bytes.
- **Status codes**: `0=OK`, `1=INVALID_ARG`, `2=OUT_OF_BOUNDS`,
  `3=IRQ_TIMEOUT`, `4=IRQ_NOT_AVAILABLE`, `5=INTERNAL_ERROR`.
- **Spaces**: `0=BRAM`, `1=MBOX`, `2=BRINGUP`, `3=DDR`, `4=CACHE_CTRL`.
- **Opcodes**: `1=PING`, `2=READ`, `3=WRITE`, `4=STEP_NS`, `5=GET_TIME_NS`,
  `6=IRQ_OPEN`, `7=IRQ_SET_ENABLE`, `8=IRQ_WAIT`, `9=IRQ_INFO`,
  `10=SET_IRQ_AVAILABLE`, `11=RESET` (`space=1` reloads `--bootloader`),
  `12=LOAD_BRAM`, `13=UART_TAKE_TX`, `14=UART_PUSH_RX`, `15=DBG_READ_REG`,
  `16=SHUTDOWN`, `17=LOAD_DDR`, `18=READ_DDR`, `19=SET_DDR_CONFIG`,
  `20=GET_DDR_STATS`.

## Verification Boundary

This simulator verifies the RV64 Spade core, firmware (`bootloader.bin`,
`payload.bin`, `uart-payload.bin`), `ingrid_bringup` warm-restart protocol,
`ingrid_mailbox`, `ingrid_uart`, `ingrid_clint`, shared BRAM, and the Rust
`ingrid-hps` protocol/CLI logic over the HAL. Hard ARM HPS bridges, Linux
kernel UIO/GIC/DTB integration, FPGA timing closure, and DE10-Nano board pins
remain hardware-only checks.
