# Platform Designer Integration, CDC, and SoC Peripherals

**Sources:** `platform/ghrd/ip/ingrid_spade_core/`, `platform/ghrd/ip/ingrid_bringup/`, `platform/ghrd/ip/ingrid_mailbox/`, `platform/ghrd/ip/ingrid_uart/`, `platform/ghrd/ip/ingrid_clint/`, `platform/ghrd/soc_system.qsys`, `platform/ghrd/DE10_NANO_SOC_GHRD.sdc`, `platform/ghrd/DE10_NANO_SoC_GHRD.v`, `build.py`, `src/avalon_mm.spade`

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
| `control` | `conduit end` | `core_release` In 1, `restart_req` In 1, `reset_phase_go` In 1 | — (async from `clk_0`) | HPS run-enable/release, warm-restart drain request, and synchronized reset-phase release from `ingrid_bringup.control` |
| `status` | `conduit end` | `halt` Out 1, `halt_reason[2:0]` Out 3, `halt_pc[63:0]` Out 64, `core_released` Out 1, `drain_ack` Out 1, `reset_ack` Out 1, `drain_stage_gray[2:0]` Out 3 | — | Latched legacy halt snapshot, `core_released`, quiesce/barrier completion ack, peripheral reset-flush ack, and Gray-coded stage to `ingrid_bringup.status` |
| `uart_soft_reset` | `conduit end` | `uart_soft_rst` Out 1 | `clk` / `reset` | Synchronous active-high soft reset (driven from registered `periph_soft_rst`) wired 1-to-1 to `ingrid_uart.soft_reset` |
| `clint_soft_reset` | `conduit end` | `clint_soft_rst` Out 1 | `clk` / `reset` | Synchronous active-high soft reset (driven from registered `periph_soft_rst`) wired 1-to-1 to `ingrid_clint.soft_reset` |
| `irq_external` | `interrupt start` | `irq_external[1:0]` In 2 (`INDIVIDUAL_REQUESTS`) | `clk` / `reset` | Bit 0 = `mailbox_irq_crosser.sender`, Bit 1 = `ingrid_uart.irq_sender` |
| `irq_software` | `conduit end` | `irq_software` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_clint.irq_software` |
| `irq_timer` | `conduit end` | `irq_timer` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_clint.irq_timer` |
| `debug` | `conduit end` | `dbg_addr[4:0]` In 5, `dbg_value[63:0]` Out 64 | `clk` / `reset` | Asynchronous architectural register observation |

### Internal Wrapper Logic (Release, Quiesce, and Write-Commit Barrier Shim)

1. **Synchronized release & warm-restart FSM (`clk_0` ↔ `core_pll`):** `core_release`, `restart_req`, and `reset_phase_go` pass through preserved synchronizer flip-flops (`SYNCHRONIZER_IDENTIFICATION FORCED`, `PRESERVE_REGISTER ON`; 3-FF depth on `reset_phase_go` + hold cycle so `mailbox_irq_crosser` flushes completely). After FPGA configuration, the wrapper holds the core in `C_HELD` (`core_soft_rst = 1`, bus gated) until HPS writes `CONTROL.CORE_RELEASE = 1`.
2. **Avalon-MM quiesce & 4-slave write-commit barrier protocol:** Because `ingrid_spade_core.avm` has `USE_WRITERESPONSE = 0`, posted writes accepted on `core_pll` can still be in flight across the independent QSys `altera_avalon_st_handshake_clock_crosser` instances for `onchip_memory2_0.s2` and `ingrid_mailbox.s0`. Resetting only one side of those crossers corrupts toggle parity and injects phantom/stale tokens (`sim/test/test_ghrd_clock_crosser_reset.py`), while resetting both sides would disrupt shared BRAM and HPS access. Instead, `mm_interconnect_0` is **never reset** during a warm restart. When `restart_req_sync` asserts (from either `C_RUN` or `C_HELD`), the wrapper:
   - finishes any in-flight core Avalon command while preserving 100% Avalon command stability (`address`/`read`/`write`/`writedata`/`byteenable` held unchanged while `avm_waitrequest == 1`) (`C_QUIESCE_CMD`);
   - latches `bus_gated = 1` (stalling any new core command with `core_avm_waitrequest = 1`) and waits for any outstanding core read response (`C_WAIT_CORE_RD`) while keeping the core un-reset;
   - issues **4 sequential side-effect-free barrier reads** using derived addresses from `ingrid_bringup_map_pkg` — BRAM `0x0000_0000`, Mailbox `ID` `0x0002_0000`, UART `STATUS` `0x0002_0108` (never stalls even when TX FIFO is full), and CLINT `MSIP` `0x0002_0200` — proving every prior posted write through each slave's FIFO/clock-crosser has committed and drained;
   - only **after** all 4 barrier reads complete, transitions to `C_HOLD_RESET`, asserts `core_soft_rst <= 1` and `periph_soft_rst <= 1` (resetting the core, `ingrid_uart`, and `ingrid_clint`; a timeout during any earlier barrier stage therefore leaves the core un-reset), clears the legacy halt snapshot, and raises `drain_ack = 1` (publishing Gray-coded `drain_stage_gray[2:0]` throughout);
   - holds reset while `ingrid_bringup` pulses `mbox_soft_rst` on `clk_0`, increments `RESTART_EPOCH`, and raises `reset_phase_go`; after the synchronized flush window, the wrapper drops `periph_soft_rst`, raises `reset_ack`, closes the 4-phase handshake, and enters `C_RUN` (`AUTO_RESUME=1`) or `C_HELD` (`AUTO_RESUME=0`).
