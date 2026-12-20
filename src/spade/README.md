# Spade workspace

This directory is the Spade source area for the core that will occupy the
stable valid/ready boundary in [`docs/core-slot-v0.md`](../../docs/core-slot-v0.md).
The current `ingrid_spade_core` unit is an idle shell: it declares the core
side ports and leaves requests deasserted so the generated HDL can be built
and exercised through the existing Cocotb/Verilator path. It is not a CPU
implementation.

This is a self-contained Swim project. Its `src/` holds Spade files and its
`swim.toml` pins the compiler. Swim writes `src/spade/build/spade.sv`, which
is ignored and documented output; the Python/Ninja graph owns the build edge,
and Bender places the generated Verilog in the per-DUT source set.

Install the pinned Swim release from Codeberg with
`toolchain/install-swim.sh`, then run:

```bash
uv run ingrid build spade
uv run ingrid test spade --sim verilator
```

The shell fixes `ADDR_WIDTH` at 32 bits to match the initial slot profile.
It has no architectural state or memory behavior yet. The user can replace
its inactive output assignments with the first hands-on Spade experiment
without changing the build or Cocotb entry points.
