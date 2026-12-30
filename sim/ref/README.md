# RISC-V opcodes reference (vendored, pinned)

This directory holds a verbatim excerpt of the machine-readable RISC-V
instruction encodings from the `riscv-opcodes` project, used as the
independent encoding oracle for `sim/test/test_spade_decode.py` (the Cocotb
bench for the Spade RV64 instruction decoder). The tests run entirely
offline: the excerpt below is the pinned source of truth; nothing is
fetched at test time.

The same encoders also drive the differential program generator
(`sim/ref/rv64_programs.py`) used by the core's QEMU-reference suite; the
execution reference itself (pinned `qemu-riscv64` user mode) is documented
in `sim/ref/qemu_reference.py`.

## Source and pin

- Upstream: <https://github.com/riscv/riscv-opcodes>
- Pinned revision: `a97ddb2afb310d34f681ef0e41845a4130b5decb`
  ("Fix RV64-only ssamoswap.d placement (#450)", 2026-12-03)
- Vendored files (verbatim, unmodified):
  - `extensions/rv_i` → `rv_i` (RV32I base + FENCE + ECALL/EBREAK)
  - `extensions/rv64_i` → `rv64_i` (RV64 additions)
  - `extensions/rv_m` → `rv_m` (RV32M/RV64M `OP` multiply/divide operations)
  - `extensions/rv64_m` → `rv64_m` (RV64M `OP-32` word multiply/divide operations)
  - `extensions/rv_zicsr` → `rv_zicsr` (Zicsr CSR instructions)
  - `extensions/rv_system` → `rv_system` (MRET, WFI)
  - `extensions/rv_zifencei` → `rv_zifencei` (FENCE.I)
  - `arg_lut.csv` → `arg_lut.csv` (operand-name → bit-range table)

## License

The upstream project is BSD-3-Clause licensed
(copyright (c) 2022 RISC-V International); the full text is in the
upstream repository's `LICENSE` file at the pinned revision. Redistribution
in source form with the copyright notice retained is permitted. The vendored
files are unmodified except for being placed in this directory; this README
provides the required attribution. The excerpt intentionally includes the
upstream copyright-bearing notice headers where present; the license terms
above cover the vendored subset.

## Format

Each instruction line is `<mnemonic> <operands...> <field=value...>` where

- `operands` are named operands whose bit ranges come from `arg_lut.csv`
  (e.g. `rd` = bits 11..7, `csr` = bits 31..20, `shamtd` = bits 25..20);
- `MSB..LSB=<value>` pins fixed field values (decimal or `0x` hex);
- lines starting with `$pseudo_op` are assembly pseudoinstructions and are
  skipped by the parser;
- the opcode is assembled from the fixed fields covering bits 6..0
  (`6..2=` plus `1..0=` in every vendored entry).

To re-pin: check out the desired upstream revision, copy the same files
here, update the pin above, and re-run the decoder tests. The tests
cross-check the decoder's supported set against `rv_i ∪ rv64_i ∪ rv_m ∪
rv64_m ∪ rv_zicsr ∪ rv_zifencei ∪ {mret, sret, wfi}` and use `sfence.vma` as
an unsupported-extension exemplar, so a re-pin that changes those sets
surfaces as test failures with the reference names attached.
