/* Ingrid Zig OpenSBI S-mode kernel link script (DDR3 @ 0x8020_0000).
 *
 * Linked for OpenSBI `fw_jump` handoff (`FW_JUMP_ADDR = 0x8020_0000`,
 * `FW_JUMP_FDT_ADDR = 0x801F_0000`, `FW_TEXT_START = 0x8000_0000`):
 *   0x8000_0000..0x801E_FFFF  OpenSBI fw_jump (reserved by OpenSBI PMP + FDT)
 *   0x801F_0000..0x801F_FFFF  Flattened Device Tree (ingrid.dtb, patched by OpenSBI)
 *   0x8020_0000               .text.entry / .text / .rodata / .data / .bss
 *                             __bss_end -> _kernel_heap_start (16-byte aligned)
 *                             [ explicit DDR kernel heap (~61.9 MiB) ]
 *                             _kernel_heap_end = _kernel_stack_guard_bottom (0x83FF_DFC0)
 *                             .stack_guard (64 B canary band)  [0x83FF_DFC0, 0x83FF_E000)
 *                             .stack       (8 KiB kernel stack)[0x83FF_E000, 0x8400_0000)
 *   0x8400_0000               _kernel_stack_top = _kernel_end = INGRID_PAYLOAD_END
 */
ENTRY(_start)
INCLUDE ../build/generated/ingrid_platform.ld

_kernel_opensbi_base = INGRID_PAYLOAD_BASE + 0x00200000;
_kernel_stack_size = 8192;
_kernel_stack_guard_size = 64;

SECTIONS
{
  _kernel_image_start = _kernel_opensbi_base;

  .text.entry _kernel_opensbi_base :
  {
    KEEP(*(.text.entry))
  }
  .text :
  {
    *(.text)
    *(.text.*)
  } =0x01000100
  .rodata :
  {
    *(.rodata)
    *(.rodata.*)
    *(.srodata)
    *(.srodata.*)
  }
  .data :
  {
    *(.data)
    *(.data.*)
    *(.sdata)
    *(.sdata.*)
  }
  .bss (NOLOAD) : ALIGN(8)
  {
    . = ALIGN(8);
    __bss_start = .;
    *(.bss)
    *(.bss.*)
    *(.sbss)
    *(.sbss.*)
    *(COMMON)
    . = ALIGN(8);
    __bss_end = .;
  }

  _kernel_image_end = __bss_end;
  _kernel_heap_start = ALIGN(16);
  _kernel_heap_end = INGRID_PAYLOAD_END - _kernel_stack_size - _kernel_stack_guard_size;

  .stack_guard _kernel_heap_end (NOLOAD) : ALIGN(16)
  {
    _kernel_stack_guard_bottom = .;
    . += _kernel_stack_guard_size;
    _kernel_stack_guard_top = .;
  }

  .stack _kernel_stack_guard_top (NOLOAD) : ALIGN(16)
  {
    _kernel_stack_bottom = .;
    . += _kernel_stack_size;
    _kernel_stack_top = .;
  }

  _kernel_end = _kernel_stack_top;

  ASSERT(_kernel_image_start == (INGRID_PAYLOAD_BASE + 0x00200000),
         "OpenSBI kernel image must start at 0x8020_0000")
  ASSERT((_kernel_heap_start % 16) == 0,
         "kernel heap start must be 16-byte aligned")
  ASSERT((_kernel_heap_end % 16) == 0,
         "kernel heap end must be 16-byte aligned")
  ASSERT(_kernel_heap_end > _kernel_heap_start,
         "kernel image overlaps stack guard")
  ASSERT((_kernel_heap_end - _kernel_heap_start) >= 4096,
         "kernel heap must have at least 4 KiB")
  ASSERT(_kernel_stack_guard_top == _kernel_stack_bottom,
         "stack guard must immediately precede kernel stack")
  ASSERT((_kernel_stack_bottom % 16) == 0 && (_kernel_stack_top % 16) == 0,
         "kernel stack bounds must be 16-byte aligned")
  ASSERT(_kernel_stack_top == INGRID_PAYLOAD_END,
         "kernel stack top must match INGRID_PAYLOAD_END")

  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
