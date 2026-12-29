# Decoder and Register File

**Sources:** `src/decode.spade`, `src/regfile.spade`, `src/common.spade`

Instruction decoding is purely combinational over the registered 32-bit `instruction` word (`RawInstruction = uint<32>`). The architectural register file provides synchronous single-port writeback and three asynchronous read ports (two architectural operands plus one live debug observer).

---

## 1. Supported ISA Matrix (`src/decode.spade`)

The decoder implements **RV64I**, **RV64M**, **Zicsr**, `FENCE`, `ECALL`, `EBREAK`, `MRET`, and `WFI`. Every encoding not listed below decodes to `InstructionKind::Illegal` and raises an illegal-instruction trap (cause 2, `mtval = zext(instruction)`).

### Base Integer RV64I

| Opcode (`[6:0]`) | Format | `funct3` | `funct7` / `funct6` | Mnemonics | `InstructionKind` | Operation Enum |
|---|---|---|---|---|---|---|
| `0b0110011` (`OP`) | R | `000`–`111` | `0000000`, `0100000` (`SUB`, `SRA`) | `ADD`, `SUB`, `SLL`, `SLT`, `SLTU`, `XOR`, `SRL`, `SRA`, `OR`, `AND` | `Alu` | `AluOp::*` |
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
| `0b0001111` (`MISC-MEM`) | I | `000` | — | `FENCE` | `Fence` | `AluOp::ADD` (no-op in core) |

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
| `000` | `0x30200073` (`001100000010_00000_000_00000_1110011`) | `MRET` | `System` | `SystemOp::Mret` |
| `000` | `0x10500073` (`000100000101_00000_000_00000_1110011`) | `WFI` | `System` | `SystemOp::Wfi` |
| `001` | `csr = instr[31:20]`, `rs1`, `rd` | `CSRRW` | `System` | `SystemOp::CsrReadWrite` |
| `010` | `csr = instr[31:20]`, `rs1`, `rd` | `CSRRS` | `System` | `SystemOp::CsrReadSet` |
| `011` | `csr = instr[31:20]`, `rs1`, `rd` | `CSRRC` | `System` | `SystemOp::CsrReadClear` |
| `101` | `csr = instr[31:20]`, `zimm = instr[19:15]`, `rd` | `CSRRWI` | `System` | `SystemOp::CsrReadWriteImmediate` |
| `110` | `csr = instr[31:20]`, `zimm = instr[19:15]`, `rd` | `CSRRSI` | `System` | `SystemOp::CsrReadSetImmediate` |
| `111` | `csr = instr[31:20]`, `zimm = instr[19:15]`, `rd` | `CSRRCI` | `System` | `SystemOp::CsrReadClearImmediate` |

---

## 2. Illegal-Instruction Detection Rules

An instruction decodes to `InstructionKind::Illegal` whenever:

- **Unsupported extensions:** any compressed (`C`), atomic (`A`), floating-point (`F`/`D`), vector, or custom opcode is encountered.
- **`MISC-MEM` with `funct3 != 000`:** including `FENCE.I` (`funct3 = 001`).
- **`JALR` with `funct3 != 000`** or **`BRANCH` with `funct3 = 010`/`011`** or **`LOAD` with `funct3 = 111`** or **`STORE` with `funct3 >= 100`**.
- **Reserved `OP-32` M encodings:** `opcode = 0b0111011`, `funct7 = 0000001`, and `funct3` in `{001, 010, 011}` are explicitly rejected.
- **Invalid shift upper bits:** `SLLI`/`SRLI`/`SRAI` require `funct6` in `{000000, 010000}`; `SLLIW`/`SRLIW`/`SRAIW` require `funct7` in `{0000000, 0100000}` (so bit 25 must be `0`).
- **Strict `SYSTEM` `funct3 = 000` matching:** only the exact 32-bit encodings of `ECALL`, `EBREAK`, `MRET`, and `WFI` are accepted; non-zero `rs1`/`rd` fields, `SRET`, `URET`, `SFENCE.VMA`, and system hints are illegal.
- **`SYSTEM` with `funct3 = 100`:** illegal.
- **Unsupported CSR addresses:** `decode.spade` identifies the six Zicsr operations structurally and forwards `csr_address = instr[31:20]`; `ingrid_machine_csr` (`src/csr.spade`) validates whether the 12-bit address is one of the eight implemented machine CSRs and raises `csr_illegal` (cause 2) if not.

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
| 6-bit `shamt` | `raw[25:20]` (6 bits) | Zero-extended to 64 bits | `SLLI`, `SRLI`, `SRAI` |
| 5-bit `shamt` | `raw[24:20]` (5 bits) | Zero-extended to 64 bits | `SLLIW`, `SRLIW`, `SRAIW` |
| CSR `zimm` | `raw[19:15]` (5 bits) | Zero-extended to 64 bits | `CSRRWI`, `CSRRSI`, `CSRRCI` |
| Illegal / other | `0` | — | `Illegal`, `OP`, `OP-32`, `FENCE`, non-imm `SYSTEM` |

