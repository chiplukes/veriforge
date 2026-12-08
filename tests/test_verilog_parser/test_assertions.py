"""Assertions (IEEE 1800-2017 16): parsing, the model, and writing them back.

Immediate assertions are modeled (``ImmediateAssertion``, an if); concurrent
assertions, property and sequence declarations and ``default disable iff``
are kept as their source text (``AssertionItem``, ``ProceduralAssertion``).
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.codegen.verilog_formatter import format_module
from veriforge.convert.to_dsl import module_to_dsl
from veriforge.model import AssertionItem, ImmediateAssertion, ProceduralAssertion, SeqBlock, SystemTaskCall
from veriforge.project import parse_file
from veriforge.reduce import parse_text
from veriforge.syntax_errors import VerilogSyntaxError

_DESIGN = """\
module m(input clk, rst_n, a, b, output reg q);
  property p_ab(x, logic y = 1'b1);
    @(posedge clk) x |->
      ##[1:3] y;
  endproperty : p_ab
  sequence s_burst(n);
    a [*n] ##1 b[->1];
  endsequence
  default disable iff (!rst_n);

  a_ok: assert property (p_ab(a, b))
    else $error("a_ok");
  assume property (@(posedge clk) not (a and b) or s_eventually [1:5] q);
  cover property (@(posedge clk) $rose(a) ##1 s_burst(2));
  cover sequence (@(posedge clk) a ##1 b);
  restrict property (@(posedge clk) a until_with b);

  always @(posedge clk) begin
    q <= a;
    chk: assert (q == a) else $error("q");
    assume #0 (b) $display("ok"); else $fatal(1, "bad");
    cover final (a && b) $display("hit");
    p_q: assert property (q |=> b);
  end

  generate if (1) begin : g
    assert property (@(posedge clk) $stable(a) || $past(b, 2));
  end endgenerate
endmodule
"""


def _module():
    return parse_text(_DESIGN).get_module("m")


def test_concurrent_items_keep_their_source_text():
    items = _module().assertions
    assert [(i.kind, i.name) for i in items] == [
        ("property", "p_ab"),
        ("sequence", "s_burst"),
        ("default disable iff", None),
        ("assert property", "a_ok"),
        ("assume property", None),
        ("cover property", None),
        ("cover sequence", None),
        ("restrict property", None),
    ]
    assert (
        items[0].source_text
        == "property p_ab(x, logic y = 1'b1);\n    @(posedge clk) x |->\n      ##[1:3] y;\n  endproperty : p_ab"
    )
    assert items[3].source_text == 'a_ok: assert property (p_ab(a, b))\n    else $error("a_ok");'


def test_immediate_assertions_are_modeled():
    body = _module().always_blocks[0].body
    stmts = body.body.statements if not isinstance(body, SeqBlock) else body.statements
    chk, assume, cover, p_q = stmts[1:]
    assert isinstance(chk, ImmediateAssertion)
    assert (chk.kind, chk.label, chk.deferral, chk.then_body) == ("assert", "chk", None, None)
    assert isinstance(chk.else_body, SystemTaskCall) and chk.else_body.task_name == "$error"
    assert (assume.kind, assume.deferral) == ("assume", "#0")
    assert isinstance(assume.then_body, SystemTaskCall) and isinstance(assume.else_body, SystemTaskCall)
    assert (cover.kind, cover.deferral, cover.else_body) == ("cover", "final", None)
    assert isinstance(p_q, ProceduralAssertion)
    assert (p_q.kind, p_q.name, p_q.statements) == ("assert property", "p_q", [])
    assert p_q.source_text == "p_q: assert property (q |=> b);"


def test_generate_block_keeps_its_assertion():
    gen = _module().generate_blocks[0]
    (item,) = gen.then_body.items
    assert isinstance(item, AssertionItem) and item.kind == "assert property"


@pytest.mark.parametrize("write", [emit_module, format_module])
def test_written_back_and_reparsed(write):
    text = write(_module())
    again = parse_text(text).get_module("m")
    assert [(a.kind, a.name) for a in again.assertions] == [(a.kind, a.name) for a in _module().assertions]
    assert write(again) == text
    # Declarations come first, so a generate block or assertion that uses them follows them.
    assert text.index("endsequence") < text.index("always @") < text.index("a_ok: assert property")
    assert "chk: assert (q == a)" in text and "assume #0 (b)" in text and "cover final (a && b)" in text


def test_continuation_lines_move_with_the_item():
    # (Two spaces in the source, four in the output: each line keeps its indentation relative to the first.)
    text = emit_module(_module())
    assert (
        "\n    property p_ab(x, logic y = 1'b1);\n      @(posedge clk) x |->\n        ##[1:3] y;\n    endproperty"
        in text
    )


@pytest.mark.parametrize(
    ("src", "binds_to_assert"),
    [
        ("if (c) assert (a); else y = 1;", True),  # (the nearest, as for if)
        ("if (c) begin assert (a); end else y = 1;", False),
        ("if (c) cover (a) y = 2; else y = 1;", False),  # (cover has no else)
        ("if (c) assert (a) else y = 2; else y = 1;", False),
    ],
)
def test_else_binds_to_the_nearest_assertion(src, binds_to_assert):
    m = parse_text(f"module top; reg c, a, y; always @* begin {src} end endmodule").get_module("top")
    (stmt,) = m.always_blocks[0].body.statements
    inner = stmt.then_body.statements[0] if isinstance(stmt.then_body, SeqBlock) else stmt.then_body
    assert isinstance(inner, ImmediateAssertion)
    assert (stmt.else_body is None) == binds_to_assert
    text = emit_module(m)
    assert emit_module(parse_text(text).get_module("top")) == text


def test_assertion_words_are_still_signal_names_in_verilog_2005():
    src = (
        "module top(input cover, output reg sequence);\n"
        "  wire property = cover;\n"
        "  always @* sequence = property;\n"
        "  u_assert assert_i (.a(cover));\n"
        "endmodule\n"
    )
    m = parse_text(src).get_module("top")
    assert {p.name for p in m.ports} == {"cover", "sequence"}
    assert [i.instance_name for i in m.instances] == ["assert_i"]
    assert not m.assertions


def test_lowrisc_style_macros(tmp_path):
    # The shape of lowRISC prim_assert's ASSERT: a conditional inside the macro text.
    (tmp_path / "prim_assert.sv").write_text(
        "`define ASSERT_ERROR(__name) \\\n"
        "`ifdef UVM \\\n"
        '  uvm_pkg::uvm_report_error("ASSERT FAILED", `"__name`"); \\\n'
        "`else \\\n"
        '  $error("%0t: (%0s:%0d) [%m] [ASSERT FAILED] %0s", $time, `__FILE__, `__LINE__, `"__name`"); \\\n'
        "`endif\n"
        "`define ASSERT(__name, __prop, __clk = clk_i, __rst = !rst_ni) \\\n"
        "  __name: assert property (@(posedge __clk) disable iff ((__rst) !== '0) (__prop)) \\\n"
        "    else begin \\\n"
        "      `ASSERT_ERROR(__name) \\\n"
        "    end\n"
        "`define ASSERT_KNOWN(__name, __sig) \\\n"
        "`ifndef FPV_ON \\\n"
        "  `ASSERT(__name, !$isunknown(__sig)) \\\n"
        "`endif\n"
        "`define ASSERT_INIT(__name, __prop) \\\n"
        "  initial begin \\\n"
        "    __name: assert (__prop) \\\n"
        "      else begin \\\n"
        "        `ASSERT_ERROR(__name) \\\n"
        "      end \\\n"
        "  end\n"
    )
    src = tmp_path / "top.sv"
    src.write_text(
        '`include "prim_assert.sv"\n'
        "module top(input clk_i, rst_ni, a, b);\n"
        "  `ASSERT(AImpliesB, a |-> b)\n"
        "  `ASSERT_KNOWN(AKnown, a)\n"
        "  `ASSERT_INIT(WidthOk, 4 > 2)\n"
        "  wire after;\n"
        "endmodule\n"
    )
    m = parse_file(src, preprocess=True).get_module("top")
    assert [(a.kind, a.name) for a in m.assertions] == [("assert property", "AImpliesB"), ("assert property", "AKnown")]
    assert "uvm_pkg" not in m.assertions[0].source_text
    assert f'"{src}", 3, "AImpliesB"' in m.assertions[0].source_text
    (init,) = m.initial_blocks
    assert isinstance(init.body.statements[0], ImmediateAssertion)
    assert m.nets[-1].name == "after" and m.nets[-1].loc.line == 6


def test_directive_left_in_text_is_reported_as_a_directive():
    with pytest.raises(VerilogSyntaxError) as info:
        parse_text("module m;\n  initial `ifdef X $display(1); `endif\nendmodule\n")
    assert info.value.message == "compiler directive `ifdef was not processed"


def test_dsl_conversion_reports_assertions():
    code = module_to_dsl(_module())
    assert "# UNSUPPORTED: assert property a_ok" in code
    assert 'unsupported("immediate assert")' in code


def test_label_before_a_non_assertion_gets_a_note():
    with pytest.raises(VerilogSyntaxError) as info:
        parse_text("module m;\n  initial begin\n    lbl: begin end\n  end\nendmodule\n")
    assert "expected 'assert'" in info.value.message
    assert any("statement labels are not supported" in n for n in info.value.notes)
