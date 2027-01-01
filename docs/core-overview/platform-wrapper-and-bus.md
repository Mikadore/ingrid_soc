# Platform Designer Integration, CDC, and SoC Peripherals

**Sources:** `platform/ghrd/ip/ingrid_spade_core/`, `platform/ghrd/ip/ingrid_bringup/`, `platform/ghrd/ip/ingrid_mailbox/`, `platform/ghrd/ip/ingrid_uart/`, `platform/ghrd/ip/ingrid_clint/`, `platform/ghrd/ip/ingrid_plic/`, `platform/ghrd/ip/ingrid_cache_ctrl/`, `platform/ghrd/soc_system.qsys`, `platform/ghrd/DE10_NANO_SOC_GHRD.sdc`, `platform/ghrd/DE10_NANO_SoC_GHRD.v`, `build.py`, `src/avalon_mm.spade`, `src/cache_l1_v0.spade`, `src/plic.spade`

This page documents how `ingrid_spade_core` and `ingrid_cache_l1_v0` (`build/spade.sv`) are wrapped as Platform Designer (QSys) components and connected to clocks, resets, 32 KiB shared BRAM, direct 256-bit 64 MiB DDR3 (`f2h_sdram0`), and custom SoC peripherals in the DE10-Nano GHRD.

---

## 1. Core QSys Wrapper (`ingrid_spade_core_wrapper`)

**Files:** `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv`, `platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_hw.tcl`

The Swim-generated `build/spade.quartus.sv` is compiled ahead of `ingrid_spade_core_wrapper.sv` in both `QUARTUS_SYNTH` and `SIM_VERILOG` filesets. Because Swim's generated Verilog leaves `` `default_nettype none `` active at EOF, the wrapper explicitly restores `` `default_nettype wire `` at its end so downstream QSys vendor submodules elaborate cleanly under Quartus.

### QSys Interface Summary

