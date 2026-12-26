# RV64I core bring-up program (Zig)

`bringup.zig` is linked at byte address 0 with `link.ld` using the pinned Zig
0.17.1 freestanding RV64I target and baseline CPU flags owned by `build.py`.
It uses only 32-bit RV64I instruction encodings (no compressed, M, A, F, D or
Zihintpause instructions); the generated Ninja target is `rv64-bringup` and
the normal `firmware` group also builds it:

```bash
uv run ingrid build firmware
# or individually:
ninja -f build/build.ninja rv64-bringup
```

The build outputs `program.elf`, `program.dis` (our deterministic ELF view,
so the actual linked instructions are visible), `program.bin` (108 bytes),
`program.map` (linker map + strict RAM-region check), and
`program.audit.txt` (instruction/startup/region/raw-image audit) under
`build/sw/rv64-bringup/`.

Program behavior and result layout:

| Step | Address | Notes |
|---|---|---|
| 19 + 23 check | `_start` at `0x0000` | Store/load 64-bit result `42` at `0x400` |
| byte-lane check | code | Store `0x7f` at `0x401`, load back with `lbu` |
| full-word check | code | Load 64-bit word from `0x400`, compare `0x0000000000007f2a` |
| success marker | `0x408` | Store `0x00000123`, completion mailbox store at `0x7f0`, self-loop park |
| failure marker | `0x408` | Store `0x00000456` and self-loop park without touching `0x7f0` |
| result area | `0x400` | 64-bit result; HPS initializes sentinel `0x1122334455667788` |
| marker area | `0x408` | 32-bit marker; HPS initializes sentinel `0x0badf00d` |

The M-mode trap/interrupt MVP (docs/18) supersedes the older EBREAK-halt
firmware report in docs/15; the success completion signal is the mailbox store
at `0x7f0` followed by the explicit RV64I `jal x0, 0` park. Build-time
verification is compile/audit only; hardware execution remains manual.
