"""Verification IP and nonsynthesizable helpers.

Home for reusable, simulator-only components shared by the benches in
``sim/test``: bus agents, scoreboard helpers, reference models, clock/reset
utilities, and simulation-only DUT wrappers around generated vendor HDL
(e.g. ``ghrd_onchip_ram_sim.sv`` around the GHRD on-chip RAM IP model,
whose generated source stays in the build output directory).  Nothing here
is part of the RTL source sets (``Bender.yml`` never references this
directory) or used for synthesis.
"""
