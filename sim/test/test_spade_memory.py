"""Exercise the Spade ready/valid to Avalon memory adapter."""

import cocotb
from cocotb.triggers import Timer


async def settle():
    await Timer(1, unit="ns")


async def tick(dut):
    dut.clk.value = 0
    await settle()
    dut.clk.value = 1
    await settle()
    dut.clk.value = 0
    await settle()


def val(signal):
    return int(signal.value)


async def setup(dut):
    for name in ("clk", "fetch_valid", "fetch_address", "data_valid", "data_address",
                 "data_write_data", "data_op", "fetch_rsp_ready", "data_rsp_ready",
                 "waitrequest", "readdata", "readdatavalid"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await tick(dut)
    dut.rst.value = 0
    await settle()


@cocotb.test()
async def arbitration_stalls_responses_and_errors(dut):
    await setup(dut)
    dut.fetch_valid.value = 1
    dut.fetch_address.value = 0x104
    dut.data_valid.value = 1
    dut.data_address.value = 0x105
    dut.data_op.value = 1  # LB
    dut.waitrequest.value = 1
    await settle()
    assert val(dut.data_ready) == 1 and val(dut.fetch_ready) == 0
    await tick(dut)
    dut.data_valid.value = 0
    await settle()
    for _ in range(3):
        assert (val(dut.read), val(dut.write), val(dut.address), val(dut.byteenable)) == (1, 0, 0x100, 0x20)
        assert val(dut.fetch_ready) == 0
        await tick(dut)
    dut.waitrequest.value = 0
    await tick(dut)
    assert val(dut.read) == 0
    await tick(dut)
    dut.readdata.value = 0x0123806789ABCDEF
    dut.readdatavalid.value = 1
    await tick(dut)
    dut.readdatavalid.value = 0
    await settle()
    for _ in range(2):
        assert val(dut.data_rsp_valid) == 1 and val(dut.data_result) == 0xFFFFFFFFFFFFFF80
        assert val(dut.fetch_rsp_valid) == 0 and val(dut.fetch_ready) == 0
        await tick(dut)
    dut.data_rsp_ready.value = 1
    await tick(dut)
    dut.data_rsp_ready.value = 0
    assert val(dut.fetch_ready) == 1
    await tick(dut)
    dut.fetch_valid.value = 0
    await settle()
    assert (val(dut.read), val(dut.address), val(dut.byteenable)) == (1, 0x100, 0xF0)
    # A same-cycle read response is accepted as well.
    dut.readdata.value = 0x1234567889ABCDEF
    dut.readdatavalid.value = 1
    await tick(dut)
    dut.readdatavalid.value = 0
    assert val(dut.fetch_rsp_valid) == 1 and val(dut.fetch_instruction) == 0x12345678
    dut.fetch_rsp_ready.value = 1
    await tick(dut)
    dut.fetch_rsp_ready.value = 0
    # Misaligned word load returns a local fault without issuing a command.
    dut.data_valid.value = 1
    dut.data_address.value = 0x103
    dut.data_op.value = 5
    await tick(dut)
    dut.data_valid.value = 0
    await settle()
    assert val(dut.read) == 0 and val(dut.write) == 0
    await tick(dut)
    assert val(dut.data_rsp_valid) == 1 and val(dut.data_fault) == 1


@cocotb.test()
async def loads_and_stores_use_expected_lanes(dut):
    await setup(dut)
    # op, offset, expected mask, expected load result
    word = 0x80FF_FFEE_89AB_CD81
    for op, offset, mask, result in [
        (1, 0, 0x01, 0xFFFFFFFFFFFFFF81), (2, 0, 0x01, 0x81),
        (3, 0, 0x03, 0xFFFFFFFFFFFFCD81), (4, 0, 0x03, 0xCD81),
        (5, 0, 0x0F, 0xFFFFFFFF89ABCD81), (6, 0, 0x0F, 0x89ABCD81),
        (7, 0, 0xFF, word), (6, 4, 0xF0, 0x80FFFFEE),
    ]:
        dut.data_valid.value = 1
        dut.data_address.value = 0x200 + offset
        dut.data_op.value = op
        await settle()
        assert val(dut.data_ready) == 1
        await tick(dut)
        dut.data_valid.value = 0
        await settle()
        assert (val(dut.read), val(dut.address), val(dut.byteenable)) == (1, 0x200, mask)
        await tick(dut)
        dut.readdata.value = word
        dut.readdatavalid.value = 1
        await tick(dut)
        dut.readdatavalid.value = 0
        assert val(dut.data_rsp_valid) == 1 and val(dut.data_result) == result
        assert val(dut.data_fault) == 0
        dut.data_rsp_ready.value = 1
        await tick(dut)
        dut.data_rsp_ready.value = 0
    for op, offset, mask, shifted in [
        (8, 3, 0x08, 0xAABBCCDD << 24),
        (9, 2, 0x0C, 0xAABBCCDD << 16),
        (10, 4, 0xF0, 0xAABBCCDD << 32),
        (11, 0, 0xFF, 0xAABBCCDD),
    ]:
        dut.data_valid.value = 1
        dut.data_address.value = 0x300 + offset
        dut.data_op.value = op
        dut.data_write_data.value = 0xAABBCCDD
        await tick(dut)
        dut.data_valid.value = 0
        await settle()
        assert (val(dut.write), val(dut.read), val(dut.address), val(dut.byteenable)) == (1, 0, 0x300, mask)
        assert val(dut.writedata) == shifted & ((1 << 64) - 1)
        await tick(dut)
        assert val(dut.data_rsp_valid) == 1 and val(dut.data_fault) == 0
        dut.data_rsp_ready.value = 1
        await tick(dut)
        dut.data_rsp_ready.value = 0


@cocotb.test()
async def local_faults_and_reset_of_stalled_command(dut):
    await setup(dut)
    # Odd fetch address (not 2-byte aligned) faults locally without bus read.
    dut.fetch_valid.value = 1
    dut.fetch_address.value = 0x101
    await tick(dut)
    dut.fetch_valid.value = 0
    assert val(dut.read) == 0 and val(dut.write) == 0
    await tick(dut)
    assert val(dut.fetch_rsp_valid) == 1 and val(dut.fetch_fault) == 1
    dut.fetch_rsp_ready.value = 1
    await tick(dut)
    dut.fetch_rsp_ready.value = 0

    # Halfword-aligned offsets 2 (BE 0x3C) and 6 (BE 0xC0) succeed (RV64C IALIGN=16).
    for addr, exp_be, exp_word in (
        (0x102, 0x3C, 0x56789ABC),
        (0x106, 0xC0, 0x00001234),
    ):
        dut.fetch_valid.value = 1
        dut.fetch_address.value = addr
        await tick(dut)
        dut.fetch_valid.value = 0
        await settle()
        assert (val(dut.read), val(dut.write), val(dut.address), val(dut.byteenable)) == (1, 0, 0x100, exp_be)
        dut.readdata.value = 0x1234_5678_9ABC_DEF0
        dut.readdatavalid.value = 1
        await tick(dut)
        dut.readdatavalid.value = 0
        assert val(dut.fetch_rsp_valid) == 1 and val(dut.fetch_fault) == 0
        assert val(dut.fetch_instruction) == exp_word
        dut.fetch_rsp_ready.value = 1
        await tick(dut)
        dut.fetch_rsp_ready.value = 0
    dut.data_valid.value = 1
    dut.data_op.value = 0  # None is not a memory transaction.
    await tick(dut)
    dut.data_valid.value = 0
    assert val(dut.read) == 0 and val(dut.write) == 0
    await tick(dut)
    assert val(dut.data_rsp_valid) == 1 and val(dut.data_fault) == 1
    dut.data_rsp_ready.value = 1
    await tick(dut)
    dut.data_rsp_ready.value = 0
    dut.fetch_valid.value = 1
    dut.fetch_address.value = 0x100
    dut.waitrequest.value = 1
    await tick(dut)
    dut.fetch_valid.value = 0
    assert val(dut.read) == 1
    dut.rst.value = 1
    await settle()
    assert val(dut.read) == 0 and val(dut.write) == 0
    await tick(dut)
    dut.rst.value = 0
    dut.waitrequest.value = 0
    await settle()
    assert val(dut.read) == 0 and val(dut.fetch_rsp_valid) == 0
    assert val(dut.fetch_ready) == 1


@cocotb.test()
async def delayed_read_response_and_reset_gating(dut):
    """A delayed read response is independent of waitrequest stalls; reset
    suppresses command acceptance even when waitrequest is low.
    """
    await setup(dut)
    dut.data_valid.value = 1
    dut.data_address.value = 0x100
    dut.data_op.value = 6  # LWU
    dut.waitrequest.value = 0
    await settle()
    assert val(dut.data_ready) == 1
    await tick(dut)
    dut.data_valid.value = 0
    await settle()
    assert (val(dut.read), val(dut.address), val(dut.byteenable)) == (1, 0x100, 0x0F)
    await tick(dut)  # read command accepted, state WaitRead

    # Hold waitrequest high and present a new request while the delayed read
    # response is still pending. The response must arrive on its own edge.
    dut.waitrequest.value = 1
    dut.fetch_valid.value = 1
    dut.fetch_address.value = 0x104
    await settle()
    assert val(dut.fetch_ready) == 0
    dut.readdata.value = 0x1234567889ABCDEF
    dut.readdatavalid.value = 1
    await tick(dut)
    dut.readdatavalid.value = 0
    await settle()
    assert val(dut.data_rsp_valid) == 1
    assert val(dut.data_result) == 0x89ABCDEF
    assert val(dut.fetch_rsp_valid) == 0
    dut.data_rsp_ready.value = 1
    await tick(dut)
    dut.data_rsp_ready.value = 0
    dut.fetch_valid.value = 0
    await settle()
    assert val(dut.fetch_ready) == 1

    # Reset gates acceptance even when waitrequest is low. The request presented
    # during reset must not be retained after reset releases.
    dut.rst.value = 1
    dut.fetch_valid.value = 1
    dut.fetch_address.value = 0x100
    dut.waitrequest.value = 0
    await tick(dut)
    dut.fetch_valid.value = 0
    dut.rst.value = 0
    await settle()
    assert val(dut.read) == 0 and val(dut.write) == 0
    assert val(dut.fetch_rsp_valid) == 0
    assert val(dut.fetch_ready) == 1
