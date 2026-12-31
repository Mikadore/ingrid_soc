"""Tier 2 Real-Interconnect Warm-Restart Torture Suite (Goal 2 & Goal 3).

Drives ``sim/bringup/ingrid_restart_qsys_sim.sv``, which instantiates the
ACTUAL QSys-generated ``soc_system_mm_interconnect_0`` (with its 4 real
``altera_avalon_st_handshake_clock_crosser`` instances) and
``altera_irq_clock_crosser`` alongside ``ingrid_spade_core_wrapper``,
``ingrid_bringup``, ``ingrid_mailbox``, ``ingrid_uart_wrapper``,
``ingrid_clint_wrapper``, and a 128 KB dual-port BRAM model.

Monitors & invariants checked continuously on every test:
  1. **Continuous Avalon-MM Stability Monitor** (every ``clk_core`` edge):
     whenever ``(avm_read || avm_write) && avm_waitrequest``, ``avm_read``,
     ``avm_write``, ``avm_address``, ``avm_writedata``, and ``avm_byteenable``
     must remain 100% identical on the next cycle — including across restart
     triggers, timeouts, and permanent stalls.
  2. **Dual-Side Write Scoreboard** (``clk_core`` acceptance -> ``clk_hps``
     commit across real handshake crossers ``crosser_001`` [BRAM] and
     ``crosser`` [Mailbox]):
       - 100% of accepted run-K writes commit with exact address/data/be
         BEFORE ``mbox_soft_rst`` rises;
       - ZERO late writes from run K commit at or after ``mbox_soft_rst``;
       - ZERO stale ``readdatavalid`` pulses while the core is held.
  3. **Complete Reset & Retention Checks:**
       - ``x1..x31 == 0`` via ``dbg_addr``/``dbg_value`` when held;
       - first instruction fetch after release is ``PC == 0x0000_0000``;
       - ``mailbox_irq == 0``, ``mailbox_hps_irq == 0``,
         ``mailbox_irq_crosser_sender == 0``, ``CORE_STATUS == 0``,
         ``HPS_NOTIFY == 0``, ``DOORBELL_COUNT == 0``;
       - ``uart_irq == 0``, ``clint_irq_software == 0``, ``clint_irq_timer == 0``;
       - shared RAM canary words 100% intact across all restarts.

Compatible with both Verilator and Questa; all randomized runs use fixed
reproducible seeds.
"""

from collections import deque
import os
from pathlib import Path
import random
import struct

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from pybuild.config.project import load_project

_ROOT = Path(os.environ.get("INGRID_ROOT", Path(__file__).resolve().parents[2]))
_PM = load_project(_ROOT).platform_map

BU_REG = {r.name: r.offset for r in _PM.bringup_regs}
MBOX_REG = {r.name: r.offset for r in _PM.mailbox_regs}
MBOX_WORD = {name: off >> 3 for name, off in MBOX_REG.items()}

MBOX_BASE = _PM.mailbox_core_base
UART_BASE = _PM.uart_core_base
CLINT_BASE = _PM.clint_core_base
CACHE_CTRL_REG = {r.name: r.offset for r in _PM.cache_ctrl_regs}
DDR_CORE_BASE = _PM.ddr_core.base
DDR_SIZE = _PM.ddr_core.size
DDR_F2SDRAM_WORD_BASE = _PM.ddr_f2sdram_word_base
DDR_F2SDRAM_WORD_COUNT = DDR_SIZE // 32
PAYLOAD_BASE = _PM.payload.base
HANDOFF_BASE = _PM.handoff.base
RESULT_BASE = _PM.result.base
RESULT_MAGIC = _PM.result_magic
HANDOFF_MAGIC = _PM.handoff_magic


def _bu_bit(reg_name: str, bit_name: str) -> int:
    for bf in _PM.bringup_bitfields:
        if bf.register == reg_name and bf.name == bit_name:
            return 1 << bf.bit
    raise KeyError((reg_name, bit_name))


def _bu_field(reg_name: str, field_name: str) -> tuple[int, int]:
    for f in _PM.bringup_fields:
        if f.register == reg_name and f.name == field_name:
            return (f.shift, f.mask)
    raise KeyError((reg_name, field_name))


def _bu_enum(group: str) -> dict[str, int]:
    return {e.name: e.value for e in _PM.bringup_enums if e.group == group}


CTRL_CORE_RELEASE = _bu_bit("CONTROL", "CORE_RELEASE")
ST_CORE_RELEASED = _bu_bit("STATUS", "CORE_RELEASED")
ST_CORE_HELD = _bu_bit("STATUS", "CORE_HELD")
RCTRL_REQ = _bu_bit("RESTART_CTRL", "RESTART_REQ")
RCTRL_AUTO_RESUME = _bu_bit("RESTART_CTRL", "AUTO_RESUME")

RST_BUSY = _bu_bit("RESTART_STATUS", "BUSY")
RST_DONE = _bu_bit("RESTART_STATUS", "DONE")
RST_ERR_TIMEOUT = _bu_bit("RESTART_STATUS", "ERR_TIMEOUT")
RST_ERR_OVERLAP = _bu_bit("RESTART_STATUS", "ERR_OVERLAP")
RST_STALL_ACTIVE = _bu_bit("RESTART_STATUS", "STALL_ACTIVE")
RST_CORE_HELD = _bu_bit("RESTART_STATUS", "CORE_HELD")
RST_FAULT_SHIFT, RST_FAULT_MASK = _bu_field("RESTART_STATUS", "FAULT_STAGE")
RST_LIVE_SHIFT, RST_LIVE_MASK = _bu_field("RESTART_STATUS", "LIVE_STAGE")

DRAIN_STAGE = _bu_enum("DRAIN_STAGE")
FSM_STATE = _bu_enum("FSM_STATE")

# Scratch and canary addresses inside reserved 32 KiB BRAM (0x4000..0x7FFF).
SCRATCH_BASE = 0x6000
CANARY_ADDRS = (0x7D00, 0x7D40, 0x7D80, 0x7DC0, 0x7F00, 0x7F80)
CANARY_VALUES = (
    0xCAFE_BABE_1111_0001,
    0xDEAD_BEEF_2222_0002,
    0x0123_4567_89AB_CDEF,
    0xFEDC_BA98_7654_3210,
    0xA5A5_5A5A_1357_2468,
    0x9988_7766_5544_3322,
)


def _int(value) -> int:
    try:
        return int(value)
    except ValueError:
        return 0


def _gray_to_bin4(g: int) -> int:
    b3 = (g >> 3) & 1
    b2 = b3 ^ ((g >> 2) & 1)
    b1 = b2 ^ ((g >> 1) & 1)
    b0 = b1 ^ (g & 1)
    return (b3 << 3) | (b2 << 2) | (b1 << 1) | b0


class SparseDdr256:
    """Sparse 64 MiB 256-bit DDR model for avm_ddr in ingrid_restart_qsys_sim."""

    def __init__(self) -> None:
        self.lines: dict[int, bytearray] = {}

    def load(self, core_addr: int, blob: bytes) -> None:
        offset = core_addr - DDR_CORE_BASE
        assert 0 <= offset and offset + len(blob) <= DDR_SIZE
        pos = 0
        while pos < len(blob):
            line_off = (offset + pos) & ~0x1F
            in_line = (offset + pos) & 0x1F
            chunk = min(32 - in_line, len(blob) - pos)
            buf = self.lines.setdefault(line_off, bytearray(32))
            buf[in_line:in_line + chunk] = blob[pos:pos + chunk]
            pos += chunk

    def read_line(self, word_addr: int) -> int:
        assert DDR_F2SDRAM_WORD_BASE <= word_addr < DDR_F2SDRAM_WORD_BASE + DDR_F2SDRAM_WORD_COUNT, (
            f"avm_ddr read outside carveout: {word_addr:#x}"
        )
        buf = self.lines.get((word_addr - DDR_F2SDRAM_WORD_BASE) << 5)
        return 0 if buf is None else int.from_bytes(buf, "little")

    def write_line(self, word_addr: int, data: int, be: int) -> None:
        assert DDR_F2SDRAM_WORD_BASE <= word_addr < DDR_F2SDRAM_WORD_BASE + DDR_F2SDRAM_WORD_COUNT, (
            f"avm_ddr write outside carveout: {word_addr:#x}"
        )
        buf = self.lines.setdefault((word_addr - DDR_F2SDRAM_WORD_BASE) << 5, bytearray(32))
        raw = data.to_bytes(32, "little")
        for idx in range(32):
            if (be >> idx) & 1:
                buf[idx] = raw[idx]


