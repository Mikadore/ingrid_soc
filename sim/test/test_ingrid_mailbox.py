"""cocotb bench for the ingrid_mailbox doorbell peripheral (docs/19 section 4).

Implementation owned by the mailbox workstream: this module must drive both
Avalon slave views (64-bit core `s0`, 32-bit HPS `s1`), the shadow/doorbell
protocol, the seq-checked ACK, sticky diagnostics, byte enables, reset, and
the `irq` level.  The placeholder test only proves elaboration; replace it.
"""

import cocotb


@cocotb.test()
async def scaffold_elaborates(dut):
    """SCAFFOLD: replaced by the full mailbox protocol suite."""
    assert dut is not None
