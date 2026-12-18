"""Elaboration cases ivtest found (2026-12-18), on every engine; expected
output is Icarus's (``-g2012`` for the unpacked output port).

Before:

- Verilog-95 port expressions (``module m({a, b}, q[7:0], , .B(A[2:1]))``,
  sim/port_expressions.py): each slot was read as its first name or dropped,
  so positional connections went to the wrong ports.
- A defparam into an instance-array element (``u[1].P``) or a named block's
  parameter (``u[0].blk.W``) was refused.
- A named block's ``reg``/``event`` (``nb.r``, ``-> nb.e``) and a task's
  event (``-> tk.te``) weren't reachable hierarchically.
- ``output reg [7:0] Q [0:3]`` was a 2-D array of 1-bit words.
- ``$value$plusargs`` read its value as ``$sscanf`` does: a negative
  ``%o``/``%h`` or bad text left the target unchanged, ``_`` ended a
  number, and a ``%d`` into a real (or ``%f`` into a vector) wrote the
  other type's bits. ``$finish_and_return`` was unsupported.
"""

from __future__ import annotations

import pytest

from veriforge.sim.testbench import Simulator
from veriforge.transforms.tree_to_model import tree_to_design
from veriforge.verilog_parser import verilog_parser

from .engines import ENGINES


def _display(source: str, engine: str, plusargs: list[str] | None = None) -> list[str]:
    design = tree_to_design(verilog_parser(start="source_text").build_tree(source))
    sim = Simulator(design.modules[-1], engine=engine, design=design)
    if plusargs:
        sim.plusargs = plusargs
    sim.run(max_time=100)
    return sim.display_output


_PORT_EXPRESSIONS = """module m({hi[39:0], lo[39:0]}, q[70:0], , .B(A[2:1]), d);
  input [47:0] hi; input [39:0] lo; input [3:0] A; input d;
  output [75:0] q;
  assign q = {hi[39:0], lo[39:0]} ^ {76{d}};
  always @(A) $display("A=%b", A[2:1]);
endmodule
module t;
  reg [79:0] x; reg [1:0] b; reg d; wire [70:0] y;
  m u(x, y, 1'b1, b, d);
  initial begin
    x = 80'h123456789a_bcdef01234; b = 2'b10; d = 0;
    #1 $display("%h %b", y, u.q[75:71]);
    d = 1; #1 $display("%h", y);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_port_expressions(engine: str) -> None:
    assert _display(_PORT_EXPRESSIONS, engine) == [
        "A=10",
        "3456789abcdef01234 00100",
        "4ba9876543210fedcb",
    ]


def test_port_expressions_emit_as_written() -> None:
    from veriforge.codegen.verilog_emitter import emit_module

    design = tree_to_design(verilog_parser(start="source_text").build_tree(_PORT_EXPRESSIONS))
    text = emit_module(design.modules[0])
    assert "module m ({hi[39:0], lo[39:0]}, q[70:0], , .B(A[2:1]), d);" in text
    assert "input [3:0] A;" in text


_SCOPES = """module c;
  parameter [71:0] P = 1;
  initial begin : blk
    parameter W = 4;
    #1 $display("%m %h %0d", P, W);
  end
endmodule
module q(input [1:0] s, input [7:0] d, output reg [7:0] Q [0:3]);
  always @* Q[s] = d;
endmodule
module t;
  c u[1:0] ();
  defparam u[1].P = 72'hab_0000000000000001, u[0].blk.W = 9;
  reg [1:0] s; reg [7:0] d; wire [7:0] Q [0:3];
  q k(s, d, Q);
  initial begin : nb
    reg [7:0] r;
    event e;
    r = 8'h5a;
    @(e) $display("nb.e %h", r);
  end
  task tk; event te; begin @(te) $display("tk.te"); end endtask
  initial tk;
  initial begin
    #2 -> nb.e; -> tk.te;
    s = 2; d = 8'h77; #1 $display("%h %h", Q[2], nb.r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_defparams_and_named_scopes(engine: str) -> None:
    out = _display(_SCOPES, engine)
    # (The two blocks at time 1 run in an order the standard leaves open.)
    assert sorted(out[:2]) == ["t.u[0].blk 000000000000000001 9", "t.u[1].blk ab0000000000000001 4"]
    assert out[2:] == ["nb.e 5a", "tk.te", "77 5a"]


_PLUSARGS = """module t;
  reg [71:0] v; reg [7:0] n; real r; integer i;
  initial begin
    if ($value$plusargs("big=%h", v)) $display("%h", v);
    if ($value$plusargs("neg=%o", v)) $display("%h", v);
    if ($value$plusargs("neg=%h", n)) $display("%h", n);
    if ($value$plusargs("bad=%d", v)) $display("%b", v[3:0]);
    if ($value$plusargs("bad=%f", r)) $display("%f", r);
    if ($value$plusargs("neg=%d", r)) $display("%f", r);
    if ($value$plusargs("real=%f", i)) $display("%0d", i);
    if ($value$plusargs("real=%f", r)) $display("%f", r);
    if (!$value$plusargs("none=%d", i)) $display("no none");
    if ($test$plusargs("fl")) $display("flag");
    $finish_and_return(1);
    $display("not reached");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_value_plusargs(engine: str) -> None:
    args = ["big=1_23456789abcdef0123x", "neg=-1_00", "bad=1x2", "real=-2.5e1units", "flag"]
    assert _display(_PLUSARGS, engine, args) == [
        "3456789abcdef0123x",
        "ffffffffffffffffc0",
        "00",
        "xxxx",
        "1.000000",
        "-100.000000",
        "-25",
        "-25.000000",
        "no none",
        "flag",
    ]
