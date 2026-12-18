// sw/hello/main.c -- freestanding hello for RV32I.
//
// Targets the QEMU riscv32 "virt" board memory map so the ELF can be smoke-run
// under QEMU and later linked unchanged for FPGA BRAM (base address is a
// link-time choice, code contains no board-specific assumptions except the
// debug UART MMIO block).
#include <stdint.h>

// 16550-style UART on QEMU virt (0x1000_0000). On the DE10-Nano this block
// would live in FPGA BRAM MMIO space; keep the same register layout.
#define UART_BASE 0x10000000u
#define UART_THR  (*(volatile uint8_t *)(UART_BASE + 0x00))
#define UART_IER  (*(volatile uint8_t *)(UART_BASE + 0x01))
#define UART_FCR  (*(volatile uint8_t *)(UART_BASE + 0x02))
#define UART_LCR  (*(volatile uint8_t *)(UART_BASE + 0x03))
#define UART_LSR  (*(volatile uint8_t *)(UART_BASE + 0x05))
#define UART_DIVL (*(volatile uint8_t *)(UART_BASE + 0x00))
#define UART_DIVH (*(volatile uint8_t *)(UART_BASE + 0x01))

// sifive "test" device on QEMU virt: write 0x5555 to finish with code 0.
#define TEST_PASS (*(volatile uint32_t *)0x100000u)

static void uart_init(void)
{
    UART_IER = 0x00;
    UART_LCR = 0x03;       // 8N1, DLAB off (divisor not needed for QEMU/emu)
    UART_FCR = 0x07;       // enable + clear FIFOs
}

static void uart_putc(char c)
{
    while (!(UART_LSR & 0x20))
        ;
    UART_THR = (uint8_t)c;
}

static void uart_puts(const char *s)
{
    while (*s)
        uart_putc(*s++);
}

void main(void)
{
    uart_init();
    uart_puts("Hello from ingrid_soc_reborn RV32I bare metal!\n");
    uart_puts("compiled by riscv-none-elf-gcc, running on QEMU virt\n");
    TEST_PASS = 0x5555;
    for (;;)
        ;
}
