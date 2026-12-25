# 23 — Working Avalon UART and Rust console bring-up

Status: implemented and verified in host tests + Verilator/Questa simulation
on 2026-12-25. **No board run, FPGA programming, reset, or SD-card action was
performed.** Base tree: latest `master` after the timer merge + Rust bring-up
merge (`0b1bccd`).

## 1. UART RTL (`src/uart.spade`)

Replaced the placeholder scaffold with a standalone single-clock Avalon-MM
UART:

- One 40 MHz clock, synchronous active-high `rst`. `s_waitrequest` is high in
  reset; single-beat byte-lane accesses are accepted while out of reset.
- Register map inside one 64-bit Avalon word (offsets 0..7): `THR`/`RBR`
  (`0x00`), `DLL`/`DLH` (`0x00`/`0x01` when `LCR.DLAB`), `IER` (`0x01`),
  `FCR` (`0x02`, write ignored), `LCR` (`0x03`, bit 7 DLAB), `LSR` (`0x05`,
  DR bit 0 / THRE bit 5). Reset: LCR/IER 0, LSR THRE set, DR clear, divisor 22
  (~113.6 kbaud at 40 MHz with 16x oversampling).
- Accepts both standalone/contract accesses (`s_address` low bits = offset and
  `byteenable = 1<<offset`) and core-style word-aligned accesses (`s_address`
  low bits zero, byte lane in `byteenable`). Unsupported offsets ≥ 8 read 0
  and ignore writes.
- Transmit: depth-1 8N1 shifter (start, 8 data LSB-first, stop) with one bit
  period = `16 * divisor` clocks; a THR write while a frame is active is
  ignored; THRE reflects idle. Reset during a frame returns TX idle and LSR
  reset value.
- Receive: two-flop RX synchronizer, start-bit detection, center sampling of
  8 data bits + stop using the same divisor; captured byte sets LSR.DR and is
  read through RBR; reading RBR clears DR.
- Interrupt: `irq_uart` is level high while DR is set and `IER` bit 0 is set;
  reading RBR clears it. Read response is combinational on acceptance
  (latency 0, with `readdatavalid` one cycle), accepted by the BFM and core.

The existing test-suite TX sampler had a latent off-by-one in
`sim/test/uart_contract.py` (`sample_tx_byte` sampled the start bit as data0);
it now samples data/stop centers at `1.5 + i` bit periods. `UART_RTL_AVAILABLE`
is enabled and `ingrid_uart` is wired through `build.py`/`SimConfig` as a
Spade test DUT.

Verilator and Questa results for `test_uart_avmm`: **7 passed, 1 skipped,
0 failed** in both simulators (the skipped case is the FIFO-ordering test,
N/A under the depth-1 design). The testbench also drives `rx` to idle high
before releasing reset so Questa's four-state simulation does not inject X
into the RX synchronizer.

## 2. Core map and boot-slice integration

- `build.py` platform map gained a core-local UART window
  `uart_core_base = 0x20100`, `uart_core_span = 0x100` (after mailbox
  `0x20000..0x200FF`). `pybuild.mapgen` renders `INGRID_UART_BASE/SPAN` into
  the C header, linker fragment, Rust module (`platform::UART_BASE = 0x20100`)
  and JSON view; validation rejects overlap with RAM/mailbox.
- `sim/bringup/ingrid_boot_slice_sim.sv` instantiates the real generated
  `ingrid_uart` on `clk40`/`base_reset` and exposes its core-side Avalon port,
  `tx`, `rx` and `irq_uart`. The cocotb boot-slice responder routes core
  commands in `[0x20100, 0x20108)` to the UART port (holding waitrequest
  across the transaction and returning read data on the following cycle),
  leaving RAM/mailbox behavior unchanged.
- The responder ignores stale core commands while `base_reset` is high and
  boot-slice setup resets before loading images, preventing back-to-back
  cocotb tests from letting the previous test's counter store corrupt the
  next payload.

