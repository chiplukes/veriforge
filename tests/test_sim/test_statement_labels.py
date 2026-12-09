"""Statement labels on blocks (IEEE 1800-2017 9.3.5), on every engine.

``name: begin ... end`` and ``name: fork ... join`` name the block as
``begin : name`` does: ``disable name`` and ``%m`` see it. Icarus 12 does
not parse statement labels; the expected output is its output for the
``begin : name`` form.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.model import ParBlock, SeqBlock
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator
from veriforge.syntax_errors import VerilogSyntaxError

from .engines import ENGINES

_SRC = """\
module tb;
  reg [69:0] acc = 0;
  integer i;
  initial begin
    outer: begin
      for (i = 0; i < 10; i = i + 1) begin
        acc = acc + 70'h10_0000_0000_0000_0000;
        if (i == 2) disable outer;
      end
    end : outer
    f: fork
      #1 $display("forked");
    join
    $display("%h %0d %m", acc, i);
    named: begin
      $display("%m");
    end
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_labeled_blocks(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=100)
    assert sim.display_output == ["forked", "300000000000000000 2 tb", "tb.named"]


def test_label_names_the_block_and_is_written_as_a_block_name():
    m = parse_text(_SRC).get_module("tb")
    outer, fork, _display, named = m.initial_blocks[0].body.statements
    assert isinstance(outer, SeqBlock) and outer.name == "outer"
    assert isinstance(fork, ParBlock) and fork.name == "f"
    assert named.name == "named"
    text = emit_module(m)
    assert "begin : outer" in text and "fork : f" in text
    assert emit_module(parse_text(text).get_module("tb")) == text


def test_label_on_another_statement_is_reported():
    with pytest.raises(VerilogSyntaxError) as info:
        parse_text("module m;\n  reg x;\n  initial begin\n    lbl: x = 1;\n  end\nendmodule\n")
    assert info.value.notes == ("a label 'name:' is supported only on begin, fork and assertions",)
