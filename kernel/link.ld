/* Ingrid Zig kernel link script (DDR3 main memory: explicit heap, guard, stack).
 *
 * Linked into the 64 MiB DDR3 payload region
 * [INGRID_PAYLOAD_BASE, INGRID_PAYLOAD_END) = [0x8000_0000, 0x8400_0000)
 * staged by HPS and jumped to by the resident bootloader in BRAM [0x0000, 0x4000).
 *
 * Layout inside DDR [0x8000_0000, 0x8400_0000):
 *   0x8000_0000  .text.entry / .text / .rodata / .data / .bss
 *                __bss_end  -> _kernel_heap_start (16-byte aligned)
 *                [ explicit DDR kernel heap (~63.9 MiB) ]
 *                _kernel_heap_end = _kernel_stack_guard_bottom (0x83FF_DFC0)
 *                .stack_guard (64 B canary band)  [0x83FF_DFC0, 0x83FF_E000)
 *                .stack       (8 KiB kernel stack)[0x83FF_E000, 0x8400_0000)
 *   0x8400_0000  _kernel_stack_top = _kernel_end = INGRID_PAYLOAD_END
 */
ENTRY(_start)
INCLUDE ../build/generated/ingrid_platform.ld

_kernel_stack_size = 8192;
_kernel_stack_guard_size = 64;

SECTIONS
{
  _kernel_image_start = INGRID_PAYLOAD_BASE;

  .text.entry INGRID_PAYLOAD_BASE :
  {
    KEEP(*(.text.entry))
  }
  .text.smode_neg_test : ALIGN(4)
  {
    KEEP(*(.text.smode_neg_test))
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

  ASSERT(_kernel_image_start == INGRID_PAYLOAD_BASE,
         "kernel image must start at INGRID_PAYLOAD_BASE")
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
