# Decoder, Decompressor, Bitmanip, Atomics, and Register File

**Sources:** `src/decompress.spade`, `src/decode.spade`, `src/bitmanip.spade`, `src/regfile.spade`, `src/common.spade`

Fetched instructions pass through the combinational RV64C (`Zca` + `Zcb` + `Zcmop`) decompressor (`src/decompress.spade`) before latching into `fetched_r` and feeding `src/decode.spade` (`RawInstruction = uint<32>`, using parallel 2–3 LUT legality predicates) in parallel with the synchronous M10K-backed register file (`regfile_sync_scalar` in `src/regfile.spade`). The core extracts `rs1`/`rs2` read addresses directly from un-gated `saved_fetch.instruction` bits during `FetchResponse`/`FetchHiResponse` (bypassing the full 32-bit decompressor) so operands arrive from M10K outputs at the start of `Execute` with zero extra cycles, alongside an asynchronous debug shadow port for simulation harnesses.

```mermaid
flowchart LR
    MEM["ingrid_spade_memory\nfetch_raw_word[31:0]\n(Beat 1 at pc, optional Beat 2 at pc+2)"]
    DECOMP["build_fetched_instruction\nsrc/decompress.spade\nZca + Zcb + Zcmop\n16b->32b or 32b pass-through"]
    FETCHFF["fetched_r FFs\nraw_instruction[31:0]\ncanonical_instruction[31:0]\nlength_bytes (2 or 4)"]

    DEC["DecodedInstruction::decode\nsrc/decode.spade\nInstructionKind, Alu/BitManip/Mul/Div/\nMem/Atomic/Cbo/SystemOp, 64b imm"]
    RF["regfile_sync_scalar XLEN=64 (src/regfile.spade)\n2x 32x64 SDP M10K RAMs + 32b written_mask FF\nun-wrapped wr_valid/wr_rd/wr_data · 1-cycle sync read\nasync dbg_regs shadow (pruned on FPGA)"]

    OPMUX["Operand & Branch Prep (Execute)\nzero_alu_a (LUI/Zimop)\nAluASource (PC/RS1), AluBSource (IMM/RS2)\nbranch_taken directly on rs1_raw, rs2"]
    PREP["prepared: PreparedExec FFs\na[63:0], b[63:0], write_data[63:0], rd[4:0]\nops, flags, csr_address, branch_taken"]

    MEM --> DECOMP
    DECOMP --> FETCHFF
    DECOMP -->|"rf_rs1_addr, rf_rs2_addr (FetchResponse->Execute)"| RF
    FETCHFF -->|"canonical_instruction[31:0]"| DEC
    DEC --> OPMUX
    RF -->|"rs1_raw, rs2 (M10K outputs)"| OPMUX
    OPMUX --> PREP
```

> [!NOTE]
> **> 80 MHz M10K timing separation:** `ingrid_spade_core` drives
> `regfile_sync_scalar` read indices (`rf_rs1_addr`, `rf_rs2_addr`) directly
> from un-gated `saved_fetch.instruction` bits (`fast_rf_rs1_addr` /
> `fast_rf_rs2_addr`, bypassing `decompress_halfword`) on the `FetchResponse` /
> `FetchHiResponse` → `Execute` transition so the synchronous 1-cycle M10K
> reads complete right as `Execute` begins, running **in parallel** with
> `DecodedInstruction::decode` with zero extra cycles, zero 32:1 FF read muxes,
> un-wrapped scalar M10K writeback (`wr_valid`/`wr_rd`/`wr_data`), and zero
> read-during-write hazards (`writeback` is always `None` during fetch states).

---

## 1. Supported ISA Matrix (`src/decompress.spade`, `src/decode.spade`)

The core implements **RV64IMACSU + `Zicsr` + `Zicntr` + `Zihpm` (0-mapped) + `Zifencei` + `Zba` + `Zbb` + `Zbs` + `Zcb` + `Zicbom` + `Zicbop` + `Zicboz` + `Zicond` + `Zihintntl` + `Zihintpause` + `Zimop` + `Zcmop`** (`FENCE`, `FENCE.I`, `ECALL`, `EBREAK`, `MRET`, `SRET`, `WFI`, `SFENCE.VMA`; `misa = 0x8000_0000_0014_1105`). Every encoding not listed below decodes to `InstructionKind::Illegal` and raises an illegal-instruction trap (cause 2, `tval = zext(raw16)` for compressed illegals or `zext(raw32)` for 32-bit illegals).