3. **External interrupt OR-reduction:** `wire core_irq_external = |irq_external;` combines bit 0 (mailbox via `mailbox_irq_crosser`) and bit 1 (UART, native `core_pll`) into the core's scalar `irq_external` input. The wrapper performs **no** CDC synchronization on `irq_external`, `irq_software`, or `irq_timer`.
4. **Coherent legacy halt snapshot:** latches `core_halt`, `core_halt_reason`, and `core_halt_pc` on the first edge where `core_halt` asserts and clears them during warm restart (`C_HOLD_RESET`). Under the M-mode trap architecture, `core_halt` stays `0`, while `core_released` reports core reset release back to `ingrid_bringup`.

---

## 2. Clocks, Resets, and SDC Timing Constraints

### Clock and Reset Topology (`platform/ghrd/soc_system.qsys`)

```mermaid
flowchart LR
    CLK50["clk_0<br/>50 MHz FPGA_CLK1_50"]
    RST50["clk_0.clk_reset<br/>from hps_0.h2f_reset"]
    PLL["core_pll (altera_pll)<br/>50 MHz default via build.py"]
    LOCK["core_pll_reset_from_locked_signal"]
    CRST["core_reset_controller<br/>SYNC_DEPTH=2 · MIN_RST=3"]

    CLK50 -->|"refclk"| PLL
    RST50 -->|"reset"| PLL
    PLL -->|"locked"| LOCK
    RST50 -->|"reset_in0"| CRST
    LOCK -->|"reset_in1"| CRST
    PLL -->|"outclk0 (core_clock_hz)"| CRST

    CRST -->|"reset_out"| CORE["ingrid_spade_core<br/>ingrid_uart · ingrid_clint<br/>mailbox_irq_crosser.sender"]
    RST50 -->|"50 MHz reset"| PERIPH50["mm_bridge_0 · onchip_memory2_0<br/>ingrid_bringup · ingrid_mailbox<br/>mailbox_irq_crosser.receiver"]
```

### SDC CDC Constraints (`platform/ghrd/DE10_NANO_SOC_GHRD.sdc`)

Every asynchronous crossing between `FPGA_CLK1_50` (`ingrid_clk50`) and `*core_pll*PLL_OUTPUT_COUNTER*divclk` (`ingrid_clk40`) is explicitly constrained:

- `set_false_path` from `ingrid_clk50` → `*ingrid_spade_core_wrapper*release_meta*`, `*restart_req_meta*`, `*reset_phase_meta0*` (core release & warm-restart control crossings)
- `set_false_path` from `ingrid_clk50` → `*mailbox_irq_crosser*` (mailbox external IRQ)
- `set_false_path` from `ingrid_clk40` → `*ingrid_bringup*|halt_meta`, `released_meta`, `drain_ack_meta`, `reset_ack_meta`
- `set_max_delay 20.000` (plus `set_false_path -hold`) from `ingrid_clk40` → `*ingrid_bringup*|*capture*` and `*drain_stage_gray_meta*` (bounds multi-bit payload & Gray-coded stage skew well inside one 50 MHz period)

