from __future__ import annotations

from pybuild.spade_verilog import (
    flatten_scoped_identifier,
    flatten_scoped_identifiers,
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
