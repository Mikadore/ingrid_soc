"""Host checks for the CLINT (mtime/mtimecmp/msip) QSys and build integration."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from pybuild.config.project import load_project
from tests.test_uart_integration import _find_connection, _qsys_connections

REPO_ROOT = Path(__file__).resolve().parents[1]
QSYS = REPO_ROOT / "platform/ghrd/soc_system.qsys"
CORE_HW = REPO_ROOT / "platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_hw.tcl"
CORE_WRAPPER = REPO_ROOT / "platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv"
CLINT_HW = REPO_ROOT / "platform/ghrd/ip/ingrid_clint/ingrid_clint_hw.tcl"
CLINT_WRAPPER = REPO_ROOT / "platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv"


@pytest.fixture(scope="module")
def project():
    return load_project(REPO_ROOT)


class TestQsysClintIntegration:
    def test_clint_window_clock_reset_and_irq_wiring(self, project) -> None:
        pm = project.platform_map
        qsys = QSYS.read_text()
        assert '<module name="ingrid_clint" kind="ingrid_clint"' in qsys

        connections = _qsys_connections(qsys)
        core_clint = _find_connection(
            connections, "avalon", "ingrid_spade_core.avm", "ingrid_clint.s0"
        )
        assert int(core_clint["baseAddress"], 0) == pm.clint_core_base == 0x20200

        for kind, start, end in (
            ("clock", "core_pll.outclk0", "ingrid_clint.clk"),
            ("reset", "core_reset_controller.reset_out", "ingrid_clint.reset"),
            ("conduit", "ingrid_clint.irq_software", "ingrid_spade_core.irq_software"),
            ("conduit", "ingrid_clint.irq_timer", "ingrid_spade_core.irq_timer"),
        ):
            _find_connection(connections, kind, start, end)

        # CLINT is core-only: must not touch HPS bridges or HPS f2h_irq0.
        assert not any(
            c["start"].startswith("mm_bridge_0.") and c["end"].startswith("ingrid_clint.")
            for c in connections
        )
        assert not any(
            c["start"].startswith("hps_0.") and c["end"].startswith("ingrid_clint.")
            for c in connections
        )

    def test_clint_component_metadata_and_wrappers(self) -> None:
        hw = CLINT_HW.read_text()
        assert "add_interface s0 avalon end" in hw
        assert "set_interface_property s0 addressUnits SYMBOLS" in hw
        assert "set_interface_property s0 explicitAddressSpan 256" in hw
        assert "add_interface_port s0 s_address address Input 8" in hw
        assert "set_interface_property s0 readLatency 0" in hw
        assert "add_interface_port s0 s_readdatavalid readdatavalid Output 1" in hw
        assert "add_interface irq_software conduit end" in hw
        assert "add_interface irq_timer conduit end" in hw
        assert "add_fileset_file ingrid_clint_map_pkg.sv" in hw
        assert "add_fileset_file ingrid_clint_wrapper.sv" in hw

        wrapper = CLINT_WRAPPER.read_text()
        assert "module ingrid_clint_wrapper" in wrapper
        assert "ingrid_clint u_ingrid_clint" in wrapper
        assert ".irq_software    (irq_software)," in wrapper
        assert ".irq_timer       (irq_timer)" in wrapper

        core_hw = CORE_HW.read_text()
        assert "add_interface irq_software conduit end" in core_hw
        assert "add_interface irq_timer conduit end" in core_hw

        core_wrapper = CORE_WRAPPER.read_text()
        assert re.search(r"input\s+wire\s+logic\s+irq_software,", core_wrapper)
        assert re.search(r"input\s+wire\s+logic\s+irq_timer,", core_wrapper)
        assert ".irq_software      (irq_software)," in core_wrapper
        assert ".irq_timer         (irq_timer)," in core_wrapper

    def test_platform_config_stages_clint_component_inputs(self, project) -> None:
        sources = {str(p) for p in project.platform.baseline_sources}
        assert "platform/ghrd/ip/ingrid_clint/ingrid_clint_hw.tcl" in sources
        assert "platform/ghrd/ip/ingrid_clint/ingrid_clint_wrapper.sv" in sources
        staged = {(str(src), str(dest)) for src, dest in project.platform.extra_staged}
        assert (
            "build/generated/ingrid_clint_map_pkg.sv",
            "ip/ingrid_clint/ingrid_clint_map_pkg.sv",
        ) in staged
        assert "ingrid_clint" in project.filesets
        assert ("test_spade_clint", "ingrid_clint") in project.sim.spade_tests
        assert ("test_ingrid_clint_irq", "ingrid_boot_slice_sim") in project.sim.spade_tests
        assert (REPO_ROOT / "sw/zig/clint.zig").is_file()

    def test_clint_rtl_offsets_and_pll_tick_rate_match_platform_map(
        self, project, tmp_path: Path
    ) -> None:
        from pybuild.qsys_stage import patch_qsys_core_pll_mhz, stage_qsys

        pm = project.platform_map
        rtl = (REPO_ROOT / "src/clint.spade").read_text()
        assert f"word_offset == 0x{pm.clint_register('MSIP').offset:02x}u32" in rtl
        assert f"word_offset == 0x{pm.clint_register('MTIME').offset:02x}u32" in rtl
        assert f"word_offset == 0x{pm.clint_register('MTIMECMP').offset:02x}u32" in rtl

        qsys = QSYS.read_text()
        assert (
            f'<parameter name="gui_output_clock_frequency0" value="{pm.core_pll_mhz_str}" />'
            in qsys
        )

        # Staging patches core_pll.gui_output_clock_frequency0 to any target MHz
        # without touching the tracked template under platform/ghrd/.
        staged = stage_qsys(QSYS, tmp_path / "soc_system.qsys", core_pll_mhz="62.5")
        staged_text = staged.read_text()
        assert '<parameter name="gui_output_clock_frequency0" value="62.5" />' in staged_text
        assert QSYS.read_text() == qsys

        with pytest.raises(ValueError):
            patch_qsys_core_pll_mhz(qsys, "0")
        with pytest.raises(ValueError):
            patch_qsys_core_pll_mhz("<system></system>", "50.0")