### Base Integer RV64I

| Opcode (`[6:0]`) | Format | `funct3` | `funct7` / `funct6` | Mnemonics | `InstructionKind` | Operation Enum |
|---|---|---|---|---|---|---|
| `0b0110011` (`OP`) | R | `000`–`111` | `0000000`, `0100000` (`SUB`, `SRA`) | `ADD`, `SUB`, `SLL`, `SLT`, `SLTU`, `XOR`, `SRL`, `SRA`, `OR`, `AND` | `Alu` | `AluOp::*` |
| `0b0110011` (`OP`) | R | `101`, `111` | `0000111` | `CZERO.EQZ`, `CZERO.NEZ` (`Zicond` v1.0) | `Alu` | `AluOp::CZERO_EQZ`, `AluOp::CZERO_NEZ` |
| `0b0111011` (`OP-32`) | R | `000`, `001`, `101` | `0000000`, `0100000` (`SUBW`, `SRAW`) | `ADDW`, `SUBW`, `SLLW`, `SRLW`, `SRAW` | `Alu` | `AluOp::*W` |
| `0b0010011` (`OP-IMM`) | I | `000`, `010`, `011`, `100`, `110`, `111` | any | `ADDI`, `SLTI`, `SLTIU`, `XORI`, `ORI`, `ANDI` | `Alu` | `AluOp::*` |
| `0b0010011` (`OP-IMM`) | I (6-bit shamt) | `001`, `101` | `funct6 = 000000` (`SLLI`, `SRLI`), `010000` (`SRAI`) | `SLLI`, `SRLI`, `SRAI` | `Alu` | `AluOp::SLL`/`SRL`/`SRA` |
| `0b0011011` (`OP-IMM-32`) | I | `000` | any | `ADDIW` | `Alu` | `AluOp::ADDW` |
| `0b0011011` (`OP-IMM-32`) | I (5-bit shamt) | `001`, `101` | `funct7 = 0000000` (`SLLIW`, `SRLIW`), `0100000` (`SRAIW`) | `SLLIW`, `SRLIW`, `SRAIW` | `Alu` | `AluOp::SLLW`/`SRLW`/`SRAW` |
| `0b0110111` (`LUI`) | U | — | — | `LUI` | `Alu` | `AluOp::ADD` (`rs1` forced `0`, `B = u_imm`) |
| `0b0010111` (`AUIPC`) | U | — | — | `AUIPC` | `Alu` | `AluOp::ADD` (`A = PC`, `B = u_imm`) |
| `0b0000011` (`LOAD`) | I | `000`–`110` | — | `LB`, `LH`, `LW`, `LD`, `LBU`, `LHU`, `LWU` | `Load` | `MemoryOp::L*` (`AluOp::ADD`) |
| `0b0100011` (`STORE`) | S | `000`–`011` | — | `SB`, `SH`, `SW`, `SD` | `Store` | `MemoryOp::S*` (`AluOp::ADD`) |
| `0b1100011` (`BRANCH`) | B | `000`, `001`, `100`–`111` | — | `BEQ`, `BNE`, `BLT`, `BGE`, `BLTU`, `BGEU` | `Branch` | `BranchOp::*` (`A = PC`, `B = b_imm`) |
| `0b1101111` (`JAL`) | J | — | — | `JAL` | `Jump` | `AluOp::ADD` (`A = PC`, `B = j_imm`) |
| `0b1100111` (`JALR`) | I | `000` | — | `JALR` | `JumpRegister` | `AluOp::ADD` (`A = RS1`, `B = i_imm`) |
| `0b0001111` (`MISC-MEM`) | I | `000` | exact `0x0100000F` | `PAUSE` (`Zihintpause`) | `Alu` | Non-ordering ALU NOP (`0 + 0 -> x0`, no `order_req`) |
| `0b0001111` (`MISC-MEM`) | I | `000` | other `fm`/`pred`/`succ`/`rs1`/`rd` | `FENCE` | `Fence` | Waits for the platform ordering barrier (`order_req`) |
| `0b0001111` (`MISC-MEM`) | I | `001` | — | `FENCE.I` (`Zifencei` v2.0) | `FenceI` | Waits for platform barrier + 1-cycle L1 `inval_all`, clears `Zalrsc` reservation (`imm12`/`rs1`/`rd` ignored; legal in M/S/U) |
| `0b0001111` (`MISC-MEM`) | I (`rd = 0`) | `010` | `imm[11:0] = 0x000 / 0x001 / 0x002 / 0x004` | `CBO.INVAL`, `CBO.CLEAN`, `CBO.FLUSH`, `CBO.ZERO` | `Cbo` | `CboOp::{Inval, Clean, Flush, Zero}` (`Zicbom` + `Zicboz` v1.0; 32 B block `rs1 & ~31`) |

