"""Vertical-slice bench: Quartus-style bootloader -> doorbell -> payload.

Implementation owned by the integration workstream (orchestrator). The bench
drives ``ingrid_boot_slice_sim``: it models the shared RAM behind the core's
Avalon master, bridges mailbox-window commands to the real mailbox s0 port
across the 40/50 MHz domains, releases the core, and checks the whole
protocol with the real linked bootloader/payload images.  The placeholder
test only proves elaboration; replace it.
"""

import cocotb


@cocotb.test()
async def scaffold_elaborates(dut):
    """SCAFFOLD: replaced by the full boot-slice suite."""
    assert dut is not None
