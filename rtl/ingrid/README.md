# rtl/ingrid — assembled core RTL (from old-stuff)

RV32I core components assembled from the three previous project iterations in
`old-stuff/` (`ingrid`, `ingrid-new`, `ingsoc`). Structure and naming follow
**ingsoc** (the newest, cleanest iteration); logic is donated by the other two
wherever theirs was more complete. This is component extraction, not a finished
SoC: read the caveats at the bottom before wiring anything up.

The assembled RTL was lint-checked with Verilator 5.054 using both default
settings and `-Wall`, with `ingrid_core` and `ingrid_memory` as tops. See
caveat 10 for the retained `IMPORTSTAR` warning. The RTL uses a conservative
SystemVerilog subset intended to be compatible with Quartus Prime Standard
(no structs in ports, no `unique`/`priority`, no interfaces, no
`always_latch`; packages + enums + plain functions + `$clog2` + indexed part
selects only). Nothing has been functionally simulated or synthesized yet.

## File map and provenance

| File | Lines | Assembled from | State |
|---|---:|---|---|
| `ingrid_pkg.sv` | ~150 | `ingsoc/common.sv` (alu_op_t etc.), extended | assembled; lint-checked, functionally unverified |
| `ingrid_alu.sv` | ~45 | `ingsoc/ingrid_alu.sv`, 1 bug fixed | assembled; lint-checked, functionally unverified |
| `ingrid_regfile.sv` | ~45 | `ingsoc/ingrid_regfile.sv`, 2 bugs fixed | assembled; lint-checked, functionally unverified (see caveat 2) |
| `ingrid_fetch.sv` | ~45 | `ingrid-new/riscv_fetch.sv` reworked + mdl.sv JALR LSB-clear | assembled; lint-checked, functionally unverified |
| `ingrid_branch.sv` | ~30 | mdl.sv branch block, extracted | assembled; lint-checked, functionally unverified |
| `ingrid_decode.sv` | ~290 | `ingrid-new/riscv_decode.sv` structure + mdl.sv control, hardened | assembled; lint-checked, functionally unverified |
| `ingrid_dpram.sv` | ~55 | replaces `ingsoc/ip/bram` (23.1 wizard IP) with inferred RTL | lint-checked; inference/read-during-write unverified (see caveats 1, 6–7) |
| `ingrid_memory.sv` | ~95 | `ingsoc/ingrid_memory.sv` wrapper + NEW sub-word logic | assembled; lint-checked, functionally unverified (see caveats 1, 5, 8) |
| `ingrid_core.sv` | ~190 | fills the empty `ingrid/ingrid/ingrid_core.sv` shell with mdl.sv's datapath | lint-checked; datapath unverified; not integration-ready (see caveat 1) |
| `reference/mdl.sv` | ~295 | `ingrid/mdl.sv` logic unchanged; header/module rename and whitespace cleanup | reference only |
| `reference/riscv_instr_pkg.sv` | ~505 | verbatim `ingsoc/inst.sverilog` (riscv-opcodes generated) | reference only |

**Lint-checked** means the assembled RTL passes Verilator 5.054 `--lint-only`
with default settings and `-Wall`, using both `ingrid_core` and
`ingrid_memory` as tops. This is a lint result only: **no functional tests or
simulation have been run, and Quartus synthesis/inference has not been
verified**. The component labels do not imply functional verification. The
core is not integration-ready with the synchronous RAM until its one-cycle
read latency is handled (caveat 1).

## What was assembled, and how

- **Decoder** (`ingrid_decode`): ingrid-new contributed the shape (field
  slicing, all five immediates computed in parallel, per-opcode case blocks);
  mdl.sv contributed the semantics (the only complete RV32I control unit in
  old-stuff). ingsoc's enum-style control types from `common.sv` are the
  output vocabulary. The decoder recognizes OP, OP-IMM, LOAD, STORE, BRANCH,
  JAL, JALR, LUI, AUIPC, FENCE (explicit NOP), and SYSTEM (flagged, no
  behavior).
- **Core** (`ingrid_core`): the old `ingrid/ingrid/ingrid_core.sv` was an
  *empty shell* with a port list — this fills it. Datapath is mdl.sv's
  single-cycle arrangement, but split into the modules above, with two
  contract changes:
  - the shell's `mem_we`/`mem_byte_en`/pre-aligned-data contract is replaced
    by a single `mem_op` output + raw address/data (sub-word handling now
    lives in exactly one place: the memory side, via `ingrid_pkg` helpers);
  - `WB_PC4` computes return addresses in the writeback mux instead of
    routing the constant 4 through the ALU (mdl.sv's trick).
- **Memory** (`ingrid_memory` + `ingrid_dpram`): ingsoc's wrapper shape (one
  data port with byte enables, one instruction port), but the Quartus 23.1
  `bram` wizard IP is replaced by plain inferred RTL, and the two gaps that
  mdl.sv only wrote TODOs about are finally implemented: store lane
  alignment and load sign/zero-extension (`store_data_align` /
  `load_data_extend` / `byte_en_for` in `ingrid_pkg` — no old iteration had
  working sub-word memory logic).

## Bugs found in the old RTL and fixed here

1. **ingsoc ALU SRA was silently SRL** — `a >>> b[4:0]` on an unsigned `a` is
   a logical shift in SystemVerilog. The old ALU test crashed before ever
   reaching SRA, so this was never caught. Fixed with `$signed(a) >>>`.
2. **ingsoc regfile reset polarity inverted** — `if (!resetn)` gated the
   write path, so in normal operation the else-branch cleared all 32
   registers every cycle, and writes were only possible while reset was
   asserted. Never exercised (ingsoc only ever tested the ALU).
