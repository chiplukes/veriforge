"""Variables of an anonymous enum/struct/union type, and `.*` port
connections, on every engine (expected values: Icarus 14); their
emit/format round trip.

Found 2026-11-25: neither parsed. An anonymous type is a typedef marked
`anonymous` (`TypedefDecl.anonymous`); `.*` is expanded once the child
module is known (`model.instances.expand_wildcard_connections`).
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=100)
    return sim.display_output


_ANONYMOUS = """\
module top;
  enum logic [1:0] {IDLE, RUN, DONE = 3} st, nx;
  enum {A, B, C} c = B;
  struct packed { logic v; logic [69:0] d; } bus;
  union packed { logic [7:0] b; logic [7:0] n; } u;
  reg clk = 0;
  always #5 clk = ~clk;
  always @(posedge clk) begin
    st <= nx;
    case (nx) IDLE: nx <= RUN; RUN: nx <= DONE; default: nx <= IDLE; endcase
  end
  initial begin
    st = IDLE; nx = RUN;
    c = C;
    bus.v = 1; bus.d = 70'h3f_0000_0000_0000_0001;
    u.b = 8'hA5;
    $display("%0d %0d %b %h %h %0d", c, $bits(c), bus.v, bus.d, u.n[7:4], $bits(bus));
    #22 $display("%0d %0d %s", st, nx, st.name());
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_anonymous_types(engine):
    assert _run(_ANONYMOUS, engine) == ["2 32 1 3f0000000000000001 a 71", "3 0 DONE"]


_WILDCARD = """\
module add(input [69:0] a, input [69:0] b, input c, output [69:0] y, output co);
  assign {co, y} = a + b + c;
endmodule
module top;
  reg [69:0] a = 70'h3f_ffff_ffff_ffff_ffff, b = 1, x = 2;
  reg c = 0;
  wire [69:0] y, y2; wire co, co2;
  add u1(.*);
  add u2(.b(x), .y(y2), .*, .co(co2));
  initial #1 $display("%h %b %h %b", y, co, y2, co2);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_wildcard_port_connections(engine):
    assert _run(_WILDCARD, engine) == ["000000000000000000 1 000000000000000001 1"]


def test_round_trip():
    # (format_design isn't checked on _ANONYMOUS: it prints no typedefs, and
    # a typedef-typed variable as `logic`, for any typedef -- known_issues.md.)
    for src, emitters in ((_ANONYMOUS, (emit_design,)), (_WILDCARD, (emit_design, format_design))):
        design = parse_text(src)
        for emit in emitters:
            text = emit(design)
            assert emit(parse_text(text)) == text
    text = emit_design(parse_text(_WILDCARD))
    assert "add u1 (.*);" in text and "add u2 (.b(x), .y(y2), .*, .co(co2));" in text
    text = emit_design(parse_text(_ANONYMOUS))
    # (One variable: the type printed in place; two: a typedef.)
    assert "enum {A, B, C} c = B;" in text and "__anon_type_st st;" in text


def test_wildcard_expansion_skips_named_ports():
    design = parse_text(_WILDCARD)
    conns = design.get_module("top").instances[1].port_connections
    assert [(c.port_name, c.from_wildcard) for c in conns] == [
        ("b", False),
        ("y", False),
        ("a", True),
        ("c", True),
        ("co", False),
    ]


_UNIONS = """\
module top;
  typedef union packed { logic [69:0] w; logic [69:0] v; } uw_t;
  typedef struct packed { logic [3:0] hi; logic [3:0] lo; } nib_t;
  typedef union packed { logic [7:0] b; nib_t n; } u_t;
  u_t u; uw_t x;
  initial begin
    u.b = 8'hA5; $display("%h %h %h %h %0d", u.n, u.n.hi, u.n.lo, u, $bits(u));
    u.n.lo = 4'h3; $display("%h", u.b);
    x.w = 70'h3f_0000_0000_0000_0001; $display("%h %0d", x.v, $bits(x));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_packed_unions(engine):
    # (Found with the anonymous union: a packed union had no layout on any
    # engine -- 1 bit wide, member writes lost, every member read x.)
    assert _run(_UNIONS, engine) == ["a5 a 5 a5 8", "a3", "3f0000000000000001 70"]


_UNPACKED_STRUCTS = """\
module top ();
typedef struct { bit [3:0] lo; bit [3:0] hi; } s_t;
typedef struct { logic [69:0] w; int n; } w_t;
s_t p1, p2;
w_t q;
struct { logic a; logic [2:0] b; } anon;
initial begin
	p1.lo = 4'h5;
	p1.hi = 4'ha;
	p2 = p1;
	q.w = 70'h3f_0000_0000_0000_0001; q.n = 300;
	anon.b = 3'd6;
	$display("%h %h %h %0d %b %b %0d", p1.hi, p1.lo, p2.hi, q.n, anon.a, anon.b, p1 == p2);
	$display("%h", q.w);
end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unpacked_structs(engine):
    # (Expected values: IEEE -- Icarus 14 doesn't support unpacked structs.
    # They had no layout, so `p1.lo` was an undeclared hierarchical name:
    # reference made a signal of it, vm/vm-fast/compiled dropped the writes.
    # An `int` member was 1 bit wide, packed or not.)
    assert _run(_UNPACKED_STRUCTS, engine) == ["a 5 a 300 x 110 1", "3f0000000000000001"]


def test_integer_atom_member_widths():
    # (Icarus 14 agrees on the bits; it prints `-3 -2` for the members,
    # which read unsigned here -- known_issues.md.)
    src = """\
module top;
  typedef struct packed { int n; byte b; logic [3:0] l; } t;
  t v;
  initial begin v.n = -3; v.b = -2; v.l = 4'hc; $display("%0d %0d %0d %0d %h", v.n, v.b, v.l, $bits(v), v); end
endmodule
"""
    for engine in ENGINES:
        assert _run(src, engine) == ["4294967293 254 12 44 fffffffdfec"], engine
