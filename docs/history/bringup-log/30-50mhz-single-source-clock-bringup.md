# 30 — 50 MHz single-source core clock timing & DE10-Nano bring-up

Status date: 2026-12-30. Branch: `codex/single-source-core-clock` (at `83d21e3`).

This document records the first full Quartus post-fit timing verification and
live DE10-Nano + Raspberry Pi Zero 2 W hardware bring-up of:

- **Single-source core clock configuration** (`PlatformMapConfig.core_clock_hz = 50_000_000`
  in `build.py`), keeping `core_pll` and all `clk_0`↔`core_pll` CDC boundaries
  intact so future frequency changes stay one-line edits;
- **Automated QSys PLL staging** (`pybuild/qsys_stage.py`) patching
  `core_pll.gui_output_clock_frequency0` in the staged `build/ghrd/soc_system.qsys`
  from `build/generated/ingrid_platform.json`;
- **Frequency-agnostic fabric UART (`src/uart.spade`)** taking a `baud_divisor: uint<16>`
  port bound at `ingrid_uart_wrapper.sv` to the build-generated
  `ingrid_uart_map_pkg::INGRID_UART_BAUD_DIVISOR` (`27` at 50 MHz → `115,740.74`
  baud, `+0.47%` error vs 115200 nominal);
- **Full RV64IM + M-mode + CLINT + parameterized UART** bitstream compiled and
  executed at **50 MHz** on live DE10-Nano hardware.

## 1. Post-fit Quartus timing and utilization (50 MHz target)

Compiled with Quartus Prime Lite **25.1std.0 Build 1129**, device
**5CSEBA6U23I7**, default fitter seed 1, via
`ninja -f build/build.ninja platform-generate ghrd-bitstream` followed by
`quartus_sta -t ../../experiments/core_paths.tcl DE10_NANO_SoC_GHRD`:

| Metric | Value | Notes |
|---|---|---|
| Core clock (`core_pll.outclk0`) | **50.0 MHz** (`20.000 ns` period) | `u0\|core_pll\|...\|divclk` |
| Reported / restricted Fmax (Slow 1100mV 100°C) | **58.20 MHz** | — |
| Reported / restricted Fmax (Slow 1100mV -40°C) | **58.15 MHz** | — |
| Core worst setup slack (Slow 100°C) | **`+2.818 ns`** (`0` violated, TNS `0.000`) | `ingrid_spade_core\|instruction[25]` → `prepared[0]` (`16.550 ns` data delay) |
| Core worst hold slack (Slow 100°C) | **`+0.358 ns`** (`0` violated, TNS `0.000`) | — |
| `FPGA_CLK1_50` Fmax / slack | **81.87 MHz**, `+7.785 ns` setup / `+0.314 ns` hold | TNS `0.000` |
| Logic utilization (ALMs) | **7,983 / 41,910 (19%)** | 10,250 total registers |
| Block memory / DSPs / PLLs | **1,051,392 / 5,662,720 bits (19%)**, **9 / 112 DSPs (8%)**, **1 / 6 PLLs (17%)** | DSP blocks reflect RV64M multiplier |

These are single-seed post-fit Timing Analyzer measurements. The baseline GHRD
hard-macro `hps_sdram_pll -> HPS_DDR3_DQ` I/O check in the DDR report is
unchanged and unrelated to the FPGA fabric clocks.

## 2. Tested artifacts and live DE10-Nano + Pi Zero run

| Artifact / Host | Details | Checksum / Identifier |
|---|---|---|
| Programmed 50 MHz GHRD SOF | `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` (7.2 MB, `core_pll = 50.0 MHz`, `INGRID_UART_BAUD_DIVISOR = 27`, RV64IM + CLINT) | SHA-256 `a0e45a7d69355c4298f2df95dfd8d10f226294a9cccc89f08994b30bb013948a`, Quartus checksum `0x048FE7A4` |
| Rust HPS CLI | `build/hps/ingrid-hps` (static ARMv7 musl) | Deployed to `de10nano:/tmp/ingrid-hps` |
| Zig UART payload | `build/sw/uart-payload/uart-payload.bin` (657 B) | Deployed to `de10nano:/tmp/uart-payload.bin` |
| DE10-Nano (`de10nano`) | `Linux ingrid-de10 6.18.68 #16 SMP armv7l` | JTAG `DE-SoC [3-1]`, `@2` `5CSEBA6U23` (`0x02D020DD`) |
| Raspberry Pi Zero 2 W (`pi-zero`) | `Linux pi-zero 6.18.65+rpt-rpi-v8 aarch64` | `/dev/serial0 -> ttyS0` (`GPIO14=TXD1`, `GPIO15=RXD1`), 115200 8N1 raw |

Explicit JTAG programming (`quartus_pgm -c "DE-SoC [3-1]" -m jtag -o "p;build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof@2"`)
succeeded (`0 errors, 0 warnings`), and no SD card was written.

Observed hardware results:

- **`ghrd bridge enable` / `ghrd status`:** Lightweight bridge enabled,
  `System ID: 0x494e4752`, `Timestamp: 0x6b347ff2`.
- **`core release` / `mbox status`:** `CORE_RELEASED yes`,
  `CORE_STATUS = 0x0000000000000001` (`CORE_READY: yes`, `DOORBELL_COUNT: 0`).
- **`/tmp/ingrid-hps boot run --payload /tmp/uart-payload.bin --seq 1`:**
  - Accepted (`seq 1`, `reason none`), `Handoff: magic 0x494e47524944484f`.
  - `RESULT` area (`0x4040`): magic `0x494e475249444f4b` (`INGRIDOK`), counter
    advancing `0x2cc -> 0x86f6` during the `boot run` poll (`+33,834` vs
    `+29,455` in the earlier 40 MHz run on the same session) and
    `0x99aa -> 0x2c496` across `sleep 0.2` (`+142,060` vs `+125,543` at 40 MHz).
- **Fabric UART TX (`DE10-Nano -> pi-zero` at 50 MHz / divisor 27):**
  `pi-zero:/dev/serial0` captured `494e475249440d0a` (`b'INGRID\r\n'`) cleanly
  at 115200 8N1.
- **Second doorbell (`--seq 2`):** Rejected cleanly as `payload_active (0x6)`
  (`CORE_STATUS: 0x0000000200000621`, `DOORBELL_COUNT: 2`), with the payload
  counter continuing uninterrupted (`0x29cb59`).

## 3. Open observations (unchanged from doc 28)

- **Fabric UART RX echo (`pi-zero -> DE10-Nano`):** Sending `b'Hi50!\r\n'` from
  `pi-zero` still returned `b''` on hardware (same physical RX wiring check
  pending on Pi pin 8 `GPIO14/TXD` → DE10-Nano Arduino D1 `PIN_AF13`; Verilator
  `test_ingrid_boot_slice_zig_uart` passes RX-IRQ echo at 50 MHz / divisor 27).
- **Hardware RV64M & CLINT program coverage:** This run verified bootloader,
  mailbox handoff, 50 MHz core execution, and divisor-27 fabric UART TX on the
  RV64IM+CLINT bitstream; dedicated live-board RV64M and CLINT IRQ payloads
  remain a separate follow-up.
