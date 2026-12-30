# Platform Designer Integration, CDC, and SoC Peripherals

**Sources:** `platform/ghrd/ip/ingrid_spade_core/`, `platform/ghrd/ip/ingrid_bringup/`, `platform/ghrd/ip/ingrid_mailbox/`, `platform/ghrd/ip/ingrid_uart/`, `platform/ghrd/ip/ingrid_clint/`, `platform/ghrd/soc_system.qsys`, `platform/ghrd/DE10_NANO_SOC_GHRD.sdc`, `platform/ghrd/DE10_NANO_SoC_GHRD.v`, `build.py`

This page documents how `ingrid_spade_core` (`build/spade.sv`) is wrapped as a Platform Designer (QSys) component and connected to clocks, resets, shared BRAM, and custom SoC peripherals in the DE10-Nano GHRD.

---

## 1. Core QSys Wrapper (`ingrid_spade_core_wrapper`)

**Files:** `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`, `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_hw.tcl`

The Swim-generated `build/spade.quartus.sv` is compiled ahead of `ingrid_spade_core_wrapper.sv` in both `QUARTUS_SYNTH` and `SIM_VERILOG` filesets. Because Swim's generated Verilog leaves `` `default_nettype none `` active at EOF, the wrapper explicitly restores `` `default_nettype wire `` at its end so downstream QSys vendor submodules elaborate cleanly under Quartus.

### QSys Interface Summary

| Interface Name | QSys Type | Direction / Width | Associated Clock / Reset | Role |
|---|---|---|---|---|
| `clk` | `clock end` | `clk` In 1 | — | `core_pll.outclk0` (50 MHz default, configured via `build.py`) |
| `reset` | `reset sink` | `rst` In 1 | `clk` (`synchronousEdges DEASSERT`) | `core_reset_controller.reset_out` |
| `avm` | `avalon start` | `address[31:0]`, `read`, `write`, `writedata[63:0]`, `byteenable[7:0]`, `waitrequest`, `readdata[63:0]`, `readdatavalid` | `clk` / `reset` | 64-bit SYMBOLS master (`readLatency=0`, `maximumPendingReadTransactions=1`) |
| `control` | `conduit end` | `core_release` In 1 | — (async from `clk_0`) | Sticky HPS release request from `ingrid_bringup.control` |
| `status` | `conduit end` | `halt` Out 1, `halt_reason[2:0]` Out 3, `halt_pc[63:0]` Out 64, `core_released` Out 1 | — | Latched legacy halt snapshot + synchronized `core_released` to `ingrid_bringup.status` |
| `irq_external` | `interrupt start` | `irq_external[1:0]` In 2 (`INDIVIDUAL_REQUESTS`) | `clk` / `reset` | Bit 0 = `mailbox_irq_crosser.sender`, Bit 1 = `ingrid_uart.irq_sender` |
| `irq_software` | `conduit end` | `irq_software` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_clint.irq_software` |
| `irq_timer` | `conduit end` | `irq_timer` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_clint.irq_timer` |
| `debug` | `conduit end` | `dbg_addr[4:0]` In 5, `dbg_value[63:0]` Out 64 | `clk` / `reset` | Asynchronous architectural register observation |

### Internal Wrapper Logic

1. **Sticky release synchronizer (`clk_0` → `core_pll`):** `core_release` passes through two preserved synchronizer flip-flops (`release_meta` → `release_sync`, tagged with `SYNCHRONIZER_IDENTIFICATION FORCED` and `PRESERVE_REGISTER ON`). The core's synchronous reset is `core_rst = rst | ~release_sync`, keeping `ingrid_spade_core` completely off the Avalon bus after FPGA configuration until the HPS writes `CONTROL.CORE_RELEASE = 1`.
2. **External interrupt OR-reduction:** `wire core_irq_external = |irq_external;` combines bit 0 (mailbox via `mailbox_irq_crosser`) and bit 1 (UART, native `core_pll`) into the core's scalar `irq_external` input. The wrapper performs **no** CDC synchronization on `irq_external`, `irq_software`, or `irq_timer` (`mailbox_irq_crosser` is the sole CDC owner for the mailbox IRQ, and UART/CLINT are native to `core_pll`).
3. **Coherent legacy halt snapshot:** latches `core_halt`, `core_halt_reason`, and `core_halt_pc` on the first edge where `core_halt` asserts so the multi-bit status conduit would remain stable across the 40→50 MHz crossing. Under the M-mode trap architecture, `core_halt` stays `0`, while `core_released = release_sync` actively reports reset release back to `ingrid_bringup`.

