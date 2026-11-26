"""Enum methods (sim/enum_methods.py) on every engine (expected values:
Icarus 14, except the 70-bit enum and `{v.name(), ...}`, which follow IEEE
1800-2017 6.19.5).

Found 2026-11-25 (sv-tests 6.19.5.x): every enum method raised
``Unresolved hierarchical function``.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module top();
  typedef enum logic [2:0] {a, b=3, c, d=6} e;
  typedef enum {p, q, r} e2;
  typedef enum logic [69:0] {W0 = 70'h1, W1 = 70'h3f_0000_0000_0000_0000, W2} ew;
  e v, w; e2 x; ew y;
  string s;
  initial begin
    v = c;
    $display("%0d %0d %0d %0d %0d", v.first(), v.last(), v.next(), v.next(2), v.prev(3));
    $display("[%s] %0d %0d", v.name(), v.num(), x.num);
    v = e'(1); $display("nm [%s] nx %b pv %b", v.name(), v.next(), v.prev());
    v = e'(3'bx1x); $display("nm [%s] nx %b", v.name(), v.next());
    x = e2'(7); $display("nx %0d [%s]", x.next(), x.name());
    w = d; w = w.next(); $display("%0d %s", w, w.name);
    y = W1; $display("%h %h %s", y.next(), y.prev(), y.name());
    s = {y.name(), "/", w.name()}; $display("[%s] %0d", s, s.len());
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_enum_methods(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == [
        "0 6 6 0 6",
        "[c] 4 3",
        "nm [] nx xxx pv xxx",
        "nm [] nx xxx",
        "nx 0 []",
        "0 a",
        "3f0000000000000001 000000000000000001 W1",
        "[W1/a] 4",
    ]


def test_enum_methods_in_clocked_logic():
    # (A state machine stepping with .next() in an always block, on every engine.)
    src = """\
module top;
  typedef enum logic [1:0] {S0, S1, S2} st_t;
  st_t st = S0;
  reg clk = 0;
  always #5 clk = ~clk;
  always @(posedge clk) st <= st.next();
  initial begin #42 $display("%0d %0d", st, st.num()); $finish; end
endmodule
"""
    for engine in ENGINES:
        design = parse_text(src)
        sim = Simulator(design.get_module("top"), engine=engine, design=design)
        sim.run(max_time=100)
        assert sim.display_output == ["1 3"], engine


def test_variable_step_fails_explicitly():
    src = "module top; typedef enum {a, b} e; e v; int k; initial v = v.next(k); endmodule\n"
    design = parse_text(src)
    with pytest.raises(NotImplementedError, match="constant step"):
        Simulator(design.get_module("top"), design=design)


_WIDTHS = """\
module top;
  typedef enum {p, q, r} e2;
  typedef enum bit [3:0] {u, t} e4;
  typedef enum logic [1:0] {k0, k1, k2} e5;
  e2 x; e4 z;
  initial begin
    e5 loc = k2;
    $display("%b %b", x, z);
    x = r; z = t; $display("%0d %0d %0d", x, z, loc);
    x = e2'(7); z = e4'(9); $display("%0d %0d %0d", x, z, $bits(x));
    x = e2'(-1); $display("%0d %0d", x, x < 0);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_enum_variable_width_and_base_type(engine):
    # (Found with the methods: an `enum {..}` (base type int) variable was 1
    # bit wide on every engine, so `x = r` stored 0; a 2-state base started
    # at x; a block-local enum variable was 1 bit wide.)
    design = parse_text(_WIDTHS)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["00000000000000000000000000000000 0000", "2 1 2", "7 9 32", "-1 1"]
