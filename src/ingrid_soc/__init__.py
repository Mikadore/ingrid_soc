"""ingrid_soc -- typed build system for the ingrid SoC (DE10-Nano).

Python is the authoritative configuration and orchestration layer. Ninja
is *generated* from the typed configuration (see :mod:`ingrid_soc.ninja`)
and executes the artifact build edges. Native tools (Quartus, Platform
Designer, cocotb, Verilator, Questa, GCC, Zig, U-Boot tools, Linux Kbuild)
keep their specialized functionality; this package owns the build policy,
not the build engine.
"""

__version__ = "0.1.0"
