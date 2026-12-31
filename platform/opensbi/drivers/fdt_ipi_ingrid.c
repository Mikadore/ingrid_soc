/*
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Ingrid SoC Avalon-MM CLINT FDT IPI driver ("ingrid,clint-v1").
 *
 * Core 64-bit byte-addressed register map (generated from build.py):
 *   +0x00 MSIP (RW: bit 0 = PENDING for hart 0)
 *
 * Registers the same M-only CLINT memregion as fdt_timer_ingrid so OpenSBI
 * deduplicates both into a single 256-byte NAPOT PMP entry.
 */

#include <sbi/riscv_io.h>
#include <sbi/sbi_domain.h>
#include <sbi/sbi_error.h>
#include <sbi/sbi_ipi.h>
#include <sbi/sbi_scratch.h>
#include <sbi_utils/fdt/fdt_helper.h>
#include <sbi_utils/ipi/fdt_ipi.h>

#define INGRID_CLINT_MSIP		0x00

static volatile char *ingrid_clint_ipi_base;

static void ingrid_ipi_send(u32 hart_index)
{
	if (!ingrid_clint_ipi_base)
		return;

	if (sbi_hartindex_to_hartid(hart_index) != 0)
		return;

	writeq_relaxed(1ULL, ingrid_clint_ipi_base + INGRID_CLINT_MSIP);
}

static void ingrid_ipi_clear(void)
{
	if (!ingrid_clint_ipi_base)
		return;

	writeq_relaxed(0ULL, ingrid_clint_ipi_base + INGRID_CLINT_MSIP);
}

static struct sbi_ipi_device ingrid_ipi = {
	.name = "ingrid_clint_ipi",
	.ipi_send = ingrid_ipi_send,
	.ipi_clear = ingrid_ipi_clear,
};

static int fdt_ipi_ingrid_init(const void *fdt, int nodeoff,
			       const struct fdt_match *match)
{
	uint64_t reg_addr, reg_size;
	int rc;

	if (nodeoff < 0 || !fdt)
		return SBI_ENODEV;

	rc = fdt_get_node_addr_size(fdt, nodeoff, 0, &reg_addr, &reg_size);
	if (rc < 0 || !reg_addr || !reg_size)
		return SBI_ENODEV;

	ingrid_clint_ipi_base = (volatile char *)(unsigned long)reg_addr;

	/* Deduplicated with fdt_timer_ingrid into 1 PMP entry. */
	rc = sbi_domain_root_add_memrange(
		(unsigned long)reg_addr, (unsigned long)reg_size,
		(unsigned long)reg_size,
		SBI_DOMAIN_MEMREGION_MMIO |
		SBI_DOMAIN_MEMREGION_M_READABLE |
		SBI_DOMAIN_MEMREGION_M_WRITABLE);
	if (rc)
		return rc;

	sbi_ipi_set_device(&ingrid_ipi);
	return 0;
}

static const struct fdt_match ipi_ingrid_match[] = {
	{ .compatible = "ingrid,clint-v1" },
	{ },
};

const struct fdt_driver fdt_ipi_ingrid = {
	.match_table = ipi_ingrid_match,
	.init = fdt_ipi_ingrid_init,
};
