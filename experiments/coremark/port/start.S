/* Freestanding RV64 startup for EEMBC CoreMark on Ingrid SoC (S-mode and M-mode). */

.section .text.entry, "ax", @progbits
.balign 4
.global _start
.type _start, @function
_start:
    la      sp, _stack_top

    /* Zero .bss */
    la      t0, __bss_start
    la      t1, __bss_end
1:
    bgeu    t0, t1, 2f
    sd      zero, 0(t0)
    addi    t0, t0, 8
    j       1b
2:
    /* Populate 64-byte stack guard canary band with deterministic pattern */
    la      t0, _stack_guard_bottom
    la      t1, _stack_guard_top
    li      t2, 0x5A5AA5A5
    slli    t3, t2, 32
    or      t2, t2, t3
3:
    bgeu    t0, t1, 4f
    sd      t2, 0(t0)
    addi    t0, t0, 8
    j       3b
4:
    fence   rw, rw
    call    main

5:
    wfi
    j       5b
.size _start, . - _start
