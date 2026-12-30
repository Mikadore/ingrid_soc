/* EEMBC CoreMark v1.02 platform port implementation for Ingrid SoC.
 *
 * - Captures `cycle`, `instret`, and `time` CSRs via 4-byte aligned reads
 *   immediately before and after the timed CoreMark `iterate()` workload.
 * - Keeps all text formatting (`ee_printf`) strictly outside the timed
 *   interval in a dedicated safe DDR3 log buffer (`0x8010_0100..0x8010_FFFF`).
 * - Publishes a binary telemetry header (`INGCMRK1`) at `0x8010_0000`,
 *   verifies stack guard, handoff/m2s integrity, and `cache_ctrl` cleanliness,
 *   writes BRAM `RESULT` (`INGRIDOK`), and notifies HPS via SBI (S-mode) or
 *   direct mailbox write (M-mode).
 */
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>

#include "coremark.h"
#include "core_portme.h"

/* CoreMark seed globals (volatile so compiler cannot fold benchmark away). */
#if VALIDATION_RUN
volatile ee_s32 seed1_volatile = 0x3415;
volatile ee_s32 seed2_volatile = 0x3415;
volatile ee_s32 seed3_volatile = 0x66;
#endif
#if PERFORMANCE_RUN
volatile ee_s32 seed1_volatile = 0x0;
volatile ee_s32 seed2_volatile = 0x0;
volatile ee_s32 seed3_volatile = 0x66;
#endif
#if PROFILE_RUN
volatile ee_s32 seed1_volatile = 0x8;
volatile ee_s32 seed2_volatile = 0x8;
volatile ee_s32 seed3_volatile = 0x8;
#endif
volatile ee_s32 seed4_volatile = ITERATIONS;
volatile ee_s32 seed5_volatile = 0;

ee_u32 default_num_contexts = 1;

/* Safe DDR3 telemetry & log window [0x8010_0000, 0x8011_0000). */
#define CM_TELEMETRY_BASE     0x80100000ULL
#define CM_LOG_BASE           0x80100100ULL
#define CM_LOG_CAPACITY       61440U
#define CM_TELEMETRY_MAGIC    0x314B524D43474E49ULL /* "INGCMRK1" LE */
#define CM_FAIL_MAGIC         0x4C49414652474E49ULL /* "INGRFAIL" LE */
#define CM_STACK_CANARY       0x5A5AA5A55A5AA5A5ULL

#define CM_FLAG_HANDOFF_OK    (1ULL << 0)
#define CM_FLAG_STACK_OK      (1ULL << 1)
#define CM_FLAG_M2S_OK        (1ULL << 2)
#define CM_FLAG_CACHE_CLEAN   (1ULL << 3)
#define CM_FLAG_LOG_OK        (1ULL << 4)
#define CM_FLAGS_ALL_OK       (CM_FLAG_HANDOFF_OK | CM_FLAG_STACK_OK | CM_FLAG_M2S_OK | CM_FLAG_CACHE_CLEAN | CM_FLAG_LOG_OK)

typedef struct {
    uint64_t magic;
    uint64_t version;
    uint64_t mode; /* 1 = S-mode, 3 = M-mode */
    uint64_t integrity_flags;
    uint64_t ticks_per_sec_cfg;
    uint64_t start_cycle;
    uint64_t stop_cycle;
    uint64_t start_instret;
    uint64_t stop_instret;
    uint64_t start_time;
    uint64_t stop_time;
    uint64_t log_len;
    uint64_t log_fnv1a;
    uint64_t start_stop_calls;
    uint64_t reserved0;
    uint64_t reserved1;
} CoreMarkTelemetry;

extern uint64_t _stack_guard_bottom[];
extern uint64_t _stack_guard_top[];

static uint64_t g_start_cycle = 0;
static uint64_t g_stop_cycle = 0;
static uint64_t g_start_instret = 0;
static uint64_t g_stop_instret = 0;
static uint64_t g_start_time = 0;
static uint64_t g_stop_time = 0;
static uint64_t g_start_stop_calls = 0;

static uint64_t g_handoff_before = 0;
static uint64_t g_m2s_before = 0;

static uint32_t g_log_len = 0;
static int g_log_overflow = 0;

static inline void
full_fence(void)
{
    __asm__ volatile("fence rw, rw" ::: "memory");
}

static inline void
read_counters(uint64_t *cyc, uint64_t *ins, uint64_t *tim)
{
    uint64_t c, i, t;
    __asm__ volatile(
        ".balign 4\n"
        "rdcycle %0\n"
        "rdinstret %1\n"
        "rdtime %2\n"
        : "=r"(c), "=r"(i), "=r"(t)
        :
        : "memory");
    *cyc = c;
    *ins = i;
    *tim = t;
}

static inline uint64_t
mmio_read64(uintptr_t addr)
{
    return *(const volatile uint64_t *)addr;
}

static inline void
mmio_write64(uintptr_t addr, uint64_t val)
{
    *(volatile uint64_t *)addr = val;
}

void
start_time(void)
{
    full_fence();
    read_counters(&g_start_cycle, &g_start_instret, &g_start_time);
}

