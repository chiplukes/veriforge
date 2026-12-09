"""Nets with a data type (IEEE 1800-2017 6.7.1), on every engine.

``wire logic [3:0] x;`` is a net (logic is a net's default data type);
``wire s_t w = e;`` and ``wire struct packed {...} w;`` are variables of
the type whose declaration assignment is a continuous assign. Expected
output: Icarus 12.

Before (2026-12-08): none of the three parsed.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.model import Net, Variable
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module top;
  typedef struct packed { logic [3:0] a; logic [65:0] b; } s_t;
  reg [69:0] r = 70'h3f_0000_0000_0000_0001;
  wire s_t w = r;
  wire logic signed [69:0] x = r;
  wire struct packed { logic [1:0] hi; logic [1:0] lo; } p;
  assign p = r[3:0];
  wire logic y;
  assign y = w.b[0];
  generate if (1) begin : g
    wire s_t gw = ~r;
  end endgenerate
  initial #1 $display("%h %h %h %0d %b %b %d %h", w.a, w.b, x, x < 0, p.hi, y, $bits(w), g.gw.a);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_typed_nets(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["f 30000000000000001 3f0000000000000001 1 00 1          70 0"]


def test_model_and_round_trip():
    m = parse_text(_SRC).get_module("top")
    nets = {n.name: n for n in m.nets}
    assert isinstance(nets["x"], Net) and nets["x"].signed and isinstance(nets["y"], Net)
    variables = {v.name: v for v in m.variables}
    assert isinstance(variables["w"], Variable) and variables["w"].initial_value is None
    assert isinstance(variables["p"], Variable)
    assert any(getattr(a.lhs, "name", None) == "w" for a in m.continuous_assigns)
    text = emit_module(m)
    assert emit_module(parse_text(text).get_module("top")) == text
