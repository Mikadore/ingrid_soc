# platform/Makefile -- headless Platform Designer generation entry points.

ifeq ($(QUARTUS_ROOTDIR),)
QUARTUS_ROOTDIR := $(realpath ../toolchain/quartus/quartus)
endif
QSYS := $(QUARTUS_ROOTDIR)/sopc_builder/bin/qsys-script
QGEN := $(QUARTUS_ROOTDIR)/sopc_builder/bin/qsys-generate

.PHONY: generate clean check

check:
	@test -x "$(QSYS)" || { \
		echo "ERROR: qsys-script not found under QUARTUS_ROOTDIR"; \
		echo "Set QUARTUS_ROOTDIR or install per docs/03-manual-actions.md"; exit 1; }

generate: check
	$(QSYS) --script=hps_minimal.tcl --qsys-dir=build
	$(QGEN) build/hps_minimal --synthesis=verilog
	@echo "Generated Platform Designer output in platform/build/"

clean:
	rm -rf build
