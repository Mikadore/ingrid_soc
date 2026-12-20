# Dual-port RAM Quartus inference experiment (Cyclone V, M10K)

Isolated experiment, no production build flow involvement. It answers one
question: does the portable behavioral `ingrid_dpram` (`src/rtl/ingrid/`)
map to Cyclone V M10K blocks in Quartus Prime Lite 25.1std, and if not,
which part of its contract blocks inference?

Reproduce (vendor tools on PATH, scratch project in ignored `build/`):

```bash
source toolchain/env-quartus.sh
quartus_sh -t experiments/dpram-synth/synth.tcl "$(pwd -P)"
grep -E "Total block memory bits|Total registers" build/synth-dpram/dpram_synth.map.summary
```

The bisect matrix below was produced by changing `TOP_LEVEL_ENTITY` +
the source-file line in `synth.tcl` to the matching `dpram_variant*_top.sv`
in `rtl/`. Analysis & Synthesis reports are per-run under
`build/synth-dpram/` (regenerated, not checked in).

## Result matrix

All runs: Quartus Prime Lite 25.1std Build 1129, Cyclone V
`5CSEBA6U23I7` (the DE10-Nano device), 256 x 64-bit words unless noted.
"uninferred" = mapped to ALUTs/registers, 0 block memory bits.

| # | Shape | Same-port RDW | Byte enables | Verdict |
|---|---|---|---|---|
| prod | true dual port (ingrid_dpram contract) | read-first | yes | **uninferred** (16512 regs, no message) |
| 1 | TDP, one write process + gated reads | read-first | yes | uninferred, Info 276009 unsupported RDW |
| 2 | minimal TDP | read-first | no | uninferred, Info 276009 unsupported RDW |
| 3 | Intel TDP template shape | read-first | no | uninferred, Info 276009 unsupported RDW |
| 4 | writes in one process, reads separate | read-first | no | uninferred (no RAM recognition at all) |
| 5 | simple dual port (write A, read B) | n/a | no | **M10K inferred**: 16384 bits, `DUAL_PORT`, `MIXED_PORTS=OLD_DATA` |
| 6 | single port, write+read | read-first | no | **M10K inferred**: 16384 bits, mapped as `DUAL_PORT` with `MIXED_PORTS=OLD_DATA` (the same-port old-data is realized on the *other* hardware port) |
| 8 | TDP, per-port write + read processes | read-first | no | uninferred, Info 276009 unsupported RDW |
| 9 | TDP, write-first (write-through) | new-data | no | **M10K inferred**: `BIDIR_DUAL_PORT`, `MIXED_PORTS=OLD_DATA`, `PORT_A/B=NEW_DATA_NO_NBE_READ` |
| 10 | TDP, byte enables nested with write-through | new-data | yes | Quartus front-end error (10028 multiple constant drivers) |
| 11 | TDP, byte enables, muxed write-through | new-data | yes | uninferred (16512 regs, no message) |
| 12 | SDP 64-bit, byte enables | n/a | yes | uninferred (16448 regs, no message) |
| 13 | SDP 32-bit, byte enables | n/a | yes | uninferred (16416 regs, no message) |
| 14 | SDP 32-bit, byte enables, exact template shape | n/a | yes | uninferred (16416 regs, no message) |

## Findings

1. **The contracted read-first TDP does not infer M10K.** Any true dual
   port shape whose port reads the word it also writes as *old data*
   (read-first) is rejected with Info 276009 "unsupported read-during-write
   behavior". The inferred `altsyncram` parameter settings from the
   successful variants show why: `READ_DURING_WRITE_MODE_PORT_A/B` is
   `NEW_DATA_NO_NBE_READ` -- Cyclone V M10K returns **new** data on a
   same-port read-during-write. Old-data same-port RDW is only realizable
   when the read rides the *other* hardware port (variants 5/6), which a
   true dual-port RAM cannot do for both ports.
2. **Byte-enable inference did not happen in any tested shape** (TDP or
   SDP, 32-bit or 64-bit, including the documented bare-template shape),
   so the byte-enable contract is an independent blocker for M10K in this
   toolchain. Quartus emits no reason for these (silent non-recognition).
3. Write-first (new-data) TDP *does* infer `BIDIR_DUAL_PORT` cleanly
   (variant 9) -- that is the shape M10K hardware supports, but it is a
   different read-during-write contract than this RAM's simulation
   contract.

Consequently `ingrid_dpram` keeps its portable, simulator-faithful
behavioral implementation, and FPGA RAM inference is **not verified**:
mapping the contracted RAM to M10K on Cyclone V needs an explicit future
decision (see docs/11-dpram.md) -- e.g. a Cyclone V-specific wrapper that
changes the same-port RDW mode and/or drops byte enables to 32-bit
sub-blocks, or vendor IP -- and must not be assumed by the HPS wrapper
work. A synthesis result is not functional verification either way.