## 3. Rust console payload

The Rust crate gained optional feature `uart-console` and
`src/console.rs`. The default `rust-payload` remains a UART-free 104-byte
payload; `rust-console` is built separately with `--features uart-console`
into `build/sw/rust-console/ingrid-console.{elf,bin,dis,map,audit.txt}`.

Console behavior (no heap, no IRQ, no `mstatus.MIE` change):

1. `rust_entry` publishes result magic `INGRIDOK` at `0x4040`.
2. Programs UART divisor 6 (~416.7 kbaud) through LCR DLAB alias, sets 8N1.
3. Polls LSR.THRE (`lbu` at `UART_BASE+5`) and writes message bytes to THR
   (`sb` at `UART_BASE+0`) for `RUST UART\n`.
4. Enters the existing `.bss`-backed advancing result counter loop.

Byte accesses map to core Avalon lane enables; the UART decodes the lane
offset from `byteenable` when the address is word-aligned. Polling uses a
volatile load loop (no `core::hint::spin_loop()`), keeping all linked
instructions in the audited RV64I subset.

## 4. Commands and observed results

```bash
toolchain/install-rust.sh
uv run ingrid graph all
ninja -f build/build.ninja register-map bootloader rust-payload rust-console spade
# standalone UART + Rust console simulation
ninja -f build/build.ninja build/test/ingrid_uart-verilator-test_uart_avmm.stamp
ninja -f build/build.ninja \
  build/test/ingrid_boot_slice_sim-verilator-test_ingrid_boot_slice_rust.stamp
```

Observed:

- `rust-console` audit: 194-byte raw image, 44 instructions, `.text`
  `0x8000..0x80b0`, `.bss` 8 bytes zeroed by startup, ISA audit PASS.
  `rust-payload` remains 104 bytes/24 instructions PASS.
- `test_uart_avmm` (Verilator and Questa): `TESTS=8 PASS=7 FAIL=0 SKIP=1`,
  including reset/idle, register/DLAB access, TX framing 0xA5, RX 0xC3
  sampling and RBR readback, THRE/DR status, RX IRQ/RBR clear, back-to-back
  write/reset-during-TX.
- `test_ingrid_boot_slice_rust` (Verilator and Questa): 2/2 tests pass:
  `rust_payload_boots_clears_bss_and_advances_counter` (25,691 ns) and
  `rust_uart_console_boots_and_transmits_line` (268,963 ns test span,
  total 294,654 ns), decoding the real `uart_tx` pin as `RUST UART\n` and
  verifying result magic/counter and UART Avalon commands.
- Existing `test_ingrid_boot_slice` remains 4/4 pass.
- Full `uv run ingrid test spade --sim verilator` and `--sim questa`:
  **15 suites / 105 cases, 0 failures, 1 skip** in both simulators.
- `uv run pytest`: **169 passed, 3 skipped**.

## 5. Hardware scope / remaining work

- No QSys component metadata/wiring for `ingrid_uart`, no HPS bridge window,
  no `tx`/`rx` FPGA pin constraints or external serial transceiver wiring, and
  no board imaging/SOF programming were added. The `qsys-hps-revision-1`
  manual decisions/pin assignments remain separate; hardware bring-up needs
  the UART connected to the core's Avalon interconnect (e.g. as another
  core-side slave) and real serializer pins before a board trial.
- Board run is explicitly authorized-manual only; not performed. Current
  evidence is standalone UART simulation, core boot-slice simulation with
  real RTL + Rust console payload, and host checks.
- `FCR` is accepted/ignored because the design is depth-1 (no FIFO); if a
  FIFO is desired later, revisit status/ordering and the skipped FIFO test.
  Interrupt wiring to the core (`irq_external`/mailbox sharing) remains
  unintegrated; the standalone `irq_uart` pin works in its test.
