"""Constant values computed at elaboration, the same on every engine
(2026-12-19); expected output is Icarus's.

Each case was wrong on every engine: a 2-state parameter (``bit``, ``int``)
kept its value's x and z bits and a signed x parameter was zero-extended;
a constant function of an x argument read all x (the integer folder has no
x), as did its ``bit`` ports and return; ``8'(v) + 'd0`` of a signed ``v``
sign-extended in a constant function; a function's unpacked array local
didn't hold values; a static local's initializer was lost in a constant
call; ``$clog2`` of a real took the double's bit pattern; a module's
``defparam`` of its own parameter was ignored or rejected; a range bound
with sized arithmetic was computed without overflow (ivtest pr3149494);
and ``'1`` read as 32 bits in a comparison, concatenation, select index,
display argument and untyped parameter.
"""

from __future__ import annotations

import pytest

from veriforge.sim.testbench import Simulator
from veriforge.transforms.tree_to_model import tree_to_design
from veriforge.verilog_parser import verilog_parser

from .engines import ENGINES

_PARAMETERS = """module t;
  localparam logic signed [7:0] sx = 8'bx0z00111;
  localparam logic [7:0] ux = 8'bx0z00111;
  localparam bit [11:0] b1 = ux;
  localparam bit signed [11:0] b2 = sx;
  localparam logic signed [11:0] l2 = sx;
  localparam int i1 = ux;
  localparam bit [69:0] w1 = {62'b0, ux};
  localparam logic [69:0] w2 = sx;
  localparam bit [3:0] b3 = 4'bx1z1;
  initial $display("%b %b %b %h %b %b %b", b1, b2, l2, i1, w1, w2, b3);
endmodule
"""

_FUNCTIONS = """module t;
  localparam logic [7:0] ux = 8'bx0z00111;
  function bit [11:0] f2(input bit [11:0] v); f2 = v; endfunction
  function logic [7:0] h(input logic [7:0] v); h = {v[3:0], v[7:4]}; endfunction
  function bit [3:0] fr(input logic [3:0] v); fr = v; endfunction
  function [31:0] c8su(input signed [5:0] v); c8su = 8'(v) + 'd0; endfunction
  function [7:0] sw(input [7:0] v);
    reg [3:0] tmp [1:2];
    begin tmp[1] = v[3:0]; tmp[2] = v[7:4]; sw = {tmp[1], tmp[2]}; end
  endfunction
  function [7:0] half(input [7:0] v);
    reg [3:0] tmp [0:1];
    begin tmp[0] = v[3:0]; half = {tmp[0], tmp[1]}; end
  endfunction
  function [71:0] wf(input [71:0] v); wf = {v[7:0], v[71:8]}; endfunction
  function integer acc(input integer v);
    static integer a = 1;
    a = a + v;
    return a;
  endfunction
  localparam p1 = f2(ux), p2 = h(ux), p3 = fr(4'bx01z), p4 = c8su(6'h3f), p5 = sw(8'ha5), p6 = half(8'ha5);
  localparam p7 = wf({8'h5a, 64'h0123456789abcdef}), p8 = acc(2), p9 = acc(3);
  reg [7:0] r1, r2; bit [7:0] r3;
  task tk(input bit [7:0] v, output [7:0] o); o = v; endtask
  initial begin
    r1 = sw(8'ha5); r2 = half(8'h3c); tk(8'bx0z00111, r3);
    $display("%b %b %b %h %h %h", p1, p2, p3, p4, p5, p6);
    $display("%h %0d %0d %h %h %b", p7, p8, p9, r1, r2, r3);
  end
endmodule
"""

_ELABORATION = """module sub;
  parameter q = 1;
  parameter q2 = q + 1;
  defparam q = 7;
  initial #1 $display("q=%0d q2=%0d", q, q2);
endmodule
module t;
  parameter c = 3'd4;
  parameter [3:0] s = c + 3'd5;
  parameter s2 = c + 2'd1;
  defparam c = 2'd2;
  sub u();
  reg [4'b1111 + 4'b0001 >> 1:0] x;
  reg [4'b1111 + 1 >> 1:0] y;
  reg [8'd200 + 8'd100 : 0] z;
  real r;
  initial begin
    x = -1; y = -1; z = -1; r = -1.0e15;
    $display("%b %b %0d %b %b %0d", c, s, s2, x, y, $bits(z));
    $display("%0d %0d %0d %0d %0d", $clog2(-1.0), $clog2(r), $clog2(1.0e20), $clog2(8.49999), $clog2(-70'sd1));
  end
endmodule
"""

_FILLS = """module t;
  parameter P = '1;
  wire [3:0] wp = P;
  reg [3:0] v;
  reg [71:0] wv;
  initial begin
    v = 4'b0010; wv = '1;
    #1;
    $display("%b %b %b %b %b", 4'hf === '1, {4'h0, '1}, {2{'1}}, v['1], wp);
    $display("%b %b %h %b", wv === '1, 72'h0 !== '0, wv, '1);
  end
endmodule
"""


def _run(source: str, engine: str) -> list[str]:
    design = tree_to_design(verilog_parser(start="source_text").build_tree(source))
    top = next(m for m in design.modules if m.name == "t")
    sim = Simulator(top, engine=engine, design=design)
    sim.run(max_time=100)
    return sim.display_output


@pytest.mark.parametrize("engine", ENGINES)
def test_two_state_and_signed_x_parameters(engine: str) -> None:
    assert _run(_PARAMETERS, engine) == [
        "000000000111 000000000111 xxxxx0z00111 00000007 " + "0" * 67 + "111 " + "x" * 63 + "0z00111 0101"
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_constant_functions_run_four_state(engine: str) -> None:
    assert _run(_FUNCTIONS, engine) == [
        "000000000111 0111x0z0 0010 000000ff 5a 5x",
        "ef5a0123456789abcd 3 4 5a cx 00000111",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_own_defparams_range_overflow_and_real_clog2(engine: str) -> None:
    assert _run(_ELABORATION, engine) == ["10 0111 3 1 111111111 45", "32 51 67 3 70", "q=7 q2=8"]


@pytest.mark.parametrize("engine", ENGINES)
def test_fill_literals_are_one_bit_self_determined(engine: str) -> None:
    assert _run(_FILLS, engine) == ["1 00001 11 1 0001", "1 0 ffffffffffffffffff 1"]