---

## 2. Clocks, Resets, and SDC Timing Constraints

### Clock and Reset Topology (`platform/ghrd/soc_system.qsys`)

```mermaid
flowchart LR
    CLK50["clk_0 (50 MHz FPGA_CLK1_50)"]
    RST50["clk_0.clk_reset (from hps_0.h2f_reset)"]
    PLL["core_pll (altera_pll, 50 MHz default via build.py)"]
    LOCK["core_pll_reset_from_locked_signal"]
    CRST["core_reset_controller (SYNC_DEPTH=2, MIN_RST=3)"]

    CLK50 -->|"refclk"| PLL
    RST50 -->|"reset"| PLL
    PLL -->|"locked"| LOCK
    RST50 -->|"reset_in0"| CRST
    LOCK -->|"reset_in1"| CRST
    PLL -->|"outclk0 (core_clock_hz)"| CRST

    CRST -->|"reset_out"| CORE["ingrid_spade_core, ingrid_uart, ingrid_clint, mailbox_irq_crosser.sender"]
    RST50 -->|"50 MHz reset"| PERIPH50["mm_bridge_0, onchip_memory2_0, ingrid_bringup, ingrid_mailbox, mailbox_irq_crosser.receiver"]
```

### SDC CDC Constraints (`platform/ghrd/DE10_NANO_SOC_GHRD.sdc`)

Every asynchronous crossing between `FPGA_CLK1_50` (`ingrid_clk50`) and `*core_pll*PLL_OUTPUT_COUNTER*divclk` (`ingrid_clk40`) is explicitly constrained:

- `set_false_path` from `ingrid_clk50` → `*ingrid_spade_core_wrapper*release_meta*` (sticky core release)
- `set_false_path` from `ingrid_clk50` → `*mailbox_irq_crosser*` (mailbox external IRQ)
- `set_false_path` from `ingrid_clk40` → `*ingrid_bringup*|halt_meta` and `released_meta`
- `set_max_delay 20.000` (plus `set_false_path -hold`) from `ingrid_clk40` → `*ingrid_bringup*|*capture*` (bounds multi-bit payload skew well inside the 2-FF + 1-cycle capture window)

> [!WARNING]
> **No mid-run core-only reset:** Cocotb simulation of QSys's generated `altera_avalon_st_handshake_clock_crosser` (`sim/test/test_ghrd_clock_crosser_reset.py`) proves that resetting only one side of the 40↔50 MHz Avalon-MM clock crosser leaves stale or phantom tokens behind. For that reason `CONTROL.CORE_RELEASE` is write-one-to-set (sticky until full FPGA/base reset); repeat board runs reconfigure the FPGA or assert full system reset so both sides reset together.

---

## 3. Shared BRAM (`onchip_memory2_0`)

`onchip_memory2_0` (`altera_avalon_onchip_memory2`) is a **128 KiB** Cyclone V M10K true dual-port RAM configured in `platform/ghrd/soc_system.qsys` with:

- `dataWidth = 64`, `dualPort = true`, `singleClockOperation = true` (clocked by 50 MHz `clk_0.clk`, reset by `clk_0.clk_reset`),
- `slave1Latency = 1`, `slave2Latency = 1`, `readDuringWriteMode = OLD_DATA`,
- `initMemContent = true`: the Ninja QSys build populates `soc_system_onchip_memory2_0.hex` from the linked Zig bootloader (`build/sw/bootloader/bootloader.bin` via `sw/tools/bin2hex.py --format intel-hex --word-bytes 8`).

