"""The ingrid SoC project description -- the authoritative build entry point.

This file plays the same role as a FuseSoC core file (or an EDAM-producing
script): it declares *what this project is made of*.  The reusable build
machinery lives in ``pybuild`` (the ``ingrid`` CLI, typed schema, tool
discovery, the generated-Ninja model/emitter, the cocotb runner); the
relationship is one-directional and explicit:

    build.py  --imports schema from-->  pybuild
    pybuild.config.project.load_project(root)  --executes-->  build.py

``load_project`` imports this file and calls ``project(root)``; every build
command, generated Ninja edge, and simulation consumes that single
instance.  Nothing in pybuild duplicates the values below, so this file is
the single source of truth for the project description:

- board facts, RTL filesets (Bender targets + ordered sources),
- the local register map (generated to SystemVerilog + C by ``pybuild.mapgen``),
- the cocotb DUT/test mapping (including the expected-failure boundary case),
- the root Swim/Spade project, Zig soft-core firmware, Rust HPS workspace,
- Quartus/Platform Designer flows, Linux/U-Boot pins, the SD-image layout,
- the pinned source checkouts (U-Boot, Linux) and open build decisions.

Everything declared here is backed by repository files or verified pins
(docs/01..12); unresolved items are explicit decisions in
``pybuild.config.decisions``, never invented defaults.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from pybuild.config.board import BoardConfig, HpsConfig
from pybuild.config.decisions import ALL_DECISIONS
from pybuild.config.filesets import FileSet
from pybuild.config.image import (
    BootConfig,
    DebianPin,
    ImageConfig,
    ImageLayout,
    PackageList,
    PartitionSpec,
)
from pybuild.config.image import PartitionType
from pybuild.config.maps import MapsConfig, MemoryRegionSpec, RegisterSpec
from pybuild.config.platform_map import (
    BringupBitfield,
    BringupEnum,
    BringupField,
    BringupRegister,
    CacheCtrlBitfield,
    CacheCtrlField,
    CacheCtrlRegister,
    ClintBitfield,
    ClintRegister,
    MboxRegister,
    PlatformMapConfig,
    PlicRegister,
    ReasonCode,
    Region,
    UartBitfield,
    UartRegister,
)
from pybuild.config.project import (
    HpsSimConfig,
    HpsSimCosimConfig,
    HpsToolConfig,
    IpTestConfig,
    LinuxFlowConfig,
    LinuxRv64Config,
    OpenSbiConfig,
    PlatformDesignerConfig,
    ProjectConfig,
    QuartusFlowConfig,
    SimConfig,
    SpadeConfig,
    SdImageConfig,
    ZigImageConfig,
    ZigKernelConfig,
)
from pybuild.config.sources import SourceCheckout, commit_ref

_P = PurePosixPath


def project(root: Path) -> ProjectConfig:
    """Return the project description bound to the checkout at ``root``.

    The only callable pybuild consumes from this file (see
    :func:`pybuild.config.project.load_build_description`).
    """

    # --------------------------------------------------------------------
    # Board (Terasic DE10-Nano, Cyclone V SoC)
    # --------------------------------------------------------------------
    board = BoardConfig(
        name="DE10-Nano",
        fpga_family="Cyclone V",
        fpga_device="5CSEBA6U23I7",
        input_clock_mhz=50.0,  # quartus/de10_nano.sdc + platform/hps_minimal.tcl
        hps=HpsConfig(
            cpu="dual-core ARM Cortex-A9",
            ddr="on-package HPS DDR (Cyclone V SoC)",
            # Planned FPGA-facing interfaces listed in platform/hps_minimal.tcl.
            planned_interfaces=(
                "h2f_lw_axi_master",
                "h2f_axi_master",
                "f2h_axi_slave",
                "f2sdram",
                "h2f_user0_clk",
                "h2f_rst_n",
                "f2h_irq0",
            ),
        ),
    )

    # --------------------------------------------------------------------
    # RTL filesets (repo-relative, order matters: packages first).
    # --------------------------------------------------------------------
    filesets = {
        # cocotb smoke-test DUTs -- minimal per-test filesets.
        "smoke_blinky": FileSet(
            "smoke_blinky",
            "counter/LED smoke DUT (Verilator+cocotb)",
            (_P("rtl/smoke_blinky.sv"),),
        ),
        "smoke_axil_periph": FileSet(
            "smoke_axil_periph",
            "AXI4-Lite register block DUT (ID/SCRATCH/COUNT/CTRL)",
            (_P("build/generated/smoke_axil_regs_pkg.sv"), _P("rtl/smoke_axil_periph.sv")),
        ),
        "smoke_axi_mem": FileSet(
            "smoke_axi_mem",
            "AXI4 slave RAM DUT (W-backpressure, variable R latency)",
            (_P("rtl/smoke_axi_mem.sv"),),
        ),
        "avalon_mm_fixture": FileSet(
            "avalon_mm_fixture",
            "handwritten portable Avalon-MM test fixture (not generated vendor IP)",
            (_P("rtl/avalon_mm_fixture.sv"),),
        ),
        # Quartus smoke design (quartus/scripts/create_project.tcl).
        "de10_nano_blinky": FileSet(
            "de10_nano_blinky",
            "board-facing top + counter for the DE10-Nano fabric (Quartus smoke design)",
            (_P("rtl/smoke_blinky.sv"), _P("rtl/de10_nano_blinky.sv")),
        ),
        # Portable byte-enabled true dual-port RAM (focused cocotb DUT).
        "ingrid_dpram": FileSet(
            "ingrid_dpram",
            "true dual-port byte-enabled RAM, portable inferred (docs/11-dpram.md)",
            (_P("rtl/ingrid/ingrid_dpram.sv"),),
            "ingrid_dpram",
        ),
        # Avalon-MM slave adapter for one dpram port B: standalone protocol
        # converter + dpram wiring top (docs/11-dpram.md). The dpram file
        # must come first (the wiring top instantiates it).
        "ingrid_dpram_avalon": FileSet(
            "ingrid_dpram_avalon",
            "Avalon-MM slave adapter for one dpram port B (docs/11-dpram.md)",
            (
                _P("rtl/ingrid/ingrid_dpram.sv"),
                _P("rtl/ingrid/ingrid_dpram_avalon.sv"),
            ),
            "ingrid_dpram_avalon",
        ),
        "ingrid_shared_ram": FileSet(
            "ingrid_shared_ram",
            "dual Avalon-MM interfaces to the shared RAM with HPS write priority",
            (
                _P("rtl/ingrid/ingrid_dpram.sv"),
                _P("rtl/ingrid/ingrid_dpram_avalon.sv"),
                _P("rtl/ingrid/ingrid_shared_ram.sv"),
            ),
            "ingrid_shared_ram",
        ),
        # Generated Spade core-shell HDL, built by Swim before Bender emits its flist.
        "ingrid_spade_core": FileSet(
            "ingrid_spade_core",
            "generated sequential Spade core with an Avalon-MM host",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_bringup": FileSet(
            "ingrid_bringup",
            "HPS core bring-up register block with status CDC and warm restart",
            (
                _P("build/generated/ingrid_bringup_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv"),
            ),
            "ingrid_bringup",
        ),
        "ingrid_cache_ctrl": FileSet(
            "ingrid_cache_ctrl",
            "dual-clock DDR / cache control & status register block",
            (
                _P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv"),
            ),
            "ingrid_cache_ctrl",
        ),
        # HPS <-> core doorbell mailbox (docs/19). The generated register-map
        # package must compile (and elaborate) before the module that imports
        # it.
        "ingrid_mailbox": FileSet(
            "ingrid_mailbox",
            "HPS<->core doorbell mailbox (shadow latch, sticky pending, seq ack)",
            (
                _P("build/generated/ingrid_mbox_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv"),
            ),
            "ingrid_mailbox",
        ),
        "ingrid_boot_slice_sim": FileSet(
            "ingrid_boot_slice_sim",
            "two-clock HPS boot vertical slice (core wrapper + bring-up + cache_ctrl + mailbox + RAM/DDR models)",
            (
                _P("build/spade.sv"),
                _P("build/generated/ingrid_bringup_map_pkg.sv"),
                _P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv"),
                _P("platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv"),
                _P("platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv"),
                _P("build/generated/ingrid_mbox_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv"),
                _P("build/generated/ingrid_uart_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv"),
                _P("build/generated/ingrid_clint_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv"),
                _P("sim/bringup/ingrid_boot_slice_sim.sv"),
            ),
            "ingrid_boot_slice_sim",
        ),
        "ingrid_fabric_sim_top": FileSet(
            "ingrid_fabric_sim_top",
            "portable Verilator fabric top for Rust HPS end-to-end simulation",
            (
                _P("build/spade.sv"),
                _P("build/generated/ingrid_bringup_map_pkg.sv"),
                _P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv"),
                _P("platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv"),
                _P("platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv"),
                _P("build/generated/ingrid_mbox_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv"),
                _P("build/generated/ingrid_uart_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv"),
                _P("build/generated/ingrid_clint_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv"),
                _P("platform/ghrd/ip/ingrid_plic/ingrid_plic_wrapper.sv"),
                _P("build/generated/ingrid_hdmi_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv"),
                _P("sim/verilator/ingrid_fabric_sim_top.sv"),
            ),
            "ingrid_fabric_sim_top",
        ),
        "ingrid_bringup_core_sim": FileSet(
            "ingrid_bringup_core_sim",
            "two-clock simulation top for bring-up controls + Spade core wrapper",
            (
                _P("build/spade.sv"),
                _P("build/generated/ingrid_bringup_map_pkg.sv"),
                _P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv"),
                _P("platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv"),
                _P("platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv"),
                _P("sim/bringup/ingrid_bringup_core_sim.sv"),
            ),
            "ingrid_bringup_core_sim",
        ),
        # These are stable, flattened test tops emitted into the same
        # generated Spade file as the shell. They share its Bender source set.
        "ingrid_spade_alu_dut": FileSet(
            "ingrid_spade_alu_dut",
            "generated Spade RV64 ALU Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_regfile_dut": FileSet(
            "ingrid_spade_regfile_dut",
            "generated Spade RV64 register-file Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_decode_dut": FileSet(
            "ingrid_spade_decode_dut",
            "generated Spade RV64 decoder Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_decompress_dut": FileSet(
            "ingrid_spade_decompress_dut",
            "generated Spade RV64C (Zca) decompressor Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_bitmanip_dut": FileSet(
            "ingrid_spade_bitmanip_dut",
            "generated Spade RV64 Zba/Zbb/Zbs bitmanip Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_multiplier_dut": FileSet(
            "ingrid_spade_multiplier_dut",
            "generated Spade RV64 multiplier interface Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_divider_dut": FileSet(
            "ingrid_spade_divider_dut",
            "generated Spade RV64 divider interface Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_memory_dut": FileSet(
            "ingrid_spade_memory_dut",
            "generated Spade Avalon memory adapter Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_csr_dut": FileSet(
            "ingrid_spade_csr_dut",
            "generated Spade RV64 M-mode CSR Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_pmp_dut": FileSet(
            "ingrid_spade_pmp_dut",
            "generated Spade RV64 PMP matcher Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_mmu_dut": FileSet(
            "ingrid_spade_mmu_dut",
            "generated Spade RV64 Sv39 MMU Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_timer": FileSet(
            "ingrid_spade_timer",
            "generated Spade timer Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_spade_sync_fifo_dut": FileSet(
            "ingrid_spade_sync_fifo_dut",
            "generated Spade single-clock FIFO Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_uart": FileSet(
            "ingrid_uart",
            "generated Spade Avalon-MM UART Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_clint": FileSet(
            "ingrid_clint",
            "generated Spade Avalon-MM CLINT (mtime/msip) Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_plic": FileSet(
            "ingrid_plic",
            "generated Spade Avalon-MM SiFive PLIC Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_hdmi_timing": FileSet(
            "ingrid_hdmi_timing",
            "generated Spade CEA-861 720p60 HDMI timing generator Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_hdmi_ctrl": FileSet(
            "ingrid_hdmi_ctrl",
            "generated Spade Avalon-MM HDMI control CSR block Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_hdmi_pixel_gen": FileSet(
            "ingrid_hdmi_pixel_gen",
            "generated Spade 720p60 test-pattern & character-renderer hook Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_adv7513_i2c": FileSet(
            "ingrid_adv7513_i2c",
            "generated Spade autonomous ADV7513 I2C init FSM Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        "ingrid_hdmi_wrapper": FileSet(
            "ingrid_hdmi_wrapper",
            "integrated 720p60 HDMI framebuffer shell (dual-clock Cell RAM + CSRs + timing + test pattern + ADV7513 I2C)",
            (
                _P("build/spade.sv"),
                _P("build/generated/ingrid_hdmi_map_pkg.sv"),
                _P("platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv"),
            ),
            "ingrid_hdmi",
        ),
        "ingrid_cache_l1_v0": FileSet(
            "ingrid_cache_l1_v0",
            "generated Spade 16 KiB unified L1 cache Cocotb top",
            (_P("build/spade.sv"),),
            "ingrid_spade_core",
        ),
        # ARCHIVED hand-written SystemVerilog twin of the Spade core
        # (rtl/archive/spade_sv/): opt-in historical comparison only, never the
        # active core or a default build/test input. Package file first.
        "archive_spade_sv_core": FileSet(
            "archive_spade_sv_core",
            "hand-written SystemVerilog twin of the sequential Spade core",
            (
                _P("rtl/archive/spade_sv/ingrid_sv_pkg.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_alu.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_regfile.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_memory.sv"),
                _P("rtl/archive/spade_sv/archive_spade_sv_core.sv"),
            ),
            "archive_spade_sv_core",
        ),
        "archive_spade_sv_alu_dut": FileSet(
            "archive_spade_sv_alu_dut",
            "hand-written SystemVerilog RV64 ALU Cocotb top (Spade twin)",
            (
                _P("rtl/archive/spade_sv/ingrid_sv_pkg.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_alu.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_dut_tops.sv"),
            ),
            "archive_spade_sv_alu_dut",
        ),
        "archive_spade_sv_regfile_dut": FileSet(
            "archive_spade_sv_regfile_dut",
            "hand-written SystemVerilog RV64 register-file Cocotb top (Spade twin)",
            (
                _P("rtl/archive/spade_sv/ingrid_sv_pkg.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_regfile.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_dut_tops.sv"),
            ),
            "archive_spade_sv_regfile_dut",
        ),
        "archive_spade_sv_decode_dut": FileSet(
            "archive_spade_sv_decode_dut",
            "hand-written SystemVerilog RV64 decoder Cocotb top (Spade twin)",
            (
                _P("rtl/archive/spade_sv/ingrid_sv_pkg.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_dut_tops.sv"),
            ),
            "archive_spade_sv_decode_dut",
        ),
        "archive_spade_sv_memory_dut": FileSet(
            "archive_spade_sv_memory_dut",
            "hand-written SystemVerilog Avalon memory adapter Cocotb top (Spade twin)",
            (
                _P("rtl/archive/spade_sv/ingrid_sv_pkg.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_memory.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_dut_tops.sv"),
            ),
            "archive_spade_sv_memory_dut",
        ),
        # ARCHIVED differential bench top: generated Spade core + archived
        # hand-written twin in one opt-in simulation (build/spade.sv is a
        # Swim byproduct; see the ingrid_spade_core fileset). The fileset
        # name is the HDL top the cocotb runner elaborates.
        "archive_spade_sv_diff_top": FileSet(
            "archive_spade_sv_diff_top",
            "ARCHIVED opt-in Spade core vs SystemVerilog twin differential Cocotb top",
            (
                _P("build/spade.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_pkg.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_alu.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_regfile.sv"),
                _P("rtl/archive/spade_sv/ingrid_sv_memory.sv"),
                _P("rtl/archive/spade_sv/archive_spade_sv_core.sv"),
                _P("sim/diff/archive_spade_sv_diff_top.sv"),
            ),
            "archive_spade_sv_diff",
        ),
        # Assembled RV64 core (rtl/ingrid/README.md): pkg must come first.
        "ingrid_core": FileSet(
            "ingrid_core",
            "RV64I core -- lint order: package before use",
            tuple(
                _P(f"rtl/ingrid/{name}")
                for name in (
                    "ingrid_pkg.sv",
                    "ingrid_alu.sv",
                    "ingrid_regfile.sv",
                    "ingrid_fetch.sv",
                    "ingrid_branch.sv",
                    "ingrid_decode.sv",
                )
            )
            + (
                _P("rtl/ingrid/ingrid_dpram.sv"),
                _P("rtl/ingrid/ingrid_memory.sv"),
                _P("rtl/ingrid/ingrid_core.sv"),
            ),
            "rv64_core",
        ),
        "ingrid_memory": FileSet(
            "ingrid_memory",
            "XLEN-wide portable RAM subsystem (pkg + dpram + wrapper)",
            (
                _P("rtl/ingrid/ingrid_pkg.sv"),
                _P("rtl/ingrid/ingrid_dpram.sv"),
                _P("rtl/ingrid/ingrid_memory.sv"),
            ),
            "rv64_memory",
        ),
        "ingrid_core_slot": FileSet(
            "ingrid_core_slot",
            "core-slot v0 RAM-backed reference endpoint (dpram before endpoint)",
            (_P("rtl/ingrid/ingrid_dpram.sv"), _P("rtl/ingrid/ingrid_core_slot.sv")),
            "ingrid_core_slot",
        ),
        "ingrid_alu": FileSet(
            "ingrid_alu",
            "RV64I ALU unit verification",
            (_P("rtl/ingrid/ingrid_pkg.sv"), _P("rtl/ingrid/ingrid_alu.sv")),
            "rv64_alu",
        ),
        "ingrid_decode": FileSet(
            "ingrid_decode",
            "RV64I decoder unit verification",
            (_P("rtl/ingrid/ingrid_pkg.sv"), _P("rtl/ingrid/ingrid_decode.sv")),
            "rv64_decode",
        ),
    }

    # --------------------------------------------------------------------
    # Local register map (generated views; local offsets only -- no HPS
    # physical base, bridge map, or IRQ is invented while QSys revision
    # one is unresolved).
    # --------------------------------------------------------------------
    maps = MapsConfig(
        region=MemoryRegionSpec(
            name="SMOKE_AXIL",
            base=0x0,  # local peripheral offset; not an HPS/global address
            size_bytes=0x10,
            address_width=4,
        ),
        registers=(
            RegisterSpec("ID", 0x00, "ro", 0x4E675244),
            RegisterSpec("SCRATCH", 0x04, "rw"),
            RegisterSpec("COUNT", 0x08, "ro"),
            RegisterSpec("CTRL", 0x0C, "rw"),
        ),
    )

    # --------------------------------------------------------------------
    # HPS boot & DDR3 main-memory platform map: single authoritative
    # description of the 32 KiB shared BRAM layout, 64 MiB DDR3 main memory
    # (core alias 0x8000_0000 <-> HPS physical 0x3000_0000), cache/DDR
    # control block, mailbox/UART/CLINT/bring-up register maps, and boot
    # protocol constants. pybuild.mapgen renders it into C, ld, Rust, Zig,
    # SystemVerilog packages, JSON, and Markdown docs.
    # --------------------------------------------------------------------
    platform_map = PlatformMapConfig(
        bram=Region("bram", 0x00000, 0x8000),
        bram_hps_page=0x20000,  # lightweight-bridge offset -> HPS 0xFF22_0000
        boot=Region("boot", 0x00000, 0x4000),
        reserved=Region("reserved", 0x4000, 0x4000),
        ddr_core=Region("ddr", 0x80000000, 0x04000000),
        ddr_hps_phys_base=0x30000000,
        payload=Region("payload", 0x80000000, 0x04000000),
        handoff=Region("handoff", 0x4000, 0x40),
        result=Region("result", 0x4040, 0x40),
        m2s_events=Region("m2s_events", 0x4800, 0x800),
        ipc=Region("ipc", 0x5000, 0x3000),
        mailbox_core_base=0x20000,
        mailbox_core_span=0x100,
        mailbox_hps_page=0x8000,  # lightweight-bridge byte offset
        mailbox_hps_span=0x1000,
        mailbox_hps_window_base=0xFF200000,  # verified from soc_system.sopcinfo
        mailbox_regs=(
            MboxRegister("ID", 0x00),
            MboxRegister("CAPS", 0x08),
            MboxRegister("ENTRY_PC", 0x10),
            MboxRegister("IMG_BASE", 0x18),
            MboxRegister("IMG_LEN", 0x20),
            MboxRegister("REQ_META", 0x28),
            MboxRegister("DOORBELL", 0x30),
            MboxRegister("IRQ_STATUS", 0x38),
            MboxRegister("ACK", 0x40),
            MboxRegister("CORE_STATUS", 0x48),
            MboxRegister("DOORBELL_COUNT", 0x50),
            MboxRegister("HPS_NOTIFY", 0x58),
        ),
        mailbox_hps_f2h_irq0_slot=3,  # FPGA_IRQ3 -> GIC SPI 43 / GIC ID 75
        mailbox_hps_irq_trigger=4,  # IRQ_TYPE_LEVEL_HIGH
        mailbox_version=1,
        mailbox_cmd_boot=1,
        mailbox_cmd_ipc=2,
        mailbox_cmd_event=3,
        boot_flag_smode=1,
        mailbox_id=0x494E47524D424F58,  # "INGRMBOX"
        handoff_magic=0x494E47524944484F,  # "INGRIDHO"
        result_magic=0x494E475249444F4B,  # "INGRIDOK"
        reasons=(
            ReasonCode("NONE", 0),
            ReasonCode("BAD_COMMAND", 1),
            ReasonCode("BAD_IMAGE", 2),
            ReasonCode("BAD_ENTRY", 3),
            ReasonCode("UNEXPECTED", 4),
            ReasonCode("ACK_MISMATCH", 5),
            ReasonCode("PAYLOAD_ACTIVE", 6),
            ReasonCode("INTERNAL", 255),
        ),
        handoff_fields=(
            MboxRegister("MAGIC", 0x00),
            MboxRegister("SEQ", 0x08),
            MboxRegister("STATE", 0x10),
            MboxRegister("REASON", 0x18),
            MboxRegister("ENTRY_PC", 0x20),
            MboxRegister("IMG_BASE", 0x28),
            MboxRegister("IMG_LEN", 0x30),
            MboxRegister("MAILBOX_BASE", 0x38),
        ),
        result_fields=(
            MboxRegister("MAGIC", 0x00),
            MboxRegister("COUNTER", 0x08),
        ),
        # Single source of truth for the core clock domain (`core_pll.outclk0`).
        # Drives the staged QSys PLL frequency, CLINT tick rate, and UART baud
        # divisor; keep `core_pll` in place so changing this value reconfigures
        # the whole build.
        core_clock_hz=80_000_000,
        uart_target_baud=115_200,
        # Avalon-MM UART at the next free 8-byte aligned core address after
        # the 256-byte mailbox window (0x20000..0x20100).
        uart_core_base=0x20100,
        uart_core_span=0x100,
        uart_regs=(
            UartRegister("DATA", 0x00, "rw"),
            UartRegister("STATUS", 0x08, "ro"),
            UartRegister("IRQ_ENABLE", 0x10, "rw"),
            UartRegister("IRQ_PENDING", 0x18, "ro"),
            UartRegister("IRQ_CLEAR", 0x20, "w1c"),
        ),
        uart_bitfields=(
            UartBitfield("STATUS", "RX_READY", 0),
            UartBitfield("STATUS", "TX_SPACE", 1),
            UartBitfield("STATUS", "TX_IDLE", 2),
            UartBitfield("STATUS", "RX_OVERRUN", 3),
            UartBitfield("STATUS", "FRAME_ERROR", 4),
            UartBitfield("IRQ_ENABLE", "RX_READY", 0),
            UartBitfield("IRQ_ENABLE", "RX_OVERRUN", 1),
            UartBitfield("IRQ_ENABLE", "FRAME_ERROR", 2),
            UartBitfield("IRQ_PENDING", "RX_READY", 0),
            UartBitfield("IRQ_PENDING", "RX_OVERRUN", 1),
            UartBitfield("IRQ_PENDING", "FRAME_ERROR", 2),
            UartBitfield("IRQ_CLEAR", "RX_OVERRUN", 1),
            UartBitfield("IRQ_CLEAR", "FRAME_ERROR", 2),
        ),
        # Avalon-MM CLINT (mtime, mtimecmp, msip) at the next free 8-byte
        # aligned core address after the 256-byte UART window (0x20100..0x20200).
        clint_core_base=0x20200,
        clint_core_span=0x100,
        clint_regs=(
            ClintRegister("MSIP", 0x00, "rw"),
            ClintRegister("MTIME", 0x08, "rw"),
            ClintRegister("MTIMECMP", 0x10, "rw"),
        ),
        clint_bitfields=(
            ClintBitfield("MSIP", "PENDING", 0),
        ),
        # Standard RISC-V / SiFive PLIC (`sifive,plic-1.0.0` / `riscv,plic0`)
        # at 0x0C00_0000 (4 MiB NAPOT window, 22-bit local byte address).
        plic_core_base=0x0C00_0000,
        plic_core_span=0x0040_0000,
        plic_num_sources=4,
        plic_num_contexts=2,
        plic_max_priority=7,
        plic_irq_mailbox=1,
        plic_irq_uart=2,
        plic_irq_hdmi=3,
        plic_regs=(
            PlicRegister("PRIORITY_BASE", 0x00_0000, "rw"),
            PlicRegister("PENDING", 0x00_1000, "ro"),
            PlicRegister("ENABLE_M", 0x00_2000, "rw"),
            PlicRegister("ENABLE_S", 0x00_2080, "rw"),
            PlicRegister("THRESHOLD_M", 0x20_0000, "rw"),
            PlicRegister("CLAIM_M", 0x20_0004, "rw"),
            PlicRegister("THRESHOLD_S", 0x20_1000, "rw"),
            PlicRegister("CLAIM_S", 0x20_1004, "rw"),
        ),
        # Dual-clock DDR/cache control peripheral (core 64-bit view at
        # 0x20300..0x203FF; HPS 32-bit LW page at 0x9000 / 0xFF20_9000).
        cache_ctrl_core_base=0x20300,
        cache_ctrl_core_span=0x100,
        cache_ctrl_hps_page=0x9000,
        cache_ctrl_hps_span=0x1000,
        cache_ctrl_id=0x494E475243414348,  # "INGRCACH"
        cache_ctrl_version=1,
        cache_ctrl_line_log2=5,  # 32-byte line (256-bit f2h_sdram0 beat)
        cache_ctrl_has_cache_storage=True,
        cache_ctrl_unified_i_d=True,
        cache_ctrl_has_drain=True,
        cache_ctrl_has_inval_all=True,
        cache_ctrl_has_writeback=False,
        cache_ctrl_size_kib=16,
        cache_ctrl_ways=1,
        cache_ctrl_regs=(
            CacheCtrlRegister("ID", 0x00, "ro"),
            CacheCtrlRegister("CAPS", 0x08, "ro"),
            CacheCtrlRegister("CMD", 0x10, "wo"),
            CacheCtrlRegister("STATUS", 0x18, "ro"),
            CacheCtrlRegister("ERR_CLEAR", 0x20, "w1c"),
            CacheCtrlRegister("DDR_CORE_BASE", 0x28, "ro"),
            CacheCtrlRegister("DDR_SPAN", 0x30, "ro"),
            CacheCtrlRegister("DDR_HPS_PHYS_BASE", 0x38, "ro"),
        ),
        cache_ctrl_bitfields=(
            CacheCtrlBitfield("CAPS", "HAS_CACHE_STORAGE", 16),
            CacheCtrlBitfield("CAPS", "UNIFIED_I_D", 17),
            CacheCtrlBitfield("CAPS", "HAS_DRAIN", 18),
            CacheCtrlBitfield("CAPS", "HAS_INVAL_ALL", 19),
            CacheCtrlBitfield("CAPS", "HAS_WRITEBACK", 20),
            CacheCtrlBitfield("CMD", "DRAIN", 0),
            CacheCtrlBitfield("CMD", "INVAL_ALL", 1),
            CacheCtrlBitfield("CMD", "DRAIN_FORCE", 2),
            CacheCtrlBitfield("STATUS", "BUSY", 0),
            CacheCtrlBitfield("STATUS", "DRAIN_DONE", 1),
            CacheCtrlBitfield("STATUS", "INVAL_DONE", 2),
            CacheCtrlBitfield("STATUS", "DDR_DIRTY", 3),
            CacheCtrlBitfield("STATUS", "ERR_OVERLAP", 4),
            CacheCtrlBitfield("STATUS", "ERR_TIMEOUT", 5),
            CacheCtrlBitfield("STATUS", "ERR_PROTOCOL", 6),
            CacheCtrlBitfield("STATUS", "ERR_UNMAPPED", 7),
            CacheCtrlBitfield("ERR_CLEAR", "ERR_OVERLAP", 4),
            CacheCtrlBitfield("ERR_CLEAR", "ERR_TIMEOUT", 5),
            CacheCtrlBitfield("ERR_CLEAR", "ERR_PROTOCOL", 6),
            CacheCtrlBitfield("ERR_CLEAR", "ERR_UNMAPPED", 7),
        ),
        cache_ctrl_fields=(
            CacheCtrlField("CAPS", "VERSION", 0, 0xFFFF),
            CacheCtrlField("CAPS", "LINE_LOG2", 24, 0xFF),
            CacheCtrlField("CAPS", "SIZE_KIB", 32, 0xFFFF),
            CacheCtrlField("CAPS", "WAYS", 48, 0xFF),
            CacheCtrlField("CAPS", "DDR_WINDOW_LOG2", 56, 0xFF),
            CacheCtrlField("STATUS", "DIRTY_BANK_MASK", 8, 0xFF),
            CacheCtrlField("STATUS", "MAINT_EPOCH", 32, 0xFFFF_FFFF),
        ),
        # HPS-facing core bring-up & repeatable warm-restart control block
        # at lightweight bridge offset 0x7000 (HPS physical 0xFF20_7000).
        bringup_hps_page=0x7000,
        bringup_hps_span=0x40,
        bringup_default_timeout_cycles=5_000_000,  # 100 ms @ 50 MHz clk_0
        bringup_regs=(
            BringupRegister("CONTROL", 0x00, "rw"),
            BringupRegister("STATUS", 0x04, "ro"),
            BringupRegister("HALT_REASON", 0x08, "ro"),
            BringupRegister("HALT_PC_LO", 0x0C, "ro"),
            BringupRegister("HALT_PC_HI", 0x10, "ro"),
            BringupRegister("RESTART_CTRL", 0x14, "wo"),
            BringupRegister("RESTART_STATUS", 0x18, "rw1c"),
            BringupRegister("RESTART_TIMEOUT", 0x1C, "rw"),
            BringupRegister("RESTART_EPOCH", 0x20, "ro"),
        ),
        bringup_bitfields=(
            BringupBitfield("CONTROL", "CORE_RELEASE", 0),
            BringupBitfield("STATUS", "HALTED", 0),
            BringupBitfield("STATUS", "CORE_RELEASED", 1),
            BringupBitfield("STATUS", "RESTART_CAPABLE", 2),
            BringupBitfield("STATUS", "RESTART_BUSY", 3),
            BringupBitfield("STATUS", "RESTART_DONE", 4),
            BringupBitfield("STATUS", "RESTART_ERR_TIMEOUT", 5),
            BringupBitfield("STATUS", "RESTART_ERR_OVERLAP", 6),
            BringupBitfield("STATUS", "RESTART_STALL_ACTIVE", 7),
            BringupBitfield("STATUS", "CORE_HELD", 8),
            BringupBitfield("RESTART_CTRL", "RESTART_REQ", 0),
            BringupBitfield("RESTART_CTRL", "AUTO_RESUME", 1),
            BringupBitfield("RESTART_STATUS", "BUSY", 0),
            BringupBitfield("RESTART_STATUS", "DONE", 1),
            BringupBitfield("RESTART_STATUS", "ERR_TIMEOUT", 2),
            BringupBitfield("RESTART_STATUS", "ERR_OVERLAP", 3),
            BringupBitfield("RESTART_STATUS", "STALL_ACTIVE", 4),
            BringupBitfield("RESTART_STATUS", "CORE_HELD", 5),
        ),
        bringup_fields=(
            BringupField("STATUS", "FSM_STATE", 9, 0x7),
            BringupField("STATUS", "DRAIN_STAGE", 12, 0xF),
            BringupField("RESTART_STATUS", "FAULT_STAGE", 8, 0xF),
            BringupField("RESTART_STATUS", "LIVE_STAGE", 12, 0xF),
        ),
        bringup_enums=(
            BringupEnum("DRAIN_STAGE", "IDLE", 0),
            BringupEnum("DRAIN_STAGE", "QUIESCE_CMD", 1),
            BringupEnum("DRAIN_STAGE", "WAIT_CORE_RD", 2),
            BringupEnum("DRAIN_STAGE", "BARRIER_BRAM", 3),
            BringupEnum("DRAIN_STAGE", "BARRIER_MBOX", 4),
            BringupEnum("DRAIN_STAGE", "BARRIER_UART", 5),
            BringupEnum("DRAIN_STAGE", "BARRIER_CLINT", 6),
            BringupEnum("DRAIN_STAGE", "BARRIER_CACHE_CTRL", 7),
            BringupEnum("DRAIN_STAGE", "DRAIN_DDR", 8),
            BringupEnum("DRAIN_STAGE", "INVAL_CACHE", 9),
            BringupEnum("DRAIN_STAGE", "HOLD_RESET", 10),
            BringupEnum("DRAIN_STAGE", "BARRIER_PLIC", 11),
            BringupEnum("DRAIN_STAGE", "BARRIER_HDMI", 12),
            BringupEnum("FSM_STATE", "IDLE", 0),
            BringupEnum("FSM_STATE", "DRAIN", 1),
            BringupEnum("FSM_STATE", "MBOX_RESET", 2),
            BringupEnum("FSM_STATE", "CORE_FLUSH", 3),
            BringupEnum("FSM_STATE", "MBOX_RELEASE", 4),
            BringupEnum("FSM_STATE", "WAIT_CLOSE", 5),
            BringupEnum("FSM_STATE", "TIMEOUT", 6),
            BringupEnum("FSM_STATE", "PARKED", 7),
        ),
    )

    # --------------------------------------------------------------------
    # Zig soft-core firmware tree (RV32 + RV64; independent of Cargo).
    #
    # One reusable Zig library (sw/zig/firmware.zig + its sources) feeds every
    # app; build policy and tool flags stay here and are executed by Ninja. All
    # RV64 apps are audited against the core's implemented RV32I/RV64I/Zicsr
    # decode subset by sw/tools/check_rv64i.py. Bootloader/payload link against
    # the generated platform constants/fragment.
    # --------------------------------------------------------------------
    zig_library_sources = tuple(
        _P(path) for path in (
            "sw/zig/firmware.zig",
            "sw/zig/arch.zig",
            "sw/zig/mmio.zig",
            "sw/zig/clint.zig",
            "sw/zig/mailbox.zig",
            "sw/zig/uart.zig",
            "sw/zig/evidence.zig",
            "sw/zig/pmp.zig",
        )
    )
    zig_generated = (
        _P("build/generated/ingrid_platform.zig"),
        _P("build/generated/ingrid_platform.ld"),
        _P("build/generated/ingrid_platform.json"),
    )
    zig_rv64 = ZigImageConfig(
        name="bootloader",
        artifact="bootloader",
        source=_P("sw/bootloader/bootloader.zig"),
        linker_script=_P("sw/bootloader/link.ld"),
        build_dir=_P("build/sw/bootloader"),
        target="riscv64-freestanding",
        cpu="baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul",
        optimize="ReleaseSmall",
        bin2hex=_P("sw/tools/bin2hex.py"),
        library_root=_P("sw/zig/firmware.zig"),
        library_sources=zig_library_sources,
        generated_inputs=zig_generated,
        linker_fragment=_P("build/generated/ingrid_platform.ld"),
        audit_kind="bootloader",
        region_name="boot",
        region_base=platform_map.boot.base,
        region_size=platform_map.boot.size,
        hex_format="intel-hex",
        hex_word_bytes=8,
        hex_base="0x0",
        hex_max_bytes=platform_map.boot.size,
        hex_pad_words=platform_map.bram.size // 8,
        emit_hex=True,
        march="rv64i_zicsr",
        mabi="lp64",
        cflags=(
            "-nostdlib",
            "-nostartfiles",
            "-ffreestanding",
            "-Wall",
            "-Wextra",
            "-Ibuild/generated",
        ),
        ldflags=("-Wl,--no-relax", "-Wl,--no-warn-rwx-segments"),
    )
    bootloader = zig_rv64.replace(
        name="bootloader",
        artifact="bootloader",
        source=_P("sw/bootloader/bootloader.zig"),
        linker_script=_P("sw/bootloader/link.ld"),
        build_dir=_P("build/sw/bootloader"),
    )
    payload = zig_rv64.replace(
        name="payload",
        artifact="payload",
        source=_P("sw/payload/payload.zig"),
        linker_script=_P("sw/payload/link.ld"),
        build_dir=_P("build/sw/payload"),
        audit_kind="payload",
        region_name="payload",
        region_base=platform_map.payload.base,
        region_size=platform_map.payload.size,
        hex_base=hex(platform_map.payload.base),
        hex_max_bytes=platform_map.payload.size,
        hex_pad_words=None,
        code_model="medium",
    )
    uart_payload = zig_rv64.replace(
        name="uart-payload",
        artifact="uart-payload",
        source=_P("sw/uart-payload/uart-payload.zig"),
        linker_script=_P("sw/uart-payload/link.ld"),
        build_dir=_P("build/sw/uart-payload"),
        audit_kind="payload",
        region_name="payload",
        region_base=platform_map.payload.base,
        region_size=platform_map.payload.size,
        emit_hex=False,
        code_model="medium",
    )
    umode_payload = zig_rv64.replace(
        name="umode-payload",
        artifact="umode-payload",
        source=_P("sw/umode-payload/umode-payload.zig"),
        linker_script=_P("sw/umode-payload/link.ld"),
        build_dir=_P("build/sw/umode-payload"),
        audit_kind="payload",
        region_name="payload",
        region_base=platform_map.payload.base,
        region_size=platform_map.payload.size,
        emit_hex=False,
        code_model="medium",
    )
    uart_rx_probe = zig_rv64.replace(
        name="uart-rx-probe",
        artifact="uart-rx-probe",
        source=_P("sw/uart-rx-probe/uart-rx-probe.zig"),
        linker_script=_P("sw/uart-rx-probe/link.ld"),
        build_dir=_P("build/sw/uart-rx-probe"),
        audit_kind="payload",
        region_name="payload",
        region_base=platform_map.payload.base,
        region_size=platform_map.payload.size,
        emit_hex=False,
        code_model="medium",
    )
    ddr_proof = zig_rv64.replace(
        name="ddr-proof",
        artifact="ddr-proof",
        source=_P("sw/ddr-proof/ddr-proof.zig"),
        linker_script=_P("sw/ddr-proof/link.ld"),
        build_dir=_P("build/sw/ddr-proof"),
        audit_kind="payload",
        region_name="payload",
        region_base=platform_map.payload.base,
        region_size=platform_map.payload.size,
        emit_hex=False,
        code_model="medium",
    )
    # Standalone Zig RV64IM kernel project (`kernel/build.zig`), staged into
    # the 64 MiB DDR3 payload region via the resident bootloader + HPS flow.
    ingrid_kernel = ZigKernelConfig(
        name="ingrid-kernel",
        artifact="kernel",
        project_dir=_P("kernel"),
        build_zig=_P("kernel/build.zig"),
        build_zon=_P("kernel/build.zig.zon"),
        linker_script=_P("kernel/link.ld"),
        sources=tuple(
            _P(path) for path in (
                "kernel/src/main.zig",
                "kernel/src/main_opensbi.zig",
                "kernel/src/lib.zig",
                "kernel/src/arch.zig",
                "kernel/src/sbi.zig",
                "kernel/src/opensbi.zig",
                "kernel/src/fdt.zig",
                "kernel/src/plic.zig",
                "kernel/src/m2s_events.zig",
                "kernel/src/clint.zig",
                "kernel/src/mmio.zig",
                "kernel/src/uart.zig",
                "kernel/src/handoff.zig",
                "kernel/src/mem.zig",
                "kernel/src/frame_alloc.zig",
                "kernel/src/frame_alloc_test.zig",
                "kernel/src/mmu.zig",
                "kernel/src/mmu_test.zig",
                "kernel/src/fmt.zig",
                "kernel/src/log.zig",
                "kernel/src/panic.zig",
                "kernel/src/trap.zig",
                "kernel/src/timer.zig",
                "kernel/src/mailbox.zig",
                "kernel/src/ipc.zig",
                "kernel/src/ipc_v2.zig",
            )
        ),
        build_dir=_P("build/kernel"),
        test_stamp=_P("build/test/kernel-host.stamp"),
        target="riscv64-freestanding",
        cpu="baseline_rv64+a+c+m+zaamo+zalrsc+zbb+zca+zicntr+zicsr-f-d",
        optimize="small",
        isa="rv64imac_zbb",
        generated_inputs=zig_generated,
        region_name="payload",
        region_base=platform_map.payload.base,
        region_size=platform_map.payload.size,
        opensbi_artifact="kernel-opensbi",
        opensbi_linker_script=_P("kernel/link_opensbi.ld"),
        opensbi_region_base=platform_map.opensbi_jump_addr,
        opensbi_region_size=platform_map.ddr_core.end - platform_map.opensbi_jump_addr,
    )

    # --------------------------------------------------------------------
    # Quartus smoke flow + (blocked) Platform Designer generation.
    # --------------------------------------------------------------------
    quartus = QuartusFlowConfig(
        project_name="ingrid_smoke",
        top_level="de10_nano_blinky",
        project_script=_P("quartus/scripts/create_project.tcl"),
        pins_script=_P("quartus/de10_nano_pins.tcl"),
        sdc=_P("quartus/de10_nano.sdc"),
        build_dir=_P("quartus/build"),
        fileset="de10_nano_blinky",
        command_dir=_P("quartus"),  # Tcl paths are relative to quartus/
    )
    platform = PlatformDesignerConfig(
        script=_P("platform/hps_minimal.tcl"),
        system_name="hps_minimal",
        command_dir=_P("platform"),
        build_dir=_P("platform/build"),
        baseline_source_dir=_P("platform/ghrd"),
        baseline_build_dir=_P("build/ghrd"),
        baseline_project="DE10_NANO_SoC_GHRD",
        baseline_system="soc_system",
        baseline_sources=tuple(_P("platform/ghrd") / p for p in (
            "soc_system.qsys", "DE10_NANO_SoC_GHRD.qpf",
            "DE10_NANO_SoC_GHRD.qsf", "DE10_NANO_SoC_GHRD.v",
            "DE10_NANO_SOC_GHRD.sdc", "ip/edge_detect/altera_edge_detector.v",
            "ip/debounce/debounce.v", "ip/altsource_probe/hps_reset.v",
            "ip/ingrid_spade_core/ingrid_spade_core_hw.tcl",
            "ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv",
            "ip/ingrid_bringup/ingrid_bringup_hw.tcl",
            "ip/ingrid_bringup/ingrid_bringup.sv",
            "ip/ingrid_mailbox/ingrid_mailbox_hw.tcl",
            "ip/ingrid_mailbox/ingrid_mailbox.sv",
            "ip/ingrid_uart/ingrid_uart_hw.tcl",
            "ip/ingrid_uart/ingrid_uart_wrapper.sv",
            "ip/ingrid_clint/ingrid_clint_hw.tcl",
            "ip/ingrid_clint/ingrid_clint_wrapper.sv",
            "ip/ingrid_plic/ingrid_plic_hw.tcl",
            "ip/ingrid_plic/ingrid_plic_wrapper.sv",
            "ip/ingrid_cache_ctrl/ingrid_cache_ctrl_hw.tcl",
            "ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv",
            "ip/ingrid_hdmi/ingrid_hdmi_hw.tcl",
            "ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv",
        )),
        # Generated component inputs: the bring-up, mailbox, UART, CLINT,
        # cache_ctrl, and HDMI register-map packages are rendered from the
        # platform map (build.py) and staged next to their components before
        # qsys-generate.
        extra_staged=(
            (_P("build/generated/ingrid_bringup_map_pkg.sv"),
             _P("ip/ingrid_bringup/ingrid_bringup_map_pkg.sv")),
            (_P("build/generated/ingrid_bringup_map_pkg.sv"),
             _P("ip/ingrid_spade_core/ingrid_bringup_map_pkg.sv")),
            (_P("build/generated/ingrid_mbox_map_pkg.sv"),
             _P("ip/ingrid_mailbox/ingrid_mbox_map_pkg.sv")),
            (_P("build/generated/ingrid_uart_map_pkg.sv"),
             _P("ip/ingrid_uart/ingrid_uart_map_pkg.sv")),
            (_P("build/generated/ingrid_clint_map_pkg.sv"),
             _P("ip/ingrid_clint/ingrid_clint_map_pkg.sv")),
            (_P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
             _P("ip/ingrid_cache_ctrl/ingrid_cache_ctrl_map_pkg.sv")),
            (_P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
             _P("ip/ingrid_spade_core/ingrid_cache_ctrl_map_pkg.sv")),
            (_P("build/generated/ingrid_hdmi_map_pkg.sv"),
             _P("ip/ingrid_hdmi/ingrid_hdmi_map_pkg.sv")),
            (_P("build/generated/ingrid_hdmi_font.mif"),
             _P("ip/ingrid_hdmi/ingrid_hdmi_font.mif")),
            (_P("build/generated/ingrid_hdmi_font.mif"),
             _P("ingrid_hdmi_font.mif")),
        ),
    )

    # --------------------------------------------------------------------
    # cocotb benches (sim/test/<module>.py, DUTs match fileset names).
    # --------------------------------------------------------------------
    sim = SimConfig(
        tests=(
            ("test_smoke_blinky", "smoke_blinky"),
            ("test_smoke_axil", "smoke_axil_periph"),
            ("test_smoke_axi_mem", "smoke_axi_mem"),
            ("test_avalon_mm_fixture", "avalon_mm_fixture"),
            ("test_rv64_alu", "ingrid_alu"),
            ("test_rv64_decode", "ingrid_decode"),
            ("test_ingrid_dpram", "ingrid_dpram"),
            ("test_ingrid_dpram_avalon", "ingrid_dpram_avalon"),
            ("test_ingrid_shared_ram", "ingrid_shared_ram"),
            ("test_ingrid_core_slot", "ingrid_core_slot"),
            ("test_ingrid_bringup", "ingrid_bringup"),
            ("test_ingrid_mailbox", "ingrid_mailbox"),
            ("test_ingrid_cache_ctrl", "ingrid_cache_ctrl"),
        ),
        # Expected-failure runs: conditions the RTL boundary check must flag
        # (the RAM's same-word cross-port write collision). See docs/11.
        expected_failures=(
            ("test_ingrid_dpram_collision", "ingrid_dpram"),
        ),
        spade_tests=(
            ("test_ingrid_spade_core", "ingrid_spade_core"),
            ("test_ingrid_spade_traps", "ingrid_spade_core"),
            ("test_ingrid_spade_interrupts", "ingrid_spade_core"),
            ("test_ingrid_spade_wfi", "ingrid_spade_core"),
            ("test_ingrid_spade_umode_pmp", "ingrid_spade_core"),
            ("test_ingrid_spade_smode", "ingrid_spade_core"),
            ("test_ingrid_spade_sstc", "ingrid_spade_core"),
            ("test_ingrid_spade_sv39", "ingrid_spade_core"),
            ("test_ingrid_spade_zicntr", "ingrid_spade_core"),
            ("test_ingrid_spade_zimop_zcmop_zihpm", "ingrid_spade_core"),
            ("test_ingrid_spade_czbb", "ingrid_spade_core"),
            ("test_ingrid_spade_zba_zbs", "ingrid_spade_core"),
            ("test_ingrid_spade_atomics", "ingrid_spade_core"),
            ("test_ingrid_spade_zicbom", "ingrid_spade_core"),
            ("test_ingrid_spade_zicboz", "ingrid_spade_core"),
            ("test_ingrid_spade_zicond", "ingrid_spade_core"),
            ("test_ingrid_spade_hints", "ingrid_spade_core"),
            ("test_spade_core_reference", "ingrid_spade_core"),
            ("test_spade_csr", "ingrid_spade_csr_dut"),
            ("test_spade_pmp", "ingrid_spade_pmp_dut"),
            ("test_spade_mmu", "ingrid_spade_mmu_dut"),
            ("test_spade_alu", "ingrid_spade_alu_dut"),
            ("test_spade_regfile", "ingrid_spade_regfile_dut"),
            ("test_spade_decode", "ingrid_spade_decode_dut"),
            ("test_spade_decompress", "ingrid_spade_decompress_dut"),
            ("test_spade_bitmanip", "ingrid_spade_bitmanip_dut"),
            ("test_spade_multiplier", "ingrid_spade_multiplier_dut"),
            ("test_spade_divider", "ingrid_spade_divider_dut"),
            ("test_spade_multiplier_arithmetic", "ingrid_spade_multiplier_dut"),
            ("test_spade_divider_arithmetic", "ingrid_spade_divider_dut"),
            ("test_spade_memory", "ingrid_spade_memory_dut"),
            ("test_spade_timer", "ingrid_spade_timer"),
            ("test_spade_clint", "ingrid_clint"),
            ("test_spade_plic", "ingrid_plic"),
            ("test_spade_hdmi_timing", "ingrid_hdmi_timing"),
            ("test_spade_hdmi_ctrl", "ingrid_hdmi_ctrl"),
            ("test_spade_hdmi_pixel_gen", "ingrid_hdmi_pixel_gen"),
            ("test_spade_adv7513_i2c", "ingrid_adv7513_i2c"),
            ("test_ingrid_hdmi", "ingrid_hdmi_wrapper"),
            ("test_spade_sync_fifo", "ingrid_spade_sync_fifo_dut"),
            ("test_uart_avmm", "ingrid_uart"),
            ("test_ingrid_bringup_core", "ingrid_bringup_core_sim"),
            ("test_ingrid_boot_slice", "ingrid_boot_slice_sim"),
            ("test_ingrid_boot_slice_zig_uart", "ingrid_boot_slice_sim"),
            ("test_ingrid_boot_slice_umode", "ingrid_boot_slice_sim"),
            ("test_ingrid_uart_irq", "ingrid_boot_slice_sim"),
            ("test_ingrid_clint_irq", "ingrid_boot_slice_sim"),
            ("test_ingrid_kernel_boot", "ingrid_boot_slice_sim"),
            ("test_ingrid_uart_rx_probe", "ingrid_boot_slice_sim"),
            ("test_spade_cache_l1_v0", "ingrid_cache_l1_v0"),
            ("test_ingrid_ddr_wrapper", "ingrid_boot_slice_sim"),
            ("test_ingrid_spade_svpbmt", "ingrid_boot_slice_sim"),
        ),
        # ARCHIVED hand-written SystemVerilog twin suites
        # (rtl/archive/spade_sv/): explicit opt-in comparison only, never part
        # of `ingrid test spade` or any default path.
        archive_sv_tests=(
            ("test_ingrid_spade_core", "archive_spade_sv_core"),
            ("test_spade_core_reference", "archive_spade_sv_core"),
            ("test_spade_alu", "archive_spade_sv_alu_dut"),
            ("test_spade_regfile", "archive_spade_sv_regfile_dut"),
            ("test_spade_decode", "archive_spade_sv_decode_dut"),
            ("test_spade_memory", "archive_spade_sv_memory_dut"),
            ("test_archive_spade_sv_differential", "archive_spade_sv_diff_top"),
        ),
        test_package="sim.test",
        test_dir=_P("sim/test"),
        spade_test_support_files=(
            _P("sim/ref/reference.py"),
            _P("sim/ref/qemu_reference.py"),
            _P("sim/ref/rv64_programs.py"),
            _P("sim/test/spade_core_harness.py"),
            _P("sim/test/uart_contract.py"),
            _P("sim/test/uart_avmm_bfm.py"),
        ),
        # Per-test build inputs (Ninja inputs to the matching cocotb edge).
        # The boot-slice integration bench loads the real linked images and
        # reads the generated platform view for its layout constants.
        test_inputs=(
            ("test_ingrid_boot_slice", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/sw/payload/payload.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_boot_slice_zig_uart", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/sw/uart-payload/uart-payload.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_boot_slice_umode", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/sw/umode-payload/umode-payload.bin"),
                # The bench also asserts symbol addresses from the ELF map;
                # depend on the map view so parallel Zig edges cannot race.
                _P("build/sw/umode-payload/umode-payload.map"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_uart_irq", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_uart_avmm", (
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_spade_clint", (
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_clint_irq", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_kernel_boot", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/kernel/kernel.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_uart_rx_probe", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/sw/uart-rx-probe/uart-rx-probe.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_ddr_wrapper", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/sw/ddr-proof/ddr-proof.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
            ("test_ingrid_spade_svpbmt", (
                _P("build/sw/bootloader/bootloader.bin"),
                _P("build/generated/ingrid_platform.json"),
            )),
        ),
        # Speed up UART-heavy kernel/payload/probe simulations by overriding
        # the simulation-only UART baud divisor to 1 (27x faster TX than
        # 115200); synthesis and UART contract suites keep
        # INGRID_UART_BAUD_DIVISOR (27). The benches derive their bit timing
        # from INGRID_PARAM_UART_BAUD_DIVISOR so assertions are unchanged.
        test_params=(
            ("test_ingrid_kernel_boot", (
                ("UART_BAUD_DIVISOR", 1),
            )),
            ("test_ingrid_uart_rx_probe", (
                ("UART_BAUD_DIVISOR", 1),
            )),
            ("test_ingrid_boot_slice_zig_uart", (
                ("UART_BAUD_DIVISOR", 1),
            )),
            ("test_ingrid_uart_irq", (
                ("UART_BAUD_DIVISOR", 1),
            )),
        ),
        # Long multi-million-cycle SoC simulations keep -O2 for fast runtime;
        # short unit/core DUTs compile with -O1 (see pybuild/sim/runner.py).
        verilator_slow_duts=(
            "ingrid_boot_slice_sim",
            "ingrid_restart_qsys_sim",
        ),
        # Split independent slow test cases onto parallel COCOTB_RUN edges
        # (each selects its case via COCOTB_TEST_FILTER). Every test in the
        # module is listed so there is no coverage loss.
        test_case_splits=(
            ("test_ingrid_kernel_boot", (
                "kernel_m6_boots_runs_timers_wfi_uart_irq_and_ipc_protocol",
                "kernel_m6_panic_reports_uart_and_bram_on_stack_guard_corruption",
            )),
            ("test_ingrid_uart_rx_probe", (
                "uart_rx_probe_loopback_pass",
                "uart_rx_probe_external_rx_polled",
            )),
            ("test_ingrid_ddr_wrapper", (
                "test_out_of_window_isolation_and_err_unmapped",
                "test_large_139kib_ddr_proof_with_stalls_and_latencies",
                "test_fence_orders_posted_ddr_writes_across_banks",
                "test_multibank_dirty_mask_auto_drain_before_bram_and_mailbox_writes",
                "test_hps_cache_ctrl_while_held_and_running_plus_stalled_ddr_restart",
                "test_ddr_atomics_auto_drain_mmio_rejection_and_clint_rdtime",
                "test_zicbom_ddr3_coherence_clean_inval_flush_cbie_and_mmio_faults",
                "test_zicboz_ddr3_l1_hit_miss_bram_and_mmio_faults",
                "test_pause_does_not_drain_dirty_ddr_banks_unlike_fence",
                "test_fence_i_self_modifying_code_bram_and_ddr_with_l1_inval_and_bank_drain",
            )),
        ),
        # Opt-in vendor-IP suite: the saved GHRD system's dual-port on-chip
        # RAM (`onchip_memory2_0`) behind a simulation-only wrapper.  The
        # first source is the generated synthesis module (a platform-generate
        # byproduct), derived from the platform description above; the
        # wrapper lives with the benches (sim/ip/).  The vendor model
        # instantiates altera_mf `altsyncram`, so the suite runs under Questa
        # only (-L altera_mf_ver) and stays out of the smoke aliases.
        ip_tests=(
            IpTestConfig(
                test_module="test_ghrd_onchip_ram",
                dut="ghrd_onchip_ram_sim",
                # Generated vendor HDL first (the wrapper instantiates it).
                sources=(
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       f"/synthesis/submodules/{platform.baseline_system}"
                       "_onchip_memory2_0.v"),
                    _P("sim/ip/ghrd_onchip_ram_sim.sv"),
                ),
                vsim_libs=("altera_mf_ver",),
            ),
            IpTestConfig(
                test_module="test_ghrd_clock_crosser_reset",
                dut="ghrd_clock_crosser_sim",
                # Generated handshake clock crosser + its synchronizer module.
                sources=(
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_handshake_clock_crosser.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_clock_crosser.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_pipeline_base.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_std_synchronizer_nocut.v"),
                    _P("sim/ip/ghrd_clock_crosser_sim.sv"),
                ),
            ),
            IpTestConfig(
                test_module="test_ingrid_restart_torture",
                dut="ingrid_restart_qsys_sim",
                # Real QSys-generated soc_system_mm_interconnect_0 (with its 4
                # handshake clock crossers) + altera_irq_clock_crosser + Spade
                # core/peripherals + 32 KiB dual-port BRAM & DDR models (Verilator & Questa).
                sources=(
                    _P("build/generated/ingrid_mbox_map_pkg.sv"),
                    _P("build/generated/ingrid_uart_map_pkg.sv"),
                    _P("build/generated/ingrid_clint_map_pkg.sv"),
                    _P("build/generated/ingrid_bringup_map_pkg.sv"),
                    _P("build/generated/ingrid_cache_ctrl_map_pkg.sv"),
                    _P("build/generated/ingrid_hdmi_map_pkg.sv"),
                    _P("build/spade.sv"),
                    _P("platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv"),
                    _P("platform/ghrd/ip/ingrid_bringup/ingrid_bringup.sv"),
                    _P("platform/ghrd/ip/ingrid_cache_ctrl/ingrid_cache_ctrl.sv"),
                    _P("platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox.sv"),
                    _P("platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv"),
                    _P("platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv"),
                    _P("platform/ghrd/ip/ingrid_plic/ingrid_plic_wrapper.sv"),
                    _P("platform/ghrd/ip/ingrid_hdmi/ingrid_hdmi_wrapper.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_std_synchronizer_nocut.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_irq_clock_crosser.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_sc_fifo.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_pipeline_base.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_pipeline_stage.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_clock_crosser.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_avalon_st_handshake_clock_crosser.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_address_alignment.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_arbitrator.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_burst_adapter_13_1.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_burst_adapter_new.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_burst_adapter_uncmpr.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_burst_adapter.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_burst_uncompressor.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_master_agent.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_master_translator.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_slave_agent.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_slave_translator.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/altera_merlin_width_adapter.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_avalon_st_adapter_error_adapter_0.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_avalon_st_adapter.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_avalon_st_adapter_006_error_adapter_0.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_avalon_st_adapter_006.v"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_cmd_demux.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_cmd_mux.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_router.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_router_001.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_router_007.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_rsp_demux.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_rsp_demux_001.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0_rsp_mux.sv"),
                    _P(f"{platform.baseline_build_dir}/{platform.baseline_system}"
                       "/synthesis/submodules/soc_system_mm_interconnect_0.v"),
                    _P("sim/bringup/ingrid_restart_qsys_sim.sv"),
                ),
                simulators=("verilator", "questa"),
                quartus_ip_sources=(
                    _P("ip/altera/primitives/altera_std_synchronizer/altera_std_synchronizer.v"),
                    _P("ip/altera/primitives/altera_std_synchronizer/altera_std_synchronizer_bundle.v"),
                ),
                extra_inputs=(
                    _P("build/sw/bootloader/bootloader.bin"),
                    _P("build/sw/payload/payload.bin"),
                    _P("build/generated/ingrid_platform.json"),
                ),
                alias_stem="test-restart-torture",
            ),
        ),
    )

    # --------------------------------------------------------------------
    # ARCHIVED opt-in comparison GHRD build: the archived hand-written
    # SystemVerilog twin replaces the generated Spade core HDL. Everything
    # else (device, Qsys system, wrapper, constraints, settings) is the
    # staged baseline copy, so post-fit timing differences come from the core
    # implementation only. This variant is never part of the default `soc`
    # build and exists only for the historical Fmax comparison in docs/16.
    # The archived twin fileset above is the single source of the ordered
    # file list; the Quartus-only alias module (which supplies the
    # component-boundary module name `ingrid_spade_core` that the shared
    # wrapper instantiates) is appended here. The build stages it as
    # `spade.quartus.sv`, which the component hw.tcl picks up ahead of the
    # generated Spade copy.
    # --------------------------------------------------------------------
    archive_sv_core_override_sources = (
        *(source for source in filesets["archive_spade_sv_core"].files),
        _P("rtl/archive/spade_sv/ingrid_sv_quartus_alias.sv"),
    )
    platform_archive_sv = PlatformDesignerConfig(
        script=platform.script,
        system_name=platform.system_name,
        command_dir=platform.command_dir,
        build_dir=_P("build/ghrd-archive-sv"),
        baseline_source_dir=platform.baseline_source_dir,
        baseline_build_dir=_P("build/ghrd-archive-sv"),
        baseline_project=platform.baseline_project,
        baseline_system=platform.baseline_system,
        baseline_sources=platform.baseline_sources,
        # Same generated component inputs (mailbox register-map package) as
        # the baseline: the staged system file is byte-identical.
        extra_staged=platform.extra_staged,
        core_override_verilog=_P("build/archive_sv_core/spade.quartus.sv"),
        core_override_sources=archive_sv_core_override_sources,
    )

    # --------------------------------------------------------------------
    # Root Swim/Spade project (spade sources under src/, output build/spade.sv).
    # --------------------------------------------------------------------
    spade = SpadeConfig(
        project_dir=_P("."),
        swim_config=_P("swim.toml"),
        compiler_lock=_P("swim.lock"),
        sources=(
            _P("src/main.spade"),
            _P("src/adv7513_i2c.spade"),
            _P("src/alu.spade"),
            _P("src/avalon_mm.spade"),
            _P("src/bitmanip.spade"),
            _P("src/cache_l1_v0.spade"),
            _P("src/clint.spade"),
            _P("src/common.spade"),
            _P("src/csr.spade"),
            _P("src/decode.spade"),
            _P("src/decompress.spade"),
            _P("src/divider.spade"),
            _P("src/hdmi_ctrl.spade"),
            _P("src/hdmi_font.spade"),
            _P("src/hdmi_pixel_gen.spade"),
            _P("src/hdmi_timing.spade"),
            _P("src/memory_unit.spade"),
            _P("src/mmu.spade"),
            _P("src/multiplier.spade"),
            _P("src/plic.spade"),
            _P("src/pmp.spade"),
            _P("src/regfile.spade"),
            _P("src/timer.spade"),
            _P("src/uart.spade"),
            _P("src/util.spade"),
        ),
        generated_verilog=_P("build/spade.sv"),
        quartus_verilog=_P("build/spade.quartus.sv"),
        # Content-committed snapshot of build/spade.sv for the Platform
        # Designer dependency: Swim rewrites its output and swim.lock on
        # every invocation even when it reports "up to date", so a direct
        # dependency on build/spade.sv would re-run the whole GHRD
        # generation + Quartus compile on every invocation.
        committed_verilog=_P("build/spade.sv.committed"),
        top="ingrid_spade_core",
    )

    # --------------------------------------------------------------------
    # RV32I bare-metal Zig hello firmware (QEMU virt smoke; ELF/dis/bin/hex).
    # The legacy C-toolchain labels are retained as descriptive values in the
    # project description; compilation policy is zig target/cpu/optimize.
    # --------------------------------------------------------------------
    hello = ZigImageConfig(
        name="hello",
        artifact="hello",
        source=_P("sw/hello/hello.zig"),
        linker_script=_P("sw/hello/link.ld"),
        build_dir=_P("sw/hello/build"),
        target="riscv32-freestanding",
        cpu="baseline_rv32-c-m-a-f-d-zaamo-zalrsc-zca-zmmul",
        optimize="ReleaseSmall",
        bin2hex=_P("sw/tools/bin2hex.py"),
        audit_kind="hello",
        region_name="ram",
        region_base=0x80000000,
        region_size=0x4000000,
        hex_format="readmemh",
        hex_word_bytes=4,
        hex_base="0x80000000",
        emit_hex=True,
        march="rv32i_zicsr",
        mabi="ilp32",
        cflags=(
            "-O2",
            "-ffreestanding",
            "-fno-builtin",
            "-nostdlib",
            "-Wall",
            "-Wextra",
            "-g",
            "-mcmodel=medany",
            "-ffunction-sections",
            "-fdata-sections",
        ),
        ldflags=("-Wl,--gc-sections,--no-warn-rwx-segments",),
    )

    # --------------------------------------------------------------------
    # RV64I bare-metal Zig bring-up program linked at byte address 0.
    # --------------------------------------------------------------------
    rv64_bringup = ZigImageConfig(
        name="rv64-bringup",
        artifact="program",
        source=_P("sw/rv64-bringup/bringup.zig"),
        linker_script=_P("sw/rv64-bringup/link.ld"),
        build_dir=_P("build/sw/rv64-bringup"),
        target="riscv64-freestanding",
        cpu="baseline_rv64-c-m-a-f-d-zaamo-zalrsc-zca-zmmul",
        optimize="ReleaseSmall",
        bin2hex=_P("sw/tools/bin2hex.py"),
        library_root=_P("sw/zig/firmware.zig"),
        library_sources=zig_library_sources,
        generated_inputs=(
            _P("build/generated/ingrid_platform.zig"),
            _P("build/generated/ingrid_platform.json"),
        ),
        audit_kind="bringup",
        region_name="bram",
        region_base=platform_map.bram.base,
        region_size=platform_map.bram.size,
        emit_hex=False,
        march="rv64i",
        mabi="lp64",
        cflags=("-nostdlib", "-nostartfiles", "-ffreestanding", "-Wall", "-Wextra"),
        ldflags=("-Wl,--no-relax", "-Wl,--no-warn-rwx-segments"),
    )

    # --------------------------------------------------------------------
    # Rust HPS workspace library/CLI (root Cargo workspace, ARM Cortex-A9).
    # --------------------------------------------------------------------
    hps = HpsToolConfig(
        manifest=_P("Cargo.toml"),
        lockfile=_P("Cargo.lock"),
        target="armv7-unknown-linux-musleabihf",
        sources=(
            _P("hps/ingrid-hps/Cargo.toml"),
            _P("hps/ingrid-hps/build.rs"),
            _P("hps/ingrid-hps/src/async_ipc.rs"),
            _P("hps/ingrid-hps/src/backend.rs"),
            _P("hps/ingrid-hps/src/config.rs"),
            _P("hps/ingrid-hps/src/error.rs"),
            _P("hps/ingrid-hps/src/ghrd.rs"),
            _P("hps/ingrid-hps/src/hps.rs"),
            _P("hps/ingrid-hps/src/irq.rs"),
            _P("hps/ingrid-hps/src/lib.rs"),
            _P("hps/ingrid-hps/src/linux/dev_mem.rs"),
            _P("hps/ingrid-hps/src/linux/fpga_manager.rs"),
            _P("hps/ingrid-hps/src/linux/mod.rs"),
            _P("hps/ingrid-hps/src/linux/uio.rs"),
            _P("hps/ingrid-hps/src/mapping.rs"),
            _P("hps/ingrid-hps/src/mmio.rs"),
            _P("hps/ingrid-hps/src/protocol/boot.rs"),
            _P("hps/ingrid-hps/src/protocol/bram.rs"),
            _P("hps/ingrid-hps/src/protocol/cache_ctrl.rs"),
            _P("hps/ingrid-hps/src/protocol/ddr.rs"),
            _P("hps/ingrid-hps/src/protocol/ipc.rs"),
            _P("hps/ingrid-hps/src/protocol/m2s.rs"),
            _P("hps/ingrid-hps/src/protocol/mailbox.rs"),
            _P("hps/ingrid-hps/src/protocol/mod.rs"),
            _P("hps/ingrid-hps/src/sim/backend.rs"),
            _P("hps/ingrid-hps/src/sim/mod.rs"),
            _P("hps/ingrid-hps/src/sim/protocol.rs"),
            _P("hps/ingrid-hps/src/tests.rs"),
            _P("hps/cli/Cargo.toml"),
            _P("hps/cli/src/main.rs"),
            _P(".cargo/config.toml"),
        ),
        generated_inputs=(_P("build/generated/ingrid_platform.rs"),),
        out=_P("build/hps/ingrid-hps"),
        cargo_dir=_P("build/hps/cargo"),
        test_stamp=_P("build/test/hps-rust.stamp"),
    )

    # --------------------------------------------------------------------
    # Standalone Verilator fabric simulator + C++20 lint + Rust HPS E2E tests.
    # CMake (Ninja) + Conan 2 stay hidden behind the top-level Ninja graph.
    # --------------------------------------------------------------------
    hps_sim = HpsSimConfig(
        fileset="ingrid_fabric_sim_top",
        top_module="ingrid_fabric_sim_top",
        source_dir=_P("sim/verilator"),
        cmake_lists=_P("sim/verilator/CMakeLists.txt"),
        conanfile=_P("sim/verilator/conanfile.txt"),
        conan_lock=_P("sim/verilator/conan.lock"),
        cpp_sources=(_P("sim/verilator/ingrid_fabric_sim.cpp"),),
        cpp_headers=(_P("sim/verilator/sim_protocol.hpp"),),
        generated_headers=(_P("build/generated/ingrid_platform.h"),),
        generated_dir=_P("build/generated"),
        build_dir=_P("build/sim/verilator-hps"),
        cmake_dir=_P("build/sim/verilator-hps/cmake"),
        binary=_P("build/sim/verilator-hps/ingrid_fabric_sim"),
        compile_commands=_P("build/sim/verilator-hps/compile_commands.json"),
        cmake_target="ingrid_fabric_sim",
        test_stamp=_P("build/test/hps-sim-e2e.stamp"),
        test_targets=(
            ("ingrid-hps", "verilator_e2e"),
            ("ingrid-hps-cli", "verilator_cli_e2e"),
        ),
        test_sources=(
            _P("hps/ingrid-hps/tests/verilator_e2e.rs"),
            _P("hps/cli/tests/verilator_cli_e2e.rs"),
        ),
        firmware_inputs=(
            bootloader.bin,
            payload.bin,
            uart_payload.bin,
            ddr_proof.bin,
            ingrid_kernel.bin,
            *(
                (ingrid_kernel.opensbi_bin,)
                if ingrid_kernel.opensbi_bin is not None
                else ()
            ),
            _P("build/opensbi/fw_jump.bin"),
            _P("build/generated/ingrid.dtb"),
        ),
        extra_test_inputs=(_P("build/generated/ingrid_platform.json"),),
        # Opt-in Spike (riscv-isa-sim / libriscv) tandem lockstep addon. Built
        # into a separate directory from the identical sources; discovery and
        # installation live in pybuild/tools/spec.py (ToolId.SPIKE) and
        # toolchain/install-spike.sh.
        cosim=HpsSimCosimConfig(
            build_dir=_P("build/sim/verilator-hps-cosim"),
            cmake_dir=_P("build/sim/verilator-hps-cosim/cmake"),
            binary=_P("build/sim/verilator-hps-cosim/ingrid_fabric_sim"),
            compile_commands=_P("build/sim/verilator-hps-cosim/compile_commands.json"),
            test_stamp=_P("build/test/hps-sim-cosim-e2e.stamp"),
            cpp_sources=(_P("sim/verilator/spike_cosim.cpp"),),
            cpp_headers=(_P("sim/verilator/spike_cosim.hpp"),),
            install_script=_P("toolchain/install-spike.sh"),
        ),
    )

    # --------------------------------------------------------------------
    # U-Boot/Linux source builds (all pins resolved; sources below).
    # --------------------------------------------------------------------
    linux = LinuxFlowConfig(
        uboot_defconfig="socfpga_de10_nano_defconfig",
        uboot_target="u-boot-with-spl.sfp",
        uboot_config_fragment=_P("image/uboot-fragment.config"),
        uboot_source_patch=_P("image/uboot-fix-dead-socfpga-guard.patch"),
        uboot_hps_patch=_P("image/uboot-de10-nano-hps.patch"),
        cross_prefix="arm-linux-gnueabihf-",  # provided by the container
        kernel_defconfig="socfpga_defconfig",
        kernel_config_fragment=_P("image/kernel-fragment.config"),
        kernel_source_patch=_P("image/kernel-de10-nano-platform.patch"),
        kernel_serial_patch=_P("image/kernel-serial-console.patch"),
        kernel_uio_patch=_P("image/kernel-de10-nano-uio-bram.patch"),
        kernel_uio_mbox_patch=_P("image/kernel-de10-nano-uio-mbox.patch"),
        kernel_uio_mbox_irq_patch=_P("image/kernel-de10-nano-uio-mbox-irq.patch"),
        kernel_ddr_cache_patch=_P("image/kernel-de10-nano-ddr-cache.patch"),
        kernel_dtb="socfpga_cyclone5_de10nano.dtb",  # kernel-built name
        uboot_build_dir=_P("build/uboot"),
        kernel_build_dir=_P("build/linux"),
        modules_dir=_P("build/rootfs/modules"),  # staging
    )

    # --------------------------------------------------------------------
    # Source-built SD image (pinned Debian snapshot; verified pins).
    # --------------------------------------------------------------------
    image = ImageConfig(
        layout=ImageLayout(
            label="dos",  # the BootROM parses an MBR, not GPT
            image_size_mib=4096,
            partitions=(
                PartitionSpec(
                    1, PartitionType.A2, 4, "raw",
                    "raw SPL+U-Boot boot image for the SoC BootROM (u-boot-with-spl.sfp)",
                ),
                PartitionSpec(
                    2, PartitionType.FAT32_LBA, 128, "vfat",
                    "boot files: zImage, DTB, boot.scr (U-Boot distro scan order: after p1)",
                ),
                PartitionSpec(
                    3, PartitionType.LINUX, 0, "ext4",  # 0 = remainder of the image
                    "Debian rootfs",
                ),
            ),
            # U-Boot v2026.07 CONFIG_ENV_OFFSET: inside the MBR gap, so p1
            # must not start before sector 2048.
            uboot_env_offset=0x4400,
        ),
        # Verified: snapshot.debian.org run with dists/trixie/Release ->
        # Debian 13.8, armhf in Architectures.
        debian=DebianPin(
            codename="trixie",
            release_version="13.8",
            snapshot_timestamp="20261218T204649Z",
            components=("main", "contrib", "non-free-firmware"),
            runtime_suite="trixie",
            runtime_mirror="https://deb.debian.org/debian",
        ),
        # Explicit, minimal headless Debian selection (auditable from this
        # description alone).
        packages=PackageList(
            essential=True,
            packages=(
                # PID 1 + boot chain (the board boots straight into the rootfs)
                "systemd-sysv",
                # SSH plus serial login for bring-up and recovery.
                "openssh-server",
                "login",
                # package management on the running board; the image build
                # itself is pinned separately to the Debian snapshot above.
                "apt",
                # Debian 13 splits this resolver out of the systemd Essential
                # closure. networkd supplies DHCP DNS to resolved, which
                # serves /etc/resolv.conf.
                "systemd-resolved",
                # Runtime APT sources use HTTPS; install Debian's trust store
                # explicitly.
                "ca-certificates",
                # networking
                "iproute2",
                "iputils-ping",
                # boot maintenance
                "kmod",  # modprobe/depmod on the target
                "e2fsprogs",  # fsck for the ext4 rootfs
                # grow p3 to the actual SD-card size on first boot; resize2fs
                # then makes the newly available ext4 capacity usable.
                "cloud-guest-utils",
                # FPGA bring-up tools (devmem/hexdump via busybox, I2C, DT
                # overlays)
                "busybox",
                "i2c-tools",
                "device-tree-compiler",
                "u-boot-tools",  # mkimage on the target for overlay/script work
                # usability
                "less",
            ),
        ),
        boot=BootConfig(
            hostname="ingrid-de10",
            console="ttyS0,115200",
            extra_bootargs="earlycon uio_pdrv_genirq.of_id=uio_pdrv_genirq",
            root_device="/dev/mmcblk0p3",
            boot_partition="0:2",  # mmc 0, MBR partition 2 (FAT)
            # zImage must load in RAM's first 128 MiB for AUTO_ZRELADDR
            kernel_addr="0x01000000",
            fdt_addr="0x18000000",
            kernel_image="zImage",
            fdt_file="socfpga_cyclone5_de10nano.dtb",  # kernel-built DTB name
            boot_script="boot.scr",
            fpga_rbf_file="soc_system.rbf",
            fpga_load_addr="0x02200000",
            enable_fpga_bridges=True,
        ),
        container_name="ingrid-image",
        containerfile=_P("toolchain/Containerfile.image"),
        include_fpga_rbf=False,
    )

    # --------------------------------------------------------------------
    # Pinned source checkouts (fetched only by `ingrid sources fetch`).
    # --------------------------------------------------------------------
    uboot = SourceCheckout(
        name="uboot",
        repo="https://github.com/u-boot/u-boot.git",
        # Upstream v2026.07 tag, verified against the tag object. DE10-Nano
        # support verified in-tree: configs/socfpga_de10_nano_defconfig,
        # board/terasic/de10-nano/qts/*, arch/arm/dts/socfpga_cyclone5_de10_nano.dts.
        ref=commit_ref("ece349ade2973e220f524ce59e59711cc919263f"),
        tag="v2026.07",
        dest=_P("build/src/u-boot"),
        description="U-Boot + SPL for the DE10-Nano HPS (socfpga_de10_nano_defconfig)",
    )
    linux_source = SourceCheckout(
        name="linux",
        repo="https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git",
        # Mainline stable v6.18.68 -- the current LTS point release on
        # kernel.org at the time of pinning; verified via the stable
        # repository (tag v6.18.68). The commit is the pin.
        ref=commit_ref("a3c82e3f4eda6662daba4bc5b67b4078cc76aa60"),
        tag="v6.18.68",
        dest=_P("build/src/linux"),
        description="Linux 6.18 LTS with mainline Cyclone V SoC support (socfpga_defconfig)",
        mirror_env="INGRID_LINUX_MIRROR",
        shallow=False,  # worktree from the local mirror carries full history
    )

    opensbi_source = SourceCheckout(
        name="opensbi",
        repo="https://github.com/riscv-software-src/opensbi.git",
        # Upstream v1.6 tag, verified against the annotated tag object.
        ref=commit_ref("bd613dd92113f683052acfb23d9dc8ba60029e0a"),
        tag="v1.6",
        dest=_P("build/src/opensbi"),
        description="OpenSBI v1.6 M-mode SBI v2.0 firmware (platform/generic + Ingrid FDT drivers)",
    )
    opensbi = OpenSbiConfig(
        source_name="opensbi",
        overlay_dir=_P("platform/opensbi"),
        build_script=_P("platform/opensbi/build_opensbi.py"),
        audit_script=_P("platform/opensbi/audit_opensbi.py"),
        patch_file=_P("platform/opensbi/opensbi-ingrid-kbuild.patch"),
        defconfig=_P("platform/opensbi/configs/ingrid_defconfig"),
        drivers=(
            _P("platform/opensbi/drivers/fdt_serial_ingrid.c"),
            _P("platform/opensbi/drivers/fdt_timer_ingrid.c"),
            _P("platform/opensbi/drivers/fdt_ipi_ingrid.c"),
            _P("platform/opensbi/drivers/fdt_reset_ingrid.c"),
        ),
        build_dir=_P("build/opensbi"),
        dts=_P("build/generated/ingrid.dts"),
        dtb=_P("build/generated/ingrid.dtb"),
        fw_text_start=platform_map.opensbi_fw_text_start,
        fw_jump_addr=platform_map.opensbi_jump_addr,
        fw_jump_fdt_addr=platform_map.opensbi_dtb_addr,
        platform_isa="rv64imac_zicsr_zifencei",
    )

    buildroot_source = SourceCheckout(
        name="buildroot",
        repo="https://github.com/buildroot/buildroot.git",
        # Upstream 2026.02.3 LTS tag, verified against the peeled commit object.
        ref=commit_ref("679b9ead7620bbf193620d1ebf56f53c1764d37a"),
        tag="2026.02.3",
        dest=_P("build/src/buildroot"),
        description="Buildroot 2026.02.3 LTS for minimal RV64IMAC soft-float Linux 6.12 + BusyBox initramfs",
    )
    linux_rv64 = LinuxRv64Config(
        source_name="buildroot",
        external_dir=_P("platform/linux-rv64"),
        defconfig="ingrid_rv64imac_defconfig",
        build_script=_P("platform/linux-rv64/build_linux_rv64.py"),
        dts_script=_P("platform/linux-rv64/gen_linux_dts.py"),
        audit_script=_P("platform/linux-rv64/audit_linux_rv64.py"),
        inputs=(
            _P("platform/linux-rv64/external.desc"),
            _P("platform/linux-rv64/external.mk"),
            _P("platform/linux-rv64/Config.in"),
            _P("platform/linux-rv64/configs/ingrid_rv64imac_defconfig"),
            _P("platform/linux-rv64/board/ingrid/linux-6.12.config"),
            _P("platform/linux-rv64/board/ingrid/patches/linux/0001-tty-serial-add-ingrid-uart.patch"),
            _P("platform/linux-rv64/board/ingrid/rootfs_overlay/init"),
            _P("platform/linux-rv64/board/ingrid/rootfs_overlay/etc/profile"),
        ),
        build_dir=_P("build/linux-rv64"),
        dl_dir=_P("build/linux-rv64/dl"),
        jump_addr=platform_map.opensbi_jump_addr,
        ddr_end=platform_map.ddr_core.end,
        max_image_bytes=16 * 1024 * 1024,
    )

    return ProjectConfig(
        root=root,
        name="ingrid_soc_reborn",
        board=board,
        filesets=filesets,
        maps=maps,
        platform_map=platform_map,
        bootloader=bootloader,
        payload=payload,
        uart_payload=uart_payload,
        umode_payload=umode_payload,
        lint_filesets=("ingrid_core", "ingrid_memory"),
        quartus=quartus,
        platform=platform,
        platform_archive_sv=platform_archive_sv,
        kernel=ingrid_kernel,
        uart_rx_probe=uart_rx_probe,
        ddr_proof=ddr_proof,
        opensbi=opensbi,
        linux_rv64=linux_rv64,
        sim=sim,
        hello=hello,
        rv64_bringup=rv64_bringup,
        hps=hps,
        hps_sim=hps_sim,
        spade=spade,
        linux=linux,
        image=image,
        sources=(uboot, linux_source, opensbi_source, buildroot_source),
        decisions=ALL_DECISIONS,
    )
