/* EEMBC CoreMark v1.02 platform port header for Ingrid SoC (RV64IMAC + Zbb).
 *
 * Official CoreMark core files (`core_main.c`, `core_list_join.c`,
 * `core_matrix.c`, `core_state.c`, `core_util.c`, `coremark.h`) are compiled
 * unmodified against this port header.
 */
#ifndef CORE_PORTME_H
#define CORE_PORTME_H

#include <stddef.h>
#include <stdint.h>
#include "ingrid_platform.h"

/* Freestanding integer-only RV64IMAC core (no F/D extensions, no libc). */
#ifndef HAS_FLOAT
#define HAS_FLOAT 0
#endif
#ifndef HAS_TIME_H
#define HAS_TIME_H 0
#endif
#ifndef USE_CLOCK
#define USE_CLOCK 0
#endif
#ifndef HAS_STDIO
#define HAS_STDIO 0
#endif
#ifndef HAS_PRINTF
#define HAS_PRINTF 0
#endif
#ifndef HAS_C99
#define HAS_C99 0
#endif

#ifndef COMPILER_VERSION
#define COMPILER_VERSION "zig-cc-unknown"
#endif
#ifndef COMPILER_FLAGS
#define COMPILER_FLAGS "-O3"
#endif
#ifndef MEM_LOCATION
#define MEM_LOCATION "STATIC (DDR3)"
#endif

/* Standard EEMBC CoreMark 2K performance run settings. */
#ifndef TOTAL_DATA_SIZE
#define TOTAL_DATA_SIZE 2000
#endif
#ifndef SEED_METHOD
#define SEED_METHOD SEED_VOLATILE
#endif
#ifndef MEM_METHOD
#define MEM_METHOD MEM_STATIC
#endif
#ifndef MULTITHREAD
#define MULTITHREAD 1
#endif
#ifndef MAIN_HAS_NOARGC
#define MAIN_HAS_NOARGC 1
#endif
#ifndef MAIN_HAS_NORETURN
#define MAIN_HAS_NORETURN 0
#endif
#ifndef ITERATIONS
#define ITERATIONS 0
#endif
#ifndef INGRID_PRIVILEGE_SMODE
#define INGRID_PRIVILEGE_SMODE 1
#endif

/* RV64 LP64 exact data types (64-bit pointers!). */
typedef int16_t   ee_s16;
typedef uint16_t  ee_u16;
typedef int32_t   ee_s32;
typedef uint32_t  ee_u32;
typedef uint8_t   ee_u8;
typedef uintptr_t ee_ptr_int;
typedef size_t    ee_size_t;

#ifndef NULL
#define NULL ((void *)0)
#endif

/* 64-bit safe 4-byte alignment macro used by core_matrix.c. */
#define align_mem(x) ((void *)(4 + (((ee_ptr_int)(x) - 1) & ~((ee_ptr_int)3))))

/* 64-bit hardware `cycle` counter ticks (never wraps in 50 MHz runs). */
#define CORETIMETYPE uint64_t
typedef uint64_t CORE_TICKS;

/* Configured core clock frequency from generated platform map (50 MHz). */
#define EE_TICKS_PER_SEC INGRID_CORE_CLOCK_HZ

extern ee_u32 default_num_contexts;

typedef struct CORE_PORTABLE_S {
    ee_u8 portable_id;
} core_portable;

void portable_init(core_portable *p, int *argc, char *argv[]);
void portable_fini(core_portable *p);

#if !defined(PROFILE_RUN) && !defined(PERFORMANCE_RUN) && !defined(VALIDATION_RUN)
#if (TOTAL_DATA_SIZE == 1200)
#define PROFILE_RUN 1
#elif (TOTAL_DATA_SIZE == 2000)
#define PERFORMANCE_RUN 1
#else
#define VALIDATION_RUN 1
#endif
#endif

int ee_printf(const char *fmt, ...);

#endif /* CORE_PORTME_H */