3. **ingsoc regfile returned X for x0 reads** — no zero-mux on the read
   ports. (The older `ingrid/ingrid/ingrid_regfile.sv` had the zero-mux but
   used a `addr-1` packing hack; ingsoc's flat array was kept + mux added.)
4. **ingrid-new decoder syntax errors** (`SUBW,;`, `ADD,;`, `endmodul,e`) —
   that file never compiled; only its correct parts were salvaged.
5. **ingrid-new fetch reset confusion** — "reset is active low" comment over
   an active-high check, plus a PC-parked-at-`-4` hack for its ideal memory.
   Replaced with a clean sync reset and a parameterizable `RESET_ADDR`.
6. **mdl.sv funct7 under-check** — decoding R-type with `{funct7[5],funct3}`
   alone aliases M-extension encodings (funct7 `0000001`) onto ADD/SUB. The
   new decoder checks the full funct7 for OP and for the OP-IMM shifts.

## Caveats / open issues before direct use

Ordered roughly by severity:

1. **The core and the memory cannot be wired together as-is (architecture
   gap).** `ingrid_core` is a single-cycle datapath that expects `instr` and
   `mem_rdata` to be valid in the *same* cycle it presents `pc`/`mem_addr`.
   `ingrid_memory`/`ingrid_dpram` have **one-cycle synchronous read latency**
   (as configured here for FPGA block RAM). The pieces have separate
   interfaces, but the complete system is not yet a bootable system and the
   datapath has not been functionally verified. Needed: a pair of
   fetch/execute pipeline registers (or a combinational fetch model for
   simulation only). This is the deliberate next work item.
2. **Regfile reset may cost area.** The 32x32 array with synchronous clear is
   likely to prevent MLAB/LUTRAM inference and may cost ~1k flip-flops; no
   synthesis report has confirmed the mapping. Dropping the reset (and
   relying on the x0 mux + write gating) is the usual fix; kept for now for
   simulation determinism, revisit at synthesis time.
3. **No trap/CSR support.** ECALL/EBREAK/CSR instructions decode to flags
   (`is_system`, `is_ebreak`) with no behavior; there is no
   `mtvec`/`mepc`/`mstatus`, no interrupt input, and no illegal-instruction
   trap (illegal encodings are silent NOPs by policy). SYSTEM instructions
   have no architectural side effects here and advance to the next PC like a
   NOP; software that requires traps or CSRs will not work. The core is not
   yet a complete runnable system regardless, because of caveat 1. `rdcycle`,
   `rdtime`, and `rdinstret` are also absent — timing loops in software are
   impossible until a CSR file exists.
4. **FENCE is a full no-op.** Fine for the single core + no caches; wrong
   once MMIO via a bridge exists (may need a fence = flush/await-idle on the
   AXI bridge).
5. **Misaligned accesses are unchecked.** LB/SB anywhere work; LH/SH/LW/SW
   that straddle word boundaries return/garbage-write without trapping (the
   spec allows a trap). Word-crossing sub-word accesses are simply broken
   silently. Add an alignment-check + trap when traps exist.
6. **`ingrid_dpram` has no initialization/backdoor.** Contents are zero in
   Verilator, X in Questa. Program loading needs a `+readmemh` hook ( Quartus
   supports `initial $readmemh` for M10K init — needs verification) or a sim
   backdoor. Nothing loads a program today.
7. **M10K inference to verify.** The TDP-with-byte-enable pattern in
   `ingrid_dpram` is the standard inference idiom, but only a Quartus
   synthesis report can confirm it maps to M10K (not LCs), and whether
   port-A read-during-write returns old data (RTL here models read-first).
   Also `WORDS` must stay a power of two for the address slicing to be exact.
8. **`ingrid_memory` word-offset slicing truncates silently.** Addresses
   beyond `WORDS*4` alias (no address-decode/PLB check). Same class of issue
   the old ingsoc wrapper had (it sliced to 8 bits); acceptable while the
   memory map is "one RAM", wrong the moment peripherals appear.
9. **Verification debt: zero.** No functional test has been ported or written
   (out of scope for this pass). The good old candidates
   (`old-stuff/ingrid-new/src/tb/` ALU and decode tests, cocotb 1.9) should be
   adapted next, and the `reference/mdl.sv` model is the natural scoreboard for an
   instruction-by-instruction equivalence check of `ingrid_core`.
10. **Toolchain checks outstanding.** Verilator 5.054 lint-only checks pass;
    Questa and Quartus 25.1 compilation/synthesis are unverified on this
    host (no binaries present — see `docs/03`). The SV subset was kept
    conservative specifically to minimize this risk. Note:
    `import ingrid_pkg::*;` at `$unit` scope trips Verilator's `-Wall
    IMPORTSTAR` style warning; this idiom is inherited from ingsoc and is
    intentional.

## Reference files (do not instantiate)

- `reference/mdl.sv` (`ingrid_core_mdl`) — old single-cycle model with logic
  unchanged; the reference-only header and module name were added and
  trailing whitespace was normalized. The module name avoids a collision
  with the new `ingrid_core`. Keep it as a cocotb scoreboard model. Its own
  acknowledged gaps (no load extension, no store alignment, ideal-memory
  assumption) are *not* fixed there on purpose — the structural core is the
  fixed version.
- `reference/riscv_instr_pkg.sv` (`riscv_instr` package) — generated
  instruction encodings from riscv-opcodes. Its localparams use `?` wildcard
  bits, which are **Z bits**: they only match under `casez`/`===`, never
  `==`. Useful as a decoder cross-check reference only.