> [!IMPORTANT]
> **Why `mm_interconnect_0` is never reset on warm restart:** Cocotb simulation of QSys's generated `altera_avalon_st_handshake_clock_crosser` (`sim/test/test_ghrd_clock_crosser_reset.py`) proves that resetting only one side of the `core_pll`↔`clk_0` Avalon-MM clock crosser leaves stale or phantom tokens behind. Repeatable warm core restart therefore leaves `mm_interconnect_0` and `onchip_memory2_0` continuously out of reset, relying on the wrapper's Avalon quiesce + 4-slave sequential write-commit barrier reads to drain every crosser cleanly before resetting the core, `ingrid_uart`, `ingrid_clint`, and `ingrid_mailbox` (`soft_reset`).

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

### A. Bring-Up & Repeatable Warm-Restart Block (`ingrid_bringup`)

- **Files:** `platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv`, `ingrid_bringup_hw.tcl`
- **Clock / Bus:** 50 MHz `clk_0`, 32-bit SYMBOLS Avalon-MM slave (`readLatency = 1`, no `waitrequest`, 6-bit byte address = 64 B span), mapped at LW `0x7000` (HPS physical `0xFF20_7000`–`0xFF20_703F`). Not mapped in the core address space.
- **Registers:** See the generated [Platform Map Reference](../architecture/generated-platform-map.md) for the authoritative offsets/bitfields (`CONTROL`, `STATUS`, `HALT_REASON`, `HALT_PC_LO`, `HALT_PC_HI`, `RESTART_CTRL`, `RESTART_STATUS`, `RESTART_TIMEOUT`, `RESTART_EPOCH`).
- **Warm-restart FSM & watchdog:** Coordinates the 6-step cross-clock handshake (`S_IDLE` → `S_DRAIN` → `S_MBOX_RESET` → `S_CORE_FLUSH` → `S_MBOX_RELEASE` → `S_WAIT_CLOSE` → `S_IDLE`), increments `RESTART_EPOCH`, pulses `mbox_soft_rst` while the core is drained and held, and supports both `AUTO_RESUME=1` (resume immediately) and `AUTO_RESUME=0` (park in `CORE_HELD=1` until HPS writes `CONTROL.CORE_RELEASE=1`). Duplicate/overlapping `RESTART_REQ` or `CORE_RELEASE` writes while busy/parked set sticky `ERR_OVERLAP`.
- **Stalled-target watchdog & late-unstall recovery:** Setting `RESTART_TIMEOUT = 0` disables the hardware watchdog (restart remains `BUSY=1, DONE=0` indefinitely if a target stalls, never falsely reporting completion). Setting `RESTART_TIMEOUT > 0` (default `5,000,000` cycles = 100 ms @ 50 MHz) transitions to `S_TIMEOUT` (`ERR_TIMEOUT=1`, `STALL_ACTIVE=1`, `DONE=0`, latched `FAULT_STAGE`, `restart_req` held `1`). While `STALL_ACTIVE=1`, W1C to `ERR_TIMEOUT` is ignored. If the slow target later unstalls (`drain_ack` rises), the FSM moves to `S_TIMEOUT_PARKED` (`STALL_ACTIVE=0`); HPS then W1Cs `ERR_TIMEOUT` (`S_PARKED_READY`) and issues a retry `RESTART_REQ`, which jumps straight to `S_MBOX_RESET` and completes cleanly.

### B. HPS↔Core Doorbell Mailbox (`ingrid_mailbox`)

- **Files:** `platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv`, `ingrid_mailbox_hw.tcl`
- **Clock / Bus:** Single 50 MHz `clk_0` register file behind two Avalon-MM slave views (`readLatency = 1`, no `waitrequest`):
  - **Core `s0`:** 64-bit, `WORDS` addressing (`s0_address[4:0]` = 32 words, 256 B span), core base `0x0002_0000` (via QSys `core_pll`↔`clk_0` handshake crosser).
  - **HPS `s1`:** 32-bit, `SYMBOLS` byte addressing (`s1_address[7:0]`), LW offset `0x8000` (HPS physical `0xFF20_8000`, 4 KiB UIO page `ingrid-mbox`). Low 32-bit word at `offset`, high 32-bit word at `offset + 4` (not an atomic 64-bit pair).
