"""Directed and randomized Cocotb checks for the single-clock Spade FIFO.

DUT: ``ingrid_spade_sync_fifo_dut`` in ``src/util.spade``, the flattened
depth-8/8-bit specialization of ``sync_fifo<D, DEPTH>`` used by ingrid_uart.
The tests cover reset, first-word-fall-through visibility, ordering, full and
empty boundaries, ignored pushes/pops, simultaneous push/pop at every boundary,
pointer wrap, reset dropping queued data, and a randomized reference model.
"""

from __future__ import annotations

from collections import deque
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


DEPTH = 8


def start_clock(dut) -> None:
    """Start a 40 MHz clock accepted by both Verilator and Questa."""
    dut.clk.value = 0
    dut.rst.value = 1
    dut.push_valid.value = 0
    dut.push_data.value = 0
    dut.pop.value = 0
    cocotb.start_soon(Clock(dut.clk, 25, unit="ns", period_high=13).start())


async def cycle(dut, *, rst: bool = False, push: int | None = None, pop: bool = False) -> None:
    """Drive one request and advance to the next rising edge.

    Inputs are changed away from the clock edge, held through the rising edge,
    then sampled 1 ns after it.
    """
    dut.rst.value = int(rst)
    dut.push_valid.value = 0 if push is None else 1
    dut.push_data.value = 0 if push is None else int(push)
    dut.pop.value = int(pop)
    await RisingEdge(dut.clk)
    await Timer(1, unit="ns")


async def reset_fifo(dut, edges: int = 2) -> None:
    """Assert synchronous reset across edges, then release it off-edge."""
    for _ in range(edges):
        await cycle(dut, rst=True)
    dut.rst.value = 0
    await Timer(1, unit="ns")
    assert_state(dut, deque(), "after reset")


def assert_state(dut, expected: deque[int], context: str = "") -> None:
    """Compare all observable FIFO outputs to the Python reference queue."""
    expected_count = len(expected)
    expected_head_valid = int(expected_count > 0)
    expected_head_data = expected[0] if expected_count else 0

    actual = (
        int(dut.count.value),
        int(dut.empty.value),
        int(dut.full.value),
        int(dut.head_valid.value),
        int(dut.head_data.value),
    )
    wanted = (
        expected_count,
        int(expected_count == 0),
        int(expected_count == DEPTH),
        expected_head_valid,
        expected_head_data,
    )
    assert actual == wanted, (
        f"{context}: (count, empty, full, head_valid, head_data) "
        f"actual={actual}, expected={wanted}, queue={list(expected)}"
    )


async def push_and_check(dut, expected: deque[int], value: int) -> None:
    """Apply one push and check the predicted state transition."""
    before = len(expected)
    accepted = before < DEPTH
    await cycle(dut, push=value)
    if accepted:
        expected.append(value)
    assert_state(dut, expected, f"after push {value:#04x}")


async def pop_and_check(dut, expected: deque[int]) -> None:
    """Apply one pop and check the predicted state transition."""
    await cycle(dut, pop=True)
    if expected:
        expected.popleft()
    assert_state(dut, expected, "after pop")


@cocotb.test()
async def reset_initializes_empty_state_and_ignores_operations(dut):
    """Reset presents an exactly empty FIFO and blocks push/pop while active."""
    start_clock(dut)
    await reset_fifo(dut)

    # Push, pop, and simultaneous push/pop while reset is high must all be
    # ignored and leave the FIFO empty.
    await cycle(dut, rst=True, push=0xA5, pop=True)
    assert_state(dut, deque(), "during reset with push+pop")
    await cycle(dut, rst=True, push=0xFF)
    assert_state(dut, deque(), "during reset with push")
    await cycle(dut, rst=True, pop=True)
    assert_state(dut, deque(), "during reset with pop")

    # Release reset with idle inputs; no stale operation may leak through.
    await cycle(dut)
    assert_state(dut, deque(), "after releasing reset")


@cocotb.test()
async def push_is_visible_on_the_write_edge_and_persists_until_poped(dut):
    """First-word-fall-through: head appears immediately after the write edge."""
    start_clock(dut)
    await reset_fifo(dut)

    await cycle(dut, push=0x5A)
    expected = deque([0x5A])
    assert_state(dut, expected, "first word after one push")

    # The head is a stable read of the stored word, not a one-cycle pulse or a
    # destructive read.
    for _ in range(4):
        await cycle(dut)
        assert_state(dut, expected, "head held while idle")

    await cycle(dut, pop=True)
    expected.clear()
    assert_state(dut, expected, "after popping the only word")

    # A pop on an empty FIFO is ignored without underflow or stale head data.
    for _ in range(3):
        await cycle(dut, pop=True)
        assert_state(dut, expected, "pop while empty")


@cocotb.test()
async def fill_to_full_preserves_order_and_ignores_extra_pushes(dut):
    """Fill all 8 entries, reject extras while full, then drain in order."""
    start_clock(dut)
    await reset_fifo(dut)
    expected: deque[int] = deque()
    values = [0x00, 0x01, 0x7F, 0x80, 0xA5, 0x5A, 0xFE, 0xFF]

    for index, value in enumerate(values):
        await push_and_check(dut, expected, value)
        assert int(dut.count.value) == index + 1
        assert int(dut.head_data.value) == values[0]
        assert int(dut.full.value) == int(index + 1 == DEPTH)
        assert int(dut.empty.value) == 0

    # Extra pushes must be ignored completely while full.
    for extra in (0xEE, 0xDD, 0xCC):
        await cycle(dut, push=extra)
        assert_state(dut, expected, f"ignored push {extra:#04x} while full")

    # Pop exposes each remaining entry in FIFO order.
    for index in range(DEPTH):
        assert int(dut.head_valid.value) == 1
        assert int(dut.head_data.value) == values[index]
        await pop_and_check(dut, expected)
        if index + 1 < DEPTH:
            assert int(dut.head_data.value) == values[index + 1]

    assert int(dut.empty.value) == 1
    await cycle(dut, pop=True)
    assert_state(dut, expected, "extra pop after empty")


