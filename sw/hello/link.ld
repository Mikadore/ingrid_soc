/* sw/hello/link.ld -- Zig RV32I smoke image at 0x80000000 (QEMU virt RAM).
 *
 * _start is in .text.entry at 0x80000000 (byte 0 of the raw image); the
 * 64 MiB RAM stack top is 0x84000000. QEMU loads this ELF directly with
 * `-kernel`, while sw/tools/bin2hex.py renders the readmemh view at base
 * 0x80000000.
 */
OUTPUT_ARCH(riscv)
ENTRY(_start)

SECTIONS
{
    .text.entry 0x80000000 : { KEEP(*(.text.entry)) }
    .text : { *(.text) *(.text.*) }
    .rodata : { *(.rodata) *(.rodata.*) *(.srodata) *(.srodata.*) }
    .data : { *(.data) *(.data.*) *(.sdata) *(.sdata.*) }
    .bss (NOLOAD) : { *(.bss) *(.bss.*) *(.sbss) *(.sbss.*) *(COMMON) }
    _stack_top = 0x84000000;

    /DISCARD/ : {
        *(.eh_frame*)
        *(.comment*)
        *(.note*)
    }
}
