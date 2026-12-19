"""Readable syntax errors: unsupported constructs, expected tokens, preprocessed locations, CLI output."""

from __future__ import annotations

import json
import pickle
from pathlib import Path

import pytest
from lark.exceptions import UnexpectedInput

from veriforge.__main__ import main
from veriforge.project import parse_file, parse_files
from veriforge.syntax_errors import VerilogSyntaxError
from veriforge.verilog_parser import VerilogParser


@pytest.fixture(scope="module")
def parser() -> VerilogParser:
    return VerilogParser(start="verilog")


def _error(parser: VerilogParser, text: str) -> VerilogSyntaxError:
    with pytest.raises(VerilogSyntaxError) as info:
        parser.build_tree(text)
    return info.value


@pytest.mark.parametrize(
    ("text", "construct", "line", "column", "underlined"),
    [
        ("module m;\nendmodule\nclass C;\n  int x;\nendclass\n", "classes", 3, 1, "class C"),
        ("virtual class Base;\nendclass\n", "classes", 1, 1, "virtual class Base"),
        ("interface class IC;\nendclass\n", "interface classes", 1, 1, "interface class"),
        ("program p;\nendprogram\n", "program blocks", 1, 1, "program p"),
        ("module m;\n  int d[];\nendmodule\n", "dynamic arrays", 2, 7, "d[]"),
        ("module m;\n  initial begin\n    byte b[];\n  end\nendmodule\n", "dynamic arrays", 3, 10, "b[]"),
        ("module m;\n  int q[$];\nendmodule\n", "queues", 2, 8, "[$]"),
        ("module m;\n  int q[$:4];\nendmodule\n", "queues", 2, 8, "[$:4]"),
        (
            "module m;\n  initial begin\n    randsequence(main)\n      main : a;\n    endsequence\n  end\nendmodule\n",
            "randsequence",
            3,
            5,
            "randsequence",
        ),
        ("module m;\n  typedef union tagged { int a; } u_t;\nendmodule\n", "tagged unions", 2, 17, "tagged"),
        ("module m;\n  mailbox #(int) mb;\nendmodule\n", "mailboxes, semaphores and process objects", 2, 3, "mailbox"),
        ("module m;\n  clocking cb @(posedge clk);\n  endclocking\nendmodule\n", "clocking blocks", 2, 3, "clocking"),
        ("nature Voltage;\nendnature\n", "Verilog-AMS", 1, 1, "nature Voltage"),
    ],
)
def test_unsupported_construct_is_named_at_the_construct(parser, text, construct, line, column, underlined):
    err = _error(parser, text)
    assert err.construct is not None and err.construct.name == construct
    assert (err.line, err.column) == (line, column)
    assert text.split("\n")[line - 1][column - 1 : column - 1 + err.length] == underlined
    assert err.message.startswith(f"{construct} ")
    assert "not supported (" in err.message


def test_singular_construct_reads_correctly(parser):
    err = _error(parser, "module m;\n  initial randcase\n    1: x = 1;\n  endcase\nendmodule\n")
    assert err.message.startswith("randcase is not supported")


def test_class_method_is_not_a_virtual_interface(parser):
    text = "module m;\n  virtual function void print();\n  endfunction\nendmodule\n"
    assert _error(parser, text).construct.name == "classes"


def test_construct_word_inside_a_string_is_ignored(parser):
    err = _error(parser, 'module m;\n  initial $display("class Foo; int q[$];");\n  wire a b c;\nendmodule\n')
    assert err.construct is None
    assert (err.line, err.column) == (3, 12)  # (`wire a b;` is a net b of a user type a)


def test_generic_error_lists_expected_tokens_in_source_terms(parser):
    err = _error(parser, "module m;\n  wire a\n  wire b;\nendmodule\n")
    assert err.construct is None
    assert (err.line, err.column) == (3, 3)
    # (`wire a` may also start a net named after a type a: `wire a b;`.)
    assert err.message == "unexpected 'wire', expected '(', ',', '::', ';', '=', '[' or an identifier"
    assert err.notes == ("is a ';' missing at the end of line 2?",)
    for internal in ("KW_", "__ANON", "SEMICOLON", "CH8"):
        assert internal not in str(err)


def test_long_expected_list_is_left_out(parser):
    err = _error(parser, "module m;\n  assign x = (a + ;\nendmodule\n")
    assert err.message == "unexpected ';'"


def test_end_of_file(parser):
    err = _error(parser, "module m;\n  wire a;\n")
    assert err.message.startswith("unexpected end of file")


def test_undefined_macro(parser):
    err = _error(parser, "module m;\n  `MY_MACRO(a)\nendmodule\n")
    assert err.message == "undefined macro `MY_MACRO"
    assert err.length == len("`MY_MACRO")


def test_report_format(parser):
    err = _error(parser, "module m;\n  int d[];\nendmodule\n")
    assert str(err).split("\n") == [
        "line 2 col 7: error: dynamic arrays are not supported (IEEE 1800-2017 7.5)",
        "   2 |   int d[];",
        "     |       ^~~",
        "note: veriforge handles synthesizable RTL; this is testbench and verification code",
    ]
    assert err.summary == "line 2 col 7: dynamic arrays are not supported (IEEE 1800-2017 7.5)"


def test_is_a_lark_error_and_pickles(parser):
    err = _error(parser, "class C;\nendclass\n")
    assert isinstance(err, UnexpectedInput)
    again = pickle.loads(pickle.dumps(err))  # noqa: S301 -- our own object
    assert str(again) == str(err)
    assert again.construct == err.construct