| Port | Master | Address Window | Clock Crossing |
|---|---|---|---|
| `s1` | `mm_bridge_0.m0` (HPS LW bridge, 32-bit adapted to 64-bit) | LW `0x0002_0000`–`0x0003_FFFF` (HPS physical `0xFF22_0000`–`0xFF23_FFFF`, UIO `ghrd-bram`) | Native 50 MHz |
| `s2` | `ingrid_spade_core.avm` (64-bit) | Core `0x0000_0000`–`0x0001_FFFF` | QSys 40↔50 MHz Avalon-MM handshake clock crosser |

Memory partitioning (authoritative in `build.py`):
- **Boot (`0x00000`–`0x03FFF`, 16 KiB):** bootloader image + stack (`BOOT_STACK_TOP = 0x04000`).
- **Reserved (`0x04000`–`0x07FFF`, 16 KiB):** 64 B `HANDOFF` record at `0x04000`, 64 B `RESULT` area at `0x04040`.
- **Payload (`0x08000`–`0x1FFFF`, 96 KiB):** HPS-staged soft-core executable images.

---

## 4. Custom SoC Peripherals

### A. Bring-Up Control Block (`ingrid_bringup`)

- **Files:** `platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv`, `ingrid_bringup_hw.tcl`
- **Clock / Bus:** 50 MHz `clk_0`, 32-bit SYMBOLS Avalon-MM slave (`readLatency = 1`, no `waitrequest`), mapped at LW `0x7000` (HPS physical `0xFF20_7000`). Not mapped in the core address space.
- **Registers:** `0x00 CONTROL` (W1S bit 0 `CORE_RELEASE`), `0x04 STATUS` (RO bit 0 `HALTED`, bit 1 `CORE_RELEASED`), `0x08 HALT_REASON`, `0x0C HALT_PC_LO`, `0x10 HALT_PC_HI`.

### B. HPS↔Core Doorbell Mailbox (`ingrid_mailbox`)

- **Files:** `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv`, `ingrid_mailbox_hw.tcl`
- **Clock / Bus:** Single 50 MHz `clk_0` register file behind two Avalon-MM slave views (`readLatency = 1`, no `waitrequest`):
  - **Core `s0`:** 64-bit, `WORDS` addressing (`s0_address[4:0]` = 32 words, 256 B span), core base `0x0002_0000` (via QSys 40↔50 MHz handshake crosser).
  - **HPS `s1`:** 32-bit, `SYMBOLS` byte addressing (`s1_address[7:0]`), LW offset `0x8000` (HPS physical `0xFF20_8000`, 4 KiB UIO page `ingrid-mbox`). Low 32-bit word at `offset`, high 32-bit word at `offset + 4` (not an atomic 64-bit pair).
- **Hardware-enforced protocol:** HPS writes staging registers (`0x10 ENTRY_PC`, `0x18 IMG_BASE`, `0x20 IMG_LEN`, `0x28 REQ_META`) and rings `0x30 DOORBELL`. If `PENDING == 0`, all four staging registers latch atomically into core-readable shadow copies, `PENDING <= 1`, `PENDING_SEQ <= stage_req_meta[63:32]`, and `0x50 DOORBELL_COUNT` increments; if `PENDING == 1`, the ring is refused and sticky `OVERRUN` (`IRQ_STATUS[1]`) sets. The core updates `0x48 CORE_STATUS` and writes `0x40 ACK` with `writedata[63:32] == PENDING_SEQ` to clear `PENDING` (mismatch sets sticky `ACK_ERROR`, `IRQ_STATUS[2]`). Both diagnostics are W1C from HPS byte 0 of `0x38 IRQ_STATUS`.
- **IRQ:** `irq = pending` (50 MHz level) → `mailbox_irq_crosser` (`altera_irq_clock_crosser`) → `ingrid_spade_core.irq_external[0]`. See [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md).

### C. Fabric Avalon-MM UART (`ingrid_uart`)

