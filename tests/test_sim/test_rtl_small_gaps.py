"""Small RTL gaps closed 2026-12-09, on every engine (values wider than 64
bits). Expected output: Icarus 12 where it accepts the source (wildcard
equality without `inside`, unsigned enums, enum name ranges, the combined
_MISC source with its redeclared scalar ports given ranges), else checked
by hand (typedef aliases and packed typedef arrays: Icarus rejects the
variable index into a struct member array).

- typedef aliases (`typedef word_t [1:0] dword_t;`), multi-range and
  unpacked typedefs, struct members of a packed typedef array type and
  member paths with an index in the middle (`r.list[i].hi`): did not parse,
  or a multi-range typedef was 2 bits wide;
- `==?`/`!=?` (did not parse) and `inside` with x/z in a value (used `==`);
- enum name ranges (`S[3]`, `T[5:4]`), an x-valued member (its x was
  lost), `enum byte unsigned` (was signed) and an enum whose base is a
  typedef's name (did not parse);
- keywordless parameter ports (`#(W = 8, int D = 4, localparam L = 3, int
  L2 = L + 1)`: L2 is a localparam), forward typedefs, stray `;`
  (`end;`, `endmodule;`, a null statement in a function, an attributed
  one), `macromodule`, `$` in identifiers (`_$n1`), `@(edge clk)`, an
  untyped first task/function port (`task show(p, q)`, `f([99:0] x, y)`:
  y is 100 bits), `input wire t_var vi`;
- an old-style port redeclared as a reg (`input l; reg [4:0] l;`): the
  local shadowed the port, so reference/compiled read x and vm 1 bit.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_TYPEDEF_ALIASES = """\
package pkg;
  typedef logic [69:0] w70_t;
  typedef w70_t [1:0] w70x2_t;
endpackage
module sub(input pkg::w70x2_t i, output pkg::w70_t o);
  assign o = i[1] ^ i[0];
endmodule
module top;
  import pkg::*;
  typedef struct packed { logic [3:0] hi; logic [65:0] lo; } e_t;
  typedef e_t [1:0] e2_t;
  typedef e2_t e2b_t;
  typedef logic signed [1:0][3:0] n_t;
  typedef logic [7:0] mem_t [4];
  typedef enum logic [1:0] {A, B, C} st_t;
  typedef st_t st2_t;
  typedef struct packed { logic [7:0] tag; e_t [2:0] list; } r_t;
  e2b_t x;
  e2_t [1:0] xx;
  n_t n;
  mem_t m;
  st2_t s;
  r_t r;
  w70x2_t wi;
  w70_t wo;
  int i;
  sub u (.i(wi), .o(wo));
  initial begin
    x[1] = {4'h9, 66'h3_0000_0000_0000_0005}; x[0].hi = 4'h7; x[0].lo = 66'h1;
    xx[1] = x; xx[0][1].lo = 66'h2_0000_0000_0000_0003;
    n = 8'hf5; m[3] = 8'hab; s = C;
    r.tag = 8'h5a;
    for (i = 0; i < 3; i = i + 1) begin
      r.list[i].hi = i + 1;
      r.list[i].lo = {2'b10, 64'h0} + i;
    end
    wi[1] = 70'h3f_0000_0000_0000_0001; wi[0] = 70'h00_0000_0000_0000_0003;
    #1;
    $display("%0d %0d %0d %0d %0d %0d", $bits(e2_t), $bits(e2b_t), $bits(n_t), $bits(mem_t), $bits(r_t), $bits(w70x2_t));
    $display("%h %h %h %h", x, x[1].lo, x[0].hi, xx[0][1].lo);
    $display("%0d %h %0d %h %s", n[1], n, $signed(n[0]), m[3], s.name());
    $display("%h", r);
    i = 2;
    $display("%h %h %h", r.list[i].hi, r.list[1].lo, r.list[i]);
    $display("%h", wo);
  end