### RV64M Multiply and Divide

| Opcode (`[6:0]`) | `funct7` | `funct3` | Mnemonic | `InstructionKind` | Operation Enum |
|---|---|---|---|---|---|
| `0b0110011` (`OP`) | `0000001` | `000` | `MUL` | `Multiply` | `MulOp::MUL` |
| `0b0110011` (`OP`) | `0000001` | `001` | `MULH` | `Multiply` | `MulOp::MULH` |
| `0b0110011` (`OP`) | `0000001` | `010` | `MULHSU` | `Multiply` | `MulOp::MULHSU` |
| `0b0110011` (`OP`) | `0000001` | `011` | `MULHU` | `Multiply` | `MulOp::MULHU` |
| `0b0111011` (`OP-32`) | `0000001` | `000` | `MULW` | `Multiply` | `MulOp::MULW` |
| `0b0110011` (`OP`) | `0000001` | `100` | `DIV` | `Divide` | `DivOp::DIV` |
| `0b0110011` (`OP`) | `0000001` | `101` | `DIVU` | `Divide` | `DivOp::DIVU` |
| `0b0110011` (`OP`) | `0000001` | `110` | `REM` | `Divide` | `DivOp::REM` |
| `0b0110011` (`OP`) | `0000001` | `111` | `REMU` | `Divide` | `DivOp::REMU` |
| `0b0111011` (`OP-32`) | `0000001` | `100` | `DIVW` | `Divide` | `DivOp::DIVW` |
| `0b0111011` (`OP-32`) | `0000001` | `101` | `DIVUW` | `Divide` | `DivOp::DIVUW` |
| `0b0111011` (`OP-32`) | `0000001` | `110` | `REMW` | `Divide` | `DivOp::REMW` |
| `0b0111011` (`OP-32`) | `0000001` | `111` | `REMUW` | `Divide` | `DivOp::REMUW` |

### System, Privileged, and Zicsr (`opcode = 0b1110011`)

