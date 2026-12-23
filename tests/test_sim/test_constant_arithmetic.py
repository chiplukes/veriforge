"""``$clog2`` of signed constants, ``===`` in parameters and ``$countbits``
with signal control bits, the same on every engine (2026-12-20); expected
output is Icarus's.

Each was wrong on every engine: ``$clog2`` of a signed negative constant
(``-(2**31)``, ``8'sh80``, a signed parameter) was the clog2 of its unsigned
bits, where Icarus gives at least 32 (ivtest clog2); a parameter using
``===``/``!==`` read x (ivtest signed_equality); and ``$countbits(e, b)``
with a signal control bit was refused (ivtest sf_countbits).
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(source: str, engine: str) -> list[str]:
    design = parse_text(source)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=100)
    return sim.display_output


# Signed negative constants give at least 32; unsigned ones, a signed
# variable, reals and positive values the plain clog2 (70 bits included).
_CLOG2 = """module t;
  parameter P = $clog2(-8'd5);
  parameter Q = $clog2(-8'sd5);
  parameter signed [7:0] S = -5;
  parameter PS = $clog2(S);
  parameter P31 = $clog2(-(2**31));
  integer r; reg signed [31:0] s = 32'sh80000000;
  initial begin
    $display("%0d %0d %0d %0d", P, Q, PS, P31);
    $display("%0d %0d %0d %0d %0d", $clog2(-(2**31)), $clog2(2**31), $clog2(8'sh80), $clog2(-8'd5), $clog2(S));
    $display("%0d %0d %0d %0d", $clog2(s), $clog2(-(40'sd5)), $clog2(-(70'sd2**68 + 3)), $clog2(-5.0));
    $display("%0d %0d", $clog2(70'h20_0000_0000_0000_0001), $clog2(32'sd2**30));
  end
endmodule
"""

# `===`/`!==` in a parameter, signed operands of different widths sign-extended.
_CASE_EQUALITY = """module t;
  parameter a = 6'sb111000 === 4'sb1000;
  parameter b = 6'sbxxx000 === 4'sbx000;
  parameter c = 6'sbzzz000 == 4'sbz000;
  parameter d = 6'b111000 === 4'b1000;
  parameter e = 70'h3f_0000_0000_0000_0001 !== 70'h3f_0000_0000_0000_0001;
  parameter f = 4'b10x0 !== 4'b10x0;
  initial $display("%b %b %b %b %b %b", a, b, c, d, e, f);
endmodule
"""

# Control bits that are signals: 1, x and z values, a 3-bit one (its least
# significant bit counts) and a 70-bit argument.
_COUNTBITS = """module t;
  reg [3:0] e = 4'b10zx; reg b0 = 0, b1 = 1, bz = 1'bz; reg [2:0] w = 3'b110; reg [69:0] big;
  initial begin
    big = {2'b1z, 4'hx, 64'h0000_0000_ffff_0001};
    $display("%0d %0d %0d %0d", $countbits(e, b0), $countbits(e, b1, 1'bx), $countbits(e, bz), $countbits(e, w));
    $display("%0d %0d", $countbits(big, b1), $countbits(big, b0, bz));
    b0 = 1'bx;
    $display("%0d", $countbits(e, b0));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_clog2_of_signed_negative_constants(engine: str) -> None:
    assert _run(_CLOG2, engine) == ["8 32 32 32", "32 32 32 8 32", "31 40 70 32", "70 30"]


@pytest.mark.parametrize("engine", ENGINES)
def test_case_equality_in_parameters(engine: str) -> None:
    assert _run(_CASE_EQUALITY, engine) == ["1 1 x 0 0 0"]


@pytest.mark.parametrize("engine", ENGINES)
def test_countbits_with_signal_control_bits(engine: str) -> None:
    assert _run(_COUNTBITS, engine) == ["1 2 1 1", "18 48", "1"]


# A string into a constant function's integral input is its bits (2026-12-21):
# `~` of it raised a Python TypeError (ivtest br_gh345).
_STRINGS = """module t;
  parameter P = "FOO";
  function automatic [23:0] flip(input [23:0] v);
    flip = ~v;
  endfunction
  function automatic [79:0] pad(input [79:0] v);
    pad = v + 1;
  endfunction
  localparam [23:0] A = flip(P);
  localparam [79:0] B = pad("HELLO");
  localparam C = flip(P) == flip("FOO");
  initial $display("%h %h %0d", A, B, C);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_string_argument_of_a_constant_function(engine: str) -> None:
    assert _run(_STRINGS, engine) == ["b9b0b0 000000000048454c4c50 1"]


# A signed, sized parameter whose value has its sign bit set is negative:
# `-2**31 / -1` folded as two unsigned values (quotient 0; ivtest
# br_gh199b) and `D < 0` was 0. An operation with an unsigned operand stays
# unsigned (`8'h80 / D`, `{1'b1, 69'b0} / D70`).
_SIGNED_PARAMETERS = """module t;
  localparam signed [31:0] n1 = 32'h8000_0000;
  localparam signed [31:0] d1 = 32'hFFFF_FFFF;
  localparam signed [31:0] q1 = n1 / d1;
  localparam signed [31:0] m1 = n1 % d1;
  localparam signed [63:0] n2 = 64'h8000_0000_0000_0000;
  localparam signed [63:0] d2 = 64'hFFFF_FFFF_FFFF_FFFF;
  localparam signed [63:0] q2 = n2 / d2;
  localparam signed [69:0] d70 = 70'h3f_ffff_ffff_ffff_ffff;
  localparam signed [69:0] q70s = -70'sd6 / d70;
  localparam signed [69:0] q70u = {1'b1, 69'b0} / d70;
  localparam integer i1 = 32'hFFFF_FFFE;
  localparam lt = d1 < 0;
  localparam signed [7:0] d8 = 8'hFF;
  localparam signed [7:0] q8 = 8'h80 / d8;
  localparam gtu = d8 > 8'd1;
  initial begin
    $display("%h %h %h", q1, m1, q2);
    $display("%0d %0d %0d %0d %0d %h %0d", q70s, q70u, i1, lt, d8, q8, gtu);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_signed_parameters_are_negative(engine: str) -> None:
    assert _run(_SIGNED_PARAMETERS, engine) == ["80000000 00000000 8000000000000000", "6 0 -2 1 -1 00 1"]
