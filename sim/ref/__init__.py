"""Pinned riscv-opcodes reference data and the decoder control oracle.

``riscv_opcodes/`` holds the verbatim vendored excerpt (pinned revision,
license, and re-pin instructions in ``README.md``).  ``reference.py`` parses
it and provides the independent expected-control mapping used by
``sim/test/test_spade_decode.py``.  Nothing here is generated at build time;
the excerpt is the offline source of truth.
"""
