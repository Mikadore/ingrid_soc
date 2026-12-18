# ingrid_soc_reborn -- top-level build entry points.
#
# Open-source flow works out of the box (verilator + cocotb + RISC-V gcc + qemu).
# Vendor flow requires Quartus (see docs/03-manual-actions.md) -- targets here
# fail with a clear message until it is installed.

ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PY   := uv run --project $(ROOT)/env
SIM  := $(PY) $(ROOT)/sim/run_tests.py

.PHONY: help setup test test-verilator test-sw test-questa version-info \
        bitstream generate-platform quartus-versions

help:
	@echo "Targets:"
	@echo "  setup              - install/refresh the python verification env (uv sync)"
	@echo "  test               - everything: verilator+cocotb smoke tests and RISC-V sw tests"
	@echo "  test-verilator     - cocotb smoke tests (blinky, AXI4-Lite, AXI4 memory)"
	@echo "  test-sw            - build sw/hello and run it in QEMU riscv32"
	@echo "  test-questa        - (blocked until Questa-Altera Starter install; see docs/03)"
	@echo "  version-info       - print installed tool versions"
	@echo "  bitstream          - headless Quartus compile (requires Quartus install)"
	@echo "  generate-platform  - headless Platform Designer HPS generation (requires Quartus)"

setup:
	uv sync --project $(ROOT)/env
	@$(MAKE) --no-print-directory version-info | sed 's/^/  /'

test: test-verilator test-sw
	@echo "ALL TESTS PASSED"

test-verilator:
	$(SIM)

test-sw:
	$(ROOT)/sw/hello/build.sh
	timeout 10 qemu-system-riscv32 -nographic -M virt -bios none \
		-kernel $(ROOT)/sw/hello/build/hello.elf

# Blocked until Quartus Lite 25.1std is installed (docs/03-manual-actions.md).
# Plan: cocotb_tools.runner with get_runner("questa") + Questa-Altera Starter
# (64-bit) + precompiled Cyclone V sim libs. The smoke RTL here is
# vendor-free, so the same testbenches should run unchanged under Questa.
#
# Licensing: Questa Starter requires the free node-locked FlexLM license
# (feature intelqsimstarter, currently valid until 2027-11-29). Deploy it with
# toolchain/setup-license.sh and ensure MGLS_LICENSE_FILE is exported.
test-questa:
	@if [ -z "$(QUARTUS_ROOTDIR)" ]; then \
		echo "BLOCKED: Questa-Altera Starter ships with Quartus Lite 25.1std."; \
		echo "See docs/03-manual-actions.md for the manual download step."; exit 1; fi
	@if [ -z "$$MGLS_LICENSE_FILE" ] && [ -z "$$LM_LICENSE_FILE" ]; then \
		echo "BLOCKED: no Questa license configured."; \
		echo "Run toolchain/setup-license.sh and export MGLS_LICENSE_FILE."; exit 1; fi
	@echo "TODO: implement Questa runner path in sim/run_tests.py after install"

version-info:
	@echo "== tool versions =="
	@verilator --version 2>/dev/null || echo "verilator: NOT FOUND"
	@uv run --project $(ROOT)/env python -c \
		"import cocotb, cocotbext.axi; print('cocotb', cocotb.__version__); print('cocotbext-axi', cocotbext.axi.__version__)"
	@$(ROOT)/toolchain/riscv-none-elf-gcc-15.2.0-1/bin/riscv-none-elf-gcc --version 2>/dev/null | head -1 \
		|| echo "riscv-none-elf-gcc: NOT FOUND (see docs/03-manual-actions.md)"
	@qemu-system-riscv32 --version 2>/dev/null | head -1 || echo "qemu: NOT FOUND"
	@if [ -n "$$QUARTUS_ROOTDIR" ]; then \
		"$$QUARTUS_ROOTDIR/quartus/bin/quartus_sh" --version; \
	else \
		echo "quartus: NOT FOUND (QUARTUS_ROOTDIR unset; see docs/03-manual-actions.md)"; \
	fi

bitstream:
	$(MAKE) -C quartus bitstream

generate-platform:
	$(MAKE) -C platform generate