### Operand Mux Control (`alu_a`, `alu_b`, `rs1`)

- **`alu_a`:** `AluASource::PC` for `AUIPC`, `BRANCH`, and `JAL`; `AluASource::RS1` for all other instructions.
- **`alu_b`:** `AluBSource::IMM` for `OP-IMM`, `OP-IMM-32`, `LOAD`, `STORE`, `BRANCH`, `JAL`, `JALR`, `LUI`, and `AUIPC`; `AluBSource::RS2` for register-register `OP` / `OP-32` (including RV64M).
- **`LUI` trick:** for `LUI` (`0b0110111`), the decoder forces `decoded.rs1 = 0` so `regfile` reads `x0 = 0`, letting `ingrid_alu` compute `0 + u_imm` using `AluOp::ADD`.
- **`DecodedInstruction` & `InstructionKind` note:** `InstructionKind` in `src/decode.spade` starts with a placeholder variant `InstructionKind` at index 0 followed by `Illegal` (1), `Alu` (2), `Load` (3), `Store` (4), `Branch` (5), `Jump` (6), `JumpRegister` (7), `Fence` (8), `System` (9), `Multiply` (10), and `Divide` (11). These indices are pinned by `sim/test/test_spade_decode.py` against `ingrid_spade_decode_dut`.

---

## 4. Register File (`src/regfile.spade`)

The generic entity `regfile<#uint XLEN>` is instantiated as `regfile::<64>` inside `ingrid_spade_core`:

```text
Inputs:  clk, rst, rs1[4:0], rs2[4:0], dbg[4:0], wr: Option<(uint<5>, uint<64>)>
Outputs: (rs1_data: uint<64>, rs2_data: uint<64>, dbg_data: uint<64>)
```

### Semantics

- **Storage:** 32 × 64-bit flip-flop array (`regs: [uint<64>; 32]`), synchronously reset to all zeros (`[0; 32]`).
- **Write port (synchronous):** on a rising clock edge when `wr == Some((rd, data))`, entry `i` updates to `data` if and only if `i == rd && rd != 0`. Because `regs[0]` resets to `0` and writes with `rd == 0` are ignored, `x0` is permanently `0`.
- **Read ports (asynchronous / combinational):** `regs[rs1]`, `regs[rs2]`, and `regs[dbg]` return the current register values combinationally in the same cycle.
- **No forwarding needed:** because `ingrid_spade_core` executes one instruction at a time and writes back only on the commit edge transitioning to `FetchRequest`, the subsequent instruction always reads already-committed register values in its `Execute` state.
- **Debug port:** `dbg` is wired directly to the top-level `dbg_addr` input and returns `dbg_value` combinationally every cycle, allowing Cocotb benches and probe wrappers to inspect all 32 architectural registers without disturbing core state.

### Standalone Verification Tops

- `ingrid_spade_decode_dut` (`src/decode.spade`): flattened scalar-port wrapper verified by `sim/test/test_spade_decode.py` against pinned `riscv-opcodes`.
- `ingrid_spade_regfile_dut` (`src/regfile.spade`): flattened `wr_valid`/`wr_rd`/`wr_data` wrapper verified by `sim/test/test_spade_regfile.py`.

---

## Related Pages

- [Control Unit and Top-Level FSM](./control-and-fsm.md)
- [ALU and RV64M Multiply/Divide](./alu-and-rv64m.md)
- [Machine CSRs, Exceptions, and Interrupts](./csr-and-traps.md)
