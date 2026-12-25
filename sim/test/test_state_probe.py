import cocotb

from sim.test.spade_core_harness import CoreBench, StallPattern, addi, ebreak, i_type, s_type

NAMES = ["FetchRequest", "FetchResponse", "Execute", "Compute", "DataRequest", "DataResponse", "Halt"]

@cocotb.test()
async def probe_state_handle(dut):
    bench = CoreBench(dut, read_latency=2, stall=StallPattern(period=3, stall=1))
    await bench.reset()
    bench.load_program([
        addi(42, 0, 5),
        addi(0x100, 0, 6),
        s_type(0, 5, 6, 3),
        i_type(0, 6, 3, 7),
        ebreak(),
    ])
    trace = []
    for _ in range(50):
        pre = int(dut.state.value)
        pre_regs = (await bench.read_register(5), await bench.read_register(7))
        halted = await bench.step()
        post = int(dut.state.value)
        post_regs = (await bench.read_register(5), await bench.read_register(7))
        trace.append((bench.cycle - 1, NAMES[pre], NAMES[post], pre_regs, post_regs,
                      int(dut.avm_read.value), int(dut.avm_write.value),
                      hex(int(dut.avm_address.value)), hex(int(dut.avm_byteenable.value)),
                      hex(int(dut.avm_writedata.value)), bench.pending is not None))
        if halted:
            break
    dut._log.info("TRACE")
    for row in trace:
        dut._log.info(str(row))
    assert False, "show logs"
