# Avalon-MM verification spike (Questa + cocotb + cocotbext-avalon)

Isolated experiment (no production RTL/config changes). Goal: prove a real
Altera-generated Avalon-MM IP can be driven/checked from cocotb in Questa with a
scriptable, reproducible flow.

## What was used

- Real IP: **`altera_avalon_onchip_memory2`** (1 KiB, 32-bit, Avalon-MM slave
  `s1`, no waitrequest / no readdatavalid / no read signal; read is
  combinational-present on `readdata`, write qualified by `chipselect&write`).
  Generated from Quartus/Platform Designer 25.1std (`Cyclone V 5CSEBA6U23I7`).
- Real bridge/wrappers (also Altera-generated, in the same system):
  **`altera_avalon_mm_bridge`** (pipeline bridge; exposes `waitrequest`,
  `readdatavalid`, `read`, `burstcount`, `response`) + generated
  `mm_interconnect` / `altera_merlin_*_translator` / reset controller.
- BFM: **`cocotbext-avalon==0.2.0`** (`AvalonMMBus` + `AvalonMMMasterBFM`).
- Simulator: **Questa Altera Starter FPGA Edition-64 2025.2** (vsim 2025.05),
  cocotb 2.0.1, Python 3.12.

The top-level DUT is the generated `avmm_bridge_ocm` system
(`build/avalon_mm/gen/avmm_bridge_ocm/`), so the test drives a real
Avalon-MM slave interface (`s0`) through real Altera bridge+interconnect into a
real Altera on-chip RAM (altsyncram).

## Reproduce

Prereqs (already present on the host toolchain): Quartus 25.1std + Questa
Starter, node-locked license, uv (`source toolchain/env-quartus.sh`, plus
`$QUARTUS_ROOTDIR/sopc_builder/bin` on PATH for qsys-script).

```bash
# in a shell with the vendor tools on PATH
source toolchain/env-quartus.sh
export PATH="$QUARTUS_ROOTDIR/sopc_builder/bin:$PATH"

# 1) (re)generate the Altera IP + simulation files (no GUI)
#    - gen_avmm_bridge_ocm.tcl is the checked-in declaration; qsys-script
#      builds the .qsys from it
#    - qsys-generate emits simulation HDL + msim_setup.tcl + .spd
#    - everything generated lands under build/avalon_mm/gen/ (git-ignored)
mkdir -p build/avalon_mm/gen
qsys-script --script=experiments/avalon_mm/gen_avmm_bridge_ocm.tcl
qsys-generate build/avalon_mm/gen/avmm_bridge_ocm.qsys \
  --simulation=VERILOG --output-directory=build/avalon_mm/gen/avmm_bridge_ocm

# 2) run the cocotb+Questa test (compiles generated RTL + runs tests)
uv run --with cocotbext-avalon python experiments/avalon_mm/sim/run_avmm_ocm.py
```

Artifacts: the generated IP tree lives under `build/avalon_mm/gen/` and the
cocotb/Questa build products under `build/avalon_mm/avmm_bridge_ocm/`
(`results.xml` + Questa logs there); both are git-ignored, keeping generated
outputs under `build/` per repository guidance. The declaration
(`gen_avmm_bridge_ocm.tcl`) is the only checked-in source of the generated
system; the cocotb runner refuses to run and points here when the generated
tree is missing.

### Complementary hand-written mock (waitrequest/latency)

The real OCM+bridge topology above accepts immediately (`waitrequest` never
asserted) and returns reads with fixed bridge latency. To also prove the BFM
handles backpressure and variable read latency, a small hand-written slave
(`rtl/avmm_wait_slave.sv`, clearly marked as mock) is provided:

```bash
uv run --with cocotbext-avalon python experiments/avalon_mm/sim/run_avmm_wait_slave.py
```

## What the real-IP cocotb test asserts (`sim/test_avmm_ocm.py`)

- basic single-beat write/readback at multiple addresses (incl. last word)
- byteenable partial writes (lane-masked update, readback)
- back-to-back writes then back-to-back reads (32 words)
- readdatavalid observed toggling on real read responses (handshake observed);
  waitrequest monitored/reported (this topology accepted immediately -> 0 cycles)
