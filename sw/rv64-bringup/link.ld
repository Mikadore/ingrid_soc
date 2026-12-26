/* sw/rv64-bringup/link.ld -- Zig RV64I bring-up program linked at address 0.
 * _start is placed in .text.entry at 0 (byte 0 of the raw image); Zig code and
 * constants follow in .text/.rodata/.data. .bss is NOLOAD if present.
 */
OUTPUT_ARCH(riscv)
ENTRY(_start)

SECTIONS
{
    .text.entry 0x00000000 : { KEEP(*(.text.entry)) }
    .text : { *(.text) *(.text.*) }
    .rodata : { *(.rodata) *(.rodata.*) *(.srodata) *(.srodata.*) }
    .data : { *(.data) *(.data.*) *(.sdata) *(.sdata.*) }
    .bss (NOLOAD) : { *(.bss) *(.bss.*) *(.sbss) *(.sbss.*) *(COMMON) }

    /DISCARD/ : {
        *(.eh_frame*)
        *(.comment*)
        *(.note*)
    }
}
