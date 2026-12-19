# quartus/Makefile -- headless Quartus build entry points.
#
# Requires QUARTUS_ROOTDIR to point at the Quartus install
# (e.g. /var/data/ingrid-tools/quartus-lite-25.1/quartus).
# Targets are deliberately script-driven: no GUI needed.

ifeq ($(QUARTUS_ROOTDIR),)
QUARTUS_ROOTDIR := $(realpath ../toolchain/quartus/quartus)
endif
QSH    := $(QUARTUS_ROOTDIR)/bin/quartus_sh
CPF    := $(QUARTUS_ROOTDIR)/bin/quartus_cpf
PROJ   := build/ingrid_smoke
DEVICE := 5CSEBA6U23I7

.PHONY: bitstream generate project clean check

check:
	@test -n "$(QUARTUS_ROOTDIR)" && test -x "$(QSH)" || { \
		echo "ERROR: Quartus not found."; \
		echo "Set QUARTUS_ROOTDIR or install per docs/03-manual-actions.md"; exit 1; }

# create .qpf/.qsf then run the full compile (syn/fit/asm/sta), headless
bitstream: check
	$(QSH) -t scripts/create_project.tcl -device $(DEVICE)
	$(QSH) --flow compile build/ingrid_smoke
	@ls -la build/output_files/ingrid_smoke.sof
	@$(MAKE) --no-print-directory rbf

# SOF -> RBF for HPS FPGA-manager runtime loading
# (quartus_cpf 25.1 uses the plain two-argument convert syntax)
rbf: check
	$(CPF) -c build/output_files/ingrid_smoke.sof build/ingrid_smoke.rbf
	@ls -la build/ingrid_smoke.rbf

clean:
	rm -rf build
