"""Directed WFI coverage for ``ingrid_spade_core`` (docs/19 section 5).

Implementation owned by the WFI workstream: decode, immediate completion on
an already-pending locally enabled interrupt, wake on ``(mie & mip) != 0``
with ``mstatus.MIE=0`` (resume at pc+4, no trap), trap on wake with
``mstatus.MIE=1`` with ``mepc = pc+4`` and the correct ``mcause``, no Avalon
traffic while waiting, masking, MRET, reset, and memory transactions around
the wait.  The placeholder test only proves elaboration; replace it.
"""

import cocotb


@cocotb.test()
async def scaffold_elaborates(dut):
    """SCAFFOLD: replaced by the full WFI suite."""
    assert dut is not None
