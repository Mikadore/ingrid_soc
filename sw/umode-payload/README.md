# U-mode + PMP smoke payload (`sw/umode-payload/`)

Freestanding RV64I/Zicsr Zig payload used by the end-to-end
`test_ingrid_boot_slice_umode` boot-slice test. It boots in M-mode, installs a
direct-mode trap handler, configures eight PMP entries (RX `.umode_text`, RW
`.umode_data`, locked deny protected BRAM page `0x6000`, deny MMIO
`[0x20000, 0x30000)`), drops to U-mode via `MRET`, and verifies allowed U-mode
data access plus U-mode `ECALL` (cause 8), denied load/store (causes 5/7),
denied M-CSR/MRET/WFI (cause 2), and denied fetch (cause 1) with zero MMIO or
protected-memory side effects. On PASS it writes RESULT magic `INGRIDOK` and
counter `9` and parks in M-mode `WFI` with `mie=0`.

Link layout is in `link.ld`; the payload is built through `build.py` /
`pybuild/ninja/graph.py` (alias `umode-payload`, included in `firmware`) and
audited by `sw/tools/check_rv64i.py`. PMP confines only the soft core's
Avalon-MM master, not the HPS path into shared BRAM.
