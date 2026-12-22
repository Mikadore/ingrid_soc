/* sw/rv64-bringup/link.ld -- bare-metal RV64I program linked at address 0. */
OUTPUT_ARCH(riscv)
ENTRY(_start)

SECTIONS
{
    . = 0x00000000;
    .text : {
        KEEP(*(.text.start))
        *(.text*)
    }

    /DISCARD/ : {
        *(.comment)
        *(.note*)
        *(.riscv.attributes)
        *(.eh_frame*)
    }
}