def test_parse_file_names_the_file(tmp_path, parser):
    src = tmp_path / "top.sv"
    src.write_text("module m;\n  int q[$];\nendmodule\n")
    with pytest.raises(VerilogSyntaxError) as info:
        parse_file(src)
    assert info.value.source_file == str(src)
    assert str(info.value).startswith(f"{src}:2:8: error: queues are not supported")


def test_preprocessed_error_points_at_the_source_line(tmp_path):
    (tmp_path / "defs.vh").write_text("localparam A = 1;\nlocalparam B = 2;\n")
    src = tmp_path / "top.sv"
    src.write_text(
        "`define LONG(x) \\\n  wire x;\n"  # a continued `define: two lines
        '`include "defs.vh"\n'  # two lines in place of one
        "module m;\n"
        "  int d[];\n"  # line 5
        "endmodule\n"
    )
    with pytest.raises(VerilogSyntaxError) as info:
        parse_file(src, preprocess=True)
    err = info.value
    assert (err.source_file, err.line, err.column) == (str(src), 5, 7)
    assert err.source_line == "  int d[];"


def test_error_in_an_included_file(tmp_path):
    (tmp_path / "bad.vh").write_text("wire ok;\nint q[$];\n")
    src = tmp_path / "top.sv"
    src.write_text('module m;\n`include "bad.vh"\nendmodule\n')
    with pytest.raises(VerilogSyntaxError) as info:
        parse_file(src, preprocess=True)
    err = info.value
    assert Path(err.source_file).name == "bad.vh"
    assert (err.line, err.column) == (2, 6)
    assert f"in a file included by {src}" in err.notes


def test_error_in_a_macro_expansion_shows_the_expanded_line(tmp_path):
    src = tmp_path / "top.sv"
    src.write_text("`define DECL(n) int n[];\nmodule m;\n  `DECL(d)\nendmodule\n")
    with pytest.raises(VerilogSyntaxError) as info:
        parse_file(src, preprocess=True)
    err = info.value
    assert err.line == 3
    assert err.source_line == "  `DECL(d)"
    assert err.expanded_line is not None and "int d[]" in err.expanded_line
    assert "after macro expansion" in str(err)


def test_parse_files_can_collect_errors_and_continue(tmp_path):
    good = tmp_path / "good.v"
    good.write_text("module good(input a, output b);\n  assign b = a;\nendmodule\n")
    bad = tmp_path / "tb.sv"
    bad.write_text("class C;\nendclass\n")
    errors: list = []
    design = parse_files([bad, good], source_errors=errors)
    assert [m.name for m in design.modules] == ["good"]
    assert len(errors) == 1 and errors[0].construct.name == "classes"
    with pytest.raises(VerilogSyntaxError):
        parse_files([bad, good])


def test_cli_prints_the_error_without_a_traceback(tmp_path, capsys):
    src = tmp_path / "tb.sv"
    src.write_text("module m;\nendmodule\nprogram p;\nendprogram\n")
    assert main(["parse-file", "-f", str(src)]) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"{src}:3:1: error: program blocks are not supported")
    assert "Traceback" not in err


def test_cli_json_error_carries_the_location(tmp_path, capsys):
    src = tmp_path / "tb.sv"
    src.write_text("module m;\n  int q[$];\nendmodule\n")
    assert main(["parse-file", "-f", str(src), "--json"]) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["type"] == "VerilogSyntaxError"
    assert (error["file"], error["line"], error["column"]) == (str(src), 2, 8)
    assert error["unsupported_construct"] == "queues"


def test_cli_reports_preprocessor_errors_without_a_traceback(tmp_path, capsys):
    src = tmp_path / "top.sv"
    src.write_text('`include "missing.vh"\nmodule m;\nendmodule\n')
    assert main(["parse-file", "-f", str(src), "--preprocess"]) == 1
    err = capsys.readouterr().err
    assert "cannot find include file" in err
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("text", "message", "underlined"),
    [
        (
            "module m;\n  generate\n    begin : blk\n      reg r;\n    end\n  endgenerate\nendmodule\n",
            "a begin-end block can't stand alone here",
            "begin",
        ),
        ("module m;\n  module inner;\n  endmodule\nendmodule\n", "nested module declarations", "module inner"),
        ("package p;\n  typedef logic [3:0] w_t;\n  w_t v;\nendpackage\n", "variables in a package", "w_t"),
        ("typedef logic [3:0] w_t;\nw_t v;\nmodule m;\nendmodule\n", "variables outside a module", "w_t"),
        ("module m;\n  initial if (1.0a != 1.0e-18) ;\nendmodule\n", "Verilog-AMS scale factors", "1.0a"),
        (
            "module m;\n  parameter integer p = 0 from [-10 : 10];\nendmodule\n",
            "parameter value ranges",
            "from",
        ),
    ],
)
def test_misplaced_or_unsupported_construct_is_named(parser, text, message, underlined):
    # (found 2026-12-18 by ivtest br988, sv_timeunit_prec3b, sv_package4,
    # sv_unit3b, scaled_real, value_range1: each was "unexpected <token>")
    err = _error(parser, text)
    assert message in err.message
    assert err.source_line is not None
    assert err.source_line[err.column - 1 : err.column - 1 + err.length] == underlined
    assert err.notes
