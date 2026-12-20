"""pybuild -- the reusable build-system implementation for the ingrid SoC.

Python is the authoritative configuration and orchestration layer; the
project-specific description lives in the root ``build.py`` and is loaded
from there (see :func:`pybuild.config.project.load_project`).  This package
provides the reusable machinery: the typed configuration schema, the tool
registry and discovery order, the generated-Ninja graph model/emitter, the
cocotb runner, and the ``ingrid`` CLI (under :mod:`pybuild.cli`).

Native tools (Quartus, Platform Designer, cocotb, Verilator, Questa, GCC,
Zig, U-Boot tools, Linux Kbuild) keep their specialized functionality;
pybuild owns the build policy, not the build engine.
"""

__version__ = "0.1.0"
