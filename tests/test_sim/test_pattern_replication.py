"""Replication in an assignment pattern, ``'{n{a, b}}`` (IEEE 1800-2017
10.9.1), on every engine.

n copies of the items; n may be a parameter, evaluated with the instance's
value. Icarus 12 does not parse it; the expected values follow the standard.

Before (2026-12-08): it did not parse (taxi's ``'{S_COUNT{'0}}``), and the
emitter dropped the initializer of every unpacked array variable or net
(``logic [7:0] a [2] = '{1, 2};`` was written ``logic [7:0] a [0:2 - 1];``).
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.codegen.verilog_formatter import format_module
from veriforge.model.expressions import AssignmentPattern
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module sub #(parameter N = 2) (output logic [69:0] o);
  logic [69:0] m [N] = '{N{70'h3f_0000_0000_0000_0005}};
  assign o = m[N-1];
endmodule
module top;
  localparam K = 3;
  logic [7:0] a [4] = '{4{8'd5}};
  logic [7:0] b [4] = '{2{8'd1, 8'd2}};
  logic [7:0] c [K] = '{K{8'hab}};
  logic [7:0] d [2] = '{8'd7, 8'd9};
  logic [69:0] so;
  sub #(.N(5)) u (.o(so));
  initial #1 $display("%0d %0d %0d %0d %h %0d %h", a[3], b[0], b[1], b[3], c[2], d[1], so);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_replication_patterns(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["5 1 2 2 ab 9 3f0000000000000005"]


@pytest.mark.parametrize("write", [emit_module, format_module])
def test_written_back(write):
    m = parse_text(_SRC).get_module("top")
    b = next(v for v in m.variables if v.name == "b")
    assert isinstance(b.initial_value, AssignmentPattern)
    assert getattr(b.initial_value.replication, "value", None) == 2 and len(b.initial_value.positional) == 2
    text = write(m)
    assert "'{2{8'd1, 8'd2}}" in text and "'{K{8'hab}}" in text and "'{8'd7, 8'd9}" in text
    assert write(parse_text(text).get_module("top")) == text


def test_count_that_is_not_constant_is_reported():
    src = "module top; integer n = 2; logic [7:0] a [2]; initial a = '{n{8'd1}}; endmodule"
    design = parse_text(src)
    with pytest.raises(NotImplementedError, match=r"replication count .* is not a constant"):
        Simulator(design.get_module("top"), engine="reference", design=design)
