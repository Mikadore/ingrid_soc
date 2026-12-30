from __future__ import annotations

from pathlib import Path

from pybuild.spade_verilog import (
    flatten_scoped_identifier,
    flatten_scoped_identifiers,
    prepare_quartus_verilog,
    strip_src_attributes,
    write_quartus_verilog,
)


def test_scoped_module_declaration_and_reference_get_the_same_flat_name() -> None:
    module_name = "std::conv::impl#18::as_int[1]"
    flat_name = flatten_scoped_identifier(module_name)
    source = (
        f"module \\{module_name} (input logic a, output logic y);\n"
        f"  \\{module_name} u(.a(a), .y(y));\n"
        "endmodule\n"
    )

    output = flatten_scoped_identifiers(source)

    assert output == (
        f"module {flat_name} (input logic a, output logic y);\n"
        f"  {flat_name} u(.a(a), .y(y));\n"
        "endmodule\n"
    )


def test_plain_escaped_identifiers_and_unscoped_modules_are_unchanged() -> None:
    source = "module top(input logic a); logic \\signal ; assign \\signal  = a; endmodule\n"

    assert flatten_scoped_identifiers(source) == source


def test_scoped_identifiers_map_injectively() -> None:
    first = flatten_scoped_identifier("pkg::item#1")
    second = flatten_scoped_identifier("pkg::item[1]")

    assert first != second
    assert first.startswith("spade_scoped_")
    assert second.startswith("spade_scoped_")


def test_strip_src_attributes_removes_only_src_annotations() -> None:
    source = (
        '    (* src = "src/alu.spade:11,10" *)\n'
        '    (* ramstyle = "M10K" *) logic [63:0] mem [0:3];\n'
        '    (* preserve *) (* src = "<compiler dir>/core/ops.spade:1,1" *) logic x;\n'
    )

    assert strip_src_attributes(source) == (
        '    (* ramstyle = "M10K" *) logic [63:0] mem [0:3];\n'
        '    (* preserve *) logic x;\n'
    )


def test_prepare_and_write_quartus_verilog_strips_src_and_flattens(tmp_path: Path) -> None:
    src = tmp_path / "spade.sv"
    out = tmp_path / "spade.quartus.sv"
    module_name = "std::conv::impl#1::f"
    flat = flatten_scoped_identifier(module_name)
    src.write_text(
        '    (* src = "src/main.spade:4,5" *)\n'
        f"module \\{module_name} (); endmodule\n",
        encoding="utf-8",
    )

    assert prepare_quartus_verilog(src.read_text(encoding="utf-8")) == f"module {flat} (); endmodule\n"
    assert write_quartus_verilog(src, out) is True
    assert out.read_text(encoding="utf-8") == f"module {flat} (); endmodule\n"
    # Second identical run preserves mtime (returns False).
    assert write_quartus_verilog(src, out) is False