| `funct3` | Exact Encoding / Fields | Mnemonic | `InstructionKind` | `SystemOp` |
|---|---|---|---|---|
| `000` | `0x00000073` (`000000000000_00000_000_00000_1110011`) | `ECALL` | `System` | `SystemOp::Ecall` |
| `000` | `0x00100073` (`000000000001_00000_000_00000_1110011`) | `EBREAK` | `System` | `SystemOp::Ebreak` |
| `000` | `0x10200073` (`000100000010_00000_000_00000_1110011`) | `SRET` | `System` | `SystemOp::Sret` |
| `000` | `0x30200073` (`001100000010_00000_000_00000_1110011`) | `MRET` | `System` | `SystemOp::Mret` |
| `000` | `0x10500073` (`000100000101_00000_000_00000_1110011`) | `WFI` | `System` | `SystemOp::Wfi` |
| `000` | `funct7 = 0001001`, `rd = 00000`, `rs1`, `rs2` | `SFENCE.VMA` | `System` | `SystemOp::SfenceVma` |
| `001` | `csr = instr[31:20]`, `rs1`, `rd` | `CSRRW` | `System` | `SystemOp::CsrReadWrite` |
| `010` | `csr = instr[31:20]`, `rs1`, `rd` | `CSRRS` | `System` | `SystemOp::CsrReadSet` |
| `011` | `csr = instr[31:20]`, `rs1`, `rd` | `CSRRC` | `System` | `SystemOp::CsrReadClear` |
| `100` | `imm12 & 0xB3C == 0x81C` (`1_n4_00_n3_n2_0_111_n1_n0`), `rs1`, `rd` | `MOP.R.0`–`MOP.R.31` (`Zimop` v1.0) | `Alu` | `AluOp::ADD` (`a=0, b=0` → writes `0` to `rd`; legal in M/S/U) |
| `100` | `funct7 & 0x59 == 0x41` (`1_n2_00_n1_n0_1`), `rs2`, `rs1`, `rd` | `MOP.RR.0`–`MOP.RR.7` (`Zimop` v1.0) | `Alu` | `AluOp::ADD` (`a=0, b=0` → writes `0` to `rd`; legal in M/S/U) |
| `101` | `csr = instr[31:20]`, `zimm = instr[19:15]`, `rd` | `CSRRWI` | `System` | `SystemOp::CsrReadWriteImmediate` |
| `110` | `csr = instr[31:20]`, `zimm = instr[19:15]`, `rd` | `CSRRSI` | `System` | `SystemOp::CsrReadSetImmediate` |
| `111` | `csr = instr[31:20]`, `zimm = instr[19:15]`, `rd` | `CSRRCI` | `System` | `SystemOp::CsrReadClearImmediate` |

### RV64C (`Zca` + `Zcb` + `Zcmop`) Compressed Instructions (`src/decompress.spade`)

16-bit instructions (`raw16[1:0] != 2'b11`) expand combinationally into standard
32-bit RV64IM/`Zba`/`Zbb` instructions with `length_bytes = 2` (IALIGN = 16):

- **Quadrant 0 (`00`):** `C.ADDI4SPN` (`nzuimm != 0`), `C.LW`, `C.LD`, `C.SW`, `C.SD`, plus **`Zcb`** byte/halfword accesses (`funct3 = 100`): `C.LBU` (`uimm[1:0]={b5,b6}`), `C.LHU` (`b6=0`, `uimm={b5,0}`), `C.LH` (`b6=1`, `uimm={b5,0}`), `C.SB` (`uimm[1:0]={b5,b6}`), `C.SH` (`b6=0`, `uimm={b5,0}`). (`0x0000`, `C.FLD`, `C.FSD`, `[12:10]=011, b6=1`, and `[12:10]=1xx` trap Illegal.)
- **Quadrant 1 (`01`):** `C.NOP`, `C.ADDI`, `C.ADDIW` (`rd != 0`), `C.LI`, `C.ADDI16SP`/`C.LUI` (`nzimm != 0`), **`Zcmop` `C.MOP.{1,3,5,7,9,11,13,15}`** (`0x6081, 0x6181, ..., 0x6781`: `funct3 = 011`, `imm6 = 0`, odd `rd` in `1..15` → expands to canonical NOP `addi x0, x0, 0` without modifying `x{n}`, legal in M/S/U), `C.SRLI`, `C.SRAI`, `C.ANDI`, `C.SUB`, `C.XOR`, `C.OR`, `C.AND`, `C.SUBW`, `C.ADDW`, `C.J`, `C.BEQZ`, `C.BNEZ`, plus **`Zcb`** (`funct3 = 100, [12:10] = 111`): `C.MUL` (`[6:5]=10` → `MUL rd', rd', rs2'`), `C.ZEXT.B` (`[4:2]=000` → `ANDI rd', rd', 255`), `C.SEXT.B` (`001` → `SEXT.B`), `C.ZEXT.H` (`010` → RV64 `ZEXT.H`), `C.SEXT.H` (`011` → `SEXT.H`), `C.ZEXT.W` (`100` → `ADD.UW rd', rd', x0`, executed via `Zba`), and `C.NOT` (`101` → `XORI rd', rd', -1`). (`[4:2] = 110/111`, `C.LUI x0, 0` `0x6001`, `C.ADDI16SP 0` `0x6101`, even-`rd` `imm6 = 0`, and `rd >= 16` `imm6 = 0` `0x6801..0x6F81` trap Illegal; standard spec HINTs expand to `NOP`.)
- **Quadrant 2 (`10`):** `C.SLLI`, `C.LWSP` (`rd != 0`), `C.LDSP` (`rd != 0`), `C.JR` (`rs1 != 0`), `C.MV`, `C.EBREAK`, `C.JALR`, `C.ADD` (with `rd = 0, rs2 != 0` HINTs including `Zihintntl` `C.NTL.{P1,PALL,S1,ALL}` expanding to `NOP`), `C.SWSP`, `C.SDSP`. (`C.FLDSP`/`C.FSDSP` and reserved encodings trap Illegal.)