endmodule
"""

_WILDCARD_EQUALITY = """\
module top;
  reg [69:0] a, p;
  reg signed [3:0] s;
  reg [7:0] u;
  wire w;
  reg [3:0] op;
  assign w = a ==? {6'b11zz00, 64'hx};
  function automatic logic f(input [3:0] v);
    reg [3:0] pat;
    pat = 4'b1x0z;
    f = v ==? pat;
  endfunction
  initial begin
    a = {6'b110100, 64'h1234}; p = {70{1'bx}}; p[69:68] = 2'b11;
    #1 $display("%b %b %b %b", w, a ==? p, a !=? p, a ==? {6'b0, 64'hx});
    a[2] = 1'bx;
    #1 $display("%b %b %b", w, a ==? {1'b1, 69'bx}, a ==? 70'b100);
    s = -2; u = 8'hfe;
    $display("%b %b %b", s ==? 8'sb1111111x, u ==? s, s ==? 4'sb111x);
    for (op = 0; op < 4; op = op + 1)
      $display("%0d %b %b %b", op, op inside {4'b00?1, 4'b0010}, op inside {[4'd2:4'd3]}, f(op | 4'b1000));
  end
endmodule
"""

_UNSIGNED_ENUM = """\
module top;
  typedef int unsigned u32;
  typedef byte unsigned u8;
  enum byte unsigned { A = 8'd200, B } e;
  u32 v = -1;
  u8 b = 8'hff;
  int i = 200;
  initial begin
    e = A;
    $display("%0d %0d %0d %0d %0d", v > 0, b, b > 0, e == i, e);
  end
endmodule
"""

_ENUM_RANGES = """\
module top;
  typedef enum logic [69:0] { S[3] = 70'h2_0000_0000_0000_0000, T[5:4], U, X = 70'bx } e_t;
  e_t e;
  initial begin
    e = S2;
    $display("%h %h %h %h %s", S0, S2, T4, U, e.name());
    e = X;
    $display("%b", e === 70'bx);
  end
endmodule
"""

_MISC = """\
typedef struct packed_fwd_t;
typedef enum integer { VA, VB, VC } t_var;
typedef logic [69:0] w_t;
macromodule sub #(W = 8, V = W + 2, int D = 4, parameter signed [3:0] N = -2, localparam L = 3, int L2 = L + 1)
  (input wire t_var vi, output t_var vo, input wire w_t wi, output wire w_t wo);
  assign vo = vi;
  assign wo = wi + 1'b1;
  initial $display("%0d %0d %0d %0d %0d %0d", W, V, D, N, L, L2);
endmodule;
module top;
  typedef logic [2:0] num_t;
  typedef enum num_t { A = 5, B } e_t;
  t_var i, o;
  w_t a, b;
  e_t e;
  integer _$n1 = 0, edges = 0;
  reg [3:0] y$q;
  reg clk = 0;
  reg [99:0] w;
  reg [7:0] t;
  function [4:0] finv;
    input l;
    reg [4:0] l;
    ;
    finv = ~l;
  endfunction
  function automatic [99:0] add(input [99:0] x, y); return x + y; endfunction
  task show(p, q); $display("%0d,%0d", p, q); endtask
  task tk; output o; reg [7:0] o; o = 8'ha5; endtask
  sub #(.W(100)) u (i, o, a, b);
  always @(edge clk) edges = edges + 1;
  initial begin
    i = VC; a = 70'h0f_ffff_ffff_ffff_ffff; e = B; y$q = 4'd9; _$n1 = 7;
    #1 clk = 1; #1 clk = 0; #1;
    (* attr = 1 *) ;
    ;
    w = add({100{1'b1}}, 100'd2);
    tk(t);
    $display("%0d %h %0d %0d", o, b, e, $bits(e));
    $display("%0d %0d %0d %h %h %h", _$n1, y$q, edges, finv(32'hab), w, t);
    show(0, 1);
  end;
endmodule;
"""


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=20)
    return sim.display_output


@pytest.mark.parametrize("engine", ENGINES)
def test_typedef_aliases_and_packed_typedef_arrays(engine):
    assert _run(_TYPEDEF_ALIASES, engine) == [
        "140 140 8 32 218 140",
        "9c0000000000000015c0000000000000001 30000000000000005 7 20000000000000003",
        "15 f5 5 ab C",
        "168e000000000000000228000000000000000460000000000000000",
        "3 20000000000000001 0e0000000000000002",
        "3f0000000000000002",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_wildcard_equality_and_inside(engine):
    assert _run(_WILDCARD_EQUALITY, engine) == [
        "1 1 0 0",
        "1 1 0",
        "1 0 1",
        "0 0 0 1",
        "1 1 0 1",
        "2 1 1 0",
        "3 1 1 0",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_unsigned_enum(engine):
    assert _run(_UNSIGNED_ENUM, engine) == ["1 255 1 1 200"]


@pytest.mark.parametrize("engine", ENGINES)
def test_enum_name_ranges_and_x_member(engine):
    assert _run(_ENUM_RANGES, engine) == [
        "020000000000000000 020000000000000002 020000000000000004 020000000000000005 S2",
        "1",
    ]


_MISC_OUT = [
    "100 102 4 -2 3 4",
    "2 100000000000000000 6 3",
    "7 9 2 14 0000000000000000000000001 a5",
    "0,1",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_small_syntax_gaps(engine):
    assert _run(_MISC, engine) == _MISC_OUT


def test_small_syntax_gaps_model():
    sub = parse_text(_MISC).get_module("sub")
    assert [(p.name, p.is_local) for p in sub.parameters] == [
        ("W", False),
        ("V", False),
        ("D", False),
        ("N", False),
        ("L", True),
        ("L2", True),
    ]
    assert [(p.name, p.net_type, p.data_type) for p in sub.ports][:2] == [
        ("vi", "wire", "t_var"),
        ("vo", None, "t_var"),
    ]


@pytest.mark.parametrize("src", [_TYPEDEF_ALIASES, _ENUM_RANGES, _MISC])
def test_emitted_source_simulates_the_same(src):
    assert _run(emit_design(parse_text(src)), "reference") == _run(src, "reference")


_WRITE_IN_TASK = """\
module top;
  initial main;
  task main;
    reg [69:0] a;
    begin
      a = 70'h3f_0000_0000_0000_0001;
      $write("PASSED\\n");
      $write("a%h", a);
      $write("b\\n");
      $display("c\\n");
      $display("d");
    end
  endtask
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_write_text_joins_the_next_display(engine):
    # A `$write`'s own "\n" stays in its entry: the compiled engine's native
    # code (a task called from `initial`, found with pr1650842) split on it.
    assert _run(_WRITE_IN_TASK, engine) == ["PASSED\na3f0000000000000001b\nc\n", "d"]
