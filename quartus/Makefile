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
	$(QSH) -t scripts/create_project.tcl -project $(PROJ) -device $(DEVICE)
	$(QSH) --flow compile $(PROJ)
	@ls -la $(PROJ).sof
	@$(MAKE) --no-print-directory rbf

# SOF -> RBF for HPS FPGA-manager runtime loading
rbf: check
	$(CPF) -c --device $(DEVICE) --bitstream_compression off \
		-o $(PROJ).rbf $(PROJ).sof
	@ls -la $(PROJ).rbf

clean:
	rm -rf build
