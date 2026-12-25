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
| `ingrid_mailbox_hw.tcl` | Qsys component metadata: the fixed port list and Avalon interface properties (`s0` 64-bit WORDS, `s1` 32-bit SYMBOLS, level `irq`). |
| `ingrid_mailbox.sv` | The RTL implementation (this directory). |
| `ingrid_mbox_map_pkg.sv` | **Generated** (`pybuild.mapgen` from `build.py`) into `build/generated/` and copied next to this component by the Ninja `QSYS_BASELINE` edge. Never edit a copy. |

## Structure of `ingrid_mailbox.sv`

The module is deliberately split so the protocol can be substituted without
touching the Avalon decode:

1. **Address decode** (`REG_*` locals, `s1_index`/`s1_high`, `merge_bytes`)
   maps the two views onto 64-bit registers: the core address *is* the word
   index; the HPS view decodes `s1_address[7:3]` + half `s1_address[2]`.
2. **Read muxes** (`always_comb`) select ID/CAPS, shadow registers (core) or
   staging registers (HPS), IRQ_STATUS, CORE_STATUS, DOORBELL_COUNT.
3. **The register file / state machine** (the `always_ff` block): staging +
   shadow registers, DOORBELL accept/refuse, seq-checked ACK, the W1C
   diagnostics, `CORE_STATUS`, `DOORBELL_COUNT`, and the registered
   one-cycle read path.

This is the extension point named in docs/19 §11 ("Replace the mailbox state
machine"). To substitute a richer controller, keep items 1-2 and the
software-visible registers and rewrite item 3; `irq` must stay the level
PENDING flag because the core wrapper synchronizes exactly that signal into
the 40 MHz core clock domain.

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
- The input ports carry an explicit `wire` net type (`input wire logic`):
  under `` `default_nettype none `` Questa's `vlog` treats a bare
  `input logic` port as an implicit net and fails with vlog-2892.
- All state is in one clock domain; `reset` is a synchronous
  active-high reset that clears everything including `irq`.

## Verification

Focused cocotb suite: `sim/test/test_ingrid_mailbox.py`
(11 tests: reset values, staging round-trip/byte enables, shadow isolation,
doorbell accept, refused doorbell/OVERRUN, seq-checked ACK/ACK_ERROR, W1C
byteenable rule, re-staging while pending, CORE_STATUS ownership, one-cycle
reads/unmapped offsets, reset while pending, level IRQ).

```sh
ninja -f build/build.ninja build/test/ingrid_mailbox-verilator.stamp
ninja -f build/build.ninja build/test/ingrid_mailbox-questa.stamp
```

Integration: the block is instantiated by `sim/bringup/ingrid_boot_slice_sim.sv`
and exercised by `sim/test/test_ingrid_boot_slice.py`.
