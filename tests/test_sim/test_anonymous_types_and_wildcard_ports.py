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
    # (Icarus 14. The members read unsigned until sim/struct_members.py.)
    src = """\
module top;
  typedef struct packed { int n; byte b; logic [3:0] l; } t;
  t v;
  initial begin v.n = -3; v.b = -2; v.l = 4'hc; $display("%0d %0d %0d %0d %h", v.n, v.b, v.l, $bits(v), v); end
endmodule
"""
    for engine in ENGINES:
        assert _run(src, engine) == ["-3 -2 12 44 fffffffdfec"], engine


# Found 2026-12-07: an anonymous type didn't parse as a block or subprogram
# local, nor as a struct/union member (ivtest sv_union1, sv_union1b,
# sv_union4b, br_gh527); a member list (`logic [3:0] hi, lo;`) didn't parse
# either (sv-tests typedef_test_7). A local's type is kept on it
# (`Variable.anonymous_type`), a member's on it (`StructField.anonymous_type`),
# and both are added to their scope's typedefs marked `inline`. Found with
# them: a struct local's member select in a process, a task or a static
# function (`s.hi`) wasn't renamed with its local -- x on every engine, named
# typedef or not; `$bits` of a union type was 1, and of an enum typedef with
# no range unset. Expected values: Icarus 14, here and after an emit/format
# round trip.
_ANONYMOUS_LOCALS = """\
module top;
  typedef struct packed { logic [3:0] hi, lo; } s_t;
  reg clk = 0;
  function automatic integer f(input integer v);
    struct packed { logic [3:0] hi, lo; } s;
    enum logic [1:0] {A, B, C} e, e2;
    s = v;
    e = B;
    e2 = C;
    return s.hi + e + e2;
  endfunction
  function static integer fs(input integer v);
    struct packed { logic [3:0] a, b; } acc = 8'h11;
    acc.a = acc.a + v;
    return acc;
  endfunction
  task automatic td(input integer v);
    struct packed { logic [39:0] h; logic [39:0] l; } w;
    w = {40'(v), 40'hff_0000_0001};
    #1 $display("td %h %h", w.h, w.l);
  endtask
  always @(posedge clk) begin
    union packed { logic [7:0] b; struct packed { logic [3:0] h, l; } n; } u;
    u.b = 8'h96;
    $display("al %0d %0d", u.n.h, u.n.l);
  end
  initial begin
    s_t named;
    static enum {X, Y = 5, Z} p = Z;
    named = 8'h3c;
    fork
      begin
        struct packed { logic [3:0] p, q; } fb;
        fb = 8'h21;
        $display("fk %0d %0d", fb.p, fb.q);
      end
    join
    $display("in %0d %0d %0d %0d", named.hi, named.lo, p, f(8'h52));
    td(32'hdeadbeef);
    $display("fs %h %h", fs(1), fs(2));
    #1 clk = 1;
  end
endmodule
"""

_ANONYMOUS_MEMBERS = """\
package p;
  typedef struct packed { union packed { logic [5:0] w; logic [1:0][2:0] t; } u; logic f; } pk_t;
endpackage
typedef enum {A, B} e_t;
typedef enum byte {C, D} eb_t;
typedef struct packed { e_t a; eb_t b; int d; logic [1:0][3:0] n; } s_t;
typedef union packed { logic [99:0] w; struct packed { logic [49:0] h, l; } q; } wide_t;
module top;
  import p::*;
  typedef union packed {
    logic [3:0] bits;
    struct packed { logic [1:0] hig, low; } words;
    struct packed { logic [1:0] hig, low; } words2;
  } bits_t;
  bits_t foo;
  wide_t u;
  pk_t k;
  struct packed { enum logic [1:0] {R, S, T} st; logic [5:0] v; } anon;
  initial begin
    foo.bits = 4'b1001;
    foo.words.low = 2'b11;
    u.w = {36'h0, 64'hffff_0000_1234_5678};
    k = 7'b1011011;
    anon.st = T;
    anon.v = 6'h2a;
    $display("%0d %0d %0d %0d %0d %0d %0d", $bits(e_t), $bits(eb_t), $bits(s_t), $bits(wide_t), $bits(bits_t), $bits(pk_t), $bits(anon));
    $display("%b %b %b %h %h", foo.bits, foo.words2.hig, foo.words.hig, u.q.h, u.q.l);
    $display("%b %b %b %0d %h", k.u.w, k.u.t[1], k.f, anon.st, anon);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_anonymous_type_locals(engine):
    assert _run(_ANONYMOUS_LOCALS, engine) == [
        "fk 2 1",
        "in 3 12 6 8",
        "td ffdeadbeef ff00000001",
        "fs 00000021 00000041",
        "al 9 6",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_anonymous_struct_and_union_members(engine):
    assert _run(_ANONYMOUS_MEMBERS, engine) == [
        "32 8 80 100 4 7 8",
        "1011 10 10 0000000003fff 3000012345678",
        "101101 101 1 2 aa",
    ]


@pytest.mark.parametrize("emit", [emit_design, format_design])
def test_inline_anonymous_types_round_trip(emit):
    for src in (_ANONYMOUS_LOCALS, _ANONYMOUS_MEMBERS):
        text = emit(parse_text(src))
        assert emit(parse_text(text)) == text
        assert "__anon_type" not in text  # (printed where declared)
    text = emit(parse_text(_ANONYMOUS_LOCALS))
    assert "enum logic [1:0] {A, B, C} e, e2;" in text
    assert _run(text, "reference") == _run(_ANONYMOUS_LOCALS, "reference")
    text = emit(parse_text(_ANONYMOUS_MEMBERS))
    assert _run(text, "reference") == _run(_ANONYMOUS_MEMBERS, "reference")
