"""System functions Icarus Verilog has beyond the standard ones, and the
real ``%`` (found 2026-12-18 by ivtest; see sim/icarus_functions.py,
sim/reals.py `resolve_ams_functions`). Expected output is Icarus's
(``-gverilog-ams`` for the Verilog-AMS names).

Before: each of these functions was refused as unsupported (``$abs``,
``$min``, ``$max``, ``$abstime``, ``$sizeof``, ``$is_signed``,
``$ivlh_to_unsigned``, ``$deposit``, ``$fread``, ``atoreal``), an undeclared
function (``abs``, ``sqrt``, ...) or a TypeError (``%`` of reals);
``$itor(10.5)`` was 10.5, not 11; a real function's call in a function
lowered after it rounded its real argument (``half(half(x))``); a parameter
concatenating other parameters (``{S1, CLR}``), or a string parameter in an
expression (``"ab" & 9'h1ff``), was x; and a ``parameter string``'s methods
were unresolved calls.
"""

from __future__ import annotations

import pytest

from veriforge.sim.testbench import Simulator
from veriforge.transforms.tree_to_model import tree_to_design
from veriforge.verilog_parser import verilog_parser

from .engines import ENGINES


def _display(source: str, engine: str, max_time: int = 100) -> list[str]:
    design = tree_to_design(verilog_parser(start="source_text").build_tree(source))
    sim = Simulator(design.modules[-1], engine=engine, design=design)
    sim.run(max_time=max_time)
    return sim.display_output


_REALS = """module t;
  real r, m, q; integer i; reg [7:0] u; reg signed [7:0] s;
  parameter real P = 7.5 % 2;
  parameter PA = $abs(-1.5), PM = $min(1, 2.5), PX = $max(3'b110, 1);
  function real half(input real x); half = x / 2; endfunction
  function real quarter(input real x); quarter = half(half(x)); endfunction
  always @* q = r % m;
  initial begin
    r = 5.5; m = 2.0; u = 8'hF0; s = -8'sd5; i = -3;
    #1 $display("%g %g %g %g %g", q, r % m, -r % m, 7 % 2.5, P);
    $display("%g %g %g %g", PA, PM, PX, quarter(10.0));
    $display("%g %g %g %g %0d", $abs(i), $abs(s), $min(u, s), $max(s, 3), $abs(i));
    r = 10.5; $display("%g %g %g %g", $itor(r), $itor(-1.5), $itor(1.0/0.0), $itor(7));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_real_modulus_abs_min_max_and_itor(engine):
    # (Icarus's `$abs`/`$min`/`$max` are real: `$min(u, s)` compares 240.0
    # with -5.0; `$itor` of a real rounds it first, an infinity to 0.)
    assert _display(_REALS, engine) == [
        "1.5 1.5 -1.5 2 1.5",
        "1.5 1 6 2.5",
        "3 5 -5 3 3",
        "11 -2 0 7",
    ]


_AMS = """module t;
  reg signed [7:0] s; reg [7:0] u; reg signed [69:0] w; real r;
  initial begin
    s = -8'sd5; u = 8'hF0; w = -70'sd5; r = -2.5;
    #1 $display("%0d %0d %0d %0d", abs(s), abs(u), abs(w), $bits(abs(s)));
    $display("%g %g %g %g %g %g %g", abs(r), min(r, 1), max(1, 2.5), log(100.0), ln(1.0), sqrt(2), pow(2, 10));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_verilog_ams_math_functions(engine):
    # (`abs` of an integer stays an integer, at its width: of a 70-bit one too.)
    assert _display(_AMS, engine) == ["5 240 5 8", "2.5 -2.5 2.5 2 0 1.41421 1024"]


def test_ams_function_names_yield_to_declared_functions():
    source = """module t;
  function integer abs(input integer x); abs = 42; endfunction
  initial $display("%0d", abs(-1));
endmodule
"""
    assert _display(source, "reference") == ["42"]


_ICARUS = """`timescale 1ms/1us
module t;
  parameter S1 = 2'd1, CLR = 1'b0;
  parameter CAT = {S1, CLR, S1};
  localparam STR = "ab";
  localparam MASKED = STR & 9'h1ff;
  parameter string NUM = "12.5e1";
  parameter one = 1, two = 2;
  parameter diff = one - two;
  reg signed [7:0] sv; reg [69:0] wide; reg [8:0] rg; reg [7:0] mem [1:4];
  integer fd, n, k; real r; string txt;
  initial begin
    $display("%b %0d %b %0d", CAT, $sizeof(CAT), MASKED, $sizeof(wide));
    $display("%b%b%b%b%b", $is_signed(sv), $is_signed(wide), $is_signed(diff), $is_signed(sv >>> 1), $is_signed(sv[3:0]));
    $display("%0d %0d", $ivlh_to_unsigned(1000 / $signed(13'd50), 12), $bits($ivlh_to_unsigned(-1, 70)));
    $deposit(sv, -8'sd7); wide = 70'h3F_0000_0000_0000_0001; $display("%0d %h", sv, wide);
    txt = "  -3.5e2x"; r = txt.atoreal(); $display("%g %g %g", r, NUM.atoreal(), txt.atoi());
    #2; $display("%g", $abstime);
    fd = $fopen("FILE", "r");
    n = $fread(rg, fd); $display("%0d %b", n, rg);
    n = $fread(mem, fd, 2, 2); $display("%0d %s %s %b", n, mem[2], mem[3], mem[4]);
    n = $fread(mem, fd); $display("%0d %s %s %s %s", n, mem[1], mem[2], mem[3], mem[4]);
    n = $fread(wide, fd); $display("%0d %h", n, wide);
    n = $fread(rg, fd); $display("%0d %b", n, rg);
    $fclose(fd);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_icarus_system_functions(engine, tmp_path):
    # ($fread fills a word's bytes most significant first, keeping the
    # unread low bits of the one the file ends in; a memory's start is a
    # declared address.)
    data = tmp_path / "data.txt"
    data.write_bytes(b"ab0123456789\n")
    source = _ICARUS.replace("FILE", data.as_posix())
    assert _display(source, engine, max_time=10) == [
        "01001 5 0000000101100010 70",
        "10110",
        "20 70",
        "-7 3f0000000000000001",
        "-350 125 0",
        "0.002",
        "2 101100010",
        "2 0 1 xxxxxxxx",
        "4 2 3 4 5",
        "5 363738390a00000001",
        "0 101100010",
    ]


def test_deposit_to_a_net_is_refused():
    source = """module t;
  reg in; wire w = in;
  initial $deposit(w, 1'b1);
endmodule
"""
    with pytest.raises(NotImplementedError, match=r"\$deposit to a net"):
        _display(source, "reference")