- **Files:** `src/uart.spade`, `src/util.spade`, `platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv`, `ingrid_uart_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (50 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (256 B span, `readLatency = 0` same-edge `s_readdatavalid`, backpressures `s_waitrequest` only on `DATA` lane-0 write when TX FIFO is full or during `rst`), core base `0x0002_0100`.
- **Registers (lane 0):** `0x00 DATA` (RW TX push / RX pop), `0x08 STATUS` (RO `RX_READY`, `TX_SPACE`, `TX_IDLE`, sticky `RX_OVERRUN`, sticky `FRAME_ERROR`), `0x10 IRQ_ENABLE`, `0x18 IRQ_PENDING`, `0x20 IRQ_CLEAR` (W1C bits 1/2).
- **Serial & IRQ:** Depth-8 TX/RX FIFOs (`sync_fifo::<uint<8>, 8>`), fixed 8N1 LSB-first, 16× RX oversampling with `baud_divisor` bound at `ingrid_uart_wrapper` from `ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR` (27 at 50 MHz → ~115,741 baud). Exported on DE10-Nano Arduino pins `FABRIC_UART_TX = PIN_AG13` (D0/RX) and `FABRIC_UART_RX = PIN_AF13` (D1/TX). `irq_sender` connects directly to `ingrid_spade_core.irq_external[1]`. See [Fabric Avalon-MM UART](../features/fabric-uart.md).

### D. Core-Local Interruptor (`ingrid_clint`)

- **Files:** `src/clint.spade`, `platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv`, `ingrid_clint_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (50 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (256 B span, `readLatency = 0` same-edge `s_readdatavalid`, zero stalls after reset), core base `0x0002_0200`.
- **Registers:** `0x00 MSIP` (RW bit 0, reset `0`), `0x08 MTIME` (RW 64-bit counter incrementing `+1` per `core_pll` tick; byte-enabled writes take priority over `+1`), `0x10 MTIMECMP` (RW 64-bit threshold, reset `0xFFFF_FFFF_FFFF_FFFF`).
- **IRQs:** Synchronous `core_pll` conduits `irq_software = msip && !rst` and `irq_timer = (mtime >= mtimecmp) && !rst` wired directly to `ingrid_spade_core`. See [Core-Local Interruptor (CLINT)](../features/clint.md).

---

## 5. Declarative Map Generation and Vertical-Slice Simulation

- **Single source of truth (`build.py` → `pybuild.mapgen` & `pybuild.qsys_stage`):** `PlatformMapConfig` in `build.py` declares `core_clock_hz` (50 MHz default) and generates `ingrid_mbox_map_pkg.sv`, `ingrid_uart_map_pkg.sv` (including `INGRID_UART_BAUD_DIVISOR`), `ingrid_clint_map_pkg.sv` (including `INGRID_CLINT_TICK_HZ`), and `ingrid_platform.{h,ld,rs,zig,json}` under `build/generated/`. During QSys staging, Ninja patches `core_pll.gui_output_clock_frequency0` in the staged `build/ghrd/soc_system.qsys` via `pybuild.qsys_stage` and copies the three SystemVerilog map packages into `build/ghrd/ip/ingrid_*/` before `qsys-generate` runs.
- **Two-clock integration bench (`sim/bringup/ingrid_boot_slice_sim.sv`):** instantiates `ingrid_spade_core_wrapper`, `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart_wrapper`, and `ingrid_clint_wrapper` across independent `clk40` and `clk50` clocks with a 3-stage `clk40` model of `altera_irq_clock_crosser`, exercising full bootloader→payload handoff, UART IRQ echo, mailbox `PAYLOAD_ACTIVE` rejection, and CLINT timer/software interrupts under Verilator and Questa.

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Avalon-MM Memory Unit](./avalon-memory-unit.md)
- [Machine CSRs, Exceptions, and Interrupts](./csr-and-traps.md)
- [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md)
- [Fabric Avalon-MM UART and DE10-Nano Wiring](../features/fabric-uart.md)
- [Core-Local Interruptor (CLINT)](../features/clint.md)
