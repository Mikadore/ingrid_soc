#!/usr/bin/env python3
"""Whole-chip / whole-stack simulation entry point -- RESERVED, NOT IMPLEMENTED.

``sim/run_soc.py`` is reserved for the eventual simulation of the assembled
system: the Spade/RV64 core on the core-slot contract, the interconnect, and
the HPS-facing stack in one simulated environment.  There is no such
assembled system yet, so this entry point deliberately does nothing except
report that state; it must never pretend to run a simulation.

For today's simulations use:

    uv run sim/run_tests.py            # unit / single-DUT cocotb benches
    uv run ingrid test [spade|smoke]   # the same suites via the Ninja graph
"""
import sys

ROOT_NOT_SIMULATABLE = 2


def main(argv: list[str] | None = None) -> int:
    print(
        "sim/run_soc.py: whole-chip/stack simulation is not implemented yet.\n"
        "The assembled system (core on the core-slot contract + interconnect\n"
        "+ HPS stack) does not exist, so there is nothing to simulate here.\n"
        "Nothing was run.\n"
        "Use sim/run_tests.py or `uv run ingrid test` for the current benches.",
        file=sys.stderr,
    )
    return ROOT_NOT_SIMULATABLE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
