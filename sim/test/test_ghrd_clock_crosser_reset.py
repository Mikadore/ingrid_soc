"""Characterize reset behavior of the generated GHRD Avalon-ST handshake
clock crosser when a transaction is outstanding.

`sim/ip/ghrd_clock_crosser_sim.sv` wraps the exact 139-bit generated module
used for both the command and response crossings in
`soc_system_mm_interconnect_0`.  These tests document why the bring-up design
does not expose an HPS-initiated mid-run core reset and why repeat board runs
use a fresh FPGA configuration:

  * resetting only the destination side while a response/command token is
    outstanding does NOT discard it -- the token survives the reset and is
    presented again after reset release (stale response / duplicated command);
  * resetting both sides together clears the toggles and buffers, removing
    the pending token; no transaction exists across a fresh configuration.
"""

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

MARKER = 0x12345678ABCDEF01


async def clock_loop(signal, high_ns, low_ns=None, offset_ns=0):
    if low_ns is None:
        low_ns = high_ns
    signal.value = 0
    if offset_ns:
        await Timer(offset_ns, unit="ns")
    while True:
        await Timer(low_ns, unit="ns")
        signal.value = 1
        await Timer(high_ns, unit="ns")
        signal.value = 0


class Bench:
    def __init__(self, dut):
        self.dut = dut
        dut.in_reset.value = 0
        dut.out_reset.value = 0
        dut.in_valid.value = 0
        dut.in_data.value = 0
        dut.in_startofpacket.value = 0
        dut.in_endofpacket.value = 0
        dut.in_channel.value = 0
        dut.in_empty.value = 0
        dut.in_error.value = 0
        dut.out_ready.value = 0
        # in_clk plays the sending clock; out_clk plays the receiving clock.
        cocotb.start_soon(clock_loop(dut.in_clk, 10, 10, 0))   # 50 MHz
        # 25 ns average period (12 ns high / 13 ns low) = 40 MHz, offset 3 ns
        cocotb.start_soon(clock_loop(dut.out_clk, 12, 13, 3))

    async def reset(self, *, in_reset=1, out_reset=1):
        d = self.dut
        # Force a clean 0->1 reset edge in case the initial value was X.
        d.in_reset.value = 0
        d.out_reset.value = 0
        await Timer(1, unit="ns")
        d.in_reset.value = in_reset
        d.out_reset.value = out_reset
        await self.wait_edges(d.in_clk, 2)
        await self.wait_edges(d.out_clk, 2)
        if not in_reset and not out_reset:
            return
        d.in_reset.value = 0
        d.out_reset.value = 0
        await self.wait_edges(d.in_clk, 2)
        await self.wait_edges(d.out_clk, 2)

    async def wait_edges(self, signal, count):
        for _ in range(count):
            await RisingEdge(signal)

    async def send_token(self, marker=MARKER):
        """Send one valid token on the input and wait for handshake acceptance.

        Avalon-ST samples in_ready/in_valid at the rising edge; check ready at
        the preceding falling edge so the accepted edge is not missed.
        """
        d = self.dut
        d.in_data.value = marker
        d.in_startofpacket.value = 1
        d.in_endofpacket.value = 1
        d.in_channel.value = 0
        d.in_valid.value = 1
        accepted = False
        for _ in range(20):
            await FallingEdge(d.in_clk)
            await Timer(1, unit="ns")
            if int(d.in_ready.value) == 1:
                await RisingEdge(d.in_clk)
                await Timer(1, unit="ns")
                accepted = True
                break
        assert accepted, "crosser input did not accept the token"
        d.in_valid.value = 0
        d.in_startofpacket.value = 0
        d.in_endofpacket.value = 0


@cocotb.test()
async def partial_destination_reset_preserves_stale_token(dut):
    bench = Bench(dut)
    await bench.reset(in_reset=1, out_reset=1)

    # Send a response/command token and hold the destination not ready so the
    # token remains pending inside the crossing.
    await bench.send_token()
    await bench.wait_edges(dut.out_clk, 3)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 1, "token did not reach destination"
    assert int(dut.out_data.value) & 0xFFFFFFFFFFFFFFFF == MARKER

    # Reset only the destination side while the source stays out of reset.
    dut.out_reset.value = 1
    await bench.wait_edges(dut.out_clk, 2)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 0, "out_reset did not clear out_valid"

    # Release only the destination reset.  The source-side toggle was never
    # reset, so the pending token reappears without a new send.
    dut.out_reset.value = 0
    await bench.wait_edges(dut.out_clk, 5)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 1, (
        "partial destination reset unexpectedly discarded the pending token; "
        "the bring-up design must not rely on that assumption"
    )
    assert int(dut.out_data.value) & 0xFFFFFFFFFFFFFFFF == MARKER, (
        "reappeared token payload was not preserved"
    )


@cocotb.test()
async def partial_source_reset_creates_phantom_token(dut):
    bench = Bench(dut)
    await bench.reset(in_reset=1, out_reset=1)

    await bench.send_token()
    await bench.wait_edges(dut.out_clk, 3)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 1
    assert int(dut.out_data.value) & 0xFFFFFFFFFFFFFFFF == MARKER

    # Consume the token on the destination side, returning the handshake.
    dut.out_ready.value = 1
    await bench.wait_edges(dut.out_clk, 2)
    await Timer(1, unit="ns")
    dut.out_ready.value = 0
    await bench.wait_edges(dut.out_clk, 2)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 0, "token was not consumed"

    # Reset only the source side while the destination stays out of reset.
    # The source toggle returns to 0, which the destination interprets as a
    # new (phantom) token after the already-consumed request.
    dut.in_reset.value = 1
    await bench.wait_edges(dut.in_clk, 2)
    await bench.wait_edges(dut.out_clk, 2)
    dut.in_reset.value = 0
    await bench.wait_edges(dut.in_clk, 4)
    await bench.wait_edges(dut.out_clk, 4)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 1, (
        "partial source reset unexpectedly produced no phantom token; "
        "the bring-up design must not rely on partial resets mid-transaction"
    )
    assert int(dut.out_data.value) & 0xFFFFFFFFFFFFFFFF == 0, (
        "phantom token should carry the reset source data buffer (zero)"
    )


@cocotb.test()
async def both_side_reset_clears_pending_token(dut):
    bench = Bench(dut)
    await bench.reset(in_reset=1, out_reset=1)

    await bench.send_token()
    await bench.wait_edges(dut.out_clk, 3)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 1

    # Fresh FPGA configuration resets both sides of the crossing.
    dut.in_reset.value = 1
    dut.out_reset.value = 1
    await bench.wait_edges(dut.in_clk, 2)
    await bench.wait_edges(dut.out_clk, 2)
    dut.in_reset.value = 0
    dut.out_reset.value = 0
    await bench.wait_edges(dut.in_clk, 5)
    await bench.wait_edges(dut.out_clk, 5)
    await Timer(1, unit="ns")
    assert int(dut.out_valid.value) == 0, (
        "both-side reset did not clear the pending token"
    )
    assert int(dut.in_ready.value) == 1, (
        "input toggle did not return to idle after both-side reset"
    )
