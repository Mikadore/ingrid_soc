/*
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Ingrid SoC Avalon-MM UART FDT serial driver ("ingrid,uart-v1").
 *
 * Core 64-bit byte-addressed register map (generated from build.py):
 *   +0x00 DATA        (RW: lane-0 byte TX write / RX pop read)
 *   +0x08 STATUS      (RO: bit 0 = RX_READY, bit 1 = TX_SPACE, bit 2 = TX_IDLE)
 *   +0x10 IRQ_ENABLE  (RW: bit 0 = RX_READY, bit 1 = RX_OVERRUN, bit 2 = FRAME_ERROR)
 *   +0x18 IRQ_PENDING (RO)
 *   +0x20 IRQ_CLEAR   (W1C: bits 1..2 sticky errors)
 */

#include <sbi/riscv_io.h>
#include <sbi/sbi_bitops.h>
#include <sbi/sbi_console.h>
#include <sbi/sbi_error.h>
#include <sbi_utils/fdt/fdt_helper.h>
#include <sbi_utils/serial/fdt_serial.h>

#define INGRID_UART_DATA		0x00
#define INGRID_UART_STATUS		0x08
#define INGRID_UART_IRQ_ENABLE		0x10
#define INGRID_UART_IRQ_CLEAR		0x20

#define INGRID_UART_STATUS_RX_READY	BIT(0)
#define INGRID_UART_STATUS_TX_SPACE	BIT(1)
#define INGRID_UART_STICKY_ERR_MASK	(BIT(1) | BIT(2))

static volatile char *ingrid_uart_base;

static void ingrid_uart_putc(char ch)
{
	if (!ingrid_uart_base)
		return;

	while ((readq(ingrid_uart_base + INGRID_UART_STATUS) &
		INGRID_UART_STATUS_TX_SPACE) == 0)
		;

	writeb((u8)ch, ingrid_uart_base + INGRID_UART_DATA);
}

static int ingrid_uart_getc(void)
{
	if (!ingrid_uart_base)
		return -1;

	if ((readq(ingrid_uart_base + INGRID_UART_STATUS) &
	     INGRID_UART_STATUS_RX_READY) == 0)
		return -1;

	return (int)(readq(ingrid_uart_base + INGRID_UART_DATA) & 0xffUL);
}

static struct sbi_console_device ingrid_uart_console = {
	.name = "ingrid_uart",
	.console_putc = ingrid_uart_putc,
	.console_getc = ingrid_uart_getc,
};

static int fdt_serial_ingrid_init(const void *fdt, int nodeoff,
				  const struct fdt_match *match)
{
	uint64_t reg_addr, reg_size;
	int rc;

	if (nodeoff < 0 || !fdt)
		return SBI_ENODEV;

	rc = fdt_get_node_addr_size(fdt, nodeoff, 0, &reg_addr, &reg_size);
	if (rc < 0 || !reg_addr || !reg_size)
		return SBI_ENODEV;

	ingrid_uart_base = (volatile char *)(unsigned long)reg_addr;

	/* Start in polled mode and clear sticky error latches before banner output. */
	writeq(0ULL, ingrid_uart_base + INGRID_UART_IRQ_ENABLE);
	writeq(INGRID_UART_STICKY_ERR_MASK,
	       ingrid_uart_base + INGRID_UART_IRQ_CLEAR);

	sbi_console_set_device(&ingrid_uart_console);
	return 0;
}

static const struct fdt_match serial_ingrid_match[] = {
	{ .compatible = "ingrid,uart-v1" },
	{ },
};

const struct fdt_driver fdt_serial_ingrid = {
	.match_table = serial_ingrid_match,
	.init = fdt_serial_ingrid_init,
};