@cocotb.test()
async def simultaneous_push_pop_at_all_boundaries(dut):
    """Push+pop together is evaluated against the pre-edge occupancy."""
    start_clock(dut)
    await reset_fifo(dut)
    expected: deque[int] = deque()

    # Empty boundary: pop is ignored, push is accepted.
    await cycle(dut, push=0x10, pop=True)
    expected.append(0x10)
    assert_state(dut, expected, "push+pop while empty")

    # Non-empty, non-full: pop the head and append the new word.
    await push_and_check(dut, expected, 0x20)  # [10, 20]
    await cycle(dut, push=0x30, pop=True)
    expected.popleft()
    expected.append(0x30)  # [20, 30]
    assert_state(dut, expected, "push+pop while partially full")

    await cycle(dut, push=0x40, pop=True)
    expected.popleft()
    expected.append(0x40)  # [30, 40]
    assert_state(dut, expected, "second push+pop while partially full")

    # Fill to full: [30, 40, 50, 60, 70, 80, 90, A0].
    for value in (0x50, 0x60, 0x70, 0x80, 0x90, 0xA0):
        await push_and_check(dut, expected, value)

    # Full boundary: push is ignored, pop removes the old head.
    await cycle(dut, push=0xEE, pop=True)
    expected.popleft()
    assert_state(dut, expected, "push+pop while full")

    # There is now one free slot; a single push fills it without replacing data.
    await push_and_check(dut, expected, 0xEE)
    assert int(dut.full.value) == 1

    # Drain and verify no value was overwritten or lost.
    while expected:
        await pop_and_check(dut, expected)
    await cycle(dut)
    assert_state(dut, deque(), "drained after simultaneous operations")


@cocotb.test()
async def reset_drops_pending_items_and_allows_clean_reuse(dut):
    """Reset while partially full or full drops queued words immediately."""
    start_clock(dut)
    await reset_fifo(dut)
    expected: deque[int] = deque()

    for value in range(4):
        await push_and_check(dut, expected, 0x30 + value)

    # One asserted reset edge must clear pointers/count/head.
    await cycle(dut, rst=True, push=0xAA, pop=True)
    expected.clear()
    assert_state(dut, expected, "reset while partially full")
    await cycle(dut)
    assert_state(dut, expected, "released after partial reset")

    # Fill completely, then reset while full and with both operations asserted.
    for value in (0x70, 0x71, 0x72, 0x73, 0x74, 0x75, 0x76, 0x77):
        await push_and_check(dut, expected, value)
    assert int(dut.full.value) == 1

    await cycle(dut, rst=True, push=0xBB, pop=True)
    expected.clear()
    assert_state(dut, expected, "reset while full")
    await cycle(dut)
    assert_state(dut, expected, "released after full reset")

    # New traffic after reset is uncontaminated by old memory contents.
    for value in (0x01, 0x02, 0x03):
        await push_and_check(dut, expected, value)
    while expected:
        await pop_and_check(dut, expected)


@cocotb.test()
async def pointer_wrap_and_round_trip_ordering(dut):
    """Repeated fill/drain rounds exercise pointer wrap modulo DEPTH."""
    start_clock(dut)
    await reset_fifo(dut)
    expected: deque[int] = deque()

    for round_index in range(4):
        values = [(round_index * 0x20 + i) & 0xFF for i in range(DEPTH)]
        for value in values:
            await push_and_check(dut, expected, value)
        assert int(dut.full.value) == 1
        assert int(dut.head_data.value) == values[0]

        # Check every head before popping; no reordering across wrap boundaries.
        for index, value in enumerate(values):
            assert int(dut.head_valid.value) == 1
            assert int(dut.head_data.value) == value
            await cycle(dut, pop=True)
            expected.popleft()
            assert_state(dut, expected, f"round {round_index} pop {index}")

        assert int(dut.empty.value) == 1

    # Partial fill/pop also wraps both pointers without filling the FIFO.
    for value in (0x11, 0x12, 0x13, 0x14, 0x15, 0x16):
        await push_and_check(dut, expected, value)
    for _ in range(4):
        await pop_and_check(dut, expected)
    for value in (0x21, 0x22, 0x23, 0x24):
        await push_and_check(dut, expected, value)
    while expected:
        await pop_and_check(dut, expected)


@cocotb.test()
async def randomized_reference_model(dut):
    """500 randomized cycles match a Python FIFO model, including resets."""
    start_clock(dut)
    await reset_fifo(dut)
    rng = random.Random(0xF1F0)
    expected: deque[int] = deque()

    for step_index in range(500):
        rst = rng.random() < 0.04
        push_valid = rng.random() < 0.55
        push_data = rng.randrange(256)
        pop = rng.random() < 0.45

        pre_count = len(expected)
        do_push = push_valid and pre_count < DEPTH
        do_pop = pop and pre_count > 0

        await cycle(
            dut,
            rst=rst,
            push=push_data if push_valid else None,
            pop=pop,
        )

        if rst:
            expected.clear()
        else:
            # Push/pop are evaluated against pre-edge occupancy.
            if do_pop:
                expected.popleft()
            if do_push:
                expected.append(push_data)

        assert_state(dut, expected, f"random cycle {step_index}")
