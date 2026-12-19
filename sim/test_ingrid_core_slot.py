"""Core slot v0 functional tests (docs/core-slot-v0.md).

Direct valid/ready drivers on the flat slot ports.  Handshakes are counted at
the rising edge, by sampling the settled signals just before each edge
(drive, settle one delay, count, tick).  A channel's ``valid`` is dropped as
soon as its request is accepted, exactly like a real sender would, so an
accepted request is never re-accepted.

Lane convention: the 64-bit data bus is a full 8-byte *lane* view of the RAM
word.  Store lane i targets word byte i (wstrb selects the lanes); a load
returns the requested lanes at their natural byte offset (lane i of rdata is
word byte i, other lanes zero).  ``size`` is log2 of the byte count.

Groups:
  1. reference lane example + read-after-write across the public ports +
     every size on both halves of the word,
  2. alignment / window / high-bit aliasing / write-mask faults, each with
     zero data and no RAM side effect (read-back proves it),
  3. concurrency: free-RAM tie-break (data wins) with the held fetch served,
     one response stalled multi-cycle while the other completes (stable
     payload, no second accept, no cross-channel blocking) in both directions,
  4. reset: no reset-edge transfer or commit, committed stores survive,
     in-flight/pending completions are dropped and never reappear,
     traffic works after reset,
  5. fabric IRQs forwarded 1:1 as levels with no latch.
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

P2 = 0x0001020304050607  # size/half coverage word
P3 = 0x1122334455667788  # last-word (window-edge) word


class Slot:
    """Flat-port driver; counts request/response handshakes at the edge."""

    @staticmethod
    def _xint(sig):
        """int(sig) that maps X/Z to None.

        Under a 4-state simulator the RAM is X until written, so a response
        read from a never-seeded word legitimately carries X.  Recording
        None instead of crashing keeps the failure in the test's own
        asserts (with a readable message) instead of the framework.
        """
        try:
            return int(sig.value)
        except ValueError:
            return None

    def __init__(self, dut):
        self.dut = dut
        self.i_req = 0  # imem request acceptances
        self.d_req = 0  # dmem request acceptances
        self.i_rsp = 0  # imem response transfers
        self.d_rsp = 0  # dmem response transfers
        self.i_rsp_data = (0, 0)  # (rdata, fault) of the last imem response
        self.d_rsp_data = (0, 0)  # (rdata, fault) of the last dmem response
        self.dup_acks = 0  # edges that accepted both channels
        clk = Clock(dut.clk, 10, unit="ns")
        cocotb.start_soon(clk.start())

    # -- channel driving -----------------------------------------------------

    def drive(self, *, i_valid=0, i_addr=0, i_ready=1,
              d_valid=0, d_addr=0, d_write=0, d_size=0, d_wdata=0,
              d_wstrb=0, d_ready=1,
              irq_soft=0, irq_timer=0, irq_ext=0):
        d = self.dut
        d.imem_req_valid.value = bool(i_valid)
        d.imem_req_addr.value = i_addr
        d.imem_rsp_ready.value = bool(i_ready)
        d.dmem_req_valid.value = bool(d_valid)
        d.dmem_req_addr.value = d_addr
        d.dmem_req_write.value = bool(d_write)
        d.dmem_req_size.value = int(d_size)
        d.dmem_req_wdata.value = d_wdata
        d.dmem_req_wstrb.value = d_wstrb
        d.dmem_rsp_ready.value = bool(d_ready)
        d.fabric_irq_software.value = bool(irq_soft)
        d.fabric_irq_timer.value = bool(irq_timer)
        d.fabric_irq_external.value = bool(irq_ext)

    async def step(self):
        """One clock edge.  Returns the pre-edge (settled) snapshot; the
        ``*_acc`` / ``*_tr`` flags are the transfer conditions at that edge."""
        await Timer(1, unit="ns")
        d = self.dut
        snap = {
            "rst": int(d.rst.value),
            "i_rdy": int(d.imem_req_ready.value),
            "d_rdy": int(d.dmem_req_ready.value),
            "i_v": int(d.imem_req_valid.value),
            "d_v": int(d.dmem_req_valid.value),
            "i_acc": False, "d_acc": False,
            "i_tr": False, "d_tr": False,
        }
        if snap["rst"] == 0:
            if snap["i_v"] and snap["i_rdy"]:
                self.i_req += 1
                snap["i_acc"] = True
                if snap["d_v"] and snap["d_rdy"]:
                    self.dup_acks += 1
            if snap["d_v"] and snap["d_rdy"]:
                self.d_req += 1
                snap["d_acc"] = True
                if snap["i_v"] and snap["i_rdy"]:
                    self.dup_acks += 1
            if int(d.imem_rsp_valid.value) and int(d.imem_rsp_ready.value):
                self.i_rsp += 1
                self.i_rsp_data = (self._xint(d.imem_rsp_rdata),
                                   int(d.imem_rsp_fault.value))
                snap["i_tr"] = True
            if int(d.dmem_rsp_valid.value) and int(d.dmem_rsp_ready.value):
                self.d_rsp += 1
                self.d_rsp_data = (self._xint(d.dmem_rsp_rdata),
                                   int(d.dmem_rsp_fault.value))
                snap["d_tr"] = True
        await RisingEdge(d.clk)
        return snap

    def state(self):
        """Post-edge snapshot of the protocol outputs."""
        d = self.dut
        return {
            "i_v": int(d.imem_rsp_valid.value),
            "i_d": self._xint(d.imem_rsp_rdata),
            "i_f": int(d.imem_rsp_fault.value),
            "d_v": int(d.dmem_rsp_valid.value),
            "d_d": self._xint(d.dmem_rsp_rdata),
            "d_f": int(d.dmem_rsp_fault.value),
            "i_rdy": int(d.imem_req_ready.value),
            "d_rdy": int(d.dmem_req_ready.value),
            "irq": (int(d.irq_software.value), int(d.irq_timer.value),
                    int(d.irq_external.value)),
        }

    async def wait_until(self, cond, timeout=30):
        """Step until ``cond(state_snapshot)`` after an edge.  Asserts the
        no-double-accept invariant on every snapshot it sees."""
        snaps = []
        for _ in range(timeout):
            snap = await self.step()
            snaps.append(snap)
            assert not (snap["i_acc"] and snap["d_acc"]), \
                "a cycle accepted a request on both channels"
            if cond():
                return snaps
        raise AssertionError("wait_until timed out")

    async def settle(self, timeout=30, balance=True):
        """Idle both channels: no pending responses, counts balanced.

        ``balance=False`` skips the count check; after a reset drops pending
        completions the accept/transfer counts are intentionally unequal."""
        for _ in range(timeout):
            await self.step()
            if ((not balance or self.i_req == self.i_rsp
                 and self.d_req == self.d_rsp)
                    and int(self.dut.imem_rsp_valid.value) == 0
                    and int(self.dut.dmem_rsp_valid.value) == 0):
                return
        raise AssertionError("channels did not settle")

    async def reset(self, cycles=3):
        self.i_req = self.d_req = self.i_rsp = self.d_rsp = 0
        self.dup_acks = 0
        self.i_rsp_data = (0, 0)
        self.d_rsp_data = (0, 0)
        self.drive()
        self.dut.rst.value = 1
        for _ in range(cycles):
            snap = await self.step()
            assert snap["i_rdy"] == 0 and snap["d_rdy"] == 0, \
                "req ready must be low during reset"
            assert self.state()["i_v"] == 0 and self.state()["d_v"] == 0, \
                "rsp valid must be low during reset"
        self.dut.rst.value = 0
        snap = await self.step()
        assert snap["i_rdy"] == 1 and snap["d_rdy"] == 1, \
            "free channels ready immediately after reset"

    # -- linear single-channel operations -------------------------------------

    async def _req(self, channel, addr, write, size, wdata, wstrb,
                   expect_rdata=None, expect_fault=False, timeout=20):
        d = self.dut
        kw = {}
        if channel == "i":
            kw["i_valid"] = 1
            kw["i_addr"] = addr
        else:
            kw["d_valid"] = 1
            kw["d_addr"] = addr
            kw["d_write"] = bool(write)
            kw["d_size"] = size
            kw["d_wdata"] = wdata
            kw["d_wstrb"] = wstrb
        reqs0 = getattr(self, channel + "_req")
        rsps0 = getattr(self, channel + "_rsp")
        self.drive(**kw)
        snap = None
        for _ in range(timeout):
            snap = await self.step()
            if snap[channel + "_acc"]:
                break
        assert snap is not None and snap[channel + "_acc"], \
            f"{channel}ch request @{addr:#x} not accepted"
        assert not snap[channel + "_tr"], \
            f"{channel}ch response transferred on the acceptance edge"
        self.drive()  # drop valid: the accepted request is complete
        for _ in range(timeout):
            await self.step()
            if getattr(self, channel + "_rsp") >= rsps0 + 1:
                break
        else:
            raise AssertionError(f"{channel}ch response never arrived")
        assert getattr(self, channel + "_req") == reqs0 + 1, \
            "second acceptance on a channel with an outstanding request"
        data, fault = getattr(self, channel + "_rsp_data")
        if data is None:
            raise AssertionError(
                f"{channel}ch response @{addr:#x} carried X/Z data "
                "(uninitialized RAM word: seed it before reading)")
        if expect_fault:
            assert fault == 1 and data == 0, \
                f"fault completion @{addr:#x}: data={data:#x} fault={fault}"
        else:
            assert fault == 0, f"unexpected fault @{addr:#x}"
            if write:
                assert data == 0, \
                    f"store completion carried data @{addr:#x}: {data:#x}"
            else:
                assert data == expect_rdata, \
                    f"readback @{addr:#x}: {data:#x} != {expect_rdata:#x}"

    async def dstore(self, addr, wdata, size, wstrb, expect_fault=False):
        await self._req("d", addr, 1, size, wdata, wstrb, expect_fault=expect_fault)

    async def dload(self, addr, size, expect_rdata=None, expect_fault=False):
        await self._req("d", addr, 0, size, 0, 0, expect_rdata=expect_rdata,
                        expect_fault=expect_fault)

    async def ifetch(self, addr, expect_rdata=None, expect_fault=False):
        await self._req("i", addr, 0, 0, 0, 0, expect_rdata=expect_rdata,
                        expect_fault=expect_fault)

    def assert_balanced(self):
        """Exactly one response per accepted request; never two accepts/edge."""
        assert self.dup_acks == 0, \
            f"a cycle accepted requests on both channels ({self.dup_acks})"
        assert self.i_req == self.i_rsp, \
            f"imem: rsp ({self.i_rsp}) != accepted requests ({self.i_req})"
        assert self.d_req == self.d_rsp, \
            f"dmem: rsp ({self.d_rsp}) != accepted requests ({self.d_req})"


# ---------------------------------------------------------------------------
# Group 1: reference lane example, read-after-write, all sizes on both halves
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_reference_example(dut):
    s = Slot(dut)
    await s.reset()

    # The worked example from the slot contract: seed a full beat and read it
    # back across sizes, patches and channels.
    P = 0x0123456789ABCDEF
    await s.dstore(0x000, P, 3, 0xFF)
    await s.ifetch(0x000, expect_rdata=0x89ABCDEF)
    await s.ifetch(0x004, expect_rdata=0x01234567)
    # 2-byte @2 keeps its lanes at byte offset 2 (lane i = word byte i).
    await s.dload(0x002, 1, expect_rdata=0x0000000089AB0000)
    # Byte @3: wstrb lane 3 = 0x08, data lane 3 = 0x5A.  The beat's byte 3 was
    # 0x89 (0x89ABCDEF low half), so the word becomes 01 23 45 67 5A AB CD EF.
    # (The requirement's example value 0x...5ABABCDEF has a stray digit; the
    # lane contract gives 0x012345675AABCDEF.)
    await s.dstore(0x003, 0x000000005A000000, 0, 0x08)
    await s.dload(0x000, 3, expect_rdata=0x012345675AABCDEF)

    # Read-after-write across the paths: every value below was seeded through
    # the public dmem port and read back through imem and dmem.  The expected
    # readback keeps the requested lanes at their natural byte offset.
    await s.dstore(0x020, P2, 3, 0xFF)
    await s.ifetch(0x020, expect_rdata=0x04050607)      # low  half (addr[2]=0)
    await s.ifetch(0x024, expect_rdata=0x00010203)      # high half (addr[2]=1)

    # word bytes 0..7 of P2 = 07 06 05 04 03 02 01 00
    wb = [0x07, 0x06, 0x05, 0x04, 0x03, 0x02, 0x01, 0x00]

    def lane_value(start, nbytes):
        v = 0
        for i in range(nbytes):
            v |= wb[start + i] << (8 * i)
        return v << (8 * start)

    for size in range(4):
        for start in range(0, 8 - (1 << size) + 1, 1 << size):  # aligned starts
            addr = 0x020 + start
            await s.dload(addr, size,
                          expect_rdata=lane_value(start, 1 << size))
    await s.dload(0x020, 3, expect_rdata=P2)
    await s.settle()
    s.assert_balanced()
    dut._log.info("core slot reference example + all sizes/halves PASSED")


# ---------------------------------------------------------------------------
# Group 2: faults (alignment, window, aliasing, mask) with no side effects
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_faults_and_no_side_effects(dut):
    s = Slot(dut)
    await s.reset()

    # Window edges: the last full word 0x7F8 is in-window; read it back.
    await s.dstore(0x7F8, P3, 3, 0xFF)
    await s.ifetch(0x7F8, expect_rdata=0x55667788)
    await s.ifetch(0x7FC, expect_rdata=0x11223344)   # last word, high half
    await s.dload(0x7FE, 1, expect_rdata=0x1122000000000000)
    await s.dload(0x7FF, 0, expect_rdata=0x1100000000000000)

    # Out of window: 0x800 is past the 2 KiB extent on both ports.
    await s.ifetch(0x800, expect_fault=True)
    await s.dload(0x800, 0, expect_fault=True)
    await s.dload(0x7FF, 1, expect_fault=True)       # extent 0x801
    await s.dstore(0x7FF, 0xFF, 1, 0xF0, expect_fault=True)  # extent 0x801

    # Alignment faults, both ports (in-window addresses).
    await s.ifetch(0x001, expect_fault=True)
    await s.ifetch(0x006, expect_fault=True)
    await s.dload(0x011, 1, expect_fault=True)       # 2-byte at odd offset
    await s.dload(0x012, 2, expect_fault=True)       # 4-byte at offset 2
    await s.dload(0x014, 3, expect_fault=True)       # 8-byte at offset 4

    # High-bit-set addresses: the low bits alias into the window; only the
    # full zero-extended check can catch them (no truncation).
    await s.ifetch(0x17FC, expect_fault=True)        # low 11 bits = 0x07FC
    await s.dload(0x1000, 0, expect_fault=True)      # low 11 bits = 0x0000
    await s.dload(0x17F8, 3, expect_fault=True)
    await s.dstore(0x1000, P3, 3, 0xFF, expect_fault=True)

    # Bad write masks fault and leave the RAM untouched.  The witness words
    # are seeded first (a 4-state simulator reads X, not 0, from an unwritten
    # word), so each faulted store's *would-be* write is proven absent by an
    # unchanged read-back.
    W1 = 0x1111111111111111
    W3 = 0x3333333333333333
    await s.dstore(0x010, W1, 3, 0xFF)
    await s.dstore(0x030, W3, 3, 0xFF)
    await s.dstore(0x010, 0x000000000000ABCD, 1, 0x0A, expect_fault=True)
    await s.dstore(0x012, 0x000000005A000000, 0, 0x0C, expect_fault=True)
    await s.dstore(0x030, 0xFEDCBA9876543210, 3, 0x7F, expect_fault=True)
    await s.dstore(0x030, 0xFEDCBA9876543210, 3, 0x00, expect_fault=True)
    await s.dload(0x010, 3, expect_rdata=W1)      # witnesses unchanged
    await s.dload(0x030, 3, expect_rdata=W3)
    await s.ifetch(0x030, expect_rdata=0x33333333)

    # The positive mask cases round-trip: contiguous masks at low (s=0) and
    # high (s=4) commit exactly the requested lanes, and an in-between
    # 2-byte store (s=2) overwrites only its two lanes.  Data lanes must
    # already sit at the target byte positions (lane i -> word byte i).
    W = 0xCAFE0000_0000BEEF   # bytes 7..0 = CA FE 00 00 00 00 BE EF
    await s.dstore(0x040, 0x000000000000BEEF, 2, 0x0F)      # bytes 0-3 (lanes 0-3)
    await s.dstore(0x044, 0xCAFE000000000000, 2, 0xF0)      # bytes 4-7 (lanes 4-7)
    await s.dload(0x040, 3, expect_rdata=W)
    await s.dstore(0x042, 0x00000000DEAD0000, 1, 0x0C)      # bytes 2-3 = AD,DE (s=2)
    await s.dload(0x040, 3, expect_rdata=0xCAFE0000_DEADBEEF)
    await s.settle()
    s.assert_balanced()
    dut._log.info("core slot fault coverage + no side effects PASSED")


# ---------------------------------------------------------------------------
# Group 3: concurrency (tie-break, held traffic, stalls, exact counts)
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_concurrent_channels(dut):
    s = Slot(dut)
    await s.reset()
    await s.dstore(0x020, P2, 3, 0xFF)

    # --- (a) free-RAM tie: data wins, the held fetch is served next ---------
    X = 0x0F0E0D0C0B0A0908
    s.drive(i_valid=1, i_addr=0x020,
            d_valid=1, d_addr=0x060, d_write=1, d_size=3,
            d_wdata=X, d_wstrb=0xFF)
    i0, d0 = s.i_rsp, s.d_rsp
    snap = await s.step()
    assert snap["d_acc"] and not snap["i_acc"], \
        "data channel must win a free-RAM tie"
    assert snap["i_rdy"] == 0, "imem must be held while the dmem req is accepted"
    s.drive(i_valid=1, i_addr=0x020)   # store accepted (drop dmem), keep fetch
    await s.wait_until(lambda: s.i_rsp >= i0 + 1 and s.d_rsp >= d0 + 1)
    s.drive()
    await s.settle()
    assert s.i_rsp_data == (0x04050607, 0)
    assert s.d_rsp_data == (0, 0)
    await s.dload(0x060, 3, expect_rdata=X)   # the tied store committed
    await s.settle()
    s.assert_balanced()

    # --- (b) dmem response stalled while the imem fetch completes -----------
    await s.reset()
    await s.dstore(0x020, P2, 3, 0xFF)
    d0, i0 = s.d_req, s.i_rsp
    s.drive(d_valid=1, d_addr=0x020, d_size=3, d_ready=0)
    snap = await s.step()
    assert snap["d_acc"], "dmem load not accepted"
    s.drive(i_valid=1, i_addr=0x024, d_ready=0)   # load accepted (drop), stall
    # imem fetch is now serviced while the dmem response stays stalled.
    await s.wait_until(lambda: s.i_rsp >= i0 + 1)
    s.drive()
    await s.settle()
    assert s.d_req == d0 + 1, "stalled channel accepted a second request"
    assert s.i_rsp_data == (0x00010203, 0)   # high half of P2
    await s.dload(0x020, 3, expect_rdata=P2)  # the stalled load now completes
    await s.settle()
    s.assert_balanced()

    # --- (b2) stalled dmem payload stays stable across cycles ---------------
    await s.reset()
    await s.dstore(0x020, P2, 3, 0xFF)
    s.drive(d_valid=1, d_addr=0x020, d_size=3, d_ready=0)
    snap = await s.step()
    assert snap["d_acc"]
    s.drive(d_ready=0)   # keep stalling, no other traffic
    stall = []
    for _ in range(12):
        await s.step()
        st = s.state()
        stall.append((st["d_v"], st["d_d"], st["d_f"]))
    valid = [t for t in stall if t[0] == 1]
    assert valid, "stalled dmem response never became valid"
    assert all(t == (1, P2, 0) for t in valid), \
        f"stalled dmem response not stable: {valid}"
    s.drive(d_ready=1)
    await s.settle()
    assert s.d_rsp_data == (P2, 0)
    await s.settle()
    s.assert_balanced()

    # --- (c) imem response stalled while the dmem store completes -----------
    await s.reset()
    Y = 0x0A09080706050403
    s.drive(i_valid=1, i_addr=0x020, i_ready=0,
            d_valid=1, d_addr=0x070, d_write=1, d_size=3,
            d_wdata=Y, d_wstrb=0xFF)
    i0, d0 = s.i_rsp, s.d_rsp
    snap = await s.step()
    assert snap["d_acc"] and not snap["i_acc"], \
        "data must win the tie even when the imem response will be stalled"
    s.drive(i_valid=1, i_addr=0x020, i_ready=0)   # store accepted, keep fetch
    # The dmem store completion transfers; the held fetch is accepted next;
    # its response is then captured and held (i_ready still low).
    await s.wait_until(lambda: s.d_rsp >= d0 + 1)
    assert s.i_req >= 1, "held fetch not accepted while the store completed"
    s.drive(i_ready=1)     # release the stalled fetch response, drop valid
    await s.wait_until(lambda: s.i_rsp >= i0 + 1)
    s.drive()
    await s.settle()
    assert s.d_rsp_data == (0, 0)   # store completion: zero data
    assert s.i_rsp_data == (0x04050607, 0)
    await s.dload(0x070, 3, expect_rdata=Y)   # the tied store committed
    await s.settle()
    s.assert_balanced()
    dut._log.info("core slot concurrency + stalls PASSED")


# ---------------------------------------------------------------------------
# Group 4: reset behaviour
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_reset_behaviour(dut):
    s = Slot(dut)
    await s.reset()

    # A committed store survives reset: the RAM has no reset, the protocol
    # state does.
    await s.dstore(0x050, P2, 3, 0xFF)
    s.dut.rst.value = 1
    for _ in range(3):
        await s.step()
    s.dut.rst.value = 0
    await s.settle()
    await s.dload(0x050, 3, expect_rdata=P2)

    # A completion that is pending on a reset edge is dropped and never
    # reappears; the store it described was already committed.
    await s.reset()
    d0 = s.d_req
    s.drive(d_valid=1, d_addr=0x070, d_write=1, d_size=3,
            d_wdata=P3, d_wstrb=0xFF, d_ready=0)
    snap = await s.step()
    assert snap["d_acc"], "store not accepted before reset"
    s.drive(d_ready=0)                    # completion pending, ready low
    await s.step()
    s.dut.rst.value = 1
    for _ in range(3):
        await s.step()
    assert s.state()["d_v"] == 0, "pending rsp must clear on reset"
    s.dut.rst.value = 0
    await s.settle(balance=False)  # the dropped completion unbalances the counts
    assert s.d_req == d0 + 1, "accepted-request count changed under reset"
    assert s.d_rsp == 0, "a reset-dropped completion reappeared"
    await s.dload(0x070, 3, expect_rdata=P3)   # committed store survived

    # A read in the pipe on a reset edge is dropped without a stale response.
    await s.reset()
    await s.dstore(0x050, P2, 3, 0xFF)
    i0 = s.i_rsp
    s.drive(i_valid=1, i_addr=0x050)
    snap = await s.step()
    assert snap["i_acc"], "fetch not accepted before reset"
    s.drive()
    s.dut.rst.value = 1                   # the capture edge lands in reset
    for _ in range(3):
        await s.step()
    s.dut.rst.value = 0
    await s.settle(balance=False)  # the dropped fetch response unbalances the counts
    assert s.i_rsp == i0, "a reset-dropped fetch response reappeared"
    await s.ifetch(0x050, expect_rdata=0x04050607)   # traffic works after reset

    # A request held during reset writes nothing: ready is low, no commit.
    # The target word is seeded first, so an unchanged read-back proves the
    # reset-held store never committed (a 4-state sim reads X, not 0).
    await s.reset()
    S8 = 0x8888888888888888
    await s.dstore(0x080, S8, 3, 0xFF)
    d0 = s.d_req
    s.dut.rst.value = 1
    s.drive(d_valid=1, d_addr=0x080, d_write=1, d_size=3,
            d_wdata=P3, d_wstrb=0xFF, d_ready=1)
    for _ in range(3):
        snap = await s.step()
        assert snap["d_rdy"] == 0 and not snap["d_acc"], \
            "a request was accepted on a reset edge"
    s.dut.rst.value = 0
    s.drive()
    await s.settle()
    assert s.d_req == d0, "a request completed during reset"
    await s.dload(0x080, 3, expect_rdata=S8)   # the seed word survived
    await s.settle()
    s.assert_balanced()
    dut._log.info("core slot reset behaviour PASSED")


# ---------------------------------------------------------------------------
# Group 5: IRQ forwarding
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_irq_forwarding(dut):
    s = Slot(dut)
    await s.reset()
    vectors = ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0),
               (0, 1, 1), (1, 1, 1), (0, 0, 0), (1, 0, 1))
    for vector in vectors:
        s.drive(irq_soft=vector[0], irq_timer=vector[1], irq_ext=vector[2])
        await s.step()
        assert s.state()["irq"] == vector, \
            f"irq forwarding mismatch for fabric input {vector}"
    s.assert_balanced()
    dut._log.info("core slot IRQ 1:1 forwarding PASSED")