# ingrid_mailbox

Platform Designer component: the HPS <-> RISC-V core boot doorbell mailbox
for the first HPS-controlled boot milestone.

The software-visible contract is `docs/19-hps-boot-handoff.md` §4 (register
map, shadow/doorbell protocol, seq-checked ACK, sticky diagnostics, level
IRQ). Do not change register offsets or semantics here without changing that
document first.

## Files

| File | Role |
|---|---|
| `ingrid_mailbox_hw.tcl` | Qsys component metadata: the fixed port list and Avalon interface properties (`s0` 64-bit WORDS, `s1` 32-bit SYMBOLS, core-facing level `irq`, HPS-facing level `irq_hps` wired to `hps_0.f2h_irq0[3]`, and `soft_reset` conduit driven by `ingrid_bringup.mbox_soft_rst`). |
| `ingrid_mailbox.sv` | The RTL implementation (this directory). |
| `ingrid_mbox_map_pkg.sv` | **Generated** (`pybuild.mapgen` from `build.py`) into `build/generated/` and copied next to this component by the Ninja `QSYS_BASELINE` edge. Never edit a copy. |

## Structure of `ingrid_mailbox.sv`

The module is deliberately split so the protocol can be substituted without
touching the Avalon decode:

1. **Address decode** (`REG_*` locals, `s1_index`/`s1_high`, `merge_bytes`)
   maps the two views onto 64-bit registers: the core address *is* the word
   index; the HPS view decodes `s1_address[7:3]` + half `s1_address[2]`.
2. **Read muxes** (`always_comb`) select ID/CAPS (including `CAPS` bit 21
   `hps_notify`), shadow registers (core) or staging registers (HPS),
   IRQ_STATUS, CORE_STATUS, DOORBELL_COUNT, and `HPS_NOTIFY` (`0x58`).
3. **The register file / state machine** (the `always_ff` block): staging +
   shadow registers, DOORBELL accept/refuse, seq-checked ACK, the W1C
   diagnostics, `CORE_STATUS`, `DOORBELL_COUNT`, `HPS_NOTIFY` (`hps_pending` +
   32-bit monotonic `hps_notify_count`), `soft_reset` handling, and the
   registered one-cycle read path.

This is the extension point named in docs/19 §11 ("Replace the mailbox state
machine"). To substitute a richer controller, keep items 1-2 and the
software-visible registers and rewrite item 3; `irq` must stay the level
PENDING flag because the core wrapper synchronizes exactly that signal into
the core clock domain, and `irq_hps` must stay driven directly from the
glitch-free `hps_pending` flip-flop because it feeds `hps_0.f2h_irq0[3]`
(active-high level GIC SPI `43`).

## Implementation notes

- Reads have exactly one-cycle latency with no `readdatavalid`; the
  registered read data holds between reads. Writes commit on the accepted
  edge and merge the byte-enabled lanes; a write with `byteenable == 0` is
  ignored.
- **W1C rule** for `IRQ_STATUS`: OVERRUN/ACK_ERROR live in the low word and
  are considered written when the write targets the low word and
  `s1_byteenable[0]` is set; with that, `writedata[1]` clears OVERRUN and
  `writedata[2]` clears ACK_ERROR. Writes that do not enable that byte, or
  that target the high word, have no effect.
- **`HPS_NOTIFY` (`0x58`) and `irq_hps`:**
  - Layout: bit `0` = `hps_pending` (drives `output logic irq_hps` directly from
    the flip-flop, zero combinational glitches), bits `[31:1]` = `0`, bits
    `[63:32]` = 32-bit monotonic `hps_notify_count` (wrapping RO counter).
    `CAPS` bit 21 (`MBOX_CAPS_HPS_NOTIFY_BIT`) advertises support.
  - Core `s0` writes with `s0_byteenable[0] && s0_writedata[0]` set
    `hps_pending <= 1'b1` and increment `hps_notify_count` (W1S; writing `0` or
    high bytes has no effect).
  - HPS `s1` writes to the low word (`!s1_high`) with
    `s1_byteenable[0] && s1_writedata[0]` clear `hps_pending <= 1'b0` (W1C;
    never alters `hps_notify_count`; high-word writes, `byteenable[0] == 0`,
    and `writedata[0] == 0` are ignored).
  - **Simultaneous set/clear race:** if the core W1S and HPS W1C occur on the
    same `clk_0` rising edge, **core set wins** (`hps_pending` stays `1` and
    `hps_notify_count` increments), guaranteeing zero lost notifications.
- **Synchronous `soft_reset` (warm core restart):** `input wire logic
  soft_reset` (active-high, `clk_0` domain, driven by
  `ingrid_bringup.mbox_soft_rst`) clears all protocol state (`PENDING`/`irq`,
  `OVERRUN`, `ACK_ERROR`, `CORE_STATUS`, staging/shadow registers,
  `DOORBELL_COUNT`, `hps_pending`/`irq_hps`, and `hps_notify_count`) and
  suppresses both `s0` and `s1` writes while asserted. **`s1` reads remain
  live** during `soft_reset`, returning valid `ID`/`CAPS` and immediate `0` for
  cleared protocol registers so HPS MMIO accesses never hang or return stale
  bus data.
- The input ports carry an explicit `wire` net type (`input wire logic`):
  under `` `default_nettype none `` Questa's `vlog` treats a bare
  `input logic` port as an implicit net and fails with vlog-2892.
- All state is in one clock domain (`clk_0`); hard `reset` is a synchronous
  active-high reset that clears everything including `irq`, `irq_hps`, and the
  registered read outputs.

## Verification

Focused cocotb suite: `sim/test/test_ingrid_mailbox.py` (covers reset values,
staging round-trip/byte enables, shadow isolation, doorbell accept, refused
doorbell/OVERRUN, seq-checked ACK/ACK_ERROR, W1C byteenable rules, re-staging
while pending, CORE_STATUS ownership, one-cycle reads/unmapped offsets, reset
while pending, level `irq`, `HPS_NOTIFY` W1S/W1C/counter/same-edge core-wins
race/byte-enable & high-word immunity, `CAPS` bit 21, and `soft_reset`
clearing + live `s1` reads).

```sh
ninja -f build/build.ninja build/test/ingrid_mailbox-verilator.stamp
ninja -f build/build.ninja build/test/ingrid_mailbox-questa.stamp
```

Integration: the block is instantiated by `sim/bringup/ingrid_boot_slice_sim.sv`
(`sim/test/test_ingrid_boot_slice.py`) and by the real-QSys-interconnect warm
restart torture bench `sim/bringup/ingrid_restart_qsys_sim.sv`
(`sim/test/test_ingrid_restart_torture.py`).