void
stop_time(void)
{
    read_counters(&g_stop_cycle, &g_stop_instret, &g_stop_time);
    g_start_stop_calls += 1;
}

CORE_TICKS
get_time(void)
{
    return (CORE_TICKS)(g_stop_cycle - g_start_cycle);
}

secs_ret
time_in_secs(CORE_TICKS ticks)
{
    return (secs_ret)(ticks / (CORE_TICKS)EE_TICKS_PER_SEC);
}

/* Minimal freestanding memory helpers in case the optimizer emits libcalls. */
void *
memcpy(void *dst, const void *src, size_t n)
{
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    while (n--) {
        *d++ = *s++;
    }
    return dst;
}

void *
memset(void *dst, int c, size_t n)
{
    uint8_t *d = (uint8_t *)dst;
    while (n--) {
        *d++ = (uint8_t)c;
    }
    return dst;
}

void *
memmove(void *dst, const void *src, size_t n)
{
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (d < s) {
        while (n--) {
            *d++ = *s++;
        }
    } else if (d > s) {
        d += n;
        s += n;
        while (n--) {
            *--d = *--s;
        }
    }
    return dst;
}

/* DDR3 text log writer for CoreMark's post-run ee_printf output. */
static void
log_putc(char ch)
{
    if (g_log_len < CM_LOG_CAPACITY - 1) {
        volatile char *buf = (volatile char *)(uintptr_t)CM_LOG_BASE;
        buf[g_log_len++] = ch;
    } else {
        g_log_overflow = 1;
    }
}

static void
log_puts(const char *s)
{
    if (!s) {
        s = "(null)";
    }
    while (*s) {
        log_putc(*s++);
    }
}

static void
log_uint(uint64_t val, unsigned base, int width, char pad, int upper)
{
    char tmp[32];
    const char *digits = upper ? "0123456789ABCDEF" : "0123456789abcdef";
    int n = 0;
    if (val == 0) {
        tmp[n++] = '0';
    } else {
        while (val != 0 && n < 31) {
            tmp[n++] = digits[val % base];
            val /= base;
        }
    }
    while (n < width) {
        log_putc(pad);
        width--;
    }
    while (n > 0) {
        log_putc(tmp[--n]);
    }
}

int
ee_printf(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    uint32_t start_len = g_log_len;

    while (*fmt) {
        if (*fmt != '%') {
            log_putc(*fmt++);
            continue;
        }
        fmt++;
        char pad = ' ';
        int width = 0;
        int is_long = 0;

        if (*fmt == '0') {
            pad = '0';
            fmt++;
        }
        while (*fmt >= '0' && *fmt <= '9') {
            width = width * 10 + (*fmt - '0');
            fmt++;
        }
        while (*fmt == 'l') {
            is_long = 1;
            fmt++;
        }

        switch (*fmt) {
            case '\0':
                break;
            case '%':
                log_putc('%');
                break;
            case 'c':
                log_putc((char)va_arg(ap, int));
                break;
            case 's':
                log_puts(va_arg(ap, const char *));
                break;
            case 'd':
            case 'i': {
                int64_t sv = is_long ? (int64_t)va_arg(ap, long) : (int64_t)va_arg(ap, int);
                if (sv < 0) {
                    log_putc('-');
                    log_uint((uint64_t)(-(sv + 1)) + 1ULL, 10, width > 0 ? width - 1 : 0, pad, 0);
                } else {
                    log_uint((uint64_t)sv, 10, width, pad, 0);
                }
                break;
            }
            case 'u': {
                uint64_t uv = is_long ? (uint64_t)va_arg(ap, unsigned long) : (uint64_t)va_arg(ap, unsigned int);
                log_uint(uv, 10, width, pad, 0);
                break;
            }
            case 'x': {
                uint64_t uv = is_long ? (uint64_t)va_arg(ap, unsigned long) : (uint64_t)va_arg(ap, unsigned int);
                log_uint(uv, 16, width, pad, 0);
                break;
            }
            case 'X': {
                uint64_t uv = is_long ? (uint64_t)va_arg(ap, unsigned long) : (uint64_t)va_arg(ap, unsigned int);
                log_uint(uv, 16, width, pad, 1);
                break;
            }
            default:
                log_putc('%');
                log_putc(*fmt);
                break;
        }
        if (*fmt) {
            fmt++;
        }
    }

    va_end(ap);
    return (int)(g_log_len - start_len);
}

static uint64_t
fnv1a64(const uint8_t *data, size_t len)
{
    uint64_t h = 0xCBF29CE484222325ULL;
    for (size_t i = 0; i < len; i++) {
        h ^= (uint64_t)data[i];
        h *= 0x00000100000001B3ULL;
    }
    return h;
}

static int
check_stack_guard(void)
{
    const volatile uint64_t *p = _stack_guard_bottom;
    const volatile uint64_t *end = _stack_guard_top;
    while (p < end) {
        if (*p != CM_STACK_CANARY) {
            return 0;
        }
        p++;
    }
    return 1;
}

