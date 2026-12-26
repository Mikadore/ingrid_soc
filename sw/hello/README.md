# RV32I bare-metal hello firmware (Zig)

`hello.zig` replaces the former C/assembly `main.c`/`start.S`/`build.sh`
smoke program for QEMU `virt` / fpga BRAM. It targets
`riscv32-freestanding` with the pinned RV32 base CPU flags owned by `build.py`
and stays in the 32-bit base instruction subset (no compressed instructions).

Build via the generated Ninja graph:

```bash
uv run ingrid build firmware
# or individually:
ninja -f build/build.ninja hello
```

Outputs under `sw/hello/build/`: `hello.elf`, `hello.dis`, `hello.bin`,
`hello.map`, `hello.audit.txt` and `hello.hex` (`$readmemh` image at base
`0x80000000`). Startup `_start` in `.text.entry` is at `0x80000000`, sets
`sp` from `_stack_top = 0x84000000` and calls `helloMain`, which prints the
banner (`compiled by Zig, running on QEMU virt`) and writes `0x5555` at
`0x100000` so the SiFive test finisher exits QEMU with code 0. `sw/tools/
elf_views.py` checks the 64 MiB RAM region; `sw/tools/check_rv64i.py` decodes
every instruction and verifies startup/linker/raw-binary consistency.

The QEMU run uses the built ELF directly (`ingrid test sw`); no test suite
was run as part of the firmware migration check.
