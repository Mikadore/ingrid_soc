from __future__ import annotations

from pathlib import Path

import pytest

from pybuild.quartus_ops import (
    main,
    render_fast_qpf,
    render_fast_qsf,
    stage_fast_project,
    verify_mif_update_log,
)


def test_stage_fast_project_writes_isolated_qpf_and_fast_qsf(tmp_path: Path) -> None:
    base_qsf = tmp_path / "DE10_NANO_SoC_GHRD.qsf"
    base_qsf.write_text(
        'set_global_assignment -name FAMILY "Cyclone V"\n'
        "set_global_assignment -name OPTIMIZE_MULTI_CORNER_TIMING ON\n",
        encoding="utf-8",
    )

    qpf, qsf = stage_fast_project(tmp_path, base_qsf, "DE10_NANO_SoC_GHRD_fast")

    assert qpf.name == "DE10_NANO_SoC_GHRD_fast.qpf"
    assert qsf.name == "DE10_NANO_SoC_GHRD_fast.qsf"
    assert 'PROJECT_REVISION = "DE10_NANO_SoC_GHRD_fast"' in qpf.read_text(encoding="utf-8")
    qsf_text = qsf.read_text(encoding="utf-8")
    assert 'FITTER_EFFORT "FAST FIT"' in qsf_text
    assert "PLACEMENT_EFFORT_MULTIPLIER 0.5" in qsf_text
    assert "ROUTER_EFFORT_MULTIPLIER 0.5" in qsf_text
    assert "OPTIMIZE_MULTI_CORNER_TIMING OFF" in qsf_text
    assert render_fast_qpf("rev") == 'QUARTUS_VERSION = "25.1"\nPROJECT_REVISION = "rev"\n'
    assert render_fast_qsf("a\n").startswith("a\n")


def test_verify_mif_update_log_accepts_processed_hex() -> None:
    log = (
        "Info (39024): Processed the following Memory Initialization File(s)\n"
        "    Info (39025): Processed Memory Initialization File /work/build/ghrd/soc_system_onchip_memory2_0.hex File: ...\n"
    )
    verify_mif_update_log(log, "soc_system_onchip_memory2_0.hex")


def test_verify_mif_update_log_rejects_warning_39023_skipped() -> None:
    log = (
        "Warning (39023): Can't find Memory Initialization File soc_system_onchip_memory2_0.hex -- skipped updates for this file\n"
        "Info (39024): Processed the following Memory Initialization File(s)\n"
        "    Info (39025): Processed Memory Initialization File /work/hps_AC_ROM.hex File: ...\n"
    )
    with pytest.raises(RuntimeError, match="Warning 39023"):
        verify_mif_update_log(log, "soc_system_onchip_memory2_0.hex")


def test_verify_mif_update_log_rejects_unmentioned_hex() -> None:
    log = (
        "Info (39024): Processed the following Memory Initialization File(s)\n"
        "    Info (39025): Processed Memory Initialization File /work/hps_AC_ROM.hex File: ...\n"
    )
    with pytest.raises(RuntimeError, match="did not report processing"):
        verify_mif_update_log(log, "soc_system_onchip_memory2_0.hex")


def test_update_mif_cli_fails_clearly_without_fitted_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main([
        "update-mif",
        "--quartus-sh", "/nonexistent/quartus_sh",
        "--project-dir", str(tmp_path),
        "--project", "DE10_NANO_SoC_GHRD",
        "--revision", "DE10_NANO_SoC_GHRD",
        "--expected-hex", "soc_system_onchip_memory2_0.hex",
        "--sof", str(tmp_path / "output_files" / "DE10_NANO_SoC_GHRD.sof"),
        "--stamp", str(tmp_path / "output_files" / "DE10_NANO_SoC_GHRD.mif-updated.stamp"),
    ])
    assert rc == 1
    assert "fitted database not found" in capsys.readouterr().err
