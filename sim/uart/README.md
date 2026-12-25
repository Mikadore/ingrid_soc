# UART verification scaffold — contract and implementation

> **Status update (2026-12-25):** `src/uart.spade` now implements the
> standalone 16550-style Avalon-MM UART (single 40 MHz clock, depth-1 TX/RX,
> DLAB divisor, LSR, RX IRQ, 8N1 TX/RX). It is wired into the Spade cocotb
> suite as DUT `ingrid_uart` and `test_uart_avmm.py` is enabled
> (`UART_RTL_AVAILABLE = True`): 7/8 tests pass, with the FIFO-ordering test
> skipped by design. The Rust `rust-console` payload drives it at core
> `platform::UART_BASE` (`0x20100`) in the boot-slice simulation. The
> original "no RTL" notes below are retained as design history; QSys
> component wiring / FPGA pin assignment and board runs remain separate
> manual integration steps.

This directory holds the test side for the Avalon-MM UART peripheral.

## What was inspected

| Topic | Source | Finding |
|---|---|---|
| Timer RTL/test convention | `src/timer.spade`, `sim/test/test_spade_timer.py` | Small entity + cocotb bench wired through `SimConfig.spade_tests`; 40 MHz single clock. |
| Avalon-MM rules | `docs/09-portable-avalon-verification.md`, `rtl/avalon_mm_fixture.sv`, `rtl/ingrid/ingrid_dpram_avalon.sv`, `docs/12-spade-workspace.md` | Single beat, one command at a time; `read`/`write` mutually exclusive; accept on rising edge with `waitrequest == 0`; hold the whole request bundle while stalled; `readdatavalid` is a one-edge data pulse (latency 0..N); sync active-high reset clears protocol state. Core profile is 64-bit data / 8 byte enables / byte address. |
| Simulator flows | `pybuild/sim/runner.py`, `pybuild/ninja/graph.py`, `sim/run_tests.py` | One runner for Verilator and Questa; per-DUT cocotb edges; `uv run ingrid test [smoke\|spade] --sim verilator\|questa`. Questa is license-gated (`SALT_LICENSE_SERVER`). |
| Platform map / serial notes | `docs/10-platform-designer-baseline.md`, `platform/ghrd/soc_system.qsys`, `docs/08-next-stage-sprint.md` | HPS UART0 is HPS I/O (`HPS_UART_RX/TX`, Linux console history), **not** a fabric Avalon UART. The saved GHRD has a vendor `jtag_uart` at H2F-lightweight offset `0x2000`, which is JTAG character I/O with no TX/RX pins. The Ingrid-specific QSys/HPS revision is still a blocked decision; do not invent a base address or IRQ. |
| Software UART usage | `sw/hello/main.c` | A 16550-style *QEMU virt* register layout (THR/IER/FCR/LCR/LSR, divisor via DLAB). It is software for a different board, says "divisor not needed for QEMU/emu", and does not define an FPGA register map, FIFO depth, baud clock, or interrupt wiring. |

**Conclusion:** there is no implemented or documented Avalon UART contract to
derive tests from. Writing register/baud/FIFO/interrupt assertions now would
mean inventing one, which the task forbids.

## Status after contract confirmation

The contract shape above was confirmed by the user. The assertions are now
written in `sim/test/test_uart_avmm.py`, gated by
`uart_contract.UART_RTL_AVAILABLE = False` because the RTL still does not
exist. Details the proposal left to be stated are collected in
`sim/test/uart_contract.py::ASSUMPTIONS` — reset values, unsupported-access
behavior, baud formula/oversampling, depth-1 (no FIFO), the `irq_uart` pin and
its clear sequence, the target core IRQ, and reset-during-TX behavior. Each
must be checked against the RTL before enabling the tests; none is claimed as
implemented behavior.

## Delivered

- `sim/test/uart_avmm_bfm.py` — Avalon-MM master BFM implementing only the
  documented transaction rules. Prefix, reset name and data width are
  parameters because the repository uses three different signal naming
  conventions; no UART-specific value is encoded.
- `sim/test/test_uart_avmm_bfm_smoke.py` — BFM validation against the known
  portable slave `rtl/avalon_mm_fixture.sv`. **This is harness validation,
  not UART coverage.**
- `sim/test/uart_contract.py` — confirmed contract constants, explicit
  assumptions, baud timing helper and serial-bit helpers.
- `sim/test/test_uart_avmm.py` — the eight gated UART cases.

## Proposed *smallest testable contract* (NOT confirmed, NOT implemented)

This is a proposal to unblock tests, not a description of existing RTL. Every
item needs confirmation before the skipped tests can be enabled.

1. **Top / clock / reset:** `ingrid_uart` in `rtl/ingrid/ingrid_uart.sv`, one
   40 MHz fabric clock, synchronous active-high reset. No second clock.
2. **Avalon slave:** `s_address` (byte address), `s_read`, `s_write`,
   `s_writedata`, `s_byteenable`, `s_waitrequest`, `s_readdata`,
   `s_readdatavalid`. 64-bit data / 8 byte enables to match the core profile;
   registers occupy byte offsets `0x00..0x07`, byte lane `i` = byte address
   `i`. Single-beat, `waitrequestAllowance = 0`, read latency 0 or 1 cycle,
   fixed and documented. Simultaneous `read`/`write` is unsupported.
3. **Registers (16550-style, aligned with `sw/hello/main.c`):** `0x00` THR
   (write) / RBR (read), `0x01` IER, `0x02` FCR (write), `0x03` LCR, `0x05`
   LSR; DLAB in LCR bit 7 aliases `0x00`/`0x01` to DLL/DLH. All reset values
   and the exact supported access widths must be stated. Behavior for
   unsupported byteenables and addresses ≥ `0x08` must be stated (suggested:
   ignore the write and return zero on read — but this is a choice, not a
   derived fact).
4. **Baud:** divisor from the 40 MHz clock with an explicit formula and
   oversampling rate; 8N1 is the only proposed format initially. Tests need
   a stated tolerance (e.g. sample centers within ±1 clock of the ideal bit
   center) justified by the implementation's oversampling.
5. **Serial pins:** names, direction, idle level, and bit order (proposed:
   `tx`/`rx`, idle high, LSB first, 1 stop bit).
6. **FIFOs:** depth and status bits, or an explicit statement that there are
   no FIFOs; overrun/underrun behavior.
7. **Interrupts:** output name, level vs pulse, mask, and the exact
   acknowledge sequence; which core IRQ input it feeds (software/timer/
   external) and whether the core-to-UART decode path is in scope.

## Remaining blockers

- UART RTL/HDL top does not exist; there is no DUT to elaborate.
- All seven contract items above are undecided.
- No address decode / interconnect exists between the core and a UART, so
  the current harness can only exercise a standalone UART slave, not the
  core-to-UART path.
- Consequently no UART test was run and no UART pass/fail result is claimed.
