"""Signedness of parameters, struct members and task outputs, and struct
members with several packed ranges, on every engine (expected values:
Icarus 14; the struct file Verilator 5.050, as Icarus can't index a
member's dimension with a variable).

Found 2026-11-25, all silent:

- an untyped parameter with a signed value (`localparam W = -A + 1`,
  `parameter Q = -4`) was unsigned: `W < 0` was false, `%0d` printed
  4294967294; an `int`/`integer`/`byte` parameter was unsigned too, and
  `int unsigned` could not be told from `int`; a `byte` parameter was 32
  bits wide;
- a signed struct member (`int n`, `byte b`, `logic signed [3:0] s`) read
  unsigned, `int unsigned u` had type "unsigned" (1 bit wide), and a
  `struct packed signed` variable was unsigned;
- a member with several packed ranges (`logic [1:0][3:0] p`) kept only its
  last one: 4 bits wide, `v.p[1]` was bit 1;
- an output port a task didn't write read 0, not x.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=100)
    return sim.display_output


_PARAMS = """\
module child #(parameter P = 1, parameter [7:0] R = 1) (output int y, output int z);
  assign y = P < 0 ? 1 : 0;
  assign z = R < 0 ? 1 : 0;
endmodule
module top;
  localparam A = 3;
  localparam W = -A + 1;
  localparam V = A - 5;
  parameter Q = -4;
  localparam [7:0] R = -A;
  localparam S = -8'sd3;
  localparam int I = -5;
  localparam integer J = -2;
  localparam int unsigned U = 3;
  localparam byte B = -1;
  localparam signed [7:0] K = -3;
  localparam logic [7:0] L = -3;
  int y1, z1, y2;
  child #(.P(-2), .R(-2)) c1 (.y(y1), .z(z1));
  child #(.P(8'd200)) c2 (.y(y2), .z());
  initial begin
    #1;
    $display("%0d %0d %0d %0d %0d", W, V, Q, R, S);
    $display("%0d %0d %0d %0d %0d %0d", I, J, U, B, K, L);
    $display("%0d %0d %0d %0d %0d %0d %0d", W < 0, Q < 0, I < 0, J < 0, B < 0, U - 4 < 0, L < 0);
    $display("%0d %0d %0d %0d", y1, z1, y2, $bits(B));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_parameter_signedness(engine):
    assert _run(_PARAMS, engine) == [
        "-2 -2 -4 253 -3",
        "-5 -2 3 -1 -3 253",
        "1 1 1 1 1 0 0",
        "1 0 0 8",
    ]


def test_parameter_types_round_trip():
    src = (
        "module t #(parameter int P = -1, parameter int unsigned Q = 2) ();\n"
        "  localparam byte unsigned B = 1; localparam signed [7:0] K = -3;\n"
        "  typedef struct packed { int n; int unsigned u; logic [1:0][3:0] p; } s_t;\n"
        "  typedef enum int unsigned {A, C} e_t;\n"
        "endmodule\n"
    )
    text = emit_design(parse_text(src))
    for piece in ("parameter int P", "int unsigned Q", "byte unsigned B", "int n;", "int unsigned u;"):
        assert piece in text, (piece, text)
    assert "logic [1:0][3:0] p;" in text and "enum int unsigned {A, C}" in text
    assert emit_design(parse_text(text)) == text
    module = parse_text(text).modules[0]
    assert [(p.name, p.signed) for p in module.parameters] == [("P", True), ("Q", False), ("B", False), ("K", True)]


_STRUCTS = """\
module top;
  parameter W = 4;
  typedef struct packed {
    int n;
    int unsigned u;
    byte b;
    logic signed [3:0] s;
    logic [1:0][W-1:0] p;
    logic [0:2][1:0] a;
    shortint unsigned h;
    logic [3:0] q;
  } s_t;
  typedef struct packed signed { logic [3:0] hi; logic [3:0] lo; } ss_t;
  typedef struct packed { ss_t in; logic [69:0] wide; } outer_t;
  s_t v;
  ss_t w;
  outer_t o;
  s_t arr [2];
  int k;
  integer x;
  initial begin
    v = '0;
    v.n = -3; v.u = -1; v.b = -2; v.s = 4'b1010; v.h = 16'hffff; v.q = 4'hf;
    v.p[1] = 4'h5; v.p[0] = 4'h9; v.p[1][3] = 1'b1;
    v.a[0] = 2'b01; v.a[2] = 2'b11;
    $display("%0d %0d %0d %0d %0d %0d", v.n, v.u, v.b, v.s, v.h, v.q);
    $display("%0d %0d %0d %0d", v.n < 0, v.b < 0, v.s < 0, v.u < 0);
    x = v.s; $display("%0d", x);
    $display("%h %h %h %b %b %b", v.p, v.p[1], v.p[0], v.p[1][3], v.a[0], v.a[2]);
    k = 1; $display("%h %b", v.p[k], v.p[k][k]);
    w = 8'hf5; $display("%0d %0d %0d", w, w < 0, w.hi);
    o.in = 8'h80; o.wide = 70'h3f_ffff_ffff_ffff_ffff;
    $display("%0d %h %0d", o.in, o.wide, o.in.hi);
    arr[1] = '0; arr[1].n = -7; k = 1; $display("%0d %0d", arr[1].n, arr[k].n);
    $display("%0d", $bits(v));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_struct_member_types(engine):
    assert _run(_STRUCTS, engine) == [
        "-3 4294967295 -2 -6 65535 15",
        "1 1 1 0",
        "-6",
        "d9 d 9 1 01 11",
        "d 0",
        "-11 1 15",
        "-128 3fffffffffffffffff 8",
        "-7 -7",
        "110",
    ]


_TASK_OUTPUTS = """\
module top;
  reg [3:0] q; bit [3:0] b; reg [69:0] w; int n;
  task automatic get(input int k, output logic [3:0] o, output bit [3:0] ob, output logic [69:0] ow, output int on);
    if (k > 0) begin o = k; ob = k; ow = {k, 66'h0} | 70'h1; on = k; end
  endtask
  initial begin
    q = 1; b = 1; w = 1; n = 1;
    get(0, q, b, w, n);
    $display("%b %b %h %0d", q, b, w, n);
    get(3, q, b, w, n);
    $display("%b %b %h %0d", q, b, w, n);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unwritten_task_outputs(engine):
    assert _run(_TASK_OUTPUTS, engine) == [
        "xxxx 0000 xxxxxxxxxxxxxxxxxx 0",
        "0011 0011 0c0000000000000001 3",
    ]
