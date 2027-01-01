/*
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Ingrid SoC Avalon-MM UART + Shared-BRAM FDT serial driver ("ingrid,uart-v1").
 *
 * Core 64-bit byte-addressed UART register map (generated from build.py):
 *   +0x00 DATA        (RW: lane-0 byte TX write / RX pop read)
 *   +0x08 STATUS      (RO: bit 0 = RX_READY, bit 1 = TX_SPACE, bit 2 = TX_IDLE)
 *   +0x10 IRQ_ENABLE  (RW: bit 0 = RX_READY, bit 1 = RX_OVERRUN, bit 2 = FRAME_ERROR)
 *   +0x18 IRQ_PENDING (RO)
 *   +0x20 IRQ_CLEAR   (W1C: bits 1..2 sticky errors)
 *
 * Optional shared-BRAM console ring ("ingrid,shared-bram-v1" + 0x400 = 0x4400,
 * HPS ghrd-bram UIO offset 0x4400, 1 KiB window 0x4400..0x47FF):
 *   +0x00 MAGIC     (0x49434F4E "ICON")
 *   +0x04 VERSION   (1)
 *   +0x08 TX_HEAD   (u32, core-owned)
 *   +0x0C TX_TAIL   (u32, HPS-owned)
 *   +0x10 RX_HEAD   (u32, HPS-owned)
 *   +0x14 RX_TAIL   (u32, core-owned)
 *   +0x18 TX_SIZE   (512 bytes)
 *   +0x1C RX_SLOTS  (64 x u32 word slots, 1 byte per slot)
 *   +0x20 FLAGS      (bit 0 = HPS_ATTACHED, bit 1 = NO_UART_WAIT)
 *   +0x24 TX_DROPS   (u32, core-owned)
 *   +0x28 BOOT_EPOCH (u32, core-owned monotonic counter incremented on init)
 *   +0x40..+0x23F    TX byte ring (512 B)
 *   +0x240..+0x33F   RX u32 slot ring (64 x u32 = 256 B)
 */

#include <libfdt.h>
#include <sbi/riscv_barrier.h>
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

#define INGRID_BRAM_CON_OFFSET		0x400UL
#define INGRID_BRAM_CON_WINDOW_SIZE	0x400UL
#define INGRID_BRAM_CON_MAGIC		0x49434F4EU /* "ICON" */
#define INGRID_BRAM_CON_VERSION		1U
#define INGRID_BRAM_CON_TX_SIZE		512U
#define INGRID_BRAM_CON_TX_MASK		(INGRID_BRAM_CON_TX_SIZE - 1U)
#define INGRID_BRAM_CON_RX_SLOTS	64U
#define INGRID_BRAM_CON_RX_MASK		(INGRID_BRAM_CON_RX_SLOTS - 1U)

#define INGRID_BRAM_CON_HDR_MAGIC	0x00UL
#define INGRID_BRAM_CON_HDR_VERSION	0x04UL
#define INGRID_BRAM_CON_HDR_TX_HEAD	0x08UL
#define INGRID_BRAM_CON_HDR_TX_TAIL	0x0CUL
#define INGRID_BRAM_CON_HDR_RX_HEAD	0x10UL
#define INGRID_BRAM_CON_HDR_RX_TAIL	0x14UL
#define INGRID_BRAM_CON_HDR_TX_SIZE	0x18UL
#define INGRID_BRAM_CON_HDR_RX_SLOTS	0x1CUL
#define INGRID_BRAM_CON_HDR_FLAGS	0x20UL
#define INGRID_BRAM_CON_HDR_TX_DROPS	0x24UL
#define INGRID_BRAM_CON_HDR_BOOT_EPOCH	0x28UL

#define INGRID_BRAM_CON_TX_BUF_OFF	0x40UL
#define INGRID_BRAM_CON_RX_BUF_OFF	0x240UL

#define INGRID_BRAM_CON_FLAG_ATTACHED	BIT(0)
#define INGRID_BRAM_CON_FLAG_NO_UART_WAIT BIT(1)
#define INGRID_BRAM_CON_FLAGS_MASK	(INGRID_BRAM_CON_FLAG_ATTACHED | \
					 INGRID_BRAM_CON_FLAG_NO_UART_WAIT)
#define INGRID_BRAM_CON_TX_SPIN_LIMIT	200000U

static volatile char *ingrid_uart_base;
static volatile char *ingrid_bram_con_base;

static void ingrid_bram_con_putc(char ch, u32 flags)
{
	u32 head, tail, spins;

	if (!ingrid_bram_con_base)
		return;

	head = readl(ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_HEAD);
	tail = readl(ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_TAIL);

	if ((u32)(head - tail) >= INGRID_BRAM_CON_TX_SIZE) {
		if (flags & INGRID_BRAM_CON_FLAG_ATTACHED) {
			for (spins = 0; spins < INGRID_BRAM_CON_TX_SPIN_LIMIT;
			     spins++) {
				tail = readl(ingrid_bram_con_base +
					     INGRID_BRAM_CON_HDR_TX_TAIL);
				if ((u32)(head - tail) <
				    INGRID_BRAM_CON_TX_SIZE)
					break;
			}
		}
		if ((u32)(head - tail) >= INGRID_BRAM_CON_TX_SIZE) {
			u32 drops = readl(ingrid_bram_con_base +
					  INGRID_BRAM_CON_HDR_TX_DROPS);
			writel(drops + 1U, ingrid_bram_con_base +
					   INGRID_BRAM_CON_HDR_TX_DROPS);
			return;
		}
	}

	writeb((u8)ch, ingrid_bram_con_base + INGRID_BRAM_CON_TX_BUF_OFF +
		       (head & INGRID_BRAM_CON_TX_MASK));
	wmb();
	writel(head + 1U, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_HEAD);
}

