# RV64I core bring-up program

`program.S` is linked at byte address 0 with `link.ld` and uses only RV64I
32-bit instruction encodings (`-march=rv64i -mabi=lp64`, `.option norvc`,
`-Wl,--no-relax`). The generated Ninja target is `rv64-bringup`; the normal
`firmware` group also builds it:

```bash
uv run ingrid graph firmware
ninja -f build/build.ninja rv64-bringup
```

The build outputs `program.elf`, `program.dis` (objdump with aliases
suppressed so the actual instructions are visible), `program.bin` (88 bytes),
and the linker map under `build/sw/rv64-bringup/`.

Program behavior and result layout:

| Function | Address | Notes |
|---|---|---|
| `_start` | `0x0000` | Compute 19+23, store/load `0x400`, check 42 |
| byte-lane check | code | Store `0x7f` at `0x401`, `lbu` check |
| full-word check | code | Load 64-bit word from `0x400`, compare `0x0000000000007f2a` |
| success marker | `0x408` | `sw 0x00000123`, then `success_ebreak` at **`0x48`** |
| failure marker | `0x408` | `sw 0x00000456`, then `failure_ebreak` at **`0x54`** |
| result area | `0x400` | 64-bit result; HPS initializes sentinel `0x1122334455667788` |
| marker area | `0x408` | 32-bit marker; HPS initializes sentinel `0x0badf00d` |

All 22 instructions are 32-bit; no compressed instructions are present. The
expected core halt status on success is `HaltReason::Ebreak = 3` at PC
`0x48`.
