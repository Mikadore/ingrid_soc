# Fabric UART verification

The final UART contract is in [docs/features/fabric-uart.md](../../docs/features/fabric-uart.md);
`src/uart.spade` is the implementation and `ingrid_uart` is the generated
Spade entity. This directory documents the original test-side work; the
active test files live in `sim/test/`:

- `sim/test/uart_contract.py` — authoritative register/bitfield constants,
  generated `INGRID_UART_BAUD_DIVISOR` (27 @ 50 MHz default) / 16× oversampling
  timing, TX frame sampler and RX frame driver.
- `sim/test/uart_avmm_bfm.py` — generic single-beat Avalon-MM master BFM
  (request-bundle holding, waitrequest, readdatavalid 0..N latency).
- `sim/test/test_uart_avmm.py` — UART cocotb suite wired through
  `SimConfig.spade_tests` as `test_uart_avmm` / fileset `ingrid_uart`
  (`build/spade.sv`). Covered: reset values, register access and lane
  gating, unsupported offsets, TX framing, TX FIFO ordering and full-FIFO
  waitrequest backpressure, reset during TX, RX FIFO ordering, empty DATA
  reads, RX overrun discard/sticky clear, and `IRQ_ENABLE`/`IRQ_PENDING`/
  `IRQ_CLEAR`/`irq_uart` for RX-ready, overrun and frame-error sources.
- `sim/test/test_uart_avmm_bfm_smoke.py` — harness validation of the BFM
  against `rtl/avalon_mm_fixture.sv`; it is deliberately not part of the
  UART suite.
- `sim/test/test_ingrid_uart_irq.py` — boot-slice integration test for
  simultaneous mailbox + UART external IRQs through the combined
  `irq_external` vector and the modeled Platform Designer IRQ clock crosser.

Run the standalone suite with:

```bash
uv run ingrid test spade --sim verilator
# or targeted:
uv run python -m pybuild.sim.runner --root . --sim verilator \
    --dut ingrid_uart --test-module test_uart_avmm
```

See [docs/features/fabric-uart.md](../../docs/features/fabric-uart.md) for the
DE10-Nano Arduino D0/RX (`PIN_AG13`) and D2 (`PIN_AG10`) header pins, Pi Zero
2 W wiring, and live hardware verification status.
