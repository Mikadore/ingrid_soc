/*
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Ingrid SoC System Reset (SRST) FDT driver ("ingrid,mailbox-v1").
 *
 * On shutdown / cold reboot / warm reboot:
 *   1. Writes status magic ("INGRIDSD" for shutdown, "INGRIDRS" for reboot)
 *      and ((u64)reason << 32) | type to the shared-BRAM RESULT area
 *      (shared_bram_base + 0x40 = 0x4040).
 *   2. Pulses ingrid_mailbox.HPS_NOTIFY (+0x58, bit 0) so the HPS observes
 *      the reset/shutdown request via IRQ or polling.
 *   3. Masks machine interrupts and parks in WFI.
 */

#include <libfdt.h>
#include <sbi/riscv_asm.h>
#include <sbi/riscv_barrier.h>
#include <sbi/riscv_encoding.h>
#include <sbi/riscv_io.h>
#include <sbi/sbi_ecall_interface.h>
#include <sbi/sbi_error.h>
#include <sbi/sbi_system.h>
#include <sbi_utils/fdt/fdt_helper.h>
#include <sbi_utils/reset/fdt_reset.h>

#define INGRID_MBOX_HPS_NOTIFY		0x58
#define INGRID_MBOX_HPS_NOTIFY_BIT	(1ULL << 0)

#define INGRID_RESULT_OFFSET		0x40
#define INGRID_RESULT_MAGIC_OFFSET	0x00
#define INGRID_RESULT_STATUS_OFFSET	0x08

#define INGRID_MAGIC_SHUTDOWN		0x494E475249445344ULL /* "INGRIDSD" */
#define INGRID_MAGIC_RESET		0x494E475249445253ULL /* "INGRIDRS" */

static volatile char *ingrid_mbox_base;
static volatile char *ingrid_result_base;

static int ingrid_system_reset_check(u32 type, u32 reason)
{
	switch (type) {
	case SBI_SRST_RESET_TYPE_SHUTDOWN:
	case SBI_SRST_RESET_TYPE_COLD_REBOOT:
	case SBI_SRST_RESET_TYPE_WARM_REBOOT:
		return 1;
	default:
		return 0;
	}
}

static void ingrid_system_reset(u32 type, u32 reason)
{
	u64 magic = (type == SBI_SRST_RESET_TYPE_SHUTDOWN)
			? INGRID_MAGIC_SHUTDOWN
			: INGRID_MAGIC_RESET;
	u64 payload = ((u64)reason << 32) | (u64)type;

	if (ingrid_result_base) {
		/* Publish payload/status before magic (publish-last convention). */
		writeq(payload,
		       ingrid_result_base + INGRID_RESULT_STATUS_OFFSET);
		wmb();
		writeq(magic, ingrid_result_base + INGRID_RESULT_MAGIC_OFFSET);
	}

	mb();

	if (ingrid_mbox_base)
		writeq(INGRID_MBOX_HPS_NOTIFY_BIT,
		       ingrid_mbox_base + INGRID_MBOX_HPS_NOTIFY);

	csr_write(CSR_MIE, 0);
	while (1)
		wfi();
}

static struct sbi_system_reset_device ingrid_reset = {
	.name = "ingrid_srst",
	.system_reset_check = ingrid_system_reset_check,
	.system_reset = ingrid_system_reset,
};

static int fdt_reset_ingrid_init(const void *fdt, int nodeoff,
				 const struct fdt_match *match)
{
	uint64_t mbox_addr = 0, bram_addr = 0;
	int rc, bram_off;

	if (nodeoff < 0 || !fdt)
		return SBI_ENODEV;

	rc = fdt_get_node_addr_size(fdt, nodeoff, 0, &mbox_addr, NULL);
	if (rc < 0 || !mbox_addr)
		return SBI_ENODEV;

	ingrid_mbox_base = (volatile char *)(unsigned long)mbox_addr;

	bram_off = fdt_node_offset_by_compatible(fdt, -1,
						 "ingrid,shared-bram-v1");
	if (bram_off >= 0 &&
	    fdt_get_node_addr_size(fdt, bram_off, 0, &bram_addr, NULL) == 0 &&
	    bram_addr) {
		ingrid_result_base =
			(volatile char *)(unsigned long)(bram_addr +
							 INGRID_RESULT_OFFSET);
	}

	sbi_system_reset_add_device(&ingrid_reset);
	return 0;
}

static const struct fdt_match reset_ingrid_match[] = {
	{ .compatible = "ingrid,mailbox-v1" },
	{ },
};

const struct fdt_driver fdt_reset_ingrid = {
	.match_table = reset_ingrid_match,
	.init = fdt_reset_ingrid_init,
};
