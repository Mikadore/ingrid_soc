# 07 — RV64 architecture and migration roadmap

## Current direction

The structural core is native RV64 SystemVerilog. The width contract is
explicit:

| Parameter | Meaning | Current default |
|---|---|---:|
| `XLEN` | Architectural register, PC, immediate, and datapath width | 64 |
| `INSTR_WIDTH` | Encoded instruction width | 32 bits |
| `ADDR_WIDTH` | External byte-address interface width | 32 bits |

RV64I word operations work on the low 32 bits and sign-extend the result to
XLEN. Normal RV64 shifts use six-bit shift amounts; word shifts use five bits.
The RV32 bare-metal QEMU hello remains a build-system smoke program, while the
HPS deploy utility remains Zig. Neither defines the core's ISA.

The current decoder covers the base RV64 integer arithmetic, control flow,
loads/stores, and word instructions. FENCE is currently a no-op, SYSTEM
instructions only raise status flags, and unsupported extensions have no
architectural behavior. Traps, CSRs, interrupts, misaligned-access
exceptions, and a complete memory protection model are not implemented.

## Build ownership and generated maps

Python remains the typed build configuration and Ninja remains the runner.
`Bender.yml` and the committed `Bender.lock` describe ordered HDL source sets
and dependencies. Ninja produces `build/hdl/*.f` by invoking Bender, then uses
those lists for Verilator and cocotb/Questa.

`src/ingrid_soc/config/maps.py` declares the local AXI-Lite smoke register
window. Ninja generates an SV package and a C header under `build/generated/`;
the RTL and cocotb test consume the declared offsets. This map has a local
base of zero relative to that peripheral. The HPS physical map is still
undecided and is intentionally not generated.

Install the pinned source-set tool once with:

```bash
toolchain/install-bender.sh
```

## Verification state

Use the existing project commands:

```bash
uv run ingrid test lint
uv run ingrid test smoke --sim verilator
uv run ingrid test smoke --sim questa
uv run ingrid test all
```

The RV64 ALU and decoder tests check shifts, word sign extension, RV64 word
decoding, and `LD`/`LWU`/`SD` decode. Existing AXI/counter tests remain in the
same cocotb path. A passing lint, unit test, or SD-image filesystem check does
not establish that the core boots or that the HPS board image boots.

## Blockers and migration order

| Blocker | Current state | Next step |
|---|---|---|
| Core/RAM timing | Core expects same-cycle instruction/load data; portable RAM is synchronous | Add a small fetch/execute control stage or another explicit latency protocol; verify with a program-level cocotb test |
| RTL behavior | Directed ALU/decoder checks exist; full instruction execution is not verified | Add regfile/fetch/memory checks and a retirement-level RV64 test after the timing contract is closed |
| RAM synthesis | Generic byte-enabled true-dual-port wrapper is lintable; Quartus inference is unverified | Run Quartus synthesis, confirm M10K mapping and read-during-write behavior |
| HPS/FPGA system | `qsys-hps-revision-1` remains unresolved; the current Tcl is a skeleton with a wrong HPS component placeholder | Confirm HPS IP names, bridges, clocks/resets, pins, IRQ, and HPS physical address map before generation |
| Physical board | No FPGA programming or SD-card boot has been performed | Keep programming explicit; validate on the DE10-Nano before claiming hardware behavior |

Proceed in that order. Add architectural trap behavior and privilege support
after the execution and memory interfaces are stable. Caches and RISC-V Linux
execution remain later roadmap decisions; the current Debian image is for the
DE10-Nano's ARM HPS and is separate from the RISC-V core.