# ---------------------------------------------------------------------------
# Minimal RV64IM instruction encoder for deterministic torture workloads
# ---------------------------------------------------------------------------
def _lui(rd: int, imm20: int) -> int:
    return ((imm20 & 0xFFFFF) << 12) | ((rd & 0x1F) << 7) | 0x37


def _addi(rd: int, rs1: int, imm12: int) -> int:
    return ((imm12 & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((rd & 0x1F) << 7) | 0x13


def _andi(rd: int, rs1: int, imm12: int) -> int:
    return ((imm12 & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (7 << 12) | ((rd & 0x1F) << 7) | 0x13


def _add(rd: int, rs1: int, rs2: int) -> int:
    return ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((rd & 0x1F) << 7) | 0x33


def _div(rd: int, rs1: int, rs2: int) -> int:
    return (1 << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | (4 << 12) | ((rd & 0x1F) << 7) | 0x33


def _sd(rs2: int, rs1: int, imm12: int) -> int:
    imm = imm12 & 0xFFF
    return (((imm >> 5) & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | (3 << 12) | ((imm & 0x1F) << 7) | 0x23


def _ld(rd: int, rs1: int, imm12: int) -> int:
    return ((imm12 & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | (3 << 12) | ((rd & 0x1F) << 7) | 0x03


def _jal(rd: int, offset: int) -> int:
    imm = offset & 0x1FFFFF
    b20 = (imm >> 20) & 1
    b10_1 = (imm >> 1) & 0x3FF
    b11 = (imm >> 11) & 1
    b19_12 = (imm >> 12) & 0xFF
    return (b20 << 31) | (b10_1 << 21) | (b11 << 20) | (b19_12 << 12) | ((rd & 0x1F) << 7) | 0x6F


WFI_INSN = 0x10500073


def _pack_insns(insns: list[int]) -> bytes:
    return b"".join(struct.pack("<I", insn & 0xFFFF_FFFF) for insn in insns)


def prog_dual_crosser_uart_clint_div_storm(*, dirty_all_regs: bool = False) -> bytes:
    """RV64IM torture program that hammers ALL 4 interconnect slaves + MDU:
      - Optionally populates x1..x31 with non-zero sentinels (proves full regfile reset).
      - Tight loop:
          * back-to-back posted stores to BRAM (crosser_001) + Mailbox
            CORE_STATUS & HPS_NOTIFY (crosser) -> dual-crosser posted writes!
          * loads from BRAM (crosser_003) and Mailbox ID (crosser_002);
          * bursts of UART DATA writes (fills 8-entry TX FIFO -> waitrequest=1);
          * CLINT MTIMECMP write & MTIME read;
          * 64-cycle DIV instruction.
    """
    insns: list[int] = []
    # Base pointers: x1=BRAM scratch (0x6000), x2=MBOX (0x20000),
    # x3=UART (0x20100), x4=CLINT (0x20200), x5=1 (HPS_NOTIFY),
    # x6=counter, x8=dividend, x9=divisor.
    insns.append(_lui(1, SCRATCH_BASE >> 12))
    insns.append(_lui(2, MBOX_BASE >> 12))
    insns.append(_addi(3, 2, UART_BASE - MBOX_BASE))
    insns.append(_addi(4, 2, CLINT_BASE - MBOX_BASE))
    insns.append(_addi(5, 0, 1))
    insns.append(_addi(6, 0, 0x120))
    insns.append(_addi(8, 0, 0x7FF))
    insns.append(_addi(9, 0, 13))
    if dirty_all_regs:
        insns.append(_addi(7, 0, 0x3F8))
        for r in range(10, 32):
            insns.append(_addi(r, 0, 0x100 + r))

    loop_idx = len(insns)
    # Increment counter and compute scratch addr x10 = x1 + (x6 & 0x3F8).
    insns.append(_addi(6, 6, 8))
    insns.append(_andi(10, 6, 0x3F8))
    insns.append(_add(10, 1, 10))
    # Dual-crosser back-to-back posted writes: BRAM -> MBOX CORE_STATUS -> BRAM -> MBOX HPS_NOTIFY.
    insns.append(_sd(6, 10, 0))                         # BRAM scratch write (crosser_001)
    insns.append(_sd(6, 2, MBOX_REG["CORE_STATUS"]))    # Mailbox CORE_STATUS (crosser)
    insns.append(_sd(8, 10, 8))                         # Second BRAM write (crosser_001)
    insns.append(_sd(5, 2, MBOX_REG["HPS_NOTIFY"]))     # Mailbox HPS_NOTIFY (crosser)
    # Interleaved reads on both crossers.
    insns.append(_ld(12, 10, 0))                        # BRAM read (crosser_003)
    insns.append(_ld(13, 2, MBOX_REG["ID"]))            # Mailbox read (crosser_002)
    # Burst 4 bytes per iteration to UART TX DATA (fills 8-entry TX FIFO in 2-3 iters).
    for ch in range(4):
        insns.append(_addi(14, 0, 0x41 + ch))
        insns.append(_sd(14, 3, 0))
    # CLINT write + read.
    insns.append(_sd(6, 4, 0x10))                       # CLINT MTIMECMP
    insns.append(_ld(15, 4, 0x08))                      # CLINT MTIME
    # 64-cycle signed DIV.
    insns.append(_div(16, 8, 9))
    # Jump back to loop_idx.
    back_off = (loop_idx - len(insns)) * 4
    insns.append(_jal(0, back_off))
    return _pack_insns(insns)


def prog_wfi_after_notify() -> bytes:
    """Dirty x1..x15, publish CORE_STATUS=READY + HPS_NOTIFY=1, then spin in WFI."""
    insns = [
        _lui(2, MBOX_BASE >> 12),
        _addi(5, 0, 1),
        *[_addi(r, 0, 0x200 + r) for r in range(6, 16)],
        _sd(5, 2, MBOX_REG["CORE_STATUS"]),
        _sd(5, 2, MBOX_REG["HPS_NOTIFY"]),
    ]
    wfi_idx = len(insns)
    insns.append(WFI_INSN)
    insns.append(_jal(0, (wfi_idx - len(insns)) * 4))
    return _pack_insns(insns)


def prog_div_heavy_loop() -> bytes:
    """Dirty x1..x15 and execute tight 64-cycle DIV + BRAM writes."""
    insns = [
        _lui(1, SCRATCH_BASE >> 12),
        _lui(2, MBOX_BASE >> 12),
        _addi(5, 0, 1),
        _addi(8, 0, 0x7AB),
        _addi(9, 0, 17),
        *[_addi(r, 0, 0x300 + r) for r in range(10, 16)],
        _sd(5, 2, MBOX_REG["HPS_NOTIFY"]),
    ]
    loop_idx = len(insns)
    insns.append(_div(10, 8, 9))
    insns.append(_div(11, 10, 9))
    insns.append(_sd(10, 1, 0))
    insns.append(_jal(0, (loop_idx - len(insns)) * 4))
    return _pack_insns(insns)


def prog_read_alignment_loop() -> bytes:
    """Tight read loop alternating fast core-domain reads (CLINT MSIP, UART
    STATUS) and crossed delayed reads (BRAM scratch, Mailbox ID)."""
    insns = [
        _lui(1, SCRATCH_BASE >> 12),
        _lui(2, MBOX_BASE >> 12),
        _addi(3, 2, UART_BASE - MBOX_BASE),
        _addi(4, 2, CLINT_BASE - MBOX_BASE),
        _addi(5, 0, 1),
    ]
    loop_idx = len(insns)
    insns.append(_ld(10, 4, 0x00))              # CLINT MSIP (fast core-domain read)
    insns.append(_ld(11, 3, 0x08))              # UART STATUS (fast core-domain read)
    insns.append(_ld(12, 1, 0x00))              # BRAM scratch (crossed delayed read)
    insns.append(_ld(13, 2, MBOX_REG["ID"]))    # Mailbox ID (crossed delayed read)
    insns.append(_sd(5, 2, MBOX_REG["HPS_NOTIFY"]))
    insns.append(_jal(0, (loop_idx - len(insns)) * 4))
    return _pack_insns(insns)


def _start_clock(signal, high_ns: int, low_ns: int, offset_ns: int = 0):
    """Create a GPI-accelerated clock with the requested phase offset."""
    signal.value = 0
    clock = Clock(
        signal,
        high_ns + low_ns,
        unit="ns",
        period_high=high_ns,
    )
    if offset_ns <= 0:
        clock.start(start_high=False)
        return clock, None

    async def _delayed_start() -> None:
        await Timer(offset_ns, unit="ns")
        clock.start(start_high=False)

    return clock, cocotb.start_soon(_delayed_start())


class RealInterconnectBench:
    """Full-system harness for ingrid_restart_qsys_sim with continuous monitors."""

    def __init__(
        self,
        dut,
        *,
        hps_hi_ns: int = 10,
        hps_lo_ns: int = 10,
        core_hi_ns: int = 12,
        core_lo_ns: int = 13,
        core_offset_ns: int = 3,
    ):
        self.dut = dut
        self._drive_idle()
        dut.base_reset.value = 1

        self._tasks = []
        self._clocks = []
        clk_hps, delayed = _start_clock(dut.clk_hps, hps_hi_ns, hps_lo_ns, 0)
        self._clocks.append(clk_hps)
        if delayed is not None:
            self._tasks.append(delayed)
        clk_core, delayed = _start_clock(
            dut.clk_core, core_hi_ns, core_lo_ns, core_offset_ns
        )
        self._clocks.append(clk_core)
        if delayed is not None:
            self._tasks.append(delayed)

        # Continuous scoreboard & monitor state.
        self.ddr = SparseDdr256()
        self.fault_ddr_waitreq = False
        self.fault_ddr_hold_rdv = False
        self.ddr_stability_checks = 0
        self.bram_pending: deque[tuple[int, int, int]] = deque()
        self.mbox_pending: deque[tuple[int, int, int]] = deque()
        self.bram_writes_accepted = 0
        self.bram_writes_committed = 0
        self.mbox_writes_accepted = 0
        self.mbox_writes_committed = 0
        self.avm_stability_checks = 0
        self.restarts_completed = 0
        self.first_fetch_after_release: list[int] = []
        self._awaiting_first_fetch = False
        self._prev_core_released = 0
        self._prev_mbox_rst = 0
        self._monitors_armed = False

    def _drive_idle(self):
        d = self.dut
        d.bu_address.value = 0
        d.bu_read.value = 0
        d.bu_write.value = 0
        d.bu_writedata.value = 0
        d.bu_byteenable.value = 0xF
        d.mbox_address.value = 0
        d.mbox_read.value = 0
        d.mbox_write.value = 0
        d.mbox_writedata.value = 0
        d.mbox_byteenable.value = 0xF
        d.cache_address.value = 0
        d.cache_read.value = 0
        d.cache_write.value = 0
        d.cache_writedata.value = 0
        d.cache_byteenable.value = 0xF
        d.bram_s1_address.value = 0
        d.bram_s1_read.value = 0
        d.bram_s1_write.value = 0
        d.bram_s1_writedata.value = 0
        d.bram_s1_byteenable.value = 0xF
        d.avm_ddr_waitrequest.value = 0
        d.avm_ddr_readdata.value = 0
        d.avm_ddr_readdatavalid.value = 0
        d.uart_rx.value = 1
        d.fault_avm_waitreq.value = 0
        d.fault_avm_hold_rdv.value = 0
        d.fault_uart_waitreq.value = 0
        d.fault_clint_waitreq.value = 0
        d.fault_cache_ctrl_waitreq.value = 0
        d.fault_plic_waitreq.value = 0
        d.fault_hdmi_waitreq.value = 0
        d.dbg_addr.value = 0

    def start_monitors(self):
        self._monitors_armed = True
        self._tasks.append(cocotb.start_soon(self._core_monitor()))
        self._tasks.append(cocotb.start_soon(self._hps_monitor()))
        self._tasks.append(cocotb.start_soon(self._ddr_responder()))

    def stop(self):
        cocotb.log.info(
            "SCOREBOARD bram_writes=%d/%d mbox_writes=%d/%d avm_stability_checks=%d restarts=%d",
            self.bram_writes_committed,
            self.bram_writes_accepted,
            self.mbox_writes_committed,
            self.mbox_writes_accepted,
            self.avm_stability_checks,
            self.restarts_completed,
        )
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        for clock in self._clocks:
            try:
                clock.stop()
            except RuntimeError:
                pass
        self._clocks.clear()

    async def hard_reset(self, cycles: int = 6):
        d = self.dut
        self._monitors_armed = False
        self._drive_idle()
        d.base_reset.value = 1
        for _ in range(cycles):
            await RisingEdge(d.clk_hps)
            await RisingEdge(d.clk_core)
        await Timer(1, unit="ns")
        d.base_reset.value = 0
        await RisingEdge(d.clk_hps)
        await RisingEdge(d.clk_core)
        await Timer(1, unit="ns")
        self.bram_pending.clear()
        self.mbox_pending.clear()
        self._prev_core_released = 0
        self._prev_mbox_rst = 0
        self._awaiting_first_fetch = False
        self._monitors_armed = True

    async def _core_monitor(self):
        """Continuous Avalon-MM stability monitor + clk_core write acceptance tracker."""
        d = self.dut
        stalled_cmd = None
        while True:
            await RisingEdge(d.clk_core)
            if not self._monitors_armed or _int(d.base_reset.value) == 1:
                stalled_cmd = None
                self._prev_core_released = 0
                self._awaiting_first_fetch = False
                continue

            rd = _int(d.obs_avm_read.value)
            wr = _int(d.obs_avm_write.value)
            addr = _int(d.obs_avm_address.value)
            wdata = _int(d.obs_avm_writedata.value)
            be = _int(d.obs_avm_byteenable.value)
            waitreq = _int(d.obs_avm_waitrequest.value)
            rdv = _int(d.obs_avm_readdatavalid.value)
            released = _int(d.core_released.value)
            drain_ack = _int(d.drain_ack.value)

            # Assert 100% Avalon-MM command stability across waitrequest=1 cycles.
            assert not (rd and wr), "Avalon-MM violation: read and write asserted together"
            if stalled_cmd is not None:
                assert (rd, wr, addr, wdata, be) == stalled_cmd, (
                    f"Avalon-MM stability violation during waitrequest=1: "
                    f"prev={stalled_cmd} now={(rd, wr, addr, wdata, be)}"
                )
                self.avm_stability_checks += 1

            if (rd or wr) and waitreq:
                stalled_cmd = (rd, wr, addr, wdata, be)
            else:
                stalled_cmd = None

            # Track first instruction fetch right after core release.
            if released == 1 and self._prev_core_released == 0:
                self._awaiting_first_fetch = True
            self._prev_core_released = released
            if self._awaiting_first_fetch and rd and not waitreq:
                self.first_fetch_after_release.append(addr)
                self._awaiting_first_fetch = False

            # Zero stale readdatavalid once wrapper is parked in C_HOLD_RESET.
            if drain_ack == 1:
                assert rdv == 0, "Stale readdatavalid arrived while drain_ack == 1"
                assert rd == 0 and wr == 0, "Command asserted while drain_ack == 1"

            # Record accepted posted writes crossing to clk_hps.
            if wr and not waitreq:
                if 0 <= addr < _PM.bram.size:
                    self.bram_pending.append(((addr >> 3) & 0xFFF, wdata, be))
                    self.bram_writes_accepted += 1
                elif MBOX_BASE <= addr < MBOX_BASE + _PM.mailbox_core_span:
                    self.mbox_pending.append(((addr >> 3) & 0x1F, wdata, be))
                    self.mbox_writes_accepted += 1

    async def _ddr_responder(self):
        """256-bit WORDS-addressed DDR slave responder + stability monitor on clk_core."""
        d = self.dut
        stalled_cmd = None
        pending_reads: deque[int] = deque()
        while True:
            await Timer(1, unit="ns")
            if _int(d.base_reset.value) == 1:
                stalled_cmd = None
                pending_reads.clear()
                d.avm_ddr_waitrequest.value = 0
                d.avm_ddr_readdatavalid.value = 0
                d.avm_ddr_readdata.value = 0
                await RisingEdge(d.clk_core)
                continue

            rd = _int(d.avm_ddr_read.value)
            wr = _int(d.avm_ddr_write.value)
            addr = _int(d.avm_ddr_address.value)
            burst = _int(d.avm_ddr_burstcount.value)
            wdata = _int(d.avm_ddr_writedata.value)
            be = _int(d.avm_ddr_byteenable.value)
            assert not (rd and wr), "avm_ddr read & write asserted together"

            rdv_out = 0
            rdata_out = 0
            if pending_reads and not self.fault_ddr_hold_rdv:
                rdata_out = pending_reads.popleft()
                rdv_out = 1

            if rd or wr:
                assert burst == 1, f"avm_ddr_burstcount={burst} != 1"
                sig = (rd, wr, addr, burst, wdata, be)
                if stalled_cmd is not None:
                    assert sig == stalled_cmd, (
                        f"avm_ddr stability violation: prev={stalled_cmd} now={sig}"
                    )
                    self.ddr_stability_checks += 1
                if self.fault_ddr_waitreq:
                    d.avm_ddr_waitrequest.value = 1
                    stalled_cmd = sig
                else:
                    d.avm_ddr_waitrequest.value = 0
                    stalled_cmd = None
                    if wr:
                        self.ddr.write_line(addr, wdata, be)
                    else:
                        pending_reads.append(self.ddr.read_line(addr))
            else:
                assert stalled_cmd is None, "stalled avm_ddr command dropped before acceptance"
                d.avm_ddr_waitrequest.value = 0

            d.avm_ddr_readdatavalid.value = rdv_out
            d.avm_ddr_readdata.value = rdata_out
            await RisingEdge(d.clk_core)

    async def _hps_monitor(self):
        """Destination-side (clk_hps) write-commit & reset-ordering scoreboard."""
        d = self.dut
        while True:
            await RisingEdge(d.clk_hps)
            if not self._monitors_armed or _int(d.base_reset.value) == 1:
                self._prev_mbox_rst = 0
                continue

            mbox_rst = _int(d.mbox_soft_rst.value)
            bram_wr = _int(d.obs_bram_s2_commit_write.value)
            mbox_wr = _int(d.obs_mbox_s0_write.value)

            # At the exact edge mbox_soft_rst asserts (and throughout it), ZERO
            # run-K writes may still be in flight or committing on clk_hps!
            if mbox_rst == 1:
                assert len(self.bram_pending) == 0, (
                    f"Late BRAM writes still pending when mbox_soft_rst=1: {len(self.bram_pending)}"
                )
                assert len(self.mbox_pending) == 0, (
                    f"Late Mailbox writes still pending when mbox_soft_rst=1: {len(self.mbox_pending)}"
                )
                assert bram_wr == 0, "Late BRAM s2 write committed during mbox_soft_rst=1"
                assert mbox_wr == 0, "Late Mailbox s0 write committed during mbox_soft_rst=1"
                assert _int(d.drain_ack.value) == 1, "mbox_soft_rst=1 while drain_ack=0"

            if bram_wr:
                assert len(self.bram_pending) > 0, (
                    f"Phantom BRAM s2 write at word {_int(d.obs_bram_s2_address.value):#x}"
                )
                exp_w, exp_d, exp_be = self.bram_pending.popleft()
                obs_w = _int(d.obs_bram_s2_address.value)
                obs_d = _int(d.obs_bram_s2_writedata.value)
                obs_be = _int(d.obs_bram_s2_byteenable.value)
                assert (obs_w, obs_d, obs_be) == (exp_w, exp_d, exp_be), (
                    f"BRAM write mismatch: got ({obs_w:#x},{obs_d:#x},{obs_be:#x}) "
                    f"expected ({exp_w:#x},{exp_d:#x},{exp_be:#x})"
                )
                self.bram_writes_committed += 1

            if mbox_wr:
                assert len(self.mbox_pending) > 0, (
                    f"Phantom Mailbox s0 write at word {_int(d.obs_mbox_s0_address.value):#x}"
                )
                exp_w, exp_d, exp_be = self.mbox_pending.popleft()
                obs_w = _int(d.obs_mbox_s0_address.value)
                obs_d = _int(d.obs_mbox_s0_writedata.value)
                obs_be = _int(d.obs_mbox_s0_byteenable.value)
                assert (obs_w, obs_d, obs_be) == (exp_w, exp_d, exp_be), (
                    f"Mailbox write mismatch: got ({obs_w:#x},{obs_d:#x},{obs_be:#x}) "
                    f"expected ({exp_w:#x},{exp_d:#x},{exp_be:#x})"
                )
                self.mbox_writes_committed += 1

            self._prev_mbox_rst = mbox_rst

    # ------------------------------------------------------------------
    # HPS MMIO accessors (clk_hps)
    # ------------------------------------------------------------------
    async def hps_step(self, cycles: int = 1):
        for _ in range(cycles):
            await RisingEdge(self.dut.clk_hps)
        await Timer(1, unit="ns")

    async def core_step(self, cycles: int = 1):
        for _ in range(cycles):
            await RisingEdge(self.dut.clk_core)
        await Timer(1, unit="ns")

    async def bu_write(self, offset: int, value: int, be: int = 0xF):
        d = self.dut
        d.bu_address.value = offset
        d.bu_writedata.value = value
        d.bu_byteenable.value = be
        d.bu_write.value = 1
        d.bu_read.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        d.bu_write.value = 0

    async def bu_read(self, offset: int) -> int:
        d = self.dut
        d.bu_address.value = offset
        d.bu_read.value = 1
        d.bu_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        val = _int(d.bu_readdata.value)
        d.bu_read.value = 0
        return val

    async def mbox_write32(self, offset: int, value: int, be: int = 0xF):
        d = self.dut
        d.mbox_address.value = offset
        d.mbox_writedata.value = value
        d.mbox_byteenable.value = be
        d.mbox_write.value = 1
        d.mbox_read.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        d.mbox_write.value = 0

    async def mbox_read32(self, offset: int) -> int:
        d = self.dut
        d.mbox_address.value = offset
        d.mbox_read.value = 1
        d.mbox_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        val = _int(d.mbox_readdata.value)
        d.mbox_read.value = 0
        return val

    async def mbox_write64(self, name: str, value: int):
        off = MBOX_REG[name]
        await self.mbox_write32(off, value & 0xFFFF_FFFF)
        await self.mbox_write32(off + 4, (value >> 32) & 0xFFFF_FFFF)

    async def mbox_read64(self, name: str) -> int:
        off = MBOX_REG[name]
        lo = await self.mbox_read32(off)
        hi = await self.mbox_read32(off + 4)
        return (hi << 32) | lo

    async def cache_read32(self, offset: int) -> int:
        d = self.dut
        d.cache_address.value = offset
        d.cache_read.value = 1
        d.cache_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        val = _int(d.cache_readdata.value)
        d.cache_read.value = 0
        return val

    async def bram_write32(self, addr: int, value: int, be: int = 0xF):
        d = self.dut
        d.bram_s1_address.value = addr
        d.bram_s1_writedata.value = value
        d.bram_s1_byteenable.value = be
        d.bram_s1_write.value = 1
        d.bram_s1_read.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        d.bram_s1_write.value = 0

    async def bram_read32(self, addr: int) -> int:
        d = self.dut
        d.bram_s1_address.value = addr
        d.bram_s1_read.value = 1
        d.bram_s1_write.value = 0
        await Timer(1, unit="ns")
        await RisingEdge(d.clk_hps)
        await Timer(1, unit="ns")
        val = _int(d.bram_s1_readdata.value)
        d.bram_s1_read.value = 0
        return val

    async def bram_write64(self, addr: int, value: int):
        await self.bram_write32(addr, value & 0xFFFF_FFFF)
        await self.bram_write32(addr + 4, (value >> 32) & 0xFFFF_FFFF)

    async def bram_read64(self, addr: int) -> int:
        lo = await self.bram_read32(addr)
        hi = await self.bram_read32(addr + 4)
        return (hi << 32) | lo

    async def load_bram_bytes(self, base: int, blob: bytes):
        padded = blob + b"\x00" * ((4 - (len(blob) % 4)) % 4)
        for off in range(0, len(padded), 4):
            word = struct.unpack_from("<I", padded, off)[0]
            await self.bram_write32(base + off, word)

    async def write_canaries(self):
        for addr, val in zip(CANARY_ADDRS, CANARY_VALUES):
            await self.bram_write64(addr, val)

    async def verify_canaries(self):
        for addr, expected in zip(CANARY_ADDRS, CANARY_VALUES):
            got = await self.bram_read64(addr)
            assert got == expected, (
                f"BRAM canary corrupted at {addr:#x}: got {got:#x} expected {expected:#x}"
            )

    async def check_all_regs_zero(self):
        """Assert x1..x31 are all 0 via dbg_addr/dbg_value."""
        d = self.dut
        for reg in range(1, 32):
            d.dbg_addr.value = reg
            await Timer(1, unit="ns")
            val = _int(d.dbg_value.value)
            assert val == 0, f"Architectural register x{reg} not zero after restart: {val:#x}"

    async def release_core(self):
        await self.bu_write(BU_REG["CONTROL"], CTRL_CORE_RELEASE)
        for _ in range(80):
            if _int(self.dut.core_released.value) == 1:
                break
            await self.hps_step(1)
        assert _int(self.dut.core_released.value) == 1, "core failed to release"

    async def restart_and_wait(self, *, auto_resume: bool, max_cycles: int = 1200) -> int:
        """Issue RESTART_REQ and wait until DONE=1; verify clean close & epoch +1."""
        prev_epoch = await self.bu_read(BU_REG["RESTART_EPOCH"])
        cmd = RCTRL_REQ | (RCTRL_AUTO_RESUME if auto_resume else 0)
        await self.bu_write(BU_REG["RESTART_CTRL"], cmd)

        for _ in range(max_cycles):
            rs = await self.bu_read(BU_REG["RESTART_STATUS"])
            if (rs & RST_ERR_TIMEOUT) != 0:
                stage = (rs >> RST_FAULT_SHIFT) & RST_FAULT_MASK
                raise AssertionError(f"Unexpected restart timeout at FAULT_STAGE={stage}")
            if (rs & RST_DONE) != 0:
                assert (rs & RST_BUSY) == 0, "DONE set while BUSY still 1"
                assert _int(self.dut.mbox_soft_rst.value) == 0, "DONE set while mbox_soft_rst=1"
                assert _int(self.dut.drain_ack.value) == 0, "DONE set while drain_ack=1"
                assert _int(self.dut.reset_ack.value) == 0, "DONE set while reset_ack=1"
                assert _int(self.dut.uart_soft_rst.value) == 0, "DONE set while uart_soft_rst=1"
                assert _int(self.dut.clint_soft_rst.value) == 0, "DONE set while clint_soft_rst=1"
                assert _int(self.dut.cache_ctrl_soft_rst.value) == 0, "DONE set while cache_ctrl_soft_rst=1"
                epoch = await self.bu_read(BU_REG["RESTART_EPOCH"])
                assert epoch == prev_epoch + 1, f"Epoch expected {prev_epoch + 1}, got {epoch}"
                self.restarts_completed += 1
                return epoch
            await self.hps_step(1)
        raise AssertionError(f"Restart did not complete within {max_cycles} clk_hps cycles")


# ===========================================================================
# Test 1: Dual-crosser posted-write drain, UART/CLINT/DIV stress, full reset
# ===========================================================================
@cocotb.test()
async def test_dual_crosser_posted_write_drain_and_full_reset_verification(dut):
    """Hammer BRAM + Mailbox + UART (TX FIFO full) + CLINT + DIV concurrently,
    inject warm restart (AUTO_RESUME=0), and prove 100% write drain, zero late
    writes, complete architectural/peripheral/IRQ-crosser reset, and canary
    retention."""
    bench = RealInterconnectBench(dut, core_hi_ns=12, core_lo_ns=13, core_offset_ns=3)
    bench.start_monitors()
    try:
        await bench.hard_reset()
        await bench.load_bram_bytes(0x0000, prog_dual_crosser_uart_clint_div_storm(dirty_all_regs=True))
        await bench.write_canaries()

        # Ring an HPS->core doorbell BEFORE restart so mailbox_irq and
        # mailbox_irq_crosser_sender are both 1 when warm restart fires.
        await bench.mbox_write64("REQ_META", (0x77 << 32) | 1)
        await bench.mbox_write32(MBOX_REG["DOORBELL"], 1)
        await bench.release_core()

        # Wait until both crossers have active traffic and both IRQs are high.
        for _ in range(1500):
            if (
                bench.bram_writes_accepted >= 4
                and bench.mbox_writes_accepted >= 4
                and _int(dut.mailbox_irq_crosser_sender.value) == 1
                and _int(dut.mailbox_hps_irq.value) == 1
            ):
                break
            await bench.hps_step(1)
        assert bench.bram_writes_accepted >= 4 and bench.mbox_writes_accepted >= 4
        assert _int(dut.mailbox_irq.value) == 1
        assert _int(dut.mailbox_irq_crosser_sender.value) == 1
        assert _int(dut.mailbox_hps_irq.value) == 1

        # Trigger warm restart-and-hold (AUTO_RESUME=0) right mid-storm!
        await bench.restart_and_wait(auto_resume=False)
        await bench.hps_step(4)
        await bench.core_step(4)

        # Verify complete reset across core, peripherals, mailbox, and IRQ crosser.
        assert len(bench.bram_pending) == 0
        assert len(bench.mbox_pending) == 0
        assert bench.bram_writes_committed == bench.bram_writes_accepted
        assert bench.mbox_writes_committed == bench.mbox_writes_accepted
        assert _int(dut.core_released.value) == 0
        assert (await bench.bu_read(BU_REG["STATUS"]) & ST_CORE_HELD) == ST_CORE_HELD
        await bench.check_all_regs_zero()
        assert _int(dut.mailbox_irq.value) == 0
        assert _int(dut.mailbox_hps_irq.value) == 0
        assert _int(dut.mailbox_irq_crosser_sender.value) == 0
        assert _int(dut.uart_irq.value) == 0
        assert _int(dut.clint_irq_software.value) == 0
        assert _int(dut.clint_irq_timer.value) == 0
        assert await bench.mbox_read64("CORE_STATUS") == 0
        assert await bench.mbox_read64("HPS_NOTIFY") == 0
        assert await bench.mbox_read64("DOORBELL_COUNT") == 0
        await bench.verify_canaries()

        # Release core and confirm PC starts cleanly at 0x0000_0000 and traffic resumes.
        fetches_before = len(bench.first_fetch_after_release)
        await bench.release_core()
        for _ in range(120):
            if len(bench.first_fetch_after_release) > fetches_before:
                break
            await bench.core_step(1)
        assert bench.first_fetch_after_release[-1] == 0x0000_0000, (
            f"First fetch after restart must be PC=0, got {bench.first_fetch_after_release[-1]:#x}"
        )
        # Let second run execute and produce fresh notifications.
        for _ in range(1500):
            if _int(dut.mailbox_hps_irq.value) == 1:
                break
            await bench.hps_step(1)
        assert _int(dut.mailbox_hps_irq.value) == 1
        await bench.verify_canaries()
    finally:
        bench.stop()


# ===========================================================================
# Test 2: Targeted WFI, mid-DIV, stalled-read, stalled-write, held-rdv restarts
# ===========================================================================
@cocotb.test()
async def test_targeted_wfi_div_and_boundary_restarts(dut):
    """Targeted restart boundaries: WFI, 64-cycle DIV, stalled read/write
    (waitrequest=1), and pending read response (readdatavalid delayed)."""
    bench = RealInterconnectBench(dut, core_hi_ns=12, core_lo_ns=13, core_offset_ns=7)
    bench.start_monitors()
    try:
        # --- Sub-case A: Restart while core is sleeping in WFI ---
        await bench.hard_reset()
        await bench.load_bram_bytes(0x0000, prog_wfi_after_notify())
        await bench.write_canaries()
        await bench.release_core()
        for _ in range(300):
            if _int(dut.mailbox_hps_irq.value) == 1:
                break
            await bench.hps_step(1)
        assert _int(dut.mailbox_hps_irq.value) == 1
        await bench.core_step(30)  # core is now parked in WFI

        fetches_before = len(bench.first_fetch_after_release)
        await bench.restart_and_wait(auto_resume=True)
        for _ in range(300):
            if _int(dut.mailbox_hps_irq.value) == 1 and len(bench.first_fetch_after_release) > fetches_before:
                break
            await bench.hps_step(1)
        assert bench.first_fetch_after_release[-1] == 0x0000_0000
        assert _int(dut.mailbox_hps_irq.value) == 1
        assert await bench.mbox_read32(MBOX_REG["HPS_NOTIFY"] + 4) == 1

        # --- Sub-case B: Restart mid-64-cycle DIV ---
        await bench.restart_and_wait(auto_resume=False)
        await bench.load_bram_bytes(0x0000, prog_div_heavy_loop())
        await bench.release_core()
        for _ in range(300):
            if _int(dut.mailbox_hps_irq.value) == 1:
                break
            await bench.hps_step(1)
        await bench.core_step(25)  # inside 64-cycle DIV
        await bench.restart_and_wait(auto_resume=False)
        await bench.check_all_regs_zero()
        await bench.verify_canaries()

        # --- Sub-case C: Restart during stalled read AND stalled write ---
        await bench.load_bram_bytes(0x0000, prog_dual_crosser_uart_clint_div_storm())
        await bench.release_core()
        await bench.core_step(40)

        # Stall next active read command via fault_avm_waitreq.
        dut.fault_avm_waitreq.value = 1
        for _ in range(100):
            await RisingEdge(dut.clk_core)
            if _int(dut.obs_avm_read.value) == 1 and _int(dut.obs_avm_waitrequest.value) == 1:
                break
        assert _int(dut.obs_avm_read.value) == 1 and _int(dut.obs_avm_waitrequest.value) == 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await bench.core_step(15)  # continuous stability monitor verifies every cycle
        dut.fault_avm_waitreq.value = 0
        for _ in range(400):
            if (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0:
                break
            await bench.hps_step(1)
        assert (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0

        # Stall next active write command via fault_avm_waitreq: wait until the
        # core actually asserts obs_avm_write (right after a clk_core edge),
        # then immediately raise fault_avm_waitreq before the next edge samples it!
        caught_write = False
        for _ in range(600):
            await RisingEdge(dut.clk_core)
            await Timer(1, unit="ns")
            if _int(dut.obs_avm_write.value) == 1:
                dut.fault_avm_waitreq.value = 1
                await Timer(1, unit="ns")
                caught_write = (_int(dut.obs_avm_waitrequest.value) == 1)
                if caught_write:
                    break
                dut.fault_avm_waitreq.value = 0
        assert caught_write, "failed to stall an active core write command"
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await bench.core_step(15)
        dut.fault_avm_waitreq.value = 0
        for _ in range(400):
            if (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0:
                break
            await bench.hps_step(1)
        assert (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0

        # --- Sub-case D: Restart while a read response is delayed (WAIT_CORE_RD) ---
        await bench.core_step(20)
        dut.fault_avm_hold_rdv.value = 1
        for _ in range(100):
            await RisingEdge(dut.clk_core)
            if _int(dut.obs_avm_read.value) == 1 and _int(dut.obs_avm_waitrequest.value) == 0:
                break
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await bench.core_step(15)
        dut.fault_avm_hold_rdv.value = 0
        for _ in range(400):
            if (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0:
                break
            await bench.hps_step(1)
        assert (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0
        assert bench.avm_stability_checks >= 20
        await bench.verify_canaries()
    finally:
        dut.fault_avm_waitreq.value = 0
        dut.fault_avm_hold_rdv.value = 0
        bench.stop()


# ===========================================================================
# Test 3: Stalled-target watchdog (TIMEOUT=0 & >0), FAULT_STAGE 1..6, recovery
# ===========================================================================
@cocotb.test()
async def test_stalled_target_timeout_all_fault_stages_and_recovery(dut):
    """Exercise RESTART_TIMEOUT == 0 (infinite wait) and RESTART_TIMEOUT > 0
    across QUIESCE_CMD, WAIT_CORE_RD, and all 4 barrier slaves (BRAM, MBOX,
    UART, CLINT), verifying exact FAULT_STAGE, Avalon stability, and late-unstall
    recovery (S_TIMEOUT -> S_TIMEOUT_PARKED -> W1C -> S_PARKED_READY -> retry)."""
    bench = RealInterconnectBench(dut, core_hi_ns=12, core_lo_ns=13, core_offset_ns=5)
    bench.start_monitors()
    try:
        await bench.hard_reset()
        await bench.load_bram_bytes(0x0000, prog_dual_crosser_uart_clint_div_storm())
        await bench.write_canaries()
        await bench.release_core()
        await bench.core_step(30)

        # 1. RESTART_TIMEOUT == 0: permanently stalled UART stays BUSY indefinitely.
        await bench.bu_write(BU_REG["RESTART_TIMEOUT"], 0)
        dut.fault_uart_waitreq.value = 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await bench.hps_step(140)
        rs = await bench.bu_read(BU_REG["RESTART_STATUS"])
        assert (rs & RST_BUSY) == RST_BUSY
        assert (rs & (RST_DONE | RST_ERR_TIMEOUT | RST_STALL_ACTIVE)) == 0
        assert _int(dut.mbox_soft_rst.value) == 0
        assert _int(dut.restart_req.value) == 1
        # Unstall and confirm clean completion.
        dut.fault_uart_waitreq.value = 0
        for _ in range(300):
            if (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0:
                break
            await bench.hps_step(1)
        assert (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_DONE) != 0
        epoch = await bench.bu_read(BU_REG["RESTART_EPOCH"])
        assert epoch == 1

        # Helper to verify S_TIMEOUT -> S_TIMEOUT_PARKED -> W1C -> retry recovery.
        async def verify_timeout_and_recover(expected_stage: int, release_fn):
            nonlocal epoch
            # Wait for watchdog expiry -> S_TIMEOUT.
            for _ in range(250):
                rs_now = await bench.bu_read(BU_REG["RESTART_STATUS"])
                if (rs_now & RST_ERR_TIMEOUT) != 0:
                    break
                await bench.hps_step(1)
            rs_now = await bench.bu_read(BU_REG["RESTART_STATUS"])
            assert (rs_now & RST_ERR_TIMEOUT) == RST_ERR_TIMEOUT, f"stage {expected_stage}: no timeout"
            assert (rs_now & RST_STALL_ACTIVE) == RST_STALL_ACTIVE
            assert (rs_now & RST_DONE) == 0
            assert (rs_now & RST_BUSY) == 0
            got_stage = (rs_now >> RST_FAULT_SHIFT) & RST_FAULT_MASK
            assert got_stage == expected_stage, (
                f"Expected FAULT_STAGE={expected_stage}, got {got_stage}"
            )
            assert _int(dut.restart_req.value) == 1
            assert _int(dut.mbox_soft_rst.value) == 0
            assert await bench.bu_read(BU_REG["RESTART_EPOCH"]) == epoch

            # W1C must be ignored while STALL_ACTIVE=1.
            await bench.bu_write(BU_REG["RESTART_STATUS"], RST_ERR_TIMEOUT)
            assert (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_ERR_TIMEOUT) == RST_ERR_TIMEOUT

            # Release fault -> core finishes drain and enters S_TIMEOUT_PARKED.
            release_fn()
            for _ in range(300):
                rs_now = await bench.bu_read(BU_REG["RESTART_STATUS"])
                if (rs_now & RST_STALL_ACTIVE) == 0:
                    break
                await bench.hps_step(1)
            rs_now = await bench.bu_read(BU_REG["RESTART_STATUS"])
            assert (rs_now & RST_STALL_ACTIVE) == 0
            assert (rs_now & RST_ERR_TIMEOUT) == RST_ERR_TIMEOUT, "ERR_TIMEOUT must persist until W1C"
            assert (rs_now & RST_DONE) == 0
            assert await bench.bu_read(BU_REG["RESTART_EPOCH"]) == epoch

            # W1C ERR_TIMEOUT -> S_PARKED_READY -> retry RESTART_REQ completes cleanly.
            await bench.bu_write(BU_REG["RESTART_STATUS"], RST_ERR_TIMEOUT)
            assert (await bench.bu_read(BU_REG["RESTART_STATUS"]) & RST_ERR_TIMEOUT) == 0
            epoch = await bench.restart_and_wait(auto_resume=True)

        await bench.bu_write(BU_REG["RESTART_TIMEOUT"], 45)

        # 2. FAULT_STAGE = QUIESCE_CMD (1): stall core command via fault_avm_waitreq.
        await bench.core_step(25)
        dut.fault_avm_waitreq.value = 1
        for _ in range(150):
            await RisingEdge(dut.clk_core)
            if (_int(dut.obs_avm_read.value) or _int(dut.obs_avm_write.value)) and _int(dut.obs_avm_waitrequest.value):
                break
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["QUIESCE_CMD"],
            lambda: setattr(dut.fault_avm_waitreq, "value", 0),
        )

        # 3. FAULT_STAGE = WAIT_CORE_RD (2): hold core read response.
        await bench.core_step(25)
        dut.fault_avm_hold_rdv.value = 1
        for _ in range(150):
            await RisingEdge(dut.clk_core)
            if _int(dut.obs_avm_read.value) == 1 and _int(dut.obs_avm_waitrequest.value) == 0:
                break
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["WAIT_CORE_RD"],
            lambda: setattr(dut.fault_avm_hold_rdv, "value", 0),
        )

        # 4. FAULT_STAGE = BARRIER_BRAM (3): stall when wrapper reaches BARRIER_BRAM.
        await bench.core_step(20)
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        for _ in range(200):
            await RisingEdge(dut.clk_core)
            if _gray_to_bin4(_int(dut.drain_stage_gray.value)) == DRAIN_STAGE["BARRIER_BRAM"]:
                dut.fault_avm_hold_rdv.value = 1
                break
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_BRAM"],
            lambda: setattr(dut.fault_avm_hold_rdv, "value", 0),
        )

        # 5. FAULT_STAGE = BARRIER_MBOX (4): stall when wrapper reaches BARRIER_MBOX.
        await bench.core_step(20)
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        for _ in range(200):
            await RisingEdge(dut.clk_core)
            if _gray_to_bin4(_int(dut.drain_stage_gray.value)) == DRAIN_STAGE["BARRIER_MBOX"]:
                dut.fault_avm_hold_rdv.value = 1
                break
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_MBOX"],
            lambda: setattr(dut.fault_avm_hold_rdv, "value", 0),
        )

        # 6. FAULT_STAGE = BARRIER_UART (5): stall real UART slave port directly!
        epoch = await bench.restart_and_wait(auto_resume=False)  # start from C_HELD -> skips core cmd
        dut.fault_uart_waitreq.value = 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_UART"],
            lambda: setattr(dut.fault_uart_waitreq, "value", 0),
        )

        # 7. FAULT_STAGE = BARRIER_CLINT (6): stall real CLINT slave port directly!
        epoch = await bench.restart_and_wait(auto_resume=False)
        dut.fault_clint_waitreq.value = 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_CLINT"],
            lambda: setattr(dut.fault_clint_waitreq, "value", 0),
        )

        # 8. FAULT_STAGE = BARRIER_CACHE_CTRL (7): stall real CACHE_CTRL s0 port!
        epoch = await bench.restart_and_wait(auto_resume=False)
        dut.fault_cache_ctrl_waitreq.value = 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_CACHE_CTRL"],
            lambda: setattr(dut.fault_cache_ctrl_waitreq, "value", 0),
        )

        # 8b. FAULT_STAGE = BARRIER_PLIC (11): stall real PLIC s0 port!
        epoch = await bench.restart_and_wait(auto_resume=False)
        dut.fault_plic_waitreq.value = 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_PLIC"],
            lambda: setattr(dut.fault_plic_waitreq, "value", 0),
        )

        # 8c. FAULT_STAGE = BARRIER_HDMI (12): stall real HDMI s_ctrl port!
        epoch = await bench.restart_and_wait(auto_resume=False)
        dut.fault_hdmi_waitreq.value = 1
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["BARRIER_HDMI"],
            lambda: setattr(dut.fault_hdmi_waitreq, "value", 0),
        )

        # 9. FAULT_STAGE = DRAIN_DDR (8): dirty a DDR bank, then stall avm_ddr barrier read!
        # Tiny BRAM program: write 1 word to DDR 0x8000_2000 (bank 2), then park in WFI.
        ddr_dirty_prog = _pack_insns([
            _addi(1, 0, 1),                      # x1 = 1
            (31 << 20) | (1 << 15) | (1 << 12) | (1 << 7) | 0x13,  # slli x1, x1, 31 -> 0x8000_0000
            _lui(2, 0x2),                        # x2 = 0x2000 (bank 2)
            _add(1, 1, 2),                       # x1 = 0x8000_2000
            _addi(3, 0, 0x42),                   # x3 = 0x42
            _sd(3, 1, 0),                        # sd x3, 0(x1) -> dirties bank 2!
            WFI_INSN,
            _jal(0, -4),
        ])
        epoch = await bench.restart_and_wait(auto_resume=False)
        await bench.load_bram_bytes(0x0000, ddr_dirty_prog)
        await bench.release_core()
        for _ in range(200):
            if _int(dut.dirty_bank_mask.value) == (1 << 2):
                break
            await bench.core_step(1)
        assert _int(dut.dirty_bank_mask.value) == (1 << 2), (
            f"expected bank 2 dirty, got {_int(dut.dirty_bank_mask.value):#x}"
        )
        bench.fault_ddr_waitreq = True
        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ | RCTRL_AUTO_RESUME)
        await verify_timeout_and_recover(
            DRAIN_STAGE["DRAIN_DDR"],
            lambda: setattr(bench, "fault_ddr_waitreq", False),
        )
        assert _int(dut.dirty_bank_mask.value) == 0
        assert bench.ddr_stability_checks > 0

        await bench.verify_canaries()
    finally:
        dut.fault_avm_waitreq.value = 0
        dut.fault_avm_hold_rdv.value = 0
        dut.fault_uart_waitreq.value = 0
        dut.fault_clint_waitreq.value = 0
        dut.fault_cache_ctrl_waitreq.value = 0
        dut.fault_plic_waitreq.value = 0
        dut.fault_hdmi_waitreq.value = 0
        bench.fault_ddr_waitreq = False
        bench.fault_ddr_hold_rdv = False
        bench.stop()


# ===========================================================================
# Test 4: Real Zig firmware multi-run + simultaneous HPS s1 hammering
# ===========================================================================
@cocotb.test()
async def test_real_firmware_multi_run_with_hps_hammering(dut):
    """Boot real Zig bootloader.bin + payload.bin through real QSys
    interconnect across 4 consecutive warm restarts (mixed AUTO_RESUME=0/1)
    while simultaneously hammering HPS mailbox s1, BRAM s1, and overlap probes."""
    boot_blob = (_ROOT / "build/sw/bootloader/bootloader.bin").read_bytes()
    payload_blob = (_ROOT / "build/sw/payload/payload.bin").read_bytes()

    bench = RealInterconnectBench(dut, core_hi_ns=12, core_lo_ns=13, core_offset_ns=3)
    bench.start_monitors()
    try:
        await bench.hard_reset()
        await bench.load_bram_bytes(0x0000, boot_blob)
        bench.ddr.load(PAYLOAD_BASE, payload_blob)
        await bench.write_canaries()
        await bench.release_core()

        async def wait_ready_irq():
            for _ in range(3000):
                if _int(dut.mailbox_hps_irq.value) == 1:
                    break
                await bench.hps_step(1)
            assert _int(dut.mailbox_hps_irq.value) == 1, "bootloader READY HPS IRQ missing"
            cs = await bench.mbox_read64("CORE_STATUS")
            assert (cs & 1) == 1, f"CORE_STATUS.READY not set when irq_hps rose: {cs:#x}"
            # Bootloader must have zeroed HANDOFF and RESULT before READY.
            assert await bench.bram_read64(HANDOFF_BASE) == 0, "stale HANDOFF not zeroed"
            assert await bench.bram_read64(RESULT_BASE) == 0, "stale RESULT not zeroed"
            await bench.mbox_write32(MBOX_REG["HPS_NOTIFY"], 1)
            assert _int(dut.mailbox_hps_irq.value) == 0

        async def boot_payload_seq1():
            await bench.mbox_write64("ENTRY_PC", PAYLOAD_BASE)
            await bench.mbox_write64("IMG_BASE", PAYLOAD_BASE)
            await bench.mbox_write64("IMG_LEN", len(payload_blob))
            await bench.mbox_write64("REQ_META", (1 << 32) | 1)
            await bench.mbox_write32(MBOX_REG["DOORBELL"], 1)
            for _ in range(4000):
                if _int(dut.mailbox_hps_irq.value) == 1:
                    break
                await bench.hps_step(1)
            assert _int(dut.mailbox_hps_irq.value) == 1, "boot result HPS IRQ missing"
            assert await bench.bram_read64(HANDOFF_BASE) == HANDOFF_MAGIC
            await bench.mbox_write32(MBOX_REG["HPS_NOTIFY"], 1)
            # Wait for payload to publish RESULT magic + non-zero counter.
            for _ in range(3000):
                if await bench.bram_read64(RESULT_BASE) == RESULT_MAGIC:
                    cnt = await bench.bram_read64(RESULT_BASE + 8)
                    if cnt > 0:
                        return cnt
                await bench.hps_step(1)
            raise AssertionError("payload did not publish RESULT counter")

        for run_idx, auto_resume in enumerate((True, False, True, False), start=1):
            await wait_ready_irq()
            cnt = await boot_payload_seq1()
            assert cnt > 0

            # Start warm restart and hammer HPS s1 mailbox + BRAM + overlap while busy.
            prev_epoch = await bench.bu_read(BU_REG["RESTART_EPOCH"])
            await bench.bu_write(
                BU_REG["RESTART_CTRL"],
                RCTRL_REQ | (RCTRL_AUTO_RESUME if auto_resume else 0),
            )
            hammered = 0
            for _ in range(1200):
                rs = await bench.bu_read(BU_REG["RESTART_STATUS"])
                if (rs & RST_DONE) != 0:
                    break
                if (rs & RST_BUSY) != 0:
                    # Hammer mailbox s1 ID read (must remain valid even during mbox_soft_rst!)
                    # plus write attempt (suppressed during mbox_soft_rst) and BRAM canary read.
                    id_lo = await bench.mbox_read32(MBOX_REG["ID"])
                    assert id_lo == (_PM.mailbox_id & 0xFFFF_FFFF), (
                        f"Mailbox ID corrupted during restart: {id_lo:#x}"
                    )
                    cache_id_lo = await bench.cache_read32(CACHE_CTRL_REG["ID"])
                    assert cache_id_lo == (_PM.cache_ctrl_id & 0xFFFF_FFFF), (
                        f"Cache-ctrl ID corrupted during restart: {cache_id_lo:#x}"
                    )
                    await bench.mbox_write32(MBOX_REG["ENTRY_PC"], 0xDEAD_BEEF)
                    await bench.bram_read32(CANARY_ADDRS[0])
                    if hammered == 1:
                        await bench.bu_write(BU_REG["RESTART_CTRL"], RCTRL_REQ)
                    hammered += 1
                await bench.hps_step(1)

            rs = await bench.bu_read(BU_REG["RESTART_STATUS"])
            assert (rs & RST_DONE) != 0, f"run {run_idx}: restart timed out"
            assert await bench.bu_read(BU_REG["RESTART_EPOCH"]) == prev_epoch + 1
            if (rs & RST_ERR_OVERLAP) != 0:
                await bench.bu_write(BU_REG["RESTART_STATUS"], RST_ERR_OVERLAP)

            if not auto_resume:
                # While held: prior payload RESULT is still inspectable in BRAM,
                # mailbox is cleanly zeroed, and core registers are all 0.
                assert await bench.bram_read64(RESULT_BASE) == RESULT_MAGIC
                assert await bench.mbox_read64("CORE_STATUS") == 0
                assert _int(dut.mailbox_hps_irq.value) == 0
                await bench.check_all_regs_zero()
                await bench.release_core()

            await bench.verify_canaries()
    finally:
        bench.stop()


# ===========================================================================
# Test 5..9: Multi-clock-phase, multi-seed randomized consecutive restart torture
# ===========================================================================
async def _run_randomized_clock_matrix_torture(
    dut,
    *,
    seed: int,
    runs: int,
    core_hi_ns: int,
    core_lo_ns: int,
    core_offset_ns: int,
):
    rng = random.Random(seed)
    bench = RealInterconnectBench(
        dut,
        hps_hi_ns=10,
        hps_lo_ns=10,
        core_hi_ns=core_hi_ns,
        core_lo_ns=core_lo_ns,
        core_offset_ns=core_offset_ns,
    )
    bench.start_monitors()
    try:
        await bench.hard_reset()
        await bench.load_bram_bytes(0x0000, prog_dual_crosser_uart_clint_div_storm())
        await bench.write_canaries()
        await bench.release_core()

        for epoch in range(1, runs + 1):
            # Let core run for a random interval long enough to reach active
            # BRAM/Mailbox/UART/CLINT/DIV traffic so restarts strike random
            # phases of posted writes, reads, TX FIFO backpressure, and DIV.
            run_cycles = rng.randint(180, 420)
            for c in range(run_cycles):
                if c % 19 == 0:
                    # Concurrent HPS mailbox staging / doorbell / HPS_NOTIFY W1C / BRAM reads.
                    op = rng.randrange(4)
                    if op == 0:
                        await bench.mbox_write32(MBOX_REG["DOORBELL"], 1)
                    elif op == 1:
                        await bench.mbox_write32(MBOX_REG["HPS_NOTIFY"], 1)
                    elif op == 2:
                        await bench.mbox_read32(MBOX_REG["CORE_STATUS"])
                    else:
                        await bench.bram_read32(CANARY_ADDRS[rng.randrange(len(CANARY_ADDRS))])
                else:
                    await bench.hps_step(1)

            auto_resume = bool(rng.randint(0, 1))
            fetches_before = len(bench.first_fetch_after_release)
            got_epoch = await bench.restart_and_wait(auto_resume=auto_resume)
            assert got_epoch == epoch

            if not auto_resume:
                await bench.core_step(3)
                await bench.check_all_regs_zero()
                assert _int(dut.mailbox_irq.value) == 0
                assert _int(dut.mailbox_hps_irq.value) == 0
                assert _int(dut.mailbox_irq_crosser_sender.value) == 0
                assert await bench.mbox_read64("CORE_STATUS") == 0
                assert await bench.mbox_read64("HPS_NOTIFY") == 0
                await bench.release_core()

            # Verify PC restarted at 0x0000_0000 on every single release.
            for _ in range(150):
                if len(bench.first_fetch_after_release) > fetches_before:
                    break
                await bench.core_step(1)
            assert bench.first_fetch_after_release[-1] == 0x0000_0000, (
                f"seed={seed:#x} epoch={epoch}: first fetch was {bench.first_fetch_after_release[-1]:#x}"
            )
            await bench.verify_canaries()

        assert bench.bram_writes_accepted > 0
        assert bench.mbox_writes_accepted > 0
        # Final clean hold to prove trailing writes drain 100%.
        await bench.restart_and_wait(auto_resume=False)
        assert len(bench.bram_pending) == 0
        assert len(bench.mbox_pending) == 0
        assert bench.bram_writes_committed == bench.bram_writes_accepted
        assert bench.mbox_writes_committed == bench.mbox_writes_accepted
    finally:
        bench.stop()


@cocotb.test()
async def test_torture_50_40mhz_offset3_seed1(dut):
    """50/40 MHz (offset 3 ns), 6 randomized consecutive restarts."""
    await _run_randomized_clock_matrix_torture(
        dut, seed=0x5040_0001, runs=6, core_hi_ns=12, core_lo_ns=13, core_offset_ns=3
    )


@cocotb.test()
async def test_torture_50_40mhz_offset11_seed2(dut):
    """50/40 MHz (offset 11 ns), 6 randomized consecutive restarts."""
    await _run_randomized_clock_matrix_torture(
        dut, seed=0x5040_0002, runs=6, core_hi_ns=12, core_lo_ns=13, core_offset_ns=11
    )


@cocotb.test()
async def test_torture_50_50mhz_offset7_seed3(dut):
    """50/50 MHz (offset 7 ns), 6 randomized consecutive restarts."""
    await _run_randomized_clock_matrix_torture(
        dut, seed=0x5050_0003, runs=6, core_hi_ns=10, core_lo_ns=10, core_offset_ns=7
    )


@cocotb.test()
async def test_torture_50_66mhz_core_faster_seed4(dut):
    """50/66.6 MHz (core faster -> max crosser write pileup), 8 randomized restarts."""
    await _run_randomized_clock_matrix_torture(
        dut, seed=0x5066_0004, runs=8, core_hi_ns=7, core_lo_ns=8, core_offset_ns=2
    )


@cocotb.test()
async def test_exact_cycle_alignment_same_edge_and_delayed_read_acceptance(dut):
    """Sweep exact 1-cycle phase offsets (before, on, and immediately after
    acceptance) for BOTH fast core-domain reads (CLINT MSIP / UART STATUS) and
    crossed delayed reads (BRAM / Mailbox ID), proving zero outstanding_read
    leaks, zero hangs, and 100% Avalon stability across all alignments."""
    # Phase-locked 50/50 MHz (offset 2 ns) gives deterministic 1-cycle stepping
    # across the 2-FF restart_req synchronizer.
    bench = RealInterconnectBench(
        dut, hps_hi_ns=10, hps_lo_ns=10, core_hi_ns=10, core_lo_ns=10, core_offset_ns=2
    )
    bench.start_monitors()
    try:
        await bench.hard_reset()
        await bench.load_bram_bytes(0x0000, prog_read_alignment_loop())
        await bench.write_canaries()
        await bench.release_core()

        # Target each slave read address across a 6-cycle alignment sweep so
        # restart_req_sync hits before, exactly on, and after acceptance/rdv!
        targets = (
            ("CLINT_MSIP", CLINT_BASE + 0x00),
            ("UART_STATUS", UART_BASE + 0x08),
            ("BRAM_SCRATCH", SCRATCH_BASE),
            ("MBOX_ID", MBOX_BASE + MBOX_REG["ID"]),
        )
        aligned_hits = 0
        for label, target_addr in targets:
            for delay_cycles in range(6):
                # Wait until core issues a read to target_addr.
                seen = False
                for _ in range(800):
                    await RisingEdge(dut.clk_core)
                    if _int(dut.obs_avm_read.value) == 1 and _int(dut.obs_avm_address.value) == target_addr:
                        seen = True
                        break
                assert seen, f"core never issued read to {label} ({target_addr:#x})"
                if delay_cycles > 0:
                    await bench.hps_step(delay_cycles)

                fetches_before = len(bench.first_fetch_after_release)
                await bench.restart_and_wait(auto_resume=True)
                for _ in range(150):
                    if len(bench.first_fetch_after_release) > fetches_before:
                        break
                    await bench.core_step(1)
                assert bench.first_fetch_after_release[-1] == 0x0000_0000, (
                    f"{label} delay={delay_cycles}: bad PC after restart"
                )
                aligned_hits += 1

        assert aligned_hits == 24
        await bench.verify_canaries()
    finally:
        bench.stop()


@cocotb.test()
async def test_torture_50_25mhz_hps_faster_seed5(dut):
    """50/25 MHz (HPS faster -> max concurrent HPS traffic), 6 randomized restarts."""
    await _run_randomized_clock_matrix_torture(
        dut, seed=0x5025_0005, runs=6, core_hi_ns=20, core_lo_ns=20, core_offset_ns=5
    )
