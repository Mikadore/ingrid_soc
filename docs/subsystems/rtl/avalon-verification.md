# Portable Avalon-MM fixture verification

`rtl/avalon_mm_fixture.sv` is handwritten test RTL. It is a small, portable
Avalon-MM memory slave used by `sim/test_avalon_mm_fixture.py`; it is not
generated Altera/Intel Platform Designer HDL and does not verify generated
vendor IP.

## Checked subset

- 32-bit data, byte-addressed 10-bit address, aligned single-beat accesses.
- `read` and `write` are mutually exclusive. A request is accepted at a rising
  edge when one is asserted and `waitrequest` is low at that edge.
- `byteenable[0]` selects `writedata[7:0]`; a zero byteenable write changes no
  byte lane.
- Addresses with nonzero `address[3:2]` introduce one to three waitrequest
  cycles. The cocotb driver checks address, controls, write data, and byteenable
  remain stable on every stalled edge.
- Read latency is selected by `address[5:4]` and is one to four rising edges
  from acceptance to the edge that samples `readdatavalid`.
- Reset clears pending transactions and response state. RAM contents are not
  reset.

## Relationship to the Spade shared bundle

`src/avalon_mm.spade` defines the project's current Spade-side Avalon-MM subset:
single-beat, byte-enabled transfers with explicit `readdatavalid`,
`waitrequestAllowance = 0`, and `AvalonMasterMM`/`AvalonSlaveMM` bundles for the
same eight current signals. It does not model every Avalon-MM configuration or
prove endpoint compatibility: address units, reset behavior, latency, pending
limits, byte-lane semantics, and register grids remain separate contracts.

This handwritten fixture deliberately exercises variable `waitrequest` stalls
and one-to-four-edge read latency while using fixture-specific 32-bit data and a
10-bit address. It verifies a portable slave-side contract; it is not generated
Spade HDL, and the Spade bundle definitions do not replace it or imply that all
Avalon-MM slaves share this fixture's timing or widths. The Spade-side tests
for the memory adapter, UART, and CLINT separately verify the project subset,
including reset-gated command acceptance and explicit response validity.

The test is registered in `SimConfig`, resolved to a dedicated typed file set,
listed as its own Bender target, and emitted as a per-DUT edge in the generated
Ninja graph. To run only this DUT through that graph:

```bash
uv run ingrid graph
ninja -f build/build.ninja build/test/avalon_mm_fixture-verilator.stamp
```

For Questa, with its license environment configured using
`source toolchain/env-quartus.sh`:

```bash
ninja -f build/build.ninja build/test/avalon_mm_fixture-questa.stamp
```

The full existing smoke suites, including this fixture, remain available via
`uv run ingrid test smoke --sim verilator` and
`uv run ingrid test smoke --sim questa`.

## BFM assessment

PR #2 reported a working `cocotbext-avalon==0.2.0` setup with cocotb 2.0.1,
along with a single-beat master, no pipelined or multiple-outstanding reads,
and no response-code checking. The package's transaction-level `read` and
`write` calls do not by themselves assert the request fields on each stalled
clock edge; a separate signal monitor would be needed for that requirement.
This target uses cocotb signal access directly, so it can state acceptance at
the sampled edge and check the held request bundle without adding another
dependency. It also makes no claim about burst behavior or vendor-specific
extensions.