### No-Op Hint Extensions (`Zihintntl`, `Zicbop`, `Zihintpause`)

All three standard RISC-V hint extensions execute legally in M, S, and U modes, advance `pc` by `length_bytes` (`+2` or `+4`), increment `minstret` by `1`, leave `x0`–`x31` unchanged, emit zero data bus accesses, and never trap on operand addresses:

| Extension | Mnemonics | Encoding Space | Core Behavior |
|---|---|---|---|
| `Zihintntl` (32-bit) | `NTL.P1`, `NTL.PALL`, `NTL.S1`, `NTL.ALL` | `ADD x0, x0, x2..x5` (`0x00200033`–`0x00500033`) | `InstructionKind::Alu` (`AluOp::ADD`, `rd = x0`); pure non-faulting NOP. |
| `Zihintntl` + `Zca` (16-bit) | `C.NTL.P1`, `C.NTL.PALL`, `C.NTL.S1`, `C.NTL.ALL` | `C.ADD x0, x2..x5` (`0x900A`, `0x900E`, `0x9012`, `0x9016`) | Decompressed to canonical `NOP` (`0x00000013`, `length_bytes = 2`); `C.EBREAK` (`0x9002`) and `C.JALR` (`rs1 != 0, rs2 = 0`) remain intact. |
| `Zicbop` | `PREFETCH.I`, `PREFETCH.R`, `PREFETCH.W` | `ORI x0, rs1, (off[11:5] << 5) \| {0, 1, 3}` (`opcode = 0x13`, `rd = 0`, `funct3 = 110`) | `InstructionKind::Alu` (`AluOp::OR`, `rd = x0`); zero memory accesses and zero traps even on unmapped, high-64-bit, MMIO, or PMP-denied `rs1` addresses in M/S/U modes. |
| `Zihintpause` | `PAUSE` | Exact `0x0100000F` (`FENCE W, 0` with `fm = 0`, `rs1 = 0`, `rd = 0`) | Decoded explicitly as `InstructionKind::Alu` (`AluOp::ADD`, `A = RS1 = x0`, `B = IMM = 0`, `rd = 0`, `writes_rd = false`) so spinlocks do **not** assert `order_req` or trigger a platform barrier; all other `MISC-MEM` `funct3 = 000` encodings remain ordering `Fence`. |

### RV64 `Zba` + `Zbb` + `Zbs` Bit Manipulation (40 Instructions, `src/bitmanip.spade`)

Evaluated combinationally in `Compute` (`InstructionKind::BitManip`) on registered `prepared` operands:

| Extension / Group | Instructions | Notes |
|---|---|---|
| `Zba` address generation (8) | `ADD.UW` (`ZEXT.W` when `rs2 = x0`), `SH1ADD`, `SH2ADD`, `SH3ADD`, `SH1ADD.UW`, `SH2ADD.UW`, `SH3ADD.UW`, `SLLI.UW` | All 7 shift-and-add ops share one 64-bit adder (`zext(rs1[31:0])` for `*.UW`, full 64-bit results with no 32-bit sign extension); `SLLI.UW` (`OP-IMM-32` `0x1B`, `funct6 = 000010`) uses a 6-bit `shamt` and shares the 64-bit left shifter with `ROL`. |
| `Zbb` unary count & sign/zero extend (9) | `CLZ`, `CTZ`, `CPOP`, `CLZW`, `CTZW`, `CPOPW`, `SEXT.B`, `SEXT.H`, `ZEXT.H` | RV64 `ZEXT.H` uses `OP-32` (`0x3B`, `rs2 = 0`); RV32 `OP` encoding rejected. |
| `Zbb` byte permutation (2) | `ORC.B`, `REV8` | RV64 `REV8` uses `imm12 = 0x6B8`; RV32 `0x698` rejected. |
| `Zbb` logic with negate (3) | `ANDN`, `ORN`, `XNOR` | `OP` (`0x33`), `funct7 = 0x20`. |
| `Zbb` signed/unsigned min/max (4) | `MIN`, `MINU`, `MAX`, `MAXU` | `OP` (`0x33`), `funct7 = 0x05`. |
| `Zbb` bitwise rotations (6) | `ROL`, `ROR`, `RORI`, `ROLW`, `RORW`, `RORIW` | 64-bit (`shamt[5:0]`) and sign-extended 32-bit (`shamt[4:0]`). |
| `Zbs` single-bit ops (8) | `BCLR`, `BCLRI`, `BEXT`, `BEXTI`, `BINV`, `BINVI`, `BSET`, `BSETI` | Bit index masked to low 6 bits (`rs2[5:0]` / `imm[5:0]`); `BEXT`/`BEXTI` return `0` or `1` and share the 64-bit right shifter with `ROR`/`RORI`. |

### RV64A (`Zaamo` + `Zalrsc`, Single-Hart RAM-Only, `opcode = 0b0101111`)

| `funct5` | `funct3` | Mnemonics | Notes |
|---|---|---|---|
| `00010` | `010` / `011` | `LR.W`, `LR.D` | `rs2 != 0` traps Illegal (cause 2); sets core-local `(res_valid, addr, width)` after successful read. |
| `00011` | `010` / `011` | `SC.W`, `SC.D` | Succeeds (`rd = 0`) with normal bus write iff reservation matches; else `rd = 1` with zero bus write. Clears reservation either way. |
| `00001`/`00000`/`00100`/`01100`/`01000`/`10000`/`10100`/`11000`/`11100` | `010` / `011` | `AMOSWAP`, `AMOADD`, `AMOXOR`, `AMOAND`, `AMOOR`, `AMOMIN`, `AMOMAX`, `AMOMINU`, `AMOMAXU` (`.W`/`.D`) | Non-interruptible single-hart RMW over 64-bit Avalon-MM; `.W` sign-extends old value to `rd`. |

`Zabha` (`.B`/`.H`), `Zacas` (`AMOCAS`), `Zawrs`, `Zalasr`, and all reserved
`funct5` values trap Illegal (cause 2). Targeting peripheral MMIO
(`!amo_allowed`) traps pre-bus with cause 5 (`LR`) or cause 7 (`SC`/`AMO`).

---

## 2. Illegal-Instruction Detection Rules

An instruction decodes to `InstructionKind::Illegal` whenever:

- **Unsupported extensions:** any floating-point (`F`/`D`, including `C.FLD*`/`C.FSD*`), vector (`V`), `Zabha`, `Zacas`, `Zbc` (`CLMUL*`), or custom opcode is encountered.
- **`MISC-MEM` with unsupported `funct3` or CBO fields:** `funct3 >= 011`, reserved `funct3 = 010` `imm[11:0]` values outside `{0x000, 0x001, 0x002, 0x004}`, and any `CBO.*` (including `CBO.ZERO`) with `rd != 0` decode as `Illegal`.
- **Reserved `Zicond` neighbors:** `OP` (`0b0110011`) with `funct7 = 0000111` and `funct3` not in `{101, 111}`, and any `OP-32` (`0b0111011`) with `funct7 = 0000111`, decode as `Illegal`.
- **`JALR` with `funct3 != 000`** or **`BRANCH` with `funct3 = 010`/`011`** or **`LOAD` with `funct3 = 111`** or **`STORE` with `funct3 >= 100`**.
- **Reserved `OP-32` M encodings:** `opcode = 0b0111011`, `funct7 = 0000001`, and `funct3` in `{001, 010, 011}` are explicitly rejected.
- **Invalid shift / bitmanip / AMO encodings:** `ZEXT.H` with `rs2 != 0`, RV32 `REV8`/`ZEXT.H`, non-matching `Zba`/`Zbs` `funct7`/`funct6`/`funct3` neighbors, `LR` with `rs2 != 0`, AMO with `funct3` not in `{010, 011}`, or invalid shift `funct6`/`funct7`.
- **Strict `SYSTEM` `funct3 = 000` matching:** only the exact 32-bit encodings of `ECALL`, `EBREAK`, `MRET`, `SRET`, `WFI`, and `SFENCE.VMA` (`funct7 = 0001001, rd = 0`) are accepted; non-zero `rs1`/`rd` fields on fixed encodings, `URET`, and other system encodings are illegal.
- **`SYSTEM` with `funct3 = 100` outside `Zimop`:** any `SYSTEM` `funct3 = 100` encoding outside `MOP.R.0..31` (`(imm12 & 0xB3C) == 0x81C`) and `MOP.RR.0..7` (`(funct7 & 0x59) == 0x41`) stays illegal.
- **Illegal CSR accesses:** `decode.spade` identifies the six Zicsr operations structurally and forwards `csr_address = instr[31:20]`; `ingrid_machine_csr` (`src/csr.spade`) validates whether the 12-bit address is implemented (44 base M/S/PMP/`Zicntr`/envcfg/MRO CSRs + 87 hardwired-zero `Zihpm` CSRs `mhpmevent3..31`/`mhpmcounter3..31`/`hpmcounter3..31` = 131 total; adjacent gaps `0x321`/`0x322`/`0xB01`/`0xB20`/`0xC20` and RV32 `*h` remain illegal), checks privilege (`priv < csr[9:8]` plus `mcounteren`/`scounteren` for URO counters) and read-only write legality (`csr[11:10] == 2'b11 && write_enabled`), and raises `csr_illegal` (cause 2) if illegal.

---

## 3. Immediate Extraction and Operand Selection

All standard RISC-V immediates are sign-extended to 64 bits (`uint<64>`), except shift amounts and CSR `zimm` which are zero-extended:

| Format / Case | Bit Assembly (`raw = instr[31:0]`) | Extension | Used By |
|---|---|---|---|
| `i_imm` | `raw[31:20]` (12 bits) | Sign-extended to 64 bits | `OP-IMM` (non-shift), `ADDIW`, `LOAD`, `JALR` |
| `s_imm` | `{raw[31:25], raw[11:7]}` (12 bits) | Sign-extended to 64 bits | `STORE` |
| `b_imm` | `{raw[31], raw[7], raw[30:25], raw[11:8], 1'b0}` (13 bits) | Sign-extended to 64 bits | `BRANCH` |
| `u_imm` | `{raw[31:12], 12'b0}` (32 bits) | Sign-extended to 64 bits | `LUI`, `AUIPC` |
| `j_imm` | `{raw[31], raw[19:12], raw[20], raw[30:21], 1'b0}` (21 bits) | Sign-extended to 64 bits | `JAL` |
| 6-bit `shamt` | `raw[25:20]` (6 bits) | Zero-extended to 64 bits | `SLLI`, `SRLI`, `SRAI`, `SLLI.UW`, `RORI`, `BCLRI`, `BEXTI`, `BINVI`, `BSETI` |
| 5-bit `shamt` | `raw[24:20]` (5 bits) | Zero-extended to 64 bits | `SLLIW`, `SRLIW`, `SRAIW`, `RORIW` |
| CSR `zimm` | `raw[19:15]` (5 bits) | Zero-extended to 64 bits | `CSRRWI`, `CSRRSI`, `CSRRCI` |
| Illegal / other | `0` | — | `Illegal`, `OP`, `OP-32`, `FENCE`, non-imm `SYSTEM` |

### Operand Mux Control (`alu_a`, `alu_b`, `rs1`)