| Interface Name | QSys Type | Direction / Width | Associated Clock / Reset | Role |
|---|---|---|---|---|
| `clk` | `clock end` | `clk` In 1 | — | `core_pll.outclk0` (80 MHz default, configured via `build.py`) |
| `reset` | `reset sink` | `rst` In 1 | `clk` (`synchronousEdges DEASSERT`) | `core_reset_controller.reset_out` |
| `avm` | `avalon start` | `address[31:0]`, `read`, `write`, `writedata[63:0]`, `byteenable[7:0]`, `waitrequest`, `readdata[63:0]`, `readdatavalid` | `clk` / `reset` | 64-bit SYMBOLS low-bus master (`readLatency=0`, `maximumPendingReadTransactions=1`) for BRAM `0x0..0x7FFF`, low MMIO `0x20000..0x206FF`, HDMI Font/Cell RAM `0x24000..0x24FFF` / `0x28000..0x2FFFF`, and PLIC `0x0C00_0000..0x0C3F_FFFF` |
| `avm_ddr` | `avalon start` | `address[26:0]`, `burstcount[7:0]` (`8'd1`), `read`, `write`, `writedata[255:0]`, `byteenable[31:0]`, `waitrequest`, `readdata[255:0]`, `readdatavalid` | `clk` / `reset` | Direct 1:1 256-bit WORDS master to `hps_0.f2h_sdram0_data`, hardware-bounded to `27'h180_0000..27'h19F_FFFF` (phys `0x3000_0000..0x33FF_FFFF`) |
| `control` | `conduit end` | `core_release` In 1, `restart_req` In 1, `reset_phase_go` In 1 | — (async from `clk_0`) | HPS run-enable/release, warm-restart drain request, and synchronized reset-phase release from `ingrid_bringup.control` |
| `status` | `conduit end` | `halt` Out 1, `halt_reason[2:0]` Out 3, `halt_pc[63:0]` Out 64, `core_released` Out 1, `drain_ack` Out 1, `reset_ack` Out 1, `drain_stage_gray[3:0]` Out 4 | — | Latched legacy halt snapshot, `core_released`, quiesce/barrier completion ack, peripheral reset-flush ack, and 4-bit Gray-coded stage (`0..11`, incl. `BARRIER_PLIC`) to `ingrid_bringup.status` |
| `uart_soft_reset` | `conduit end` | `uart_soft_rst` Out 1 | `clk` / `reset` | Synchronous active-high soft reset (driven from registered `periph_soft_rst`) wired 1-to-1 to `ingrid_uart.soft_reset` |
| `clint_soft_reset` | `conduit end` | `clint_soft_rst` Out 1 | `clk` / `reset` | Synchronous active-high soft reset (driven from registered `periph_soft_rst`) wired 1-to-1 to `ingrid_clint.soft_reset` |
| `cache_ctrl_soft_reset` | `conduit end` | `cache_ctrl_soft_rst` Out 1 | `clk` / `reset` | Synchronous active-high soft reset (driven from registered `periph_soft_rst`) wired 1-to-1 to `ingrid_cache_ctrl.soft_reset` |
| `plic_soft_reset` | `conduit end` | `plic_soft_rst` Out 1 | `clk` / `reset` | Synchronous active-high soft reset (driven from registered `periph_soft_rst`) wired 1-to-1 to `ingrid_plic.soft_reset` |
| `maint` | `conduit end` | `maint_drain_req`, `maint_drain_force`, `maint_inval_req` In 1; `maint_ack`, `maint_busy`, `maint_err_timeout`, `ddr_dirty`, `dirty_bank_mask[7:0]`, `err_protocol_pulse`, `err_unmapped_pulse` Out | `clk` / `reset` | Maintenance and diagnostic conduit wired 1-to-1 to `ingrid_cache_ctrl` |
| `irq_m_external` | `conduit end` | `irq_m_external` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_plic.irq_m_external` (PLIC Context 0 → `mip.MEIP`) |
| `irq_s_external` | `conduit end` | `irq_s_external` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_plic.irq_s_external` (PLIC Context 1 → `mip.SEIP`) |
| `irq_software` | `conduit end` | `irq_software` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_clint.irq_software` |
| `irq_timer` | `conduit end` | `irq_timer` In 1 | `clk` / `reset` | Direct `core_pll` conduit from `ingrid_clint.irq_timer` |
| `mtime_value` | `conduit end` | `mtime_value[63:0]` In 64 | `clk` / `reset` | Direct `core_pll` conduit carrying live 64-bit `ingrid_clint` `MTIME` into `ingrid_spade_core` for both the read-only `Zicntr` `time` CSR (`0xC01`) and `Sstc` `stimecmp` (`0x14D`) |
| `debug` | `conduit end` | `dbg_addr[4:0]` In 5, `dbg_value[63:0]` Out 64 | `clk` / `reset` | Asynchronous architectural register observation |

### Internal Wrapper Logic (Address Isolation, DDR Bank Ordering, and Warm-Restart Shim)

1. **Pre-interconnect address split & unmapped isolation:** Decodes `core_avm_address[31:0]` using generated constants from `ingrid_cache_ctrl_map_pkg`:
   - `0x8000_0000..0x83FF_FFFF` (64 MiB DDR) → Spade `ingrid_cache_l1_v0` (instantiated on `core_pll` with **hard `rst` only** — never reset during warm restart) → direct 256-bit `avm_ddr` with hardwired word prefix `6'b001100` (`27'h180_0000..27'h19F_FFFF`, physical `0x3000_0000..0x33FF_FFFF`) and `burstcount = 8'd1`.
   - Valid low-bus windows (BRAM `0x0..0x7FFF`, mailbox `0x20000..0x200FF`, UART `0x20100..0x201FF`, CLINT `0x20200..0x202FF`, `ingrid_cache_ctrl` `0x20300..0x203FF`, HDMI CSR `0x20400..0x205FF`, `hdmi_pll_reconfig` `0x20600..0x206FF`, HDMI Font RAM `0x24000..0x24FFF`, HDMI Cell RAM `0x28000..0x2FFFF`, PLIC `0x0C00_0000..0x0C3F_FFFF`) → `avm` (`mm_interconnect_0`).
   - Any other 32-bit address → intercepted locally (read returns `0` immediately, write dropped, `err_unmapped_pulse` latches sticky `CACHE_CTRL.STATUS.ERR_UNMAPPED`; zero transactions reach `avm` or `avm_ddr`).
2. **Cyclone V `dirty_bank_mask[7:0]` automatic ordering, `Svpbmt` hardware enforcement, `FENCE.I` coherence & `Zicbom` dispatch:** Tracks accepted DDR writes by Cyclone V SDRAM bank (`cache_ddr_address[14:12]`) alongside a 1-bit registered `ddr_dirty_q` shadow (`|dirty_bank_mask_q`). Inside the wrapper (external QSys ports unchanged), `ingrid_spade_core`'s registered `avm_pbmt[1:0]` drives `ingrid_cache_l1_v0.core_uncached = (core_avm_pbmt != 2'b00)` so `NC`/`IO` pages bypass L1 read hits and suppress refill allocation. Before forwarding any core write to HPS-visible BRAM (`0x0..0x7FFF`) or `ingrid_mailbox` (`0x20000..0x200FF`), OR any read/write with `core_avm_pbmt == 2'b10` (`IO`) to DDR3 or the low bus, while `ddr_dirty_q && !cache_busy`, the wrapper holds `core_avm_waitrequest = 1` (gating both low-bus and L1) and executes Platform DDR Drain (`OWNER_AUTO`: `cache.drain_req/ack` + 1-beat 256-bit readback per dirty bank at `0x3000_0000 + (b << 12)`), guaranteeing SDRAM visibility across banks before the low-bus notification or `IO` access commits (zero extra cycles on `PMA`/`NC`). On core `order_req` (`OWNER_CORE`), the wrapper executes the 7 low-bus barrier reads + Platform DDR Drain, and when `fence_i_req` (`Zifencei`) is also asserted, additionally executes 1-cycle `ingrid_cache_l1_v0` invalidation (`inval_req/ack`) before raising `order_ack`. The same drain/invalidation machinery services `ingrid_cache_ctrl` (`CMD.DRAIN`/`DRAIN_FORCE`/`INVAL_ALL` in `C_HELD` and `C_RUN`) and `Zicbom` `cbo_req` (`OWNER_CBO`):
   - **DDR (`0x8000_0000..0x83FF_FFFF`):** `cbo.inval` runs targeted single-line invalidation (`inval_line_req/addr/ack`) on `ingrid_cache_l1_v0` with zero DDR traffic; `cbo.clean` runs Platform DDR Drain while preserving L1 cache lines; `cbo.flush` (and S/U `cbo.inval` under `CBIE=01`) runs Platform DDR Drain followed by targeted single-line invalidation.
   - **Uncached BRAM (`0x0000_0000..0x0000_7FFF`):** `cbo.inval` acknowledges immediately (L1 no-op); `cbo.clean` and `cbo.flush` execute the 7 low-bus ordering readbacks + Platform DDR Drain.
   - **MMIO / unmapped (`!amo_allowed`):** trapped pre-bus inside `ingrid_spade_core` (`CboCheck`, cause 7) with zero bus or wrapper traffic. See [DDR3 Main Memory & Unified L1 Cache](../features/ddr3-and-l1-cache.md).
3. **Synchronized release & warm-restart FSM (`clk_0` ↔ `core_pll`):** `core_release`, `restart_req`, and `reset_phase_go` pass through preserved synchronizer flip-flops (`SYNCHRONIZER_IDENTIFICATION FORCED`, `PRESERVE_REGISTER ON`; 3-FF depth on `reset_phase_go` + hold cycle so `mailbox_irq_crosser` flushes completely). After FPGA configuration, the wrapper holds the core in `C_HELD` (`core_soft_rst = 1`, bus gated) until HPS writes `CONTROL.CORE_RELEASE = 1`.
4. **Avalon-MM quiesce, 7-slave low-bus barriers, and DDR drain/inval:** Because `ingrid_spade_core.avm` has `USE_WRITERESPONSE = 0`, `mm_interconnect_0`, `onchip_memory2_0`, and `ingrid_cache_l1_v0` are **never reset** during a warm restart. When `restart_req_sync` asserts (from either `C_RUN` or `C_HELD`), the wrapper:
   - finishes any in-flight low-bus or DDR Avalon command while preserving 100% Avalon command stability (`C_QUIESCE_CMD`);
   - latches `bus_gated = 1` and waits for any outstanding low-bus core read response (`C_WAIT_CORE_RD`) while keeping the core un-reset;
   - issues **7 sequential side-effect-free low-bus barrier reads** using derived addresses from `ingrid_bringup_map_pkg` — BRAM `0x0000_0000`, Mailbox `ID` `0x0002_0000`, UART `STATUS` `0x0002_0108`, CLINT `MSIP` `0x0002_0200`, Cache Ctrl `ID` `0x0002_0300`, PLIC `PENDING` `0x0C00_1000`, and HDMI `ID` `0x0002_0400`;
   - runs **Platform DDR Drain** (`DRAIN_DDR = 8`: `cache.drain` + per-dirty-bank readbacks) followed by **`cache.inval`** (`INVAL_CACHE = 9`);
   - only **after** all barriers, DDR drain, and cache invalidation complete, transitions to `C_HOLD_RESET` (`HOLD_RESET = 10`), asserts `core_soft_rst <= 1` and `periph_soft_rst <= 1` (resetting the core, `ingrid_uart`, `ingrid_clint`, `ingrid_cache_ctrl`, and `ingrid_plic`), clears the legacy halt snapshot, and raises `drain_ack = 1` (publishing 4-bit Gray-coded `drain_stage_gray[3:0]` throughout);
   - holds reset while `ingrid_bringup` pulses `mbox_soft_rst` on `clk_0`, increments `RESTART_EPOCH`, and raises `reset_phase_go`; after the synchronized flush window, the wrapper drops `periph_soft_rst`, raises `reset_ack`, closes the 4-phase handshake, and enters `C_RUN` (`AUTO_RESUME=1`) or `C_HELD` (`AUTO_RESUME=0`).
5. **External interrupts (PLIC) & legacy halt snapshot:** `irq_m_external` (PLIC Context 0) and `irq_s_external` (PLIC Context 1) route straight through `ingrid_spade_core_wrapper` to `ingrid_spade_core`. Legacy `core_halt` stays `0` under the M/S/U-mode trap architecture, while `core_released` reports core reset release back to `ingrid_bringup`.

---

## 2. Clocks, Resets, and SDC Timing Constraints

### Clock and Reset Topology (`platform/ghrd/soc_system.qsys`)

```mermaid
flowchart LR
    CLK50["clk_0<br/>50 MHz FPGA_CLK1_50"]
    RST50["clk_0.clk_reset<br/>from hps_0.h2f_reset"]
    PLL["core_pll (altera_pll)<br/>80 MHz default via build.py"]
    LOCK["core_pll_reset_from_locked_signal"]
    CRST["core_reset_controller<br/>SYNC_DEPTH=2 · MIN_RST=3"]

    CLK50 -->|"refclk"| PLL
    RST50 -->|"reset"| PLL
    PLL -->|"locked"| LOCK
    RST50 -->|"reset_in0"| CRST
    LOCK -->|"reset_in1"| CRST
    PLL -->|"outclk0 (core_clock_hz)"| CRST

    CRST -->|"reset_out"| CORE["ingrid_spade_core · ingrid_cache_l1_v0<br/>ingrid_uart · ingrid_clint · ingrid_plic · ingrid_cache_ctrl.s0<br/>mailbox_irq_crosser.sender"]
    RST50 -->|"50 MHz reset"| PERIPH50["mm_bridge_0 · onchip_memory2_0<br/>ingrid_bringup · ingrid_mailbox · ingrid_cache_ctrl.s1<br/>mailbox_irq_crosser.receiver"]
```

### SDC CDC Constraints (`platform/ghrd/DE10_NANO_SOC_GHRD.sdc`)

Every asynchronous crossing between `FPGA_CLK1_50` (`ingrid_clk50`), `*core_pll*PLL_OUTPUT_COUNTER*divclk` (`ingrid_clk40`, 80 MHz default), and Fractional-N `*hdmi_pll*divclk` (`ingrid_clk_pix`, 74.25 MHz default) is explicitly constrained:

- `set_false_path` from `ingrid_clk50` → `*ingrid_spade_core_wrapper*release_meta*`, `*restart_req_meta*`, `*reset_phase_meta0*` (core release & warm-restart control crossings)
- `set_false_path` from `ingrid_clk50` → `*mailbox_irq_crosser*` (mailbox external IRQ)
- `set_false_path` from `ingrid_clk40` → `*ingrid_bringup*|halt_meta`, `released_meta`, `drain_ack_meta`, `reset_ack_meta`
- `set_max_delay 12.000` (plus `set_false_path -hold`) on `drain_stage_gray_meta*` (`core_pll` → `clk_0`), `ingrid_cache_ctrl` `hps_cmd_bits_h*`/`hps_clr_mask_h*` (`clk_0` → `core_pll`), `ingrid_hdmi` `i2c_snap_*` (`core_pll` → `clk_0`), and `ingrid_hdmi` `init_count_r*` (`clk_0` → `core_pll`), bounding multi-bit payload and Gray-coded stage skew strictly within `< 1 × T_core` up to `83 MHz`; `set_max_delay 20.000` on `core_pll` → `clk_0` static capture/shadow payloads (`*capture*`, `st_snapshot_c*`); and `set_max_delay 6.000` on `core_pll` → `hdmi_pll` shadow bundles (`snap_*_r*` → `latched_*_p*`).

> [!IMPORTANT]
> **Why `mm_interconnect_0` is never reset on warm restart:** Cocotb simulation of QSys's generated `altera_avalon_st_handshake_clock_crosser` (`sim/test/test_ghrd_clock_crosser_reset.py`) proves that resetting only one side of the `core_pll`↔`clk_0` Avalon-MM clock crosser leaves stale or phantom tokens behind. Repeatable warm core restart therefore leaves `mm_interconnect_0`, `onchip_memory2_0`, `ingrid_cache_l1_v0`, and `f2h_sdram0` continuously out of reset, relying on the wrapper's Avalon quiesce + 7-slave low-bus sequential write-commit barrier reads + DDR dirty-bank drain + L1 cache invalidation to drain every path cleanly before resetting the core, `ingrid_uart`, `ingrid_clint`, `ingrid_plic`, `ingrid_hdmi` (IRQs only), `ingrid_mailbox`, and `ingrid_cache_ctrl` (`soft_reset`).

---

## 3. Shared BRAM (`onchip_memory2_0`, 32 KiB) & Direct DDR3 (`f2h_sdram0`, 64 MiB)

`onchip_memory2_0` (`altera_avalon_onchip_memory2`) is a **32 KiB** Cyclone V M10K true dual-port RAM configured in `platform/ghrd/soc_system.qsys` with:

- `dataWidth = 64`, `dualPort = true`, `singleClockOperation = true` (clocked by 50 MHz `clk_0.clk`, reset by `clk_0.clk_reset`),
- `slave1Latency = 1`, `slave2Latency = 1`, `readDuringWriteMode = OLD_DATA`,
- `initMemContent = true`: the Ninja QSys build populates `soc_system_onchip_memory2_0.hex` from the linked Zig bootloader (`build/sw/bootloader/bootloader.bin` via `sw/tools/bin2hex.py --format intel-hex --word-bytes 8 --pad-words 4096`).

| Port / Interface | Master | Address Window | Clock Crossing |
|---|---|---|---|
| `onchip_memory2_0.s1` | `mm_bridge_0.m0` (HPS LW bridge, 32-bit adapted to 64-bit) | LW `0x0002_0000`–`0x0002_7FFF` (HPS physical `0xFF22_0000`–`0xFF22_7FFF`, UIO `ghrd-bram`) | Native 50 MHz |
| `onchip_memory2_0.s2` | `ingrid_spade_core.avm` (64-bit) | Core `0x0000_0000`–`0x0000_7FFF` (uncached) | QSys `core_pll`↔`clk_0` Avalon-MM handshake clock crosser |
| `hps_0.f2h_sdram0_data` | `ingrid_spade_core.avm_ddr` (256-bit WORDS, direct 1:1; `f2sdram_only_master` removed) | Core `0x8000_0000`–`0x83FF_FFFF` ↔ HPS physical `0x3000_0000`–`0x33FF_FFFF` (64 MiB, UIO `ingrid-ddr`) | `f2h_sdram0_clock = core_pll.outclk0` (hard SDRAM controller CDC) |

Memory partitioning (authoritative in `build.py`):
- **BRAM Boot (`0x00000`–`0x03FFF`, 16 KiB):** bootloader image + stack (`BOOT_STACK_TOP = 0x04000`).
- **BRAM Reserved (`0x04000`–`0x07FFF`, 16 KiB):** 64 B `HANDOFF` (`0x04000`), 64 B `RESULT` (`0x04040`), and 12 KiB bidirectional IPC v2 window (`0x05000`–`0x07FFF`).
- **DDR3 Payload / Main Memory (`0x8000_0000`–`0x83FF_FFFF`, 64 MiB):** HPS-staged soft-core executable images, Zig kernel image, ~63.9 MiB heap, stack guard, and stack.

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
  - **HPS→Core (`irq`):** `irq = pending` (50 MHz level) → `mailbox_irq_crosser` (`altera_irq_clock_crosser`) → `ingrid_plic` Source 1 (`irq_sources[0]`).
  - **Core→HPS (`irq_hps`):** `irq_hps = hps_pending` (50 MHz level) → `hps_0.f2h_irq0[3]` (Cyclone V GIC SPI 43 / GIC ID 75, active-high level, Linux UIO `ingrid-mbox`). See [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md).

### C. Fabric Avalon-MM UART (`ingrid_uart`)

- **Files:** `src/uart.spade`, `src/avalon_mm.spade`, `src/util.spade`, `platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv`, `ingrid_uart_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (80 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (256 B span, `readLatency = 0` same-edge `s_readdatavalid`, backpressures `s_waitrequest` only on `DATA` lane-0 write when TX FIFO is full or during `rst`), core base `0x0002_0100`. Accepts synchronous `soft_reset` from `ingrid_spade_core.uart_soft_reset` (`rst = reset | soft_reset`). The Spade side uses the shared reversed `AvalonSlaveMM` bundle locally and keeps its exported flat `s_*` ports unchanged (including `baud_divisor`); the QSys wrapper continues to zero-extend the local 8-bit address to the Spade-side 32-bit `s_address` and bind `baud_divisor`.
- **Registers (lane 0):** `0x00 DATA` (RW TX push / RX pop), `0x08 STATUS` (RO `RX_READY`, `TX_SPACE`, `TX_IDLE`, sticky `RX_OVERRUN`, sticky `FRAME_ERROR`), `0x10 IRQ_ENABLE`, `0x18 IRQ_PENDING`, `0x20 IRQ_CLEAR` (W1C bits 1/2).
- **Serial & IRQ:** Depth-8 TX/RX FIFOs (`sync_fifo::<uint<8>, 8>`), fixed 8N1 LSB-first, 16× RX oversampling with `baud_divisor` bound at `ingrid_uart_wrapper` from `ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR` (43 at 80 MHz → ~116,279 baud, +0.94% error). Exported on DE10-Nano Arduino pins `FABRIC_UART_TX = PIN_AG13` (D0/RX) and `FABRIC_UART_RX = PIN_AG10` (D2, weak pull-up ON). `irq_sender` connects directly to `ingrid_plic` Source 2 (`irq_sources[1]`). See [Fabric Avalon-MM UART](../features/fabric-uart.md).

### D. Core-Local Interruptor (`ingrid_clint`)

- **Files:** `src/clint.spade`, `src/avalon_mm.spade`, `platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv`, `ingrid_clint_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (80 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (256 B span, `readLatency = 0` same-edge `s_readdatavalid`, zero stalls after reset), core base `0x0002_0200`. Accepts synchronous `soft_reset` from `ingrid_spade_core.clint_soft_reset` (`rst = reset | soft_reset`). The Spade side uses the shared reversed `AvalonSlaveMM` bundle locally without changing the exported flat `s_*` ports; the QSys wrapper continues to zero-extend the local 8-bit address to the Spade-side 32-bit `s_address`.
- **Registers:** `0x00 MSIP` (RW bit 0, reset `0`), `0x08 MTIME` (RW 64-bit counter incrementing `+1` per `core_pll` tick; byte-enabled writes take priority over `+1`), `0x10 MTIMECMP` (RW 64-bit threshold, reset `0xFFFF_FFFF_FFFF_FFFF`).
- **IRQs:** Synchronous `core_pll` conduits `irq_software = msip && !rst` and `irq_timer = (mtime >= mtimecmp) && !rst` wired directly to `ingrid_spade_core`. See [Core-Local Interruptor (CLINT)](../features/clint.md).

### E. Dual-Clock Cache & DDR Control (`ingrid_cache_ctrl`)

- **Files:** `platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv`, `ingrid_cache_ctrl_hw.tcl`, `platform/ghrd/ip/ingrid_cache_ctrl/README.md`
- **Clock / Bus:** Dual-clock slave keeping `mm_bridge_0` single-clock `clk_0` with zero QSys clock crossers:
  - **Core `s0` (`core_pll`):** 64-bit SYMBOLS, 256 B span at `0x0002_0300`, latency 0.
  - **HPS `s1` (`clk_0`):** 32-bit SYMBOLS, 256 B span at LW `0x0000_9000` (HPS physical `0xFF20_9000`, 4 KiB UIO page `ingrid-cache`), latency 1, no `waitrequest`.
- **CDC & Registers:** Internal 4-phase toggle CDC crosses HPS `CMD` (`DRAIN`, `INVAL_ALL`, `DRAIN_FORCE`) and `ERR_CLEAR` into `clk_core`, while an atomic 4-phase 64-bit snapshot bridge returns `STATUS` (`BUSY`, `DRAIN_DONE`, `INVAL_DONE`, `DDR_DIRTY`, `ERR_*`, `DIRTY_BANK_MASK[7:0]`, `MAINT_EPOCH[63:32]`) to `clk_hps` without torn reads. `CAPS` honestly reports `HAS_CACHE_STORAGE = 1`, `SIZE_KIB = 16`, `WAYS = 1`, `HAS_WRITEBACK = 0` (`0x1A01_0010_050F_0001`). Accepts `soft_reset` from `ingrid_spade_core.cache_ctrl_soft_reset` while keeping `s1` reads live. See [DDR3 Main Memory & Unified L1 Cache](../features/ddr3-and-l1-cache.md) and the generated [Platform Map Reference](../architecture/generated-platform-map.md).

### F. Platform-Level Interrupt Controller (`ingrid_plic`)

- **Files:** `src/plic.spade`, `platform/ghrd/ip/ingrid_plic/ingrid_plic_wrapper.sv`, `ingrid_plic_hw.tcl`
- **Clock / Bus:** Native `core_pll.outclk0` (80 MHz default), core-only 64-bit SYMBOLS Avalon-MM slave (4 MiB NAPOT span `0x0C00_0000`–`0x0C3F_FFFF`, 22-bit local byte address, `readLatency = 0` same-edge `s_readdatavalid`, zero stalls after reset). Accepts synchronous `soft_reset` from `ingrid_spade_core.plic_soft_reset`.
- **Sources & Contexts:** `sifive,plic-1.0.0` compatible with 4 level-sensitive interrupt sources (Source 1 = `mailbox_irq_crosser.sender`, Source 2 = `ingrid_uart.irq_sender`, Sources 3–4 spare) and 2 contexts (Context 0 → `irq_m_external` / `mip.MEIP`, Context 1 → `irq_s_external` / `mip.SEIP`). See [Platform-Level Interrupt Controller (PLIC)](../features/plic.md).

---

## 5. Declarative Map Generation and Vertical-Slice Simulation

- **Single source of truth (`build.py` → `pybuild.mapgen` & `pybuild.qsys_stage`):** `PlatformMapConfig` in `build.py` declares `core_clock_hz` (80 MHz default), the verified `f2h_irq0[3]` HPS IRQ mapping, and all peripheral/bring-up/cache-control maps, generating `ingrid_bringup_map_pkg.sv`, `ingrid_mbox_map_pkg.sv`, `ingrid_uart_map_pkg.sv` (including `INGRID_UART_BAUD_DIVISOR`), `ingrid_clint_map_pkg.sv` (including `INGRID_CLINT_TICK_HZ`), `ingrid_cache_ctrl_map_pkg.sv`, `ingrid_hdmi_map_pkg.sv`, and `ingrid_platform.{h,ld,rs,zig,json}` under `build/generated/`. During QSys staging, Ninja patches `core_pll.gui_output_clock_frequency0` in the staged `build/ghrd/soc_system.qsys` via `pybuild.qsys_stage` and copies the generated SystemVerilog map packages into `build/ghrd/ip/ingrid_*/` before `qsys-generate` runs.
- **Simplified two-clock boot slice (`sim/bringup/ingrid_boot_slice_sim.sv`):** instantiates `ingrid_spade_core_wrapper` (real `ingrid_spade_core` + `ingrid_cache_l1_v0`), `ingrid_bringup`, `ingrid_mailbox`, `ingrid_uart_wrapper`, `ingrid_clint_wrapper`, and `ingrid_cache_ctrl` across independent `clk40` and `clk50` clocks with a 3-stage `clk40` model of `altera_irq_clock_crosser`, exercising full bootloader→payload handoff, core-to-HPS `irq_hps` notifications (boot-ready, accept, reject, `PAYLOAD_ACTIVE`, unsolicited payload), DDR3/L1/`Zicbom`/`Zifencei`/`PAUSE` coherence, multi-run warm restarts, UART IRQ echo, and CLINT timer/software interrupts under Verilator and Questa.
- **Real QSys interconnect & clock-crosser restart torture bench (`sim/bringup/ingrid_restart_qsys_sim.sv`):** instantiates the actual generated `soc_system_mm_interconnect_0` (with all four `altera_avalon_st_handshake_clock_crosser` instances) and `altera_irq_clock_crosser` to stress-test posted-write draining, Avalon-MM command stability during stalls, stalled-target fault injection, multi-clock-phase/multi-seed consecutive warm restarts, and zero late writes / phantom tokens under Verilator and Questa. Live DE10-Nano hardware verification of both UIO SPI 43 interrupts and repeatable warm core restart (`--hold` and `--auto-resume`, with FPGA configuration performed manually over JTAG) is recorded in [31-hps-uio-irq-and-warm-restart-bringup.md](../history/bringup-log/31-hps-uio-irq-and-warm-restart-bringup.md); stalled-target watchdog fault recovery remains simulation-only, and fabric UART RX board validation, dedicated live RV64M/CLINT runs, and Rust-controlled FPGA programming remain pending.

---

## Related Pages

- [Ingrid Core Overview](./index.md)
- [Unified Memory Model, PMAs, Ordering & Coherence](../architecture/memory-model-and-coherence.md)
- [Avalon-MM Memory Unit](./avalon-memory-unit.md)
- [Machine/Supervisor/User CSRs, Exceptions, PMP, and Interrupts](./csr-and-traps.md)
- [HPS-Controlled Boot and Mailbox Handoff](../features/hps-boot-handoff.md)
- [DDR3 Main Memory & Unified L1 Cache](../features/ddr3-and-l1-cache.md)
- [Fabric Avalon-MM UART and DE10-Nano Wiring](../features/fabric-uart.md)
- [Core-Local Interruptor (CLINT)](../features/clint.md)
