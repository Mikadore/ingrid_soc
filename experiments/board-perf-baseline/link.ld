/* Benchmark suite linker script (shared by S-mode and M-mode payloads).
 *
 * Links strictly into the first 1 MiB of the 64 MiB DDR3 payload region
 * [INGRID_PAYLOAD_BASE, INGRID_PAYLOAD_BASE + 0x10_0000) = [0x8000_0000, 0x8010_0000),
 * leaving explicitly partitioned, non-overlapping DDR regions for:
 *   0x8010_0000 .. 0x801F_FFFF (1 MiB)  : Structured telemetry header + per-run records
 *   0x8020_0000 .. 0x803F_FFFF (2 MiB)  : DDR benchmark buffer A (4 KiB-aligned, 8 banks)
 *   0x8040_0000 .. 0x805F_FFFF (2 MiB)  : DDR benchmark buffer B (4 KiB-aligned, 8 banks)
 *   0x8060_0000 .. 0x8060_FFFF (64 KiB) : DDR single-hart atomic scratch region
 *   0x8070_0000 .. 0x807F_FFFF (1 MiB)  : Representative end-to-end pipeline scratch
 *   0x83FF_DFC0 .. 0x83FF_DFFF (64 B)   : Stack guard canary band
 *   0x83FF_E000 .. 0x83FF_FFFF (8 KiB)  : Benchmark stack (_stack_top = 0x8400_0000)
 *
 * Safe BRAM scratch [0x4100, 0x4700) lies strictly inside the unallocated gap
 * between RESULT [0x4040, 0x4080) and m2s_events [0x4800, 0x5000).
 */
ENTRY(_start)
INCLUDE build/generated/ingrid_platform.ld

_bench_stack_size = 8192;
_bench_stack_guard_size = 64;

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

  _bench_image_end = ALIGN(16);

  _bench_guard_bottom = INGRID_PAYLOAD_END - _bench_stack_size - _bench_stack_guard_size;
  .stack_guard _bench_guard_bottom (NOLOAD) : ALIGN(16)
  {
    _stack_guard_bottom = .;
    . += _bench_stack_guard_size;
    _stack_guard_top = .;
  }

  .stack _stack_guard_top (NOLOAD) : ALIGN(16)
  {
    _stack_bottom = .;
    . += _bench_stack_size;
    _stack_top = .;
  }

  _payload_end = _stack_top;

  ASSERT(_payload_base == INGRID_PAYLOAD_BASE,
         "benchmark image must start at INGRID_PAYLOAD_BASE")
  ASSERT(_bench_image_end <= INGRID_PAYLOAD_BASE + 0x100000,
         "benchmark image exceeds 1 MiB reserved code/data window (would collide with telemetry)")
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
