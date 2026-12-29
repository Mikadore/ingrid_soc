"""Unit tests for the deterministic SV-core bundle producer."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pybuild.sv_core_bundle import (
    BundleError,
    CORE_MODULE,
    RENAMED_CORE_MODULE,
    compose_bundle,
    main,
    rename_generated_core,
)


SAMPLE = """\
`default_nettype none
module ingrid_spade_core (
    input clk,
    output [31:0] avm_address
);
  logic \\std::cdc::sync2 ;
endmodule

module ingrid_uart (
    input clk
);
endmodule

module ingrid_clint (
    input clk
);
endmodule

module ingrid_spade_core_dut (
    input clk
);
endmodule

`default_nettype none
"""


def test_renames_the_single_core_module_and_keeps_peripherals() -> None:
    renamed = rename_generated_core(SAMPLE)
    assert f"module {RENAMED_CORE_MODULE} (" in renamed
    assert "module ingrid_spade_core (" not in renamed
    assert "module ingrid_spade_core_dut (" in renamed
    assert "module ingrid_uart (" in renamed
    assert "module ingrid_clint (" in renamed
    assert "logic \\std::cdc::sync2 ;" in renamed


def test_missing_definition_is_rejected_loudly() -> None:
    with pytest.raises(BundleError, match="found 0"):
        rename_generated_core("module ingrid_spade_core_dut ();\n" "module ingrid_uart ();\n")


def test_multiple_definitions_are_rejected_loudly() -> None:
    duplicate = SAMPLE + "\nmodule ingrid_spade_core ( /* second */ );\n"
    with pytest.raises(BundleError, match="found 2"):
        rename_generated_core(duplicate)


def test_compose_appends_sources_in_order_with_comments() -> None:
    appended = [
        "// package\npackage ingrid_svc_pkg;\n",
        "// alias\nmodule ingrid_spade_core ();\n  ingrid_svc_core u_core();\n",
        "// no trailing newline content",
    ]
    bundled = compose_bundle(SAMPLE, appended)
    assert f"module {RENAMED_CORE_MODULE} (" in bundled
    assert "// package" in bundled and "// alias" in bundled
    assert bundled.index("// package") < bundled.index("// alias")
    assert bundled.index("module ingrid_uart (") < bundled.index("// package")
    assert "// no trailing newline content\n" in bundled


def test_duplicate_alias_name_conflicts_with_source_definition() -> None:
    # Source's generated module must be renamed so appending the alias module
    # named ingrid_spade_core leaves only one ingrid_spade_core definition.
    alias = "module ingrid_spade_core (); endmodule\n"
    bundled = compose_bundle(SAMPLE, [alias])
    assert bundled.count("module ingrid_spade_core (") == 1
    assert bundled.count(f"module {RENAMED_CORE_MODULE} (") == 1


def test_cli_writes_both_outputs_content_stable(tmp_path: Path) -> None:
    quartus_in = tmp_path / "spade.quartus.sv"
    sim_in = tmp_path / "spade.sv"
    quartus_in.write_text(SAMPLE, encoding="utf-8")
    sim_in.write_text(SAMPLE, encoding="utf-8")
    package = tmp_path / "rtl" / "sv_core" / "ingrid_svc_pkg.sv"
    alias = tmp_path / "rtl" / "sv_core" / "ingrid_svc_spade_alias.sv"
    package.parent.mkdir(parents=True)
    package.write_text("// package\n", encoding="utf-8")
    alias.write_text("module ingrid_spade_core (); endmodule\n", encoding="utf-8")
    q_out = tmp_path / "build" / "sv_core" / "spade.quartus.sv"
    s_out = tmp_path / "build" / "sv_core" / "spade.sim.sv"
    argv = [
        "--quartus-source", str(quartus_in),
        "--sim-source", str(sim_in),
        "--output-quartus", str(q_out),
        "--output-sim", str(s_out),
        str(package), str(alias),
    ]
    rc = main(argv)
    assert rc == 0
    assert q_out.is_file() and s_out.is_file()
    assert q_out.read_text() == s_out.read_text()
    assert "module ingrid_spade_core (" in q_out.read_text()
    assert "module ingrid_uart (" in q_out.read_text()
    assert "module ingrid_clint (" in q_out.read_text()
    # content-stable no-op preserves mtime.
    q_mtime = q_out.stat().st_mtime_ns
    assert main(argv) == 0
    assert q_out.stat().st_mtime_ns == q_mtime


def test_cli_reports_missing_core(tmp_path: Path, capsys) -> None:
    q_in = tmp_path / "q.sv"
    s_in = tmp_path / "s.sv"
    append = tmp_path / "a.sv"
    q_in.write_text("module ingrid_uart (); endmodule\n", encoding="utf-8")
    s_in.write_text("module ingrid_uart (); endmodule\n", encoding="utf-8")
    append.write_text("// alias\n", encoding="utf-8")
    rc = main([
        "--quartus-source", str(q_in),
        "--sim-source", str(s_in),
        "--output-quartus", str(tmp_path / "q.out.sv"),
        "--output-sim", str(tmp_path / "s.out.sv"),
        str(append),
    ])
    assert rc == 2
    assert "expected exactly one" in capsys.readouterr().err


def test_missing_peripheral_guard(tmp_path: Path) -> None:
    source = "module ingrid_spade_core (); endmodule\n"
    with pytest.raises(BundleError, match="peripheral module"):
        # build_bundle guard; compose itself does not guard but this checks
        # the exact failure path via a temporary call.
        from pybuild.sv_core_bundle import build_bundle
        q = tmp_path / "q.sv"
        s = tmp_path / "s.sv"
        a = tmp_path / "a.sv"
        q.write_text(source, encoding="utf-8")
        s.write_text(source, encoding="utf-8")
        a.write_text("module ingrid_spade_core (); endmodule\n", encoding="utf-8")
        build_bundle(q, s, [a], tmp_path / "q.out.sv", tmp_path / "s.out.sv")


if __name__ == "__main__":
    sys.exit(0)
