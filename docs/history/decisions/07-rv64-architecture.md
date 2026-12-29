# 07 — RV64 architecture and migration roadmap

## Reference RTL and new-core direction

There is no current core implementation. `rtl/ingrid/` contains RV64
SystemVerilog reference modules and smoke targets; `src/main.spade` is an
inactive interface shell. The new core will be developed primarily under
`src/`, either in Spade or in SystemVerilog with a Spade wrapper. It will use
Avalon-MM at its memory/peripheral boundary. The width notes below describe
the intended RV64 contract, not an existing core.

| Parameter | Meaning | Reference value |
|---|---|---:|
| `XLEN` | Architectural register, PC, immediate, and datapath width | 64 |
| `INSTR_WIDTH` | Encoded instruction width | 32 bits |
| `ADDR_WIDTH` | External byte-address interface width | 32 bits |

RV64I word operations work on the low 32 bits and sign-extend the result to
XLEN. Normal RV64 shifts use six-bit shift amounts; word shifts use five bits.
The RV32 bare-metal QEMU hello remains a build-system smoke program, while the
HPS deploy utility is a Rust boundary library/CLI and soft-core firmware runs
in Zig (see docs/25). Neither defines the core's ISA.

The reference decoder covers the base RV64 integer arithmetic, control flow,
loads/stores, and word instructions. FENCE is currently a no-op, SYSTEM
instructions only raise status flags, and unsupported extensions have no
architectural behavior. Traps, CSRs, interrupts, misaligned-access
exceptions, and a complete memory protection model are not implemented.

## Build ownership and generated maps

Python remains the typed build configuration and Ninja remains the runner.
`Bender.yml` and the committed `Bender.lock` describe ordered HDL source sets
and dependencies. Ninja produces `build/hdl/*.f` by invoking Bender, then uses
those lists for Verilator and cocotb/Questa.

`build.py` declares the local AXI-Lite smoke register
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

| Area | Current state | Next step |
|---|---|---|
| New core interface | No core implementation; the Spade shell is inactive. The intended boundary is one Avalon-MM master for instruction and data traffic. | Define arbitration, request holding, response tagging, address/data widths, and accepted latency. One master serializes simultaneous requests; it does not issue two independent commands at once. |
| RAM implementation | Open. The reference inferred RAM has a documented Quartus inference mismatch; Quartus On-Chip Memory IP is now an allowed candidate behind Avalon-MM. | Compare the IP configuration and any portable model against the selected clocks, width, byte enables, latency, and read-during-write/collision behavior. |
| RTL behavior | Reference ALU/decoder checks exist; no new core execution is verified. | Build the new core in `src/`, then add directed and program-level tests against the agreed Avalon-MM target. |
| HPS/FPGA system | The reviewed DE10-Nano GHRD build and HPS-to-fabric SYSID/LED smoke test are complete. The inactive Spade shell is connected to on-chip RAM port `s2` but is idle; no Ingrid core is implemented or verified. | Reuse that HPS baseline and declare new Ingrid windows from the generated Platform Designer map. |
| Physical board | The reference GHRD was JTAG-loaded and HPS reads/writes were verified. New core hardware has not been tested. | Keep programming explicit; validate each new core and memory configuration on the DE10-Nano before claiming hardware behavior. |

Proceed in that order. Add architectural trap behavior and privilege support
after the execution and memory interfaces are stable. Caches and RISC-V Linux
execution remain later roadmap decisions; the current Debian image is for the
DE10-Nano's ARM HPS and is separate from the RISC-V core.
