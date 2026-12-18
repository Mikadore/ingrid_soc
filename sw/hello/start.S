// sw/hello/start.S -- minimal crt0 for bare-metal RV32I on DE10-Nano/QEMU-virt.
    .section .text.start, "ax"
    .globl _start
_start:
    // set up stack (top of RAM from linker script)
    la      sp, __stack_top

    // clear .bss
    la      t0, __bss_start
    la      t1, __bss_end
1:  bgeu    t0, t1, 2f
    sw      zero, 0(t0)
    addi    t0, t0, 4
    j       1b
2:  call    main
    // main returned: park
3:  wfi
    j       3b

    .size _start, . - _start