- **Hardware-enforced protocol:** HPS writes staging registers (`0x10 ENTRY_PC`, `0x18 IMG_BASE`, `0x20 IMG_LEN`, `0x28 REQ_META`) and rings `0x30 DOORBELL`. If `PENDING == 0`, all four staging registers latch atomically into core-readable shadow copies, `PENDING <= 1`, `PENDING_SEQ <= stage_req_meta[63:32]`, and `0x50 DOORBELL_COUNT` increments; if `PENDING == 1`, the ring is refused and sticky `OVERRUN` (`IRQ_STATUS[1]`) sets. The core updates `0x48 CORE_STATUS` and writes `0x40 ACK` with `writedata[63:32] == PENDING_SEQ` to clear `PENDING` (mismatch sets sticky `ACK_ERROR`, `IRQ_STATUS[2]`). Both diagnostics are W1C from HPS byte 0 of `0x38 IRQ_STATUS`.
- **Core→HPS notification (`0x58 HPS_NOTIFY`, `CAPS` bit 21):** Independent of the HPS→core doorbell. Bit `0` (`hps_pending`) drives `irq_hps` directly from a single FF (glitch-free); bits `[63:32]` hold a 32-bit wrapping monotonic `NOTIFY_COUNT` (RO) incremented on every accepted core W1S write (`s0_byteenable[0] && s0_writedata[0]`) so coalesced bursts and reset epochs are directly observable. HPS clears bit `0` via W1C on low-word byte 0 (`!s1_high && s1_byteenable[0] && s1_writedata[0]`). On a simultaneous same-edge core W1S and HPS W1C, **core set wins** so no event can be lost.
- **Warm-restart `soft_reset`:** Active-high synchronous `soft_reset` (driven by `ingrid_bringup.mbox_soft_rst`) clears all protocol registers (`stage_*`, `shadow_*`, `pending`, `pending_seq`, `overrun`, `ack_error`, `core_status`, `doorbell_count`, `hps_pending`/`irq_hps`, `hps_notify_count`) and suppresses writes while keeping the HPS `s1` read path live (`ID`/`CAPS` remain valid, cleared registers read `0`).
- **IRQs:**
  - **HPS→Core (`irq`):** `irq = pending` (50 MHz level) → `mailbox_irq_crosser` (`altera_irq_clock_crosser`) → `ingrid_spade_core.irq_external[0]`.
  - **Core→HPS (`irq_hps`):** `irq_hps = hps_pending` (50 MHz level) → `hps_0.f2h_irq0[3]` (Cyclone V GIC SPI 43 / GIC ID 75, active-high level, Linux UIO `ingrid-mbox`). See [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md).

### C. Fabric Avalon-MM UART (`ingrid_uart`)