- **`alu_a`:** `AluASource::PC` for `AUIPC`, `BRANCH`, and `JAL`; `AluASource::RS1` for all other instructions.
- **`alu_b`:** `AluBSource::IMM` for `OP-IMM`, `OP-IMM-32`, `LOAD`, `STORE`, `BRANCH`, `JAL`, `JALR`, `LUI`, and `AUIPC`; `AluBSource::RS2` for register-register `OP` / `OP-32` (including RV64M).
- **`LUI` trick:** for `LUI` (`0b0110111`), the decoder forces `decoded.rs1 = 0` so `regfile` reads `x0 = 0`, letting `ingrid_alu` compute `0 + u_imm` using `AluOp::ADD`.
- **`DecodedInstruction` & `InstructionKind` note:** `InstructionKind` in `src/decode.spade` starts with a placeholder variant `InstructionKind` at index 0 followed by `Illegal` (1), `Alu` (2), `Load` (3), `Store` (4), `Branch` (5), `Jump` (6), `JumpRegister` (7), `Fence` (8), `System` (9), `Multiply` (10), `Divide` (11), `BitManip` (12), `Atomic` (13), `Cbo` (14), and `FenceI` (15). These indices are pinned by `sim/test/test_spade_decode.py` against `ingrid_spade_decode_dut`.

---

## 4. Register File (`src/regfile.spade`)

`ingrid_spade_core` instantiates the synchronous M10K-backed entity
`regfile_sync_scalar::<64>` (which takes un-wrapped `wr_valid`, `wr_rd`, and
`wr_data` ports to avoid `Option` zero-gating on M10K `porta_datain`; the
wrapped `regfile_sync::<64>` and FF-based `regfile::<64>` remain for standalone
`ingrid_spade_regfile_dut` unit tests):

```text
Inputs:  clk, rst, rs1_addr[4:0], rs2_addr[4:0], dbg[4:0], wr_valid, wr_rd[4:0], wr_data[63:0]
Outputs: (rs1_data: uint<64>, rs2_data: uint<64>, dbg_data: uint<64>)
```

### Semantics

- **Storage (4 M10Ks, 33 FFs on Cyclone V):** two mirrored portable
  `std::mem::simple_dual_port_ram::<uint<64>, 32>` banks (`rf1`, `rf2`, `4,096`
  total block-memory bits, `0` MLABs) store `x1`–`x31`, paired with a 32-bit
  `written_mask` FF (synchronously cleared to `0` on `rst`; bit `0` never sets)
  and two 1-bit registered read-valid flags (`rs1_valid_r`, `rs2_valid_r`).
- **Write port (synchronous):** on a rising clock edge when `wr == Some((rd, data))`
  and `!rst && rd != 0`, both RAM banks write `data` at `rd` and set
  `written_mask[rd]`. Because bit `0` never sets, `x0` always reads `0`, and a
  1-cycle synchronous `rst` clears all 32 architectural registers logically
  without needing a multi-cycle M10K scrub.
- **Read ports (synchronous 1-cycle, zero extra core cycles):** `rf_rs1_addr`
  and `rf_rs2_addr` are presented unconditionally (`Option::Some(addr)`) during
  `FetchResponse` / `FetchHiResponse` so `rs1_data` and `rs2_data` emerge from
  the M10K output registers at the start of `Execute` (masked to `0` whenever
  `!rs*_valid_r`).
- **No forwarding or mixed-port hazards:** because `ingrid_spade_core` executes
  one instruction at a time and `writeback` is always `None` during fetch
  states, reads and writes never collide on the same clock edge.
- **Debug port:** `dbg` reads an asynchronous shadow array `dbg_regs` driving
  `dbg_value` combinationally every cycle for Cocotb harnesses; because
  `dbg_value` is unconnected in `DE10_NANO_SoC_GHRD`, Quartus synthesis prunes
  `dbg_regs` completely (`0` ALMs, `0` FFs on FPGA).

### Standalone Verification Tops

- `ingrid_spade_decode_dut` (`src/decode.spade`): flattened scalar-port wrapper verified by `sim/test/test_spade_decode.py` against pinned `riscv-opcodes`.
- `ingrid_spade_regfile_dut` (`src/regfile.spade`): flattened `wr_valid`/`wr_rd`/`wr_data` wrapper verified by `sim/test/test_spade_regfile.py`.

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [ALU and RV64M Multiply/Divide](./alu-and-rv64m.md)
- [Machine CSRs, Exceptions, and Interrupts](./csr-and-traps.md)