- reset releases cleanly and bus is usable immediately after

All 5 pass on Questa (5/5). The mock adds passing assertions for waitrequest
backpressure and variable read latency (0..3 cycles) under the same BFM.

## cocotbext-avalon assessment (0.2.0, observed)

- Works with cocotb 2.0.1 / Python 3.12 (declares `cocotb<3,>=2.0`, `>=py3.10`).
- API (actual): `AvalonMMBus.from_prefix(entity, "s0")` builds the signal bundle;
  `AvalonMMMasterBFM(bus, clock, ...)` does `await write(addr,data,byteenable=,timeout_cycles=)` /
  `await read(addr,byteenable=,timeout_cycles=)`. No `start()` needed (master is
  direct-drive, not a background coroutine). `AvalonMMMemoryBFM` is a slave-side
  memory model (not used here except for reference).
- Handles optional signals gracefully (waitrequest / readdatavalid / burstcount /
  byteenable / debugaccess may be absent). Drives `burstcount=1` and
  `beginbursttransfer` per access.
- Limitations / maturity notes (demonstrated): single-beat only (no burst
  sequencing API on master), no pipeline/multiple-outstanding reads, no
  response-code checking, read requires a `read` signal to be present on the bus
  (`_require_read` gates on `read & readdata`) — an OCM-style port with no
  `read` pin but combinational `readdata` is NOT drivable as a "read" via the
  BFM without an adapter/wrapper (we exposed the bridge's `s0` which *does* have
  `read`). `reset_active_level` kwarg not accepted by MasterBFM (only SlaveBFM).
  Package is small/young (0.2.0); API shape differs from the README-style names.

## Comparison vs cocotbext-axi (repo baseline)

| aspect | cocotbext-axi (in use) | cocotbext-avalon (this spike) |
|---|---|---|
| maturity | widely used, 0.1.x but battle-tested here | 0.2.0, small/young |
| API shape | Master/Bus classes, burst-aware, rich | MasterBFM single-beat read/write, simple |
| transactions | AXI bursts/IDs/handshakes modelled | single-beat; burstcount fixed to 1 on master |
| signals | full AXI4/AxiLite | addr/data/r/w/waitrequest/readdatavalid/byteenable (+ optional burst/resp) |
| backpressure | native | native (waitrequest) — verified on mock |
| variable read latency | native (readdatavalid / ready) | native (readdatavalid) — verified on mock |
| reset | active-level handling | no master-side reset kwarg; slave has it |
| cocotb 2.x / Questa | proven in this repo | works (verified here) |

## Recommendation

- **Avalon-MM is viable for Ingrid peripherals.** Real Altera OCM was generated,
  wired through a real bridge/interconnect, and verified from cocotb in Questa
  with a fully scriptable, no-GUI flow (qsys-script + qsys-generate +
  cocotb_tools.runner + cocotbext-avalon). Basic R/W, byteenables, back-to-back
  transactions, readdatavalid handshaking, and reset all pass.
- **Prefer it where it fits (simple memory-mapped CSRs/BRAM peripherals).**
  Avalon-MM is simpler RTL than AXI4-Lite and is native to Platform Designer /
  Intel IP — no protocol adapters needed for Altera memory-mapped IP.
- **Keep AXI4-Lite as the primary fabric/CPU-facing option for now.**
  `cocotbext-axi` is more mature and featureful (bursts/IDs, richer semantics);
  `cocotbext-avalon` 0.2.0 is single-beat-only and younger. For anything needing
  bursts, outstanding transactions, or a proven verification ecosystem, AXI wins.
- **Practical caveat:** many raw Altera sub-IP slaves (e.g. onchip_memory2 `s1`)
  omit `read`/`waitrequest`/`readdatavalid`; the BFM expects a full Avalon-MM
  agent interface. Use the bridge/exported system interface (or a thin wrapper)
  as the verification boundary — which matches how it would be used in a real PD
  system anyway.
- **Do not migrate existing interfaces yet.** This spike justifies Avalon-MM as a
  supported/first-class peripheral option, not a wholesale bus replacement.
