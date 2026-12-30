/* EEMBC CoreMark v1.02 linker script for Ingrid SoC (S-mode and M-mode).
 *
 * Places the freestanding CoreMark image strictly inside the first 1 MiB of
 * the 64 MiB DDR3 payload window [0x8000_0000, 0x8010_0000):
 *   0x8000_0000 .. 0x800F_FFFF (1 MiB)  : CoreMark code + rodata + data + bss (incl. static_memblk[2000])
 *   0x8010_0000 .. 0x8010_FFFF (64 KiB) : Binary telemetry header (INGCMRK1) + ee_printf text log
 *   0x83FF_BFC0 .. 0x83FF_BFFF (64 B)   : Stack guard canary band
 *   0x83FF_C000 .. 0x83FF_FFFF (16 KiB) : CoreMark stack (_stack_top = 0x8400_0000)
 *
 * BRAM is never used as CoreMark data scratch; only read-only HANDOFF/m2s
 * checks and final BRAM RESULT publication touch BRAM.
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

_cm_stack_size = 16384;
_cm_stack_guard_size = 64;

SECTIONS
{
  _payload_base = INGRID_PAYLOAD_BASE;

  .text.entry INGRID_PAYLOAD_BASE :
  {
    KEEP(*(.text.entry))
  }
  .text : ALIGN(4)
  {
    *(.text)
    *(.text.*)
  } =0x01000100
  .rodata : ALIGN(8)
  {
    *(.rodata)
    *(.rodata.*)
    *(.srodata)
    *(.srodata.*)
  }
  .data : ALIGN(8)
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

  _cm_image_end = ALIGN(16);

  _cm_guard_bottom = INGRID_PAYLOAD_END - _cm_stack_size - _cm_stack_guard_size;
  .stack_guard _cm_guard_bottom (NOLOAD) : ALIGN(16)
  {
    _stack_guard_bottom = .;
    . += _cm_stack_guard_size;
    _stack_guard_top = .;
  }

  .stack _stack_guard_top (NOLOAD) : ALIGN(16)
  {
    _stack_bottom = .;
    . += _cm_stack_size;
    _stack_top = .;
  }

  _payload_end = _stack_top;

  ASSERT(_payload_base == INGRID_PAYLOAD_BASE,
         "CoreMark image must start at INGRID_PAYLOAD_BASE")
  ASSERT(_cm_image_end <= INGRID_PAYLOAD_BASE + 0x100000,
         "CoreMark image exceeds 1 MiB code/data window (would collide with telemetry at 0x80100000)")
  ASSERT((_stack_guard_bottom % 16) == 0 && (_stack_guard_top % 16) == 0,
         "stack guard must be 16-byte aligned")
  ASSERT(_stack_guard_top == _stack_bottom,
         "stack guard must immediately precede stack")
  ASSERT((_stack_bottom % 16) == 0 && (_stack_top % 16) == 0,
         "stack bounds must be 16-byte aligned")
  ASSERT(_stack_top == INGRID_PAYLOAD_END,
         "stack top must match INGRID_PAYLOAD_END")

  /DISCARD/ :
  {
    *(.eh_frame*)
    *(.comment*)
    *(.note*)
  }
}
