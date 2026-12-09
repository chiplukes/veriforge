"""Type parameters with a built-in type (IEEE 1800-2017 6.20.3), and
typedefs of an integer atom, on every engine. Expected output: Icarus 12.

``parameter type T = logic [3:0]`` and ``#(.T(logic [69:0]))``/``.T(int)``:
each instance's T is a typedef named after the type (``__vf_logic_69_0``,
``__vf_int``), as a typedef-name override already was an alias of that
typedef. Before (2026-12-08) a built-in value left T unresolved: its ports
were one bit wide and read 0, and ``$bits(T)`` came from another instance.

``typedef int t;`` was 1 bit wide in simulation, and ``$bits(t)`` 1.

An override with a typedef of the parameter's own name, passed on to an
inner instance (PULP's ``.payload_t(payload_t)``): the default's typedef
must not stay (a regression of the change above, found by the PULP
stream_xbar tests: the struct was 1 bit wide).
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_TYPE_PARAMS = """\
module m #(parameter type T = logic [3:0], parameter W = $bits(T)) (input T i, output T o);
  assign o = ~i;
  initial #1 $display("%0d %h", W, o);
endmodule
module top;
  typedef struct packed { logic [2:0] a; logic [66:0] b; } s_t;
  logic [69:0] a = 70'h1;
  logic [69:0] b;
  logic [3:0] c;
  int d;
  byte e;
  s_t f;
  m #(.T(logic [69:0])) u1 (.i(a), .o(b));
  m u2 (.i(4'h3), .o(c));
  m #(.T(int)) u3 (.i(-5), .o(d));
  m #(.T(byte)) u4 (.i(8'h7f), .o(e));
  m #(.T(s_t)) u5 (.i(a), .o(f));
  initial #2 $display("%0d %0d %0d", d, e, f.a);
endmodule
"""

_INT_TYPEDEF = """\
typedef int ti_t;
typedef time tt_t;
module m (input ti_t i, output ti_t o);
  ti_t q;
  tt_t t = 0;
  assign o = ~i;
  initial #1 $display("%0d %h %0d %0d %0d", $bits(ti_t), o, $bits(q), $bits(int), t - 1 > 0);
endmodule
module top;
  int d;
  m u3 (.i(-5), .o(d));
  initial #2 $display("%0d", d);
endmodule
"""


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    return sim.display_output


@pytest.mark.parametrize("engine", ENGINES)
def test_type_parameters(engine):
    assert _run(_TYPE_PARAMS, engine) == [
        "70 3ffffffffffffffffe",
        "4 c",
        "32 00000004",
        "8 80",
        "70 3ffffffffffffffffe",
        "4 -128 7",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_integer_atom_typedefs(engine):
    assert _run(_INT_TYPEDEF, engine) == ["32 00000004 32 32 1", "4"]


_PASSED_ON = """\
module leaf #(parameter type D = logic) (input D i, output D o);
  assign o = i;
endmodule
module mid #(parameter W = 1, parameter type payload_t = logic [W-1:0]) (input payload_t i, output payload_t o);
  leaf #(.D(payload_t)) l (.i(i), .o(o));
  initial #1 $display("%0d", $bits(payload_t));
endmodule
module top;
  typedef struct packed { logic [65:0] a; logic [3:0] b; } payload_t;
  payload_t x = {66'h3_0000_0000_0000_0001, 4'h9}, y;
  logic [7:0] p, q = 8'ha5;
  mid #(.payload_t(payload_t)) u1 (.i(x), .o(y));
  mid #(.W(8)) u2 (.i(q), .o(p));
  initial #2 $display("%h %h %h", y.a, y.b, p);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_same_named_typedef_passed_on(engine):
    assert _run(_PASSED_ON, engine) == ["70", "8", "30000000000000001 9 a5"]
