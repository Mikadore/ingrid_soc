"""Host checks for the UART / combined external IRQ / QSys integration."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from pybuild.config.project import load_project

REPO_ROOT = Path(__file__).resolve().parents[1]
QSYS = REPO_ROOT / "platform/ghrd/soc_system.qsys"
CORE_HW = REPO_ROOT / "platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_hw.tcl"
CORE_WRAPPER = REPO_ROOT / "platform/ghrd/ip/ingrid_spade_core/ingrid_spade_core_wrapper.sv"
MBOX_HW = REPO_ROOT / "platform/ghrd/ip/ingrid_mailbox/ingrid_mailbox_hw.tcl"
UART_HW = REPO_ROOT / "platform/ghrd/ip/ingrid_uart/ingrid_uart_hw.tcl"
UART_WRAPPER = REPO_ROOT / "platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv"
GHRD_TOP = REPO_ROOT / "platform/ghrd/DE10_NANO_SoC_GHRD.v"
GHRD_QSF = REPO_ROOT / "platform/ghrd/DE10_NANO_SoC_GHRD.qsf"
GHRD_SDC = REPO_ROOT / "platform/ghrd/DE10_NANO_SOC_GHRD.sdc"


@pytest.fixture(scope="module")
def project():
    return load_project(REPO_ROOT)


def _qsys_connections(text: str) -> list[dict[str, str | None]]:
    connections = []
    for match in re.finditer(
        r"<connection\b([^>]*?)(?:/>|>(.*?)</connection>)", text, re.S
    ):
        attrs = match.group(1)
        body = match.group(2) or ""
        def get(attr: str):
            found = re.search(rf'{attr}="([^"]+)"', attrs)
            return found.group(1) if found else None
        def param(name: str):
            found = re.search(
                rf'<parameter name="{name}" value="([^"]+)"', body
            )
            return found.group(1) if found else None
        connections.append({
            "kind": get("kind"),
            "start": get("start"),
            "end": get("end"),
            "baseAddress": param("baseAddress"),
            "irqNumber": param("irqNumber"),
        })
    return connections


def _find_connection(connections, kind, start, end):
    matches = [
        c for c in connections
        if c["kind"] == kind and c["start"] == start and c["end"] == end
    ]
    assert len(matches) == 1, (
        f"expected exactly one {kind} connection {start} -> {end}, got {matches}"
    )
    return matches[0]


class TestQsysUartIntegration:
    def test_uart_window_and_clock_reset_wiring(self, project) -> None:
        pm = project.platform_map
        qsys = QSYS.read_text()
        assert '<module name="ingrid_uart" kind="ingrid_uart"' in qsys or (
            '<module\n   name="ingrid_uart"\n   kind="ingrid_uart"' in qsys
        )
        crosser = re.search(
            r'<module\s+name="mailbox_irq_crosser".*?</module>', qsys, re.S
        )
        assert crosser is not None
        assert 'kind="altera_irq_clock_crosser"' in crosser.group(0)
        assert '<parameter name="IRQ_WIDTH" value="1" />' in crosser.group(0)

        connections = _qsys_connections(qsys)
        core_uart = _find_connection(
            connections, "avalon", "ingrid_spade_core.avm", "ingrid_uart.s0"
        )
        assert int(core_uart["baseAddress"], 0) == pm.uart_core_base == 0x20100
        assert any(
            c["kind"] == "avalon"
            and c["start"] == "ingrid_spade_core.avm"
            and c["end"] == "onchip_memory2_0.s2"
            and c["baseAddress"] == "0x0000"
            for c in connections
        )
        assert any(
            c["kind"] == "avalon"
            and c["start"] == "ingrid_spade_core.avm"
            and c["end"] == "ingrid_mailbox.s0"
            and c["baseAddress"] == "0x00020000"
            for c in connections
        )

        # UART runs on the 40 MHz core clock/reset; the mailbox crosses
        # 50 -> 40 MHz through the IRQ clock crosser.
        for kind, start, end in (
            ("clock", "core_pll.outclk0", "ingrid_uart.clk"),
            ("reset", "core_reset_controller.reset_out", "ingrid_uart.reset"),
            ("clock", "clk_0.clk", "mailbox_irq_crosser.receiver_clk"),
            ("reset", "clk_0.clk_reset", "mailbox_irq_crosser.receiver_clk_reset"),
            ("clock", "core_pll.outclk0", "mailbox_irq_crosser.sender_clk"),
            (
                "reset",
                "core_reset_controller.reset_out",
                "mailbox_irq_crosser.sender_clk_reset",
            ),
        ):
            _find_connection(connections, kind, start, end)

        # Serial conduit exported for the fabric top-level pins.
        assert (
            '<interface name="uart" internal="ingrid_uart.serial" '
            'type="conduit" dir="end" />' in qsys
        )

    def test_interrupt_vector_and_single_cdc_owner(self) -> None:
        connections = _qsys_connections(QSYS.read_text())
        uart_irq = _find_connection(
            connections,
            "interrupt",
            "ingrid_plic.irq_receiver",
            "ingrid_uart.irq_sender",
        )
        assert uart_irq["irqNumber"] == "1"
        mbox_irq = _find_connection(
            connections,
            "interrupt",
            "ingrid_plic.irq_receiver",
            "mailbox_irq_crosser.sender",
        )
        assert mbox_irq["irqNumber"] == "0"
        crosser_in = _find_connection(
            connections,
            "interrupt",
            "mailbox_irq_crosser.receiver",
            "ingrid_mailbox.irq",
        )
        assert crosser_in["irqNumber"] == "0"
        _find_connection(
            connections,
            "conduit",
            "ingrid_plic.irq_m_external",
            "ingrid_spade_core.irq_m_external",
        )
        _find_connection(
            connections,
            "conduit",
            "ingrid_plic.irq_s_external",
            "ingrid_spade_core.irq_s_external",
        )
        # The old conduit connection must be gone; no second CDC path exists.
        assert not any(
            c["kind"] == "conduit" and c["end"] == "ingrid_spade_core.irq"
            for c in connections
        )

        core_hw = CORE_HW.read_text()
        assert "add_interface irq_m_external conduit end" in core_hw
        assert "add_interface irq_s_external conduit end" in core_hw
        assert "add_interface irq conduit" not in core_hw

        mailbox_hw = MBOX_HW.read_text()
        assert "add_interface irq interrupt end" in mailbox_hw
        assert "set_interface_property irq associatedClock clk" in mailbox_hw
        assert "set_interface_property irq associatedReset reset" in mailbox_hw

        wrapper = CORE_WRAPPER.read_text()
        assert re.search(r"input\s+wire\s+logic\s+irq_m_external,", wrapper)
        assert re.search(r"input\s+wire\s+logic\s+irq_s_external,", wrapper)
        assert ".irq_m_external    (irq_m_external)," in wrapper
        assert ".irq_s_external    (irq_s_external)," in wrapper
        assert "irq_meta" not in wrapper
        assert "irq_sync" not in wrapper
        # Timer and software interrupts arrive synchronously from ingrid_clint
        # in the same core domain (no wrapper CDC flops).
        assert "irq_timer_meta" not in wrapper
        assert ".irq_timer         (irq_timer)," in wrapper
        assert ".irq_software      (irq_software)," in wrapper

        sdc = GHRD_SDC.read_text()
        assert "set_false_path -from $ingrid_clk50 -to [get_registers {*mailbox_irq_crosser*}]" in sdc
        assert "ingrid_spade_core_wrapper*irq_meta*" not in sdc
        assert "ingrid_spade_core_wrapper*irq_timer_meta*" not in sdc

    def test_uart_component_metadata_and_wrapper(self) -> None:
        hw = UART_HW.read_text()
        assert "add_interface s0 avalon end" in hw
        assert "set_interface_property s0 addressUnits SYMBOLS" in hw
        assert "set_interface_property s0 explicitAddressSpan 256" in hw
        assert "add_interface_port s0 s_address address Input 8" in hw
        assert "set_interface_property s0 readLatency 0" in hw
        assert "add_interface_port s0 s_readdatavalid readdatavalid Output 1" in hw
        assert "add_interface irq_sender interrupt end" in hw
        assert "set_interface_property irq_sender associatedClock clk" in hw
        assert "add_interface serial conduit end" in hw
        assert "add_fileset_file ingrid_uart_map_pkg.sv" in hw
        assert "add_fileset_file ingrid_uart_wrapper.sv" in hw

        wrapper = UART_WRAPPER.read_text()
        assert "import ingrid_uart_map_pkg::*;" in wrapper
        assert "module ingrid_uart_wrapper" in wrapper
        assert "ingrid_uart u_ingrid_uart" in wrapper
        assert ".rst             (reset | soft_reset)," in wrapper
        assert "parameter logic [15:0] BAUD_DIVISOR = INGRID_UART_BAUD_DIVISOR" in wrapper
        assert ".baud_divisor    (BAUD_DIVISOR)," in wrapper
        assert ".irq_uart        (irq)" in wrapper

    def test_platform_config_stages_uart_component_inputs(self, project) -> None:
        sources = {str(p) for p in project.platform.baseline_sources}
        assert "platform/ghrd/ip/ingrid_uart/ingrid_uart_hw.tcl" in sources
        assert "platform/ghrd/ip/ingrid_uart/ingrid_uart_wrapper.sv" in sources
        staged = {(str(src), str(dest)) for src, dest in project.platform.extra_staged}
        assert (
            "build/generated/ingrid_uart_map_pkg.sv",
            "ip/ingrid_uart/ingrid_uart_map_pkg.sv",
        ) in staged
        assert "ingrid_uart" in project.filesets
        assert ("test_uart_avmm", "ingrid_uart") in project.sim.spade_tests
        assert ("test_ingrid_uart_irq", "ingrid_boot_slice_sim") in project.sim.spade_tests


class TestFabricUartBoardWiring:
    def test_top_level_conduit_and_pins_are_explicit(self) -> None:
        top = GHRD_TOP.read_text()
        assert "output              FABRIC_UART_TX" in top
        assert "input               FABRIC_UART_RX" in top
        assert ".uart_tx(FABRIC_UART_TX)" in top
        assert ".uart_rx(FABRIC_UART_RX)" in top
        # HPS UART remains dedicated to the onboard FT232R.
        assert ".hps_0_hps_io_hps_io_uart0_inst_RX(HPS_UART_RX)" in top
        assert ".hps_0_hps_io_hps_io_uart0_inst_TX(HPS_UART_TX)" in top

        qsf = GHRD_QSF.read_text()
        for line in (
            'set_instance_assignment -name IO_STANDARD "3.3-V LVTTL" -to FABRIC_UART_TX',
            'set_instance_assignment -name IO_STANDARD "3.3-V LVTTL" -to FABRIC_UART_RX',
            "set_instance_assignment -name WEAK_PULL_UP_RESISTOR ON -to FABRIC_UART_RX",
            "set_location_assignment PIN_AG13 -to FABRIC_UART_TX",
            "set_location_assignment PIN_AG10 -to FABRIC_UART_RX",
            'set_instance_assignment -name IO_STANDARD "3.3-V LVTTL" -to HPS_UART_RX',
            'set_instance_assignment -name IO_STANDARD "3.3-V LVTTL" -to HPS_UART_TX',
        ):
            assert line in qsf
        # Arduino D0/RX and D2 are the user's female-header connection.
        assert "Arduino_IO0" in qsf and "Arduino_IO2" in qsf
        assert "D0/RX" in qsf and "D2" in qsf
        assert "FT232R" in qsf

    def test_uart_contract_and_board_docs_exist(self) -> None:
        docs = REPO_ROOT / "docs/features/fabric-uart.md"
        assert docs.is_file()
        text = docs.read_text()
        assert "0x20100" in text
        assert "IRQ_PENDING" in text and "IRQ_CLEAR" in text
        assert "Arduino_IO0" in text and "PIN_AG13" in text
        assert "Arduino_IO2" in text and "PIN_AG10" in text
        assert "D0/RX" in text and "D2" in text
        assert "JP7" not in text
        assert "PIN_A22" in text and "PIN_B21" in text
        assert "J4" in text and "FT232R" in text
        assert "not" in text.lower() and "de10-nano" in text.lower()