static int
cache_ctrl_clean(void)
{
    uint64_t st = mmio_read64((uintptr_t)(INGRID_CACHE_CTRL_BASE + INGRID_CACHE_CTRL_STATUS));
    uint64_t err_mask = INGRID_CACHE_CTRL_STATUS_ERR_OVERLAP_MASK |
                        INGRID_CACHE_CTRL_STATUS_ERR_TIMEOUT_MASK |
                        INGRID_CACHE_CTRL_STATUS_ERR_PROTOCOL_MASK |
                        INGRID_CACHE_CTRL_STATUS_ERR_UNMAPPED_MASK;
    return (st & err_mask) == 0;
}

static void
notify_hps(void)
{
#if INGRID_PRIVILEGE_SMODE
    register uint64_t a7 __asm__("a7") = INGRID_SBI_FID_NOTIFY_HPS;
    register uint64_t a0 __asm__("a0") = 0;
    __asm__ volatile("ecall" : "+r"(a0) : "r"(a7) : "memory");
#else
    mmio_write64((uintptr_t)(INGRID_MAILBOX_BASE + INGRID_MBOX_HPS_NOTIFY), 1ULL);
#endif
}

void
portable_init(core_portable *p, int *argc, char *argv[])
{
    (void)argc;
    (void)argv;

    g_handoff_before = mmio_read64((uintptr_t)INGRID_HANDOFF_BASE);
    g_m2s_before = mmio_read64((uintptr_t)INGRID_M2S_EVENTS_BASE);
    g_log_len = 0;
    g_log_overflow = 0;
    g_start_stop_calls = 0;

    if (sizeof(ee_ptr_int) < sizeof(ee_u8 *)) {
        ee_printf("ERROR! Please define ee_ptr_int to a type that holds a pointer!\n");
    }
    if (sizeof(ee_u32) != 4) {
        ee_printf("ERROR! Please define ee_u32 to a 32b unsigned type!\n");
    }
    p->portable_id = 1;
}

void
portable_fini(core_portable *p)
{
    p->portable_id = 0;

    /* NUL-terminate log text cleanly. */
    volatile char *log_buf = (volatile char *)(uintptr_t)CM_LOG_BASE;
    log_buf[g_log_len] = '\0';

    uint64_t flags = 0;
    uint64_t handoff_after = mmio_read64((uintptr_t)INGRID_HANDOFF_BASE);
    uint64_t m2s_after = mmio_read64((uintptr_t)INGRID_M2S_EVENTS_BASE);
    if (g_handoff_before == INGRID_HANDOFF_MAGIC && handoff_after == INGRID_HANDOFF_MAGIC) {
        flags |= CM_FLAG_HANDOFF_OK;
    }
    if (check_stack_guard()) {
        flags |= CM_FLAG_STACK_OK;
    }
    if (m2s_after == g_m2s_before) {
        flags |= CM_FLAG_M2S_OK;
    }
    if (cache_ctrl_clean()) {
        flags |= CM_FLAG_CACHE_CLEAN;
    }
    if (!g_log_overflow) {
        flags |= CM_FLAG_LOG_OK;
    }

    uint64_t digest = fnv1a64((const uint8_t *)(uintptr_t)CM_LOG_BASE, (size_t)g_log_len);
    int ok = (flags == CM_FLAGS_ALL_OK);

    volatile CoreMarkTelemetry *tel = (volatile CoreMarkTelemetry *)(uintptr_t)CM_TELEMETRY_BASE;
    tel->version = 1;
    tel->mode = INGRID_PRIVILEGE_SMODE ? 1ULL : 3ULL;
    tel->integrity_flags = flags;
    tel->ticks_per_sec_cfg = EE_TICKS_PER_SEC;
    tel->start_cycle = g_start_cycle;
    tel->stop_cycle = g_stop_cycle;
    tel->start_instret = g_start_instret;
    tel->stop_instret = g_stop_instret;
    tel->start_time = g_start_time;
    tel->stop_time = g_stop_time;
    tel->log_len = (uint64_t)g_log_len;
    tel->log_fnv1a = digest;
    tel->start_stop_calls = g_start_stop_calls;
    tel->reserved0 = 0;
    tel->reserved1 = 0;
    full_fence();
    tel->magic = ok ? CM_TELEMETRY_MAGIC : CM_FAIL_MAGIC;
    full_fence();

    /* Publish BRAM RESULT words (triggers DDR dirty-bank drain before BRAM write). */
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + 0x10), tel->mode);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + 0x18), flags);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + 0x20), digest);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + 0x28), g_stop_cycle - g_start_cycle);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + 0x30), g_stop_instret - g_start_instret);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + 0x38), CM_TELEMETRY_BASE);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + INGRID_RESULT_COUNTER_OFFSET), (uint64_t)g_log_len);
    mmio_write64((uintptr_t)(INGRID_RESULT_BASE + INGRID_RESULT_MAGIC_OFFSET),
                 ok ? INGRID_RESULT_MAGIC : CM_FAIL_MAGIC);

    notify_hps();
}
