//! Deterministic, disassembly-auditable RV64IMAC+Zbb+Zicntr benchmark kernels.
//!
//! Microbenchmarks (Categories 0..4) are emitted as explicit `.balign 4`
//! `.option norvc` C-ABI RV64 assembly functions so that:
//!   1. Every intended instruction (`mul`/`mulh`/`div`/`rem`/Zbb/`lr`/`sc`/
//!      `amo`/`fence`) is guaranteed present in the linked binary and cannot
//!      be folded away by the compiler.
//!   2. Every repetition executes an exact, known instruction count verifiable
//!      directly against `instret`.
//!   3. All inputs come from runtime registers (`a0`, `a1`, `a2`) and every
//!      kernel returns a live 64-bit integrity checksum in `a0`.
//!
//! Category 6 (`benchE2eFramePipeline`) is intentionally written in idiomatic
//! Zig (compiled with `-O ReleaseSmall` RV64IMAC+Zbb, matching the real kernel)
//! to measure a representative end-to-end S-mode kernel-style workload.

const platform = @import("platform");

pub extern fn benchEmptyCall(seed: u64, unused: u64) callconv(.c) u64;
pub extern fn benchIntAluDep(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchIntAluIndep(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchIntShiftLogic(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchBranchTaken(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchBranchNotTaken(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchMulLow(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchMulHigh(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchDivRem64(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchDivRem32(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchDivByZero(seed: u64, iters: u64, zero_div: u64) callconv(.c) u64;
pub extern fn benchZbbCountPerm(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchZbbRotLogicMinMax(seed: u64, iters: u64) callconv(.c) u64;
pub extern fn benchMemReadSeq(base: u64, byte_len: u64) callconv(.c) u64;
pub extern fn benchMemWriteSeq(base: u64, byte_len: u64, seed: u64) callconv(.c) u64;
pub extern fn benchMemCopySeq(dst: u64, src: u64, byte_len: u64) callconv(.c) u64;
pub extern fn benchMemChecksum64(base: u64, byte_len: u64) callconv(.c) u64;
pub extern fn benchMemReadStride(base: u64, stride_bytes: u64, count: u64) callconv(.c) u64;
pub extern fn benchMemScatterChase(base: u64, start_offset: u64, steps: u64) callconv(.c) u64;
pub extern fn benchFenceNoOp(iters: u64, unused: u64) callconv(.c) u64;
pub extern fn benchFenceClean(iters: u64, unused: u64) callconv(.c) u64;
pub extern fn benchStore1Fence(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchStore1NoFence(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchStore8BanksFence(base: u64, iters: u64) callconv(.c) u64;
pub extern fn benchStore8BanksNoFence(base: u64, iters: u64) callconv(.c) u64;
pub extern fn benchLrScRelaxed(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchLrScAq(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchLrScRl(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchLrScAqRl(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchScFail(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchAmoAddRelaxed(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchAmoAddAq(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchAmoAddRl(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchAmoAddAqRl(addr: u64, iters: u64) callconv(.c) u64;
pub extern fn benchAmoMixed(addr: u64, iters: u64) callconv(.c) u64;

comptime {
    asm (
        \\.section .text.bench_kernels,"ax",@progbits
        \\.option push
        \\.option norvc
        \\
        \\.balign 4
        \\.globl benchEmptyCall
        \\.type benchEmptyCall, @function
        \\benchEmptyCall:
        \\  ret
        \\.size benchEmptyCall, . - benchEmptyCall
        \\
        \\.balign 4
        \\.globl benchIntAluDep
        \\.type benchIntAluDep, @function
        \\benchIntAluDep:
        \\  li t0, 0x13579bdf
        \\  li t1, 0x2468ace1
        \\  li t2, -1
        \\  srli t2, t2, 1
        \\.balign 4
        \\1:
        \\  add a0, a0, t0
        \\  sub a0, a0, t1
        \\  xor a0, a0, t0
        \\  or  a0, a0, t1
        \\  and a0, a0, t2
        \\  slli a0, a0, 3
        \\  srli a0, a0, 1
        \\  addw a0, a0, t0
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchIntAluDep, . - benchIntAluDep
        \\
        \\.balign 4
        \\.globl benchIntAluIndep
        \\.type benchIntAluIndep, @function
        \\benchIntAluIndep:
        \\  mv t0, a0
        \\  addi t1, a0, 17
        \\  addi t2, a0, 37
        \\  addi t3, a0, 73
        \\  addi t4, a0, 131
        \\  addi t5, a0, 251
        \\  addi a2, a0, 509
        \\  addi a3, a0, 1021
        \\  li t6, 0x13579bdf
        \\  li a4, 0x2468ace1
        \\  li a5, -1
        \\  srli a5, a5, 1
        \\.balign 4
        \\1:
        \\  add t0, t0, t6
        \\  sub t1, t1, a4
        \\  xor t2, t2, t6
        \\  or  t3, t3, a4
        \\  and t4, t4, a5
        \\  slli t5, t5, 3
        \\  srli a2, a2, 1
        \\  addw a3, a3, t6
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  xor a0, t0, t1
        \\  xor a0, a0, t2
        \\  xor a0, a0, t3
        \\  xor a0, a0, t4
        \\  xor a0, a0, t5
        \\  xor a0, a0, a2
        \\  xor a0, a0, a3
        \\  ret
        \\.size benchIntAluIndep, . - benchIntAluIndep
        \\
        \\.balign 4
        \\.globl benchIntShiftLogic
        \\.type benchIntShiftLogic, @function
        \\benchIntShiftLogic:
        \\  li t0, 5
        \\  li t1, 3
        \\  li t2, 0x55aa33cc
        \\  li t3, 0x0f0f0f0f
        \\.balign 4
        \\1:
        \\  sll a0, a0, t0
        \\  srl a0, a0, t1
        \\  sra a0, a0, t1
        \\  xor a0, a0, t2
        \\  or  a0, a0, t3
        \\  and a0, a0, t2
        \\  slt t4, a0, t2
        \\  sltu t5, t2, a0
        \\  add a0, a0, t4
        \\  xor a0, a0, t5
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchIntShiftLogic, . - benchIntShiftLogic
        \\
        \\.balign 4
        \\.globl benchBranchTaken
        \\.type benchBranchTaken, @function
        \\benchBranchTaken:
        \\  li t0, 1
        \\  li t1, 2
        \\.balign 4
        \\1:
        \\  beq t0, t0, 2f
        \\  addi a0, a0, 111
        \\2:
        \\  bne t0, t1, 3f
        \\  addi a0, a0, 222
        \\3:
        \\  blt t0, t1, 4f
        \\  addi a0, a0, 333
        \\4:
        \\  bge t1, t0, 5f
        \\  addi a0, a0, 444
        \\5:
        \\  addi a0, a0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchBranchTaken, . - benchBranchTaken
        \\
        \\.balign 4
        \\.globl benchBranchNotTaken
        \\.type benchBranchNotTaken, @function
        \\benchBranchNotTaken:
        \\  li t0, 1
        \\  li t1, 2
        \\.balign 4
        \\1:
        \\  beq t0, t1, 6f
        \\  bne t0, t0, 6f
        \\  blt t1, t0, 6f
        \\  bge t0, t1, 6f
        \\  addi a0, a0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\6:
        \\  li a0, -1
        \\  ret
        \\.size benchBranchNotTaken, . - benchBranchNotTaken
        \\
        \\.balign 4
        \\.globl benchMulLow
        \\.type benchMulLow, @function
        \\benchMulLow:
        \\  li t0, 0x2545f491
        \\  slli t0, t0, 32
        \\  li t1, 0x4f6cdd1d
        \\  or t0, t0, t1
        \\  li t2, 0x1000001b
        \\.balign 4
        \\1:
        \\  mul  a0, a0, t0
        \\  mulw a0, a0, t2
        \\  mul  a0, a0, t0
        \\  mulw a0, a0, t2
        \\  mul  a0, a0, t0
        \\  mulw a0, a0, t2
        \\  mul  a0, a0, t0
        \\  mulw a0, a0, t2
        \\  addi a0, a0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchMulLow, . - benchMulLow
        \\
        \\.balign 4
        \\.globl benchMulHigh
        \\.type benchMulHigh, @function
        \\benchMulHigh:
        \\  li t0, -1
        \\  slli t0, t0, 48
        \\  xor t0, t0, a0
        \\  li t1, 0x517cc1b7
        \\  slli t1, t1, 32
        \\  ori t1, t1, 0x7a5
        \\.balign 4
        \\1:
        \\  mulh   t2, a0, t0
        \\  mulhu  t3, t2, t1
        \\  mulhsu t4, t3, t0
        \\  mulh   t5, t4, t1
        \\  mulhu  t2, t5, t0
        \\  mulhsu t3, t2, t1
        \\  mulh   t4, t3, t0
        \\  mulhu  t5, t4, t1
        \\  xor a0, a0, t5
        \\  addi a0, a0, 13
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchMulHigh, . - benchMulHigh
        \\
        \\.balign 4
        \\.globl benchDivRem64
        \\.type benchDivRem64, @function
        \\benchDivRem64:
        \\  mv t0, a0
        \\  li t1, 0x1234567
        \\  li t6, 0x9e3779b
        \\  slli t6, t6, 32
        \\  ori t6, t6, 0x7c1
        \\.balign 4
        \\1:
        \\  ori  t2, t1, 1
        \\  div  t3, t0, t2
        \\  divu t4, t0, t2
        \\  rem  t5, t0, t2
        \\  remu t2, t0, t2
        \\  xor  a0, a0, t3
        \\  xor  a0, a0, t4
        \\  add  a0, a0, t5
        \\  xor  a0, a0, t2
        \\  add  t0, t0, t6
        \\  addi t1, t1, 19
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchDivRem64, . - benchDivRem64
        \\
        \\.balign 4
        \\.globl benchDivRem32
        \\.type benchDivRem32, @function
        \\benchDivRem32:
        \\  mv t0, a0
        \\  li t1, 0x7654321
        \\.balign 4
        \\1:
        \\  ori   t2, t1, 1
        \\  divw  t3, t0, t2
        \\  divuw t4, t0, t2
        \\  remw  t5, t0, t2
        \\  remuw t2, t0, t2
        \\  xor   a0, a0, t3
        \\  xor   a0, a0, t4
        \\  add   a0, a0, t5
        \\  xor   a0, a0, t2
        \\  addi  t0, t0, 1237
        \\  addi  t1, t1, 31
        \\  addi  a1, a1, -1
        \\  bnez  a1, 1b
        \\  ret
        \\.size benchDivRem32, . - benchDivRem32
        \\
        \\.balign 4
        \\.globl benchDivByZero
        \\.type benchDivByZero, @function
        \\benchDivByZero:
        \\.balign 4
        \\1:
        \\  divu t0, a0, a2
        \\  remu t1, a0, a2
        \\  div  t2, a0, a2
        \\  rem  t3, a0, a2
        \\  xor  a0, a0, t0
        \\  add  a0, a0, t1
        \\  xor  a0, a0, t2
        \\  add  a0, a0, t3
        \\  addi a0, a0, 7
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  ret
        \\.size benchDivByZero, . - benchDivByZero
        \\
        \\.balign 4
        \\.globl benchZbbCountPerm
        \\.type benchZbbCountPerm, @function
        \\benchZbbCountPerm:
        \\  mv t0, a0
        \\.balign 4
        \\1:
        \\  clz   t1, t0
        \\  ctz   t2, t0
        \\  cpop  t3, t0
        \\  rev8  t4, t0
        \\  orc.b t5, t0
        \\  clzw  a2, t0
        \\  ctzw  a3, t0
        \\  cpopw a4, t0
        \\  add   a0, a0, t1
        \\  xor   a0, a0, t2
        \\  add   a0, a0, t3
        \\  xor   a0, a0, t4
        \\  xor   a0, a0, t5
        \\  add   a0, a0, a2
        \\  xor   a0, a0, a3
        \\  add   a0, a0, a4
        \\  addi  t0, t0, 173
        \\  addi  a1, a1, -1
        \\  bnez  a1, 1b
        \\  ret
        \\.size benchZbbCountPerm, . - benchZbbCountPerm
        \\
        \\.balign 4
        \\.globl benchZbbRotLogicMinMax
        \\.type benchZbbRotLogicMinMax, @function
        \\benchZbbRotLogicMinMax:
        \\  li t0, 7
        \\  li t1, 13
        \\  mv t2, a0
        \\  addi t3, a0, 991
        \\.balign 4
        \\1:
        \\  rol    t2, t2, t0
        \\  ror    t2, t2, t1
        \\  rori   t2, t2, 19
        \\  andn   t4, t2, t3
        \\  orn    t5, t2, t3
        \\  xnor   t2, t4, t5
        \\  min    t4, t2, t3
        \\  maxu   t5, t2, t3
        \\  sext.b a2, t4
        \\  zext.h a3, t5
        \\  xor    a0, a0, t2
        \\  add    a0, a0, a2
        \\  xor    a0, a0, a3
        \\  addi   t3, t3, 257
        \\  addi   a1, a1, -1
        \\  bnez   a1, 1b
        \\  ret
        \\.size benchZbbRotLogicMinMax, . - benchZbbRotLogicMinMax
        \\
        \\.balign 4
        \\.globl benchMemReadSeq
        \\.type benchMemReadSeq, @function
        \\benchMemReadSeq:
        \\  add t6, a0, a1
        \\  li a2, 0
        \\.balign 4
        \\1:
        \\  ld t0, 0(a0)
        \\  ld t1, 8(a0)
        \\  ld t2, 16(a0)
        \\  ld t3, 24(a0)
        \\  xor a2, a2, t0
        \\  xor a2, a2, t1
        \\  xor a2, a2, t2
        \\  xor a2, a2, t3
        \\  addi a0, a0, 32
        \\  bltu a0, t6, 1b
        \\  mv a0, a2
        \\  ret
        \\.size benchMemReadSeq, . - benchMemReadSeq
        \\
        \\.balign 4
        \\.globl benchMemWriteSeq
        \\.type benchMemWriteSeq, @function
        \\benchMemWriteSeq:
        \\  add t6, a0, a1
        \\  mv t0, a2
        \\  addi t1, a2, 1
        \\  addi t2, a2, 2
        \\  addi t3, a2, 3
        \\  li a3, 0
        \\.balign 4
        \\1:
        \\  sd t0, 0(a0)
        \\  sd t1, 8(a0)
        \\  sd t2, 16(a0)
        \\  sd t3, 24(a0)
        \\  addi t0, t0, 4
        \\  addi t1, t1, 4
        \\  addi t2, t2, 4
        \\  addi t3, t3, 4
        \\  xor a3, a3, t0
        \\  addi a0, a0, 32
        \\  bltu a0, t6, 1b
        \\  mv a0, a3
        \\  ret
        \\.size benchMemWriteSeq, . - benchMemWriteSeq
        \\
        \\.balign 4
        \\.globl benchMemCopySeq
        \\.type benchMemCopySeq, @function
        \\benchMemCopySeq:
        \\  add t6, a1, a2
        \\  li a3, 0
        \\.balign 4
        \\1:
        \\  ld t0, 0(a1)
        \\  ld t1, 8(a1)
        \\  ld t2, 16(a1)
        \\  ld t3, 24(a1)
        \\  sd t0, 0(a0)
        \\  sd t1, 8(a0)
        \\  sd t2, 16(a0)
        \\  sd t3, 24(a0)
        \\  xor a3, a3, t0
        \\  xor a3, a3, t3
        \\  addi a1, a1, 32
        \\  addi a0, a0, 32
        \\  bltu a1, t6, 1b
        \\  mv a0, a3
        \\  ret
        \\.size benchMemCopySeq, . - benchMemCopySeq
        \\
        \\.balign 4
        \\.globl benchMemChecksum64
        \\.type benchMemChecksum64, @function
        \\benchMemChecksum64:
        \\  add t6, a0, a1
        \\  li t0, 0x13579bdf
        \\  slli t0, t0, 32
        \\  ori t0, t0, 0x246
        \\.balign 4
        \\1:
        \\  ld t1, 0(a0)
        \\  add t0, t0, t1
        \\  rori t0, t0, 7
        \\  xor t0, t0, t1
        \\  addi a0, a0, 8
        \\  bltu a0, t6, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchMemChecksum64, . - benchMemChecksum64
        \\
        \\.balign 4
        \\.globl benchMemReadStride
        \\.type benchMemReadStride, @function
        \\benchMemReadStride:
        \\  li t0, 0
        \\.balign 4
        \\1:
        \\  ld t1, 0(a0)
        \\  add t0, t0, t1
        \\  rori t0, t0, 5
        \\  add a0, a0, a1
        \\  addi a2, a2, -1
        \\  bnez a2, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchMemReadStride, . - benchMemReadStride
        \\
        \\.balign 4
        \\.globl benchMemScatterChase
        \\.type benchMemScatterChase, @function
        \\benchMemScatterChase:
        \\  li t0, 0
        \\  mv t1, a1
        \\.balign 4
        \\1:
        \\  add t2, a0, t1
        \\  ld t1, 0(t2)
        \\  xor t0, t0, t1
        \\  addi a2, a2, -1
        \\  bnez a2, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchMemScatterChase, . - benchMemScatterChase
        \\
        \\.balign 4
        \\.globl benchFenceNoOp
        \\.type benchFenceNoOp, @function
        \\benchFenceNoOp:
        \\  li t0, 0
        \\.balign 4
        \\1:
        \\  addi t0, t0, 1
        \\  addi a0, a0, -1
        \\  bnez a0, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchFenceNoOp, . - benchFenceNoOp
        \\
        \\.balign 4
        \\.globl benchFenceClean
        \\.type benchFenceClean, @function
        \\benchFenceClean:
        \\  li t0, 0
        \\.balign 4
        \\1:
        \\  fence rw, rw
        \\  addi t0, t0, 1
        \\  addi a0, a0, -1
        \\  bnez a0, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchFenceClean, . - benchFenceClean
        \\
        \\.balign 4
        \\.globl benchStore1Fence
        \\.type benchStore1Fence, @function
        \\benchStore1Fence:
        \\  li t0, 1
        \\.balign 4
        \\1:
        \\  sd t0, 0(a0)
        \\  fence rw, rw
        \\  addi t0, t0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchStore1Fence, . - benchStore1Fence
        \\
        \\.balign 4
        \\.globl benchStore1NoFence
        \\.type benchStore1NoFence, @function
        \\benchStore1NoFence:
        \\  li t0, 1
        \\.balign 4
        \\1:
        \\  sd t0, 0(a0)
        \\  addi t0, t0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchStore1NoFence, . - benchStore1NoFence
        \\
        \\.balign 4
        \\.globl benchStore8BanksFence
        \\.type benchStore8BanksFence, @function
        \\benchStore8BanksFence:
        \\  li t0, 1
        \\  li t1, 4096
        \\  add a2, a0, t1
        \\  add a3, a2, t1
        \\  add a4, a3, t1
        \\  add a5, a4, t1
        \\  add a6, a5, t1
        \\  add a7, a6, t1
        \\  add t2, a7, t1
        \\.balign 4
        \\1:
        \\  sd t0, 0(a0)
        \\  sd t0, 0(a2)
        \\  sd t0, 0(a3)
        \\  sd t0, 0(a4)
        \\  sd t0, 0(a5)
        \\  sd t0, 0(a6)
        \\  sd t0, 0(a7)
        \\  sd t0, 0(t2)
        \\  fence rw, rw
        \\  addi t0, t0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchStore8BanksFence, . - benchStore8BanksFence
        \\
        \\.balign 4
        \\.globl benchStore8BanksNoFence
        \\.type benchStore8BanksNoFence, @function
        \\benchStore8BanksNoFence:
        \\  li t0, 1
        \\  li t1, 4096
        \\  add a2, a0, t1
        \\  add a3, a2, t1
        \\  add a4, a3, t1
        \\  add a5, a4, t1
        \\  add a6, a5, t1
        \\  add a7, a6, t1
        \\  add t2, a7, t1
        \\.balign 4
        \\1:
        \\  sd t0, 0(a0)
        \\  sd t0, 0(a2)
        \\  sd t0, 0(a3)
        \\  sd t0, 0(a4)
        \\  sd t0, 0(a5)
        \\  sd t0, 0(a6)
        \\  sd t0, 0(a7)
        \\  sd t0, 0(t2)
        \\  addi t0, t0, 1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t0
        \\  ret
        \\.size benchStore8BanksNoFence, . - benchStore8BanksNoFence
        \\
        \\.balign 4
        \\.globl benchLrScRelaxed
        \\.type benchLrScRelaxed, @function
        \\benchLrScRelaxed:
        \\  li t3, 0
        \\.balign 4
        \\1:
        \\  lr.d t0, (a0)
        \\  addi t1, t0, 1
        \\  sc.d t2, t1, (a0)
        \\  add  t3, t3, t2
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  slli t3, t3, 32
        \\  or   a0, t3, t1
        \\  ret
        \\.size benchLrScRelaxed, . - benchLrScRelaxed
        \\
        \\.balign 4
        \\.globl benchLrScAq
        \\.type benchLrScAq, @function
        \\benchLrScAq:
        \\  li t3, 0
        \\.balign 4
        \\1:
        \\  lr.d.aq t0, (a0)
        \\  addi t1, t0, 1
        \\  sc.d t2, t1, (a0)
        \\  add  t3, t3, t2
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  slli t3, t3, 32
        \\  or   a0, t3, t1
        \\  ret
        \\.size benchLrScAq, . - benchLrScAq
        \\
        \\.balign 4
        \\.globl benchLrScRl
        \\.type benchLrScRl, @function
        \\benchLrScRl:
        \\  li t3, 0
        \\.balign 4
        \\1:
        \\  lr.d t0, (a0)
        \\  addi t1, t0, 1
        \\  sc.d.rl t2, t1, (a0)
        \\  add  t3, t3, t2
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  slli t3, t3, 32
        \\  or   a0, t3, t1
        \\  ret
        \\.size benchLrScRl, . - benchLrScRl
        \\
        \\.balign 4
        \\.globl benchLrScAqRl
        \\.type benchLrScAqRl, @function
        \\benchLrScAqRl:
        \\  li t3, 0
        \\.balign 4
        \\1:
        \\  lr.d.aqrl t0, (a0)
        \\  addi t1, t0, 1
        \\  sc.d.aqrl t2, t1, (a0)
        \\  add  t3, t3, t2
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  slli t3, t3, 32
        \\  or   a0, t3, t1
        \\  ret
        \\.size benchLrScAqRl, . - benchLrScAqRl
        \\
        \\.balign 4
        \\.globl benchScFail
        \\.type benchScFail, @function
        \\benchScFail:
        \\  li t0, 0
        \\  li t1, 0xdead
        \\.balign 4
        \\1:
        \\  sc.d t2, t1, (a0)
        \\  add  t0, t0, t2
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv   a0, t0
        \\  ret
        \\.size benchScFail, . - benchScFail
        \\
        \\.balign 4
        \\.globl benchAmoAddRelaxed
        \\.type benchAmoAddRelaxed, @function
        \\benchAmoAddRelaxed:
        \\  li t0, 1
        \\  li t2, 0
        \\.balign 4
        \\1:
        \\  amoadd.d t1, t0, (a0)
        \\  xor t2, t2, t1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t2
        \\  ret
        \\.size benchAmoAddRelaxed, . - benchAmoAddRelaxed
        \\
        \\.balign 4
        \\.globl benchAmoAddAq
        \\.type benchAmoAddAq, @function
        \\benchAmoAddAq:
        \\  li t0, 1
        \\  li t2, 0
        \\.balign 4
        \\1:
        \\  amoadd.d.aq t1, t0, (a0)
        \\  xor t2, t2, t1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t2
        \\  ret
        \\.size benchAmoAddAq, . - benchAmoAddAq
        \\
        \\.balign 4
        \\.globl benchAmoAddRl
        \\.type benchAmoAddRl, @function
        \\benchAmoAddRl:
        \\  li t0, 1
        \\  li t2, 0
        \\.balign 4
        \\1:
        \\  amoadd.d.rl t1, t0, (a0)
        \\  xor t2, t2, t1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t2
        \\  ret
        \\.size benchAmoAddRl, . - benchAmoAddRl
        \\
        \\.balign 4
        \\.globl benchAmoAddAqRl
        \\.type benchAmoAddAqRl, @function
        \\benchAmoAddAqRl:
        \\  li t0, 1
        \\  li t2, 0
        \\.balign 4
        \\1:
        \\  amoadd.d.aqrl t1, t0, (a0)
        \\  xor t2, t2, t1
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t2
        \\  ret
        \\.size benchAmoAddAqRl, . - benchAmoAddAqRl
        \\
        \\.balign 4
        \\.globl benchAmoMixed
        \\.type benchAmoMixed, @function
        \\benchAmoMixed:
        \\  li t0, 0x55aa
        \\  li t1, 0x33cc
        \\  li t2, 0x0f0f
        \\  li t3, 0x1234
        \\  li t5, 0
        \\.balign 4
        \\1:
        \\  amoswap.d t4, t0, (a0)
        \\  xor t5, t5, t4
        \\  amoxor.d  t4, t1, (a0)
        \\  xor t5, t5, t4
        \\  amoor.d   t4, t2, (a0)
        \\  xor t5, t5, t4
        \\  amominu.w t4, t3, (a0)
        \\  xor t5, t5, t4
        \\  addi t0, t0, 17
        \\  addi a1, a1, -1
        \\  bnez a1, 1b
        \\  mv a0, t5
        \\  ret
        \\.size benchAmoMixed, . - benchAmoMixed
        \\
        \\.option pop
    );
}

// ---------------------------------------------------------------------------
// Category 5 helpers: UART TX transfer benchmarks
// ---------------------------------------------------------------------------

inline fn uartReadStatus() u64 {
    return @as(*const volatile u64, @ptrFromInt(platform.uart.base + platform.uart.status)).*;
}

inline fn uartWriteByte(b: u8) void {
    @as(*volatile u64, @ptrFromInt(platform.uart.base + platform.uart.data)).* = b;
}

pub noinline fn uartWaitIdle() void {
    while ((uartReadStatus() & platform.uart.status_tx_idle_mask) == 0) {}
}

/// Enqueue 8 bytes into an already-empty 8-byte hardware UART TX FIFO (measures
/// core-side MMIO write path without serial baud-rate backpressure).
pub noinline fn benchUartFifoBurst8(seed: u64, _: u64) callconv(.c) u64 {
    var acc: u64 = seed;
    var i: u32 = 0;
    while (i < 8) : (i += 1) {
        const ch: u8 = @truncate('0' + (i & 7));
        uartWriteByte(ch);
        acc = (acc *% 31) +% ch;
    }
    return acc;
}

/// Transmit 64 bytes over polled fabric UART (115,200 nominal / 115,741 actual
/// baud) and wait for `STATUS.TX_IDLE == 1` so all 640 serial bit times complete.
pub noinline fn benchUartStream64(seed: u64, _: u64) callconv(.c) u64 {
    var acc: u64 = seed;
    var i: u32 = 0;
    while (i < 64) : (i += 1) {
        while ((uartReadStatus() & platform.uart.status_tx_space_mask) == 0) {}
        const ch: u8 = @truncate('A' + (i & 15));
        uartWriteByte(ch);
        acc = (acc *% 131) +% ch;
    }
    while ((uartReadStatus() & platform.uart.status_tx_idle_mask) == 0) {}
    return acc;
}

// ---------------------------------------------------------------------------
// Category 6: Representative End-to-End S-Mode Kernel-Style Workload
//
// Exercises DDR3 main memory, RV64I, RV64C, RV64M (mul/divu/remu), Zbb
// (ctz/rev8/rol), and RV64A (amoswap.d + amoadd.d + fence) together in a
// realistic frame-descriptor / packet processing pipeline (8 KiB payload across
// 32 x 256 B frames, NO physical-frame allocator implementation).
// ---------------------------------------------------------------------------

pub const e2e_frame_count: usize = 32;
pub const e2e_frame_bytes: usize = 256;
pub const e2e_total_bytes: usize = e2e_frame_count * e2e_frame_bytes; // 8,192 B

pub fn initE2eScratch(base: u64, seed: u64) void {
    const bitmap: [*]volatile u64 = @ptrFromInt(base);
    const in_buf: [*]volatile u64 = @ptrFromInt(base + 0x1000);
    const out_buf: [*]volatile u64 = @ptrFromInt(base + 0x4000);
    const desc: [*]volatile u64 = @ptrFromInt(base + 0x8000);

    var i: usize = 0;
    while (i < 16) : (i += 1) {
        bitmap[i] = (@as(u64, 1) << @intCast((i * 3) & 31)) | (@as(u64, 1) << @intCast(32 + ((i * 5 + 7) & 31)));
    }
    var state: u64 = seed;
    i = 0;
    while (i < e2e_total_bytes / 8) : (i += 1) {
        state = state *% 6364136223846793005 +% 1442695040888963407;
        in_buf[i] = state;
        out_buf[i] = 0;
    }
    i = 0;
    while (i < e2e_frame_count + 4) : (i += 1) {
        desc[i] = 0;
    }
}

pub noinline fn benchE2eFramePipeline(base: u64, seed: u64) callconv(.c) u64 {
    const bitmap: [*]const volatile u64 = @ptrFromInt(base);
    const in_buf: [*]const volatile u64 = @ptrFromInt(base + 0x1000);
    const out_buf: [*]volatile u64 = @ptrFromInt(base + 0x4000);
    const desc_base: u64 = base + 0x8000;
    const total_counter_addr: u64 = desc_base + 0x100;

    @as(*volatile u64, @ptrFromInt(total_counter_addr)).* = 0;

    var keys: [e2e_frame_count]u32 = undefined;
    var found: usize = 0;
    var w: usize = 0;
    while (w < 16) : (w += 1) {
        var bits: u64 = bitmap[w];
        while (bits != 0) {
            var tz: u64 = undefined;
            asm volatile ("ctz %[o], %[i]" : [o] "=r" (tz) : [i] "r" (bits));
            if (found < e2e_frame_count) {
                keys[found] = @intCast((w << 6) + @as(usize, @intCast(tz)));
                found += 1;
            }
            bits &= bits - 1;
        }
    }

    var composite: u64 = seed ^ found;
    var frame_idx: usize = 0;
    while (frame_idx < e2e_frame_count) : (frame_idx += 1) {
        const key: u64 = keys[frame_idx];
        const word_base = frame_idx * (e2e_frame_bytes / 8);
        var fhash: u64 = 0xcbf29ce484222325 ^ key;
        var j: usize = 0;
        while (j < e2e_frame_bytes / 8) : (j += 1) {
            const raw = in_buf[word_base + j];
            var swapped: u64 = undefined;
            asm volatile ("rev8 %[o], %[i]" : [o] "=r" (swapped) : [i] "r" (raw));
            var rot: u64 = undefined;
            asm volatile ("rol %[o], %[i], %[s]" : [o] "=r" (rot) : [i] "r" (swapped), [s] "r" (@as(u64, 13)));
            const mixed = (rot ^ (key *% 0x9e3779b97f4a7c15)) +% @as(u64, @intCast(j));
            out_buf[word_base + j] = mixed;
            fhash ^= mixed;
            fhash *%= 0x00000100000001b3;
        }
        const divisor: u64 = (key & 0x3F) | 1;
        var bucket: u64 = undefined;
        var quot: u64 = undefined;
        asm volatile ("remu %[o], %[a], %[b]" : [o] "=r" (bucket) : [a] "r" (fhash), [b] "r" (divisor));
        asm volatile ("divu %[o], %[a], %[b]" : [o] "=r" (quot) : [a] "r" (fhash), [b] "r" (divisor));
        const desc_word = (fhash & 0xFFFF_FFFF_FFFF_0000) | (bucket & 0xFFFF);

        const desc_addr = desc_base + @as(u64, @intCast(frame_idx)) * 8;
        var prev_desc: u64 = undefined;
        asm volatile ("amoswap.d %[o], %[v], (%[p])"
            : [o] "=r" (prev_desc),
            : [v] "r" (desc_word),
              [p] "r" (desc_addr),
            : .{ .memory = true }
        );
        var prev_cnt: u64 = undefined;
        asm volatile ("amoadd.d %[o], %[v], (%[p])"
            : [o] "=r" (prev_cnt),
            : [v] "r" (@as(u64, 1)),
              [p] "r" (total_counter_addr),
            : .{ .memory = true }
        );
        composite ^= desc_word ^ (quot >> 17) ^ prev_cnt;
    }

    asm volatile ("fence rw, rw" ::: .{ .memory = true });

    const final_cnt = @as(*const volatile u64, @ptrFromInt(total_counter_addr)).*;
    return composite ^ (final_cnt << 48);
}
