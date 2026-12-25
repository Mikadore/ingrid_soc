/* Example-payload link script: freestanding RV64 image in the payload region.
 *
 * INCLUDE pulls in the generated INGRID_* constants (build/generated/
 * ingrid_platform.ld, rendered from build.py by pybuild.mapgen).
 *
 * Layout: .text starts at INGRID_PAYLOAD_BASE with the entry (.text.entry)
 * first, so the raw objcopy binary starts with _start at offset 0; HPS
 * software stages this image only inside [INGRID_PAYLOAD_BASE,
 * INGRID_PAYLOAD_END). .rodata, .data and .bss stay inside the region; the
 * build enforces the 96 KiB limit with bin2hex.py --max-bytes 0x18000.
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

SECTIONS
{
  .text INGRID_PAYLOAD_BASE :
  {
    *(.text.entry)          /* entry first: byte 0 is _start */
    *(.text*)
    *(.rodata*)
  }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
  _payload_end = .;
}
