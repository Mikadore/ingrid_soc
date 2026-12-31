/*
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Ingrid SoC Avalon-MM CLINT FDT timer driver ("ingrid,clint-v1").
 *
 * Core 64-bit byte-addressed register map (generated from build.py):
 *   +0x00 MSIP     (RW: bit 0 = PENDING)
 *   +0x08 MTIME    (RW: 64-bit free-running cycle counter)
 *   +0x10 MTIMECMP (RW: 64-bit compare register)
 *
 * Adds one naturally aligned M-only PMP region for the 256-byte CLINT window
 * (0x20200..0x202FF), leaving adjacent mailbox/UART/cache-ctrl S-mode accessible.
 */

#include <sbi/riscv_io.h>
#include <sbi/sbi_domain.h>
#include <sbi/sbi_error.h>
#include <sbi/sbi_timer.h>
#include <sbi_utils/fdt/fdt_helper.h>
#include <sbi_utils/timer/fdt_timer.h>

#define INGRID_CLINT_MTIME		0x08
#define INGRID_CLINT_MTIMECMP		0x10

static volatile char *ingrid_clint_timer_base;

static u64 ingrid_timer_value(void)
{
	return readq_relaxed(ingrid_clint_timer_base + INGRID_CLINT_MTIME);
}

static void ingrid_timer_event_stop(void)
{
	writeq_relaxed(-1ULL, ingrid_clint_timer_base + INGRID_CLINT_MTIMECMP);
}

static void ingrid_timer_event_start(u64 next_event)
{
	writeq_relaxed(next_event,
		       ingrid_clint_timer_base + INGRID_CLINT_MTIMECMP);
}

static int ingrid_timer_warm_init(void)
{
	if (!ingrid_clint_timer_base)
		return SBI_ENODEV;

	ingrid_timer_event_stop();
	return 0;
}

static struct sbi_timer_device ingrid_timer = {
	.name = "ingrid_clint_timer",
	.timer_freq = 50000000UL,
	.timer_value = ingrid_timer_value,
	.timer_event_start = ingrid_timer_event_start,
	.timer_event_stop = ingrid_timer_event_stop,
	.warm_init = ingrid_timer_warm_init,
};

static int fdt_timer_ingrid_init(const void *fdt, int nodeoff,
				 const struct fdt_match *match)
{
	uint64_t reg_addr, reg_size;
	unsigned long freq = 0;
	int rc;

	if (nodeoff < 0 || !fdt)
		return SBI_ENODEV;

	rc = fdt_get_node_addr_size(fdt, nodeoff, 0, &reg_addr, &reg_size);
	if (rc < 0 || !reg_addr || !reg_size)
		return SBI_ENODEV;

	rc = fdt_parse_timebase_frequency(fdt, &freq);
	if (rc)
		return rc;

	ingrid_clint_timer_base = (volatile char *)(unsigned long)reg_addr;
	ingrid_timer.timer_freq = freq;

	/* Protect CLINT window (256 B @ 0x20200) as M-mode only (1 PMP entry). */
	rc = sbi_domain_root_add_memrange(
		(unsigned long)reg_addr, (unsigned long)reg_size,
		(unsigned long)reg_size,
		SBI_DOMAIN_MEMREGION_MMIO |
		SBI_DOMAIN_MEMREGION_M_READABLE |
		SBI_DOMAIN_MEMREGION_M_WRITABLE);
	if (rc)
		return rc;

	sbi_timer_set_device(&ingrid_timer);
	return 0;
}

static const struct fdt_match timer_ingrid_match[] = {
	{ .compatible = "ingrid,clint-v1" },
	{ },
};

const struct fdt_driver fdt_timer_ingrid = {
	.match_table = timer_ingrid_match,
	.init = fdt_timer_ingrid_init,
};
