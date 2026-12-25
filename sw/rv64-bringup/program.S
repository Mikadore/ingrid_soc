// sw/rv64-bringup/program.S -- short bare-metal RV64I bring-up program.
//
// Linked at byte address 0 and fetched by the Ingrid core immediately after
// the HPS releases its reset.  All instructions are 32 bits (RV64I, no C
// extension); .option norvc and -march=rv64i keep the assembler honest.
//
// Result/marker layout (initialized to sentinels by the HPS before a run):
//   0x400: 64-bit result value (initial sentinel 0x1122334455667788)
//   0x401: byte lane used for the 0x7f byte store/load check
//   0x408: 32-bit success/failure marker (initial sentinel 0xa5a5a5a5)

    .option norvc
    .option norelax

    .section .text.start, "ax"
    .globl _start
_start:
    // 1. Compute 19 + 23, store the 64-bit result at 0x400, load it back,
    //    and branch to the failure path if it is not 42.
    addi    x1, x0, 19
    addi    x2, x0, 23
    add     x3, x1, x2
    addi    x4, x0, 0x400            // x4 = result base address
    sd      x3, 0(x4)                 // mem64[0x400] = 42
    ld      x5, 0(x4)                 // x5 = mem64[0x400]
    addi    x6, x0, 42
    bne     x5, x6, fail

    // 2. Store byte 0x7f at 0x401, load it back, and check it.
    addi    x7, x0, 0x7f
    sb      x7, 1(x4)                 // mem8[0x401] = 0x7f
    lbu     x8, 1(x4)                 // x8 = zero-extended mem8[0x401]
    bne     x8, x7, fail

    // 3. Load the complete 64-bit word at 0x400 and check
    //    0x0000000000007f2a (little-endian lane update, upper bytes preserved).
    ld      x9, 0(x4)
    lui     x10, 0x8                  // x10 = 0x0000000000008000
    addi    x10, x10, -0xd6           // x10 = 0x0000000000007f2a
    bne     x9, x10, fail

    // 4. Success: write 0x00000123 as a 32-bit marker at 0x408, then signal
    //    simulation completion with the testbench mailbox store at 0x7f0 and
    //    park in a self-loop (EBREAK is an architectural trap under the
    //    M-mode MVP and is no longer used for completion).
    addi    x11, x0, 0x123
    sw      x11, 8(x4)                // mem32[0x408] = 0x00000123
success_mailbox:
    sd      x0, 0x7f0(x0)             // simulation completion mailbox
success_loop:
    jal     x0, 0                     // park after completion

    // 5. Failure: write 0x00000456 as a 32-bit marker at 0x408, never touch
    //    the mailbox, and park in a self-loop.
fail:
    addi    x12, x0, 0x456
    sw      x12, 8(x4)                // mem32[0x408] = 0x00000456
failure_loop:
    jal     x0, 0                     // park on failure
