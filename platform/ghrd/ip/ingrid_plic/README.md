# ingrid_plic

Platform Designer component: standard RISC-V / SiFive PLIC (`sifive,plic-1.0.0` /
`riscv,plic0`) for Ingrid's single-hart RV64 core in the `core_pll` clock domain.

## Files

| File | Role |
|---|---|
| `ingrid_plic_hw.tcl` | QSys component metadata: `s0` 64-bit `SYMBOLS` Avalon-MM slave (4 MiB NAPOT span, 22-bit byte address, read latency 0), 4-input `irq_receiver` (`INDIVIDUAL_REQUESTS`), `irq_m_external` / `irq_s_external` conduits, and `soft_reset` conduit. |
| `ingrid_plic_wrapper.sv` | Platform Designer wrapper instantiating the Swim-generated Spade entity `ingrid_plic` (`src/plic.spade`). |

## Hardware Contract

- **Base address / span:** `0x0C00_0000`, span `0x0040_0000` (4 MiB NAPOT, 22-bit local byte address).
- **64-bit Avalon-MM slave with dual 32-bit lane decode:** OpenSBI, Linux, and Zig issue 32-bit `lw`/`sw` accesses on 4-byte-aligned PLIC offsets (`+0x0`, `+0x4`). Each 8-byte word decodes both 32-bit halves independently via `s_byteenable`:
  - `s_byteenable[3:0] != 0` selects the 32-bit register at `s_address & ~7` in `s_readdata[31:0]` / `s_writedata[31:0]`.
  - `s_byteenable[7:4] != 0` selects the 32-bit register at `(s_address & ~7) + 4` in `s_readdata[63:32]` / `s_writedata[63:32]`.
  - Read latency is 0 cycles (`s_readdatavalid = read_accepted`) with zero wait states when `!reset && !soft_reset`.
- **Interrupt sources (`N = 4`, active-high level-triggered in `core_pll`):**
  - Source `0`: reserved / hardwired `0`
  - Source `1` (`irq_sources[0]`): `ingrid_mailbox` (crossed into `core_pll` by QSys `altera_irq_clock_crosser`)
  - Source `2` (`irq_sources[1]`): `ingrid_uart`
  - Sources `3..4` (`irq_sources[2..3]`): spare
- **Contexts (`2`):**
  - Context `0` (Hart 0 M-mode) -> `irq_m_external`
  - Context `1` (Hart 0 S-mode) -> `irq_s_external`
- **Priorities & thresholds:** 3-bit (`0..7`); `0` disables a source, `1..7` are active priorities, ties break to the lowest source ID, and a source is eligible only when `prio[id] > threshold[ctx]`.

## Register Map (32-bit registers)

| Offset | Register | Access | Reset | Bits |
|---|---|---|---|---|
| `0x00_0000` | `PRIORITY[0]` | RO | `0` | Hardwired `0` |
| `0x00_0004` + `4*(id-1)` | `PRIORITY[1..4]` | R/W | `0` | `[2:0]` source priority (`0..7`) |
| `0x00_1000` | `PENDING` | RO | `0` | `[4:1]` = `irq_in[id-1] && !claimed[id-1]`, bit `0` = `0` |
| `0x00_2000` | `ENABLE[0]` (M) | R/W | `0` | `[4:1]` per-source enable for Context 0, bit `0` = `0` |
| `0x00_2080` | `ENABLE[1]` (S) | R/W | `0` | `[4:1]` per-source enable for Context 1, bit `0` = `0` |
| `0x20_0000` | `THRESHOLD[0]` (M) | R/W | `0` | `[2:0]` priority threshold for Context 0 |
| `0x20_0004` | `CLAIM/COMPLETE[0]` (M) | R/W | `0` | Read claims highest-priority eligible ID (`0` if none); write completes enabled ID |
| `0x20_1000` | `THRESHOLD[1]` (S) | R/W | `0` | `[2:0]` priority threshold for Context 1 |
| `0x20_1004` | `CLAIM/COMPLETE[1]` (S) | R/W | `0` | Read claims highest-priority eligible ID (`0` if none); write completes enabled ID |

Unimplemented offsets read `0` and ignore writes without stalling. Asserting `soft_reset` synchronously clears all priorities, enables, thresholds, and `claimed` flops while stalling bus commands and deasserting both interrupt outputs.

## Verification

Standalone Verilator cocotb contract suite: `sim/test/test_spade_plic.py`.

```sh
ninja -f build/build.ninja build/test/ingrid_plic-verilator-test_spade_plic.stamp
```