static void ingrid_uart_putc(char ch)
{
	u32 flags = 0;

	if (ingrid_bram_con_base) {
		flags = readl(ingrid_bram_con_base +
			      INGRID_BRAM_CON_HDR_FLAGS);
		ingrid_bram_con_putc(ch, flags);
	}

	if (!ingrid_uart_base)
		return;

	if (flags & INGRID_BRAM_CON_FLAG_NO_UART_WAIT) {
		if (readq(ingrid_uart_base + INGRID_UART_STATUS) &
		    INGRID_UART_STATUS_TX_SPACE)
			writeb((u8)ch, ingrid_uart_base + INGRID_UART_DATA);
		return;
	}

	while ((readq(ingrid_uart_base + INGRID_UART_STATUS) &
		INGRID_UART_STATUS_TX_SPACE) == 0)
		;

	writeb((u8)ch, ingrid_uart_base + INGRID_UART_DATA);
}

static int ingrid_uart_getc(void)
{
	if (ingrid_bram_con_base) {
		u32 head = readl(ingrid_bram_con_base +
				 INGRID_BRAM_CON_HDR_RX_HEAD);
		u32 tail = readl(ingrid_bram_con_base +
				 INGRID_BRAM_CON_HDR_RX_TAIL);
		if (head != tail) {
			u32 word;
			rmb();
			word = readl(ingrid_bram_con_base +
				     INGRID_BRAM_CON_RX_BUF_OFF +
				     ((tail & INGRID_BRAM_CON_RX_MASK) * 4U));
			mb();
			writel(tail + 1U, ingrid_bram_con_base +
					  INGRID_BRAM_CON_HDR_RX_TAIL);
			return (int)(word & 0xffU);
		}
	}

	if (!ingrid_uart_base)
		return -1;

	if ((readq(ingrid_uart_base + INGRID_UART_STATUS) &
	     INGRID_UART_STATUS_RX_READY) == 0)
		return -1;

	return (int)(readq(ingrid_uart_base + INGRID_UART_DATA) & 0xffUL);
}

static void ingrid_bram_con_init(const void *fdt)
{
	uint64_t bram_addr = 0, bram_size = 0;
	int bram_off;
	u32 prev_flags = 0;
	u32 next_epoch = 1U;

	bram_off = fdt_node_offset_by_compatible(fdt, -1,
						 "ingrid,shared-bram-v1");
	if (bram_off < 0)
		return;
	if (fdt_get_node_addr_size(fdt, bram_off, 0,
				   &bram_addr, &bram_size) < 0)
		return;
	if (!bram_addr ||
	    bram_size < (INGRID_BRAM_CON_OFFSET + INGRID_BRAM_CON_WINDOW_SIZE))
		return;

	ingrid_bram_con_base =
		(volatile char *)(unsigned long)(bram_addr +
						 INGRID_BRAM_CON_OFFSET);

	if (readl(ingrid_bram_con_base + INGRID_BRAM_CON_HDR_MAGIC) ==
		    INGRID_BRAM_CON_MAGIC &&
	    readl(ingrid_bram_con_base + INGRID_BRAM_CON_HDR_VERSION) ==
		    INGRID_BRAM_CON_VERSION) {
		prev_flags = readl(ingrid_bram_con_base +
				   INGRID_BRAM_CON_HDR_FLAGS) &
			     INGRID_BRAM_CON_FLAGS_MASK;
		next_epoch = readl(ingrid_bram_con_base +
				   INGRID_BRAM_CON_HDR_BOOT_EPOCH) + 1U;
	}

	writel(0U, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_HEAD);
	writel(0U, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_TAIL);
	writel(0U, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_RX_HEAD);
	writel(0U, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_RX_TAIL);
	writel(INGRID_BRAM_CON_TX_SIZE,
	       ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_SIZE);
	writel(INGRID_BRAM_CON_RX_SLOTS,
	       ingrid_bram_con_base + INGRID_BRAM_CON_HDR_RX_SLOTS);
	writel(prev_flags, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_FLAGS);
	writel(0U, ingrid_bram_con_base + INGRID_BRAM_CON_HDR_TX_DROPS);
	wmb();
	writel(next_epoch,
	       ingrid_bram_con_base + INGRID_BRAM_CON_HDR_BOOT_EPOCH);
	writel(INGRID_BRAM_CON_VERSION,
	       ingrid_bram_con_base + INGRID_BRAM_CON_HDR_VERSION);
	writel(INGRID_BRAM_CON_MAGIC,
	       ingrid_bram_con_base + INGRID_BRAM_CON_HDR_MAGIC);
	mb();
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

	ingrid_bram_con_init(fdt);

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
