"""Cocotb unit / single-DUT benches (``sim.test.*`` modules).

Each module drives one DUT through its Bender fileset; the DUT <-> module
mapping lives in the root ``build.py`` (``SimConfig``) and the runner in
:mod:`pybuild.sim.runner`.
"""
