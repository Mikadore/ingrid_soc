"""Functional tests for the handwritten, portable Avalon-MM fixture."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer


def request_values(dut):
    """Return every master-driven field, including payload when not writing."""
    return (
        int(dut.s_address.value),
        int(dut.s_read.value),
        int(dut.s_write.value),
        int(dut.s_writedata.value),
        int(dut.s_byteenable.value),
    )


async def reset_dut(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.reset.value = 1
    dut.s_address.value = 0
    dut.s_read.value = 0
    dut.s_write.value = 0
    dut.s_writedata.value = 0
    dut.s_byteenable.value = 0xF

    for _ in range(2):
        await RisingEdge(dut.clk)
        await Timer(1, unit="ns")
        assert int(dut.s_readdatavalid.value) == 0
        assert int(dut.s_waitrequest.value) == 1

    await FallingEdge(dut.clk)
    dut.reset.value = 0


async def issue(dut, address, *, read, data=0, byteenable=0xF):
    """Drive one request until its Avalon acceptance edge.

    Avalon accepts this single-beat request at a rising edge where read or
    write is asserted and waitrequest is low. The fields are checked at every
    rising edge, including each edge where waitrequest holds the request off.
    """
    assert address % 4 == 0, f"fixture only tests aligned word accesses: {address:#x}"
    expected = (address, int(read), int(not read), data, byteenable)
    await FallingEdge(dut.clk)
    dut.s_address.value = address
    dut.s_read.value = int(read)
    dut.s_write.value = int(not read)
    dut.s_writedata.value = data
    dut.s_byteenable.value = byteenable

    wait_cycles = 0
    for _ in range(32):
        await RisingEdge(dut.clk)
        observed = request_values(dut)
        assert observed == expected, (
            "Avalon master request changed before acceptance: "
            f"expected {expected!r}, observed {observed!r}"
        )
        # Read waitrequest in the RisingEdge callback, before waiting for a
        # read-only phase, so this is the value sampled for this edge.
        if int(dut.s_waitrequest.value) == 0:
            break
        wait_cycles += 1
    else:
        raise AssertionError(f"request at {address:#x} was never accepted")

    await FallingEdge(dut.clk)
    dut.s_read.value = 0
    dut.s_write.value = 0
    return wait_cycles


async def write(dut, address, data, *, byteenable=0xF, expected_wait):
    wait_cycles = await issue(
        dut,
        address,
        read=False,
        data=data,
        byteenable=byteenable,
    )
    assert wait_cycles == expected_wait, (
        f"write @{address:#x}: observed {wait_cycles} wait cycles, "
        f"expected {expected_wait}"
    )


async def read(dut, address, *, expected_wait, expected_latency):
    wait_cycles = await issue(dut, address, read=True)
    assert wait_cycles == expected_wait, (
        f"read @{address:#x}: observed {wait_cycles} wait cycles, "
        f"expected {expected_wait}"
    )

    for latency in range(1, 33):
        await RisingEdge(dut.clk)
        if int(dut.s_readdatavalid.value):
            data = int(dut.s_readdata.value)
            assert latency == expected_latency, (
                f"read @{address:#x}: response after {latency} cycles, "
                f"expected {expected_latency}"
            )
            return data
    raise AssertionError(f"read response @{address:#x} timed out")


@cocotb.test()
async def test_single_beat_reads_writes_and_byte_enables(dut):
    await reset_dut(dut)

    await write(dut, 0x000, 0xAABBCCDD, expected_wait=0)
    await write(dut, 0x000, 0x11223344, byteenable=0b0101, expected_wait=0)
    value = await read(dut, 0x000, expected_wait=0, expected_latency=1)
    assert value == 0xAA22CC44, f"byte-lane readback mismatch: {value:#010x}"

    # A zero byteenable write must leave all four byte lanes untouched.
    await write(dut, 0x000, 0xFFFFFFFF, byteenable=0, expected_wait=0)
    value = await read(dut, 0x000, expected_wait=0, expected_latency=1)
    assert value == 0xAA22CC44, f"zero-byteenable write changed data: {value:#010x}"

    await write(dut, 0x3FC, 0xDEADBEEF, expected_wait=3)
    value = await read(dut, 0x3FC, expected_wait=3, expected_latency=4)
    assert value == 0xDEADBEEF, f"last-word readback mismatch: {value:#010x}"


@cocotb.test()
async def test_waitrequest_and_delayed_read_responses(dut):
    await reset_dut(dut)

    for address, expected_wait in ((0x004, 1), (0x008, 2), (0x00C, 3)):
        await write(
            dut,
            address,
            0x5A000000 | address,
            expected_wait=expected_wait,
        )

    for address in (0x010, 0x020, 0x030):
        await write(
            dut,
            address,
            0x5A000000 | address,
            expected_wait=0,
        )

    # The fixture selects response latency from address[5:4], independent of
    # the waitrequest pattern in address[3:2]. Latency is measured from the
    # accepted read edge to the edge that samples readdatavalid.
    for address, expected_latency in ((0x010, 2), (0x020, 3), (0x030, 4)):
        value = await read(
            dut,
            address,
            expected_wait=0,
            expected_latency=expected_latency,
        )
        assert value == 0x5A000000 | address, (
            f"readback @{address:#x}: {value:#010x}"
        )


@cocotb.test()
async def test_reset_cancels_pending_read_and_preserves_storage(dut):
    await reset_dut(dut)
    address = 0x030  # longest response latency in the fixture
    expected = 0xC001D00D
    await write(dut, address, expected, expected_wait=0)

    # Accept a read, then reset before its delayed response is due.
    await issue(dut, address, read=True)
    dut.reset.value = 1
    assert int(dut.s_waitrequest.value) == 1
    for _ in range(2):
        await RisingEdge(dut.clk)
        assert int(dut.s_readdatavalid.value) == 0

    await FallingEdge(dut.clk)
    dut.reset.value = 0
    for _ in range(5):
        await RisingEdge(dut.clk)
        assert int(dut.s_readdatavalid.value) == 0, "stale read response after reset"

    value = await read(dut, address, expected_wait=0, expected_latency=4)
    assert value == expected, f"reset changed RAM contents: {value:#010x}"