- **Files:** `src/uart.spade`, `src/avalon_mm.spade`, `src/util.spade`, `platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv`, `ingrid_uart_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (50 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (256 B span, `readLatency = 0` same-edge `s_readdatavalid`, backpressures `s_waitrequest` only on `DATA` lane-0 write when TX FIFO is full or during `rst`), core base `0x0002_0100`. Accepts synchronous `soft_reset` from `ingrid_spade_core.uart_soft_reset` (`rst = reset | soft_reset`). The Spade side uses the shared reversed `AvalonSlaveMM` bundle locally and keeps its exported flat `s_*` ports unchanged (including `baud_divisor`); the QSys wrapper continues to zero-extend the local 8-bit address to the Spade-side 32-bit `s_address` and bind `baud_divisor`.
- **Registers (lane 0):** `0x00 DATA` (RW TX push / RX pop), `0x08 STATUS` (RO `RX_READY`, `TX_SPACE`, `TX_IDLE`, sticky `RX_OVERRUN`, sticky `FRAME_ERROR`), `0x10 IRQ_ENABLE`, `0x18 IRQ_PENDING`, `0x20 IRQ_CLEAR` (W1C bits 1/2).
- **Serial & IRQ:** Depth-8 TX/RX FIFOs (`sync_fifo::<uint<8>, 8>`), fixed 8N1 LSB-first, 16× RX oversampling with `baud_divisor` bound at `ingrid_uart_wrapper` from `ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR` (27 at 50 MHz → ~115,741 baud). Exported on DE10-Nano Arduino pins `FABRIC_UART_TX = PIN_AG13` (D0/RX) and `FABRIC_UART_RX = PIN_AG10` (D2, weak pull-up ON). `irq_sender` connects directly to `ingrid_spade_core.irq_external[1]`. See [Fabric Avalon-MM UART](../features/fabric-uart.md).

### D. Core-Local Interruptor (`ingrid_clint`)

- **Files:** `src/clint.spade`, `src/avalon_mm.spade`, `platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv`, `ingrid_clint_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (50 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (256 B span, `readLatency = 0` same-edge `s_readdatavalid`, zero stalls after reset), core base `0x0002_0200`. Accepts synchronous `soft_reset` from `ingrid_spade_core.clint_soft_reset` (`rst = reset | soft_reset`). The Spade side uses the shared reversed `AvalonSlaveMM` bundle locally without changing the exported flat `s_*` ports; the QSys wrapper continues to zero-extend the local 8-bit address to the Spade-side 32-bit `s_address`.
- **Registers:** `0x00 MSIP` (RW bit 0, reset `0`), `0x08 MTIME` (RW 64-bit counter incrementing `+1` per `core_pll` tick; byte-enabled writes take priority over `+1`), `0x10 MTIMECMP` (RW 64-bit threshold, reset `0xFFFF_FFFF_FFFF_FFFF`).
- **IRQs:** Synchronous `core_pll` conduits `irq_software = msip && !rst` and `irq_timer = (mtime >= mtimecmp) && !rst` wired directly to `ingrid_spade_core`. See [Core-Local Interruptor (CLINT)](../features/clint.md).

---

## 5. Declarative Map Generation and Vertical-Slice Simulation

- **Single source of truth (`build.py` → `pybuild.mapgen` & `pybuild.qsys_stage`):** `PlatformMapConfig` in `build.py` declares `core_clock_hz` (50 MHz default), the verified `f2h_irq0[3]` HPS IRQ mapping, and all peripheral/bring-up maps, generating `ingrid_bringup_map_pkg.sv`, `ingrid_mbox_map_pkg.sv`, `ingrid_uart_map_pkg.sv` (including `INGRID_UART_BAUD_DIVISOR`), `ingrid_clint_map_pkg.sv` (including `INGRID_CLINT_TICK_HZ`), and `ingrid_platform.{h,ld,rs,zig,json}` under `build/generated/`. During QSys staging, Ninja patches `core_pll.gui_output_clock_frequency0` in the staged `build/ghrd/soc_system.qsys` via `pybuild.qsys_stage` and copies the generated SystemVerilog map packages into `build/ghrd/ip/ingrid_*/` before `qsys-generate` runs.
- **Simplified two-clock boot slice (`sim/bringup/ingrid_boot_slice_sim.sv`):** instantiates `ingrid_spade_core_wrapper`, `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart_wrapper`, and `ingrid_clint_wrapper` across independent `clk40` and `clk50` clocks with a 3-stage `clk40` model of `altera_irq_clock_crosser`, exercising full bootloader→payload handoff, core-to-HPS `irq_hps` notifications (boot-ready, accept, reject, `PAYLOAD_ACTIVE`, unsolicited payload), multi-run warm restarts, UART IRQ echo, and CLINT timer/software interrupts under Verilator and Questa.
- **Real QSys interconnect & clock-crosser restart torture bench (`sim/bringup/ingrid_restart_qsys_sim.sv`):** instantiates the actual generated `soc_system_mm_interconnect_0` (with all four `altera_avalon_st_handshake_clock_crosser` instances) and `altera_irq_clock_crosser` to stress-test posted-write draining, Avalon-MM command stability during stalls, stalled-target fault injection, multi-clock-phase/multi-seed consecutive warm restarts, and zero late writes / phantom tokens under Verilator and Questa. Live DE10-Nano hardware verification of both UIO SPI 43 interrupts and repeatable warm core restart (`--hold` and `--auto-resume`, with FPGA configuration performed manually over JTAG) is recorded in [31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md); stalled-target watchdog fault recovery remains simulation-only, and fabric UART RX board validation, dedicated live RV64M/CLINT runs, and Rust-controlled FPGA programming remain pending.

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Avalon-MM Memory Unit](./avalon-memory-unit.md)
- [Machine CSRs, Exceptions, and Interrupts](./csr-and-traps.md)
- [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md)
- [Fabric Avalon-MM UART and DE10-Nano Wiring](../features/fabric-uart.md)
- [Core-Local Interruptor (CLINT)](../features/clint.md)
