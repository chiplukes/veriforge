"""``$display``-family formatting across engines (found 2026-10-08; see
sim/display_format.py). Expected output is Icarus Verilog's.

Before: every engine printed a value containing x as a lone ``x``, never
padded ``%h``/``%b``/``%o``/``%d`` to the value's width, printed signed
values unsigned and dropped arguments left over after a format string;
compiled also ignored x bits and truncated wide arguments to 64 bits (and
left a negative signed declaration initializer x), and vm-fast printed a
wide argument as 0.
"""

from __future__ import annotations

import pytest

from veriforge.sim.testbench import Clock, Simulator
from veriforge.transforms.tree_to_model import tree_to_design
from veriforge.verilog_parser import verilog_parser

from .engines import ENGINES

_SRC = """module t(input clk);
  reg [7:0] a = 8'h05; reg [7:0] x8 = 8'bxxxx0101;
  reg [9:0] m = 10'b1x_xx11_0x0x; reg [7:0] ax = 8'hxx; reg [7:0] p = 8'b0000_00x1;
  reg signed [7:0] s = -8'sd5; reg [31:0] i = 7; integer k = -3;
  reg [99:0] w = {4'b1010, 96'h1}; reg [99:0] wx = {4'b1x10, 96'h1}; reg signed [99:0] ws = -100'sd12345678901234567890;
  reg [64:0] w65 = {1'b1, 64'd0};
  always @(posedge clk) begin
    $display("[%h][%0h][%5h][%05h][%1h]", a, a, a, a, a);
    $display("[%b][%0b][%12b][%012b]", a, a, a, a);
    $display("[%o][%0o][%5o]", a, a, a);
    $display("[%d][%0d][%5d][%05d][%1d]", a, a, a, a, a);
    $display("[%d][%0d][%d][%0d][%d][%d]", s, s, i, i, k, k);
    $display("[%h][%h][%h][%h]", x8, m, ax, p);
    $display("[%o][%o]", x8, m);
    $display("[%d][%d][%d][%0d][%5d]", x8, ax, p, ax, ax);
    $display("[%b][%0b]", m, p);
    $display("[%0h][%0o][%0b][%0d]", 8'h00, 8'h00, 8'h00, 8'h00);
    $display("[%0h][%0b]", ax, x8);
    $display("[%h][%d][%0d][%o]", w, w, w, w);
    $display("[%h][%d][%b]", wx, wx, w65);
    $display("[%d][%0d][%h]", ws, ws, ws);
    $display(a, s, k);
    $display("a=", a, " s=", s);
    $display("v=%0d", a, s, "|", x8);
    $display("%0d %d %h %d", $signed(a), -s, s, s + 8'sd1);
  end
endmodule
"""

_EXPECTED = [
    "[05][5][   05][00005][05]",
    "[00000101][101][    00000101][000000000101]",
    "[005][5][  005]",
    "[  5][5][    5][00005][5]",
    "[  -5][-5][         7][7][         -3][         -3]",
    "[x5][XXX][xx][0X]",
    "[xX5][1x6X]",
    "[  X][  x][  X][x][    x]",
    "[1xxx110x0x][x1]",
    "[0][0][0][0]",
    "[xx][xxxx0101]",
    "[a000000000000000000000001][ 792281625142643375935439503361][792281625142643375935439503361][1200000000000000000000000000000001]",
    "[X000000000000000000000001][                              X][10000000000000000000000000000000000000000000000000000000000000000]",
    "[          -12345678901234567890][-12345678901234567890][fffffffff54ab567314e0f52e]",
    "  5  -5         -3",
    "a=  5 s=  -5",
    "v=5  -5|  X",
    "5    5 fb   -4",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_display_formats(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_SRC), source_file="fmt.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.fork(Clock(sim.signal("clk"), period=10))
    sim.run(max_time=8)
    assert list(sim.display_output) == _EXPECTED


_NEG_INIT = """module t;
  reg [7:0] r = -3'b001; reg [7:0] q = ~3'b001; reg signed [15:0] s = -8'sd3; reg [7:0] u = -1;
  initial #1 $display("%h %h %h %h", r, q, s, u);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_declaration_initializer_context_width(engine):
    """Reference evaluated declaration initializers self-determined
    (``-3'b001`` -> 07), compiled left sized negations x."""
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_NEG_INIT), source_file="neg.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == ["ff fe fffd ff"]


# 2026-10-09: ``$displayh/b/o``/``$writeh/b/o`` (leftover arguments in
# that radix; they were treated as plain $display), ``%e/%f/%g`` with
# width/precision (unimplemented: printed literally), signed ``%d`` of
# function/task ports and locals, and vm's ``$write`` (each was its own
# line). Expected output is Icarus's.
_RADIX = """module t;
  function automatic [7:0] f(input signed [7:0] a);
    reg signed [7:0] loc;
    integer n;
    begin loc = a; n = -5; $display("f: %d %d %d", a, loc, n); f = a; end
  endfunction
  task automatic tk(input signed [3:0] b);
    reg signed [3:0] l2;
    begin l2 = b; $display("tk: %d %d", b, l2); end
  endtask
  reg [7:0] a = 8'h5a; reg [11:0] w = 12'habc; integer i = 7; reg [7:0] y; reg [3:0] x4 = 4'b1x01;
  reg [7:0] x8 = 8'bx; reg signed [7:0] s = -8'sd3;
  initial begin
    #1;
    $displayh(a, " ", w);
    $displayb(a, x4);
    $displayo(w, " ", i);
    $writeh(a); $write("|"); $writeb(x4); $display;
    y = f(-8'sd3); tk(-4'sd2);
    $display("[%f][%e][%g][%0.2f][%10.3f][%.1e]", i, i, a, i, a, w);
    $display("[%f][%e][%g][%010.3f][%f]", x8, x8, x8, s, s);
  end
endmodule
"""
_RADIX_EXPECTED = [
    "5a abc",
    "010110101x01",
    "5274 00000000007",
    "5a|1x01",
    "f:   -3   -3          -5",
    "tk: -2 -2",
    "[7.000000][7.000000e+00][90][7.00][    90.000][2.7e+03]",
    "[0.000000][0.000000e+00][0][-00003.000][-3.000000]",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_radix_tasks_real_formats_and_local_signedness(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_RADIX), source_file="radix.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == _RADIX_EXPECTED


# The same formats from a clocked process (compiled's native code path), and
# %m in a named block.
_RADIX_NATIVE = """module t(input clk);
  reg [7:0] a = 8'h5a; reg [11:0] w = 12'habc; integer i = 7; reg [3:0] x4 = 4'b1x01;
  reg [7:0] x8 = 8'bx; reg signed [7:0] s = -8'sd3; reg [99:0] big = {4'h9, 96'h0};
  always @(posedge clk) begin : blk
    $displayh(a, " ", w);
    $displayb(a, x4);
    $writeh(a); $write("|"); $writeb(x4); $display;
    $display("%m [%f][%e][%g][%0.2f][%10.3f][%.1e]", i, i, a, i, a, w);
    $display("[%f][%e][%g][%010.3f][%f][%g]", x8, x8, x8, s, s, big);
  end
endmodule
"""
_RADIX_NATIVE_EXPECTED = [
    "5a abc",
    "010110101x01",
    "5a|1x01",
    "t.blk [7.000000][7.000000e+00][90][7.00][    90.000][2.7e+03]",
    "[0.000000][0.000000e+00][0][-00003.000][-3.000000][7.13053e+29]",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_radix_and_real_formats_native(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_RADIX_NATIVE), source_file="rnat.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.fork(Clock(sim.signal("clk"), period=10))
    sim.run(max_time=8)
    assert list(sim.display_output) == _RADIX_NATIVE_EXPECTED


# %m: the hierarchical scope (instance path, named block, function/task) --
# it used to print a "<module>" placeholder.
_SCOPE = """module t;
  sub u_a();
  initial begin : top_blk
    #2 $display("%m");
  end
endmodule
module sub;
  function automatic integer f(input integer x); begin $display("in f: %m"); f = x; end endfunction
  task automatic tk; $display("in tk: %m"); endtask
  inner u_in();
  integer r;
  initial begin
    #1 $display("sub: %m 100%%m");
    begin : named
      $display("named: %m");
    end
    r = f(1); tk;
  end
endmodule
module inner;
  initial #3 $display("inner: %m");
endmodule
"""
_SCOPE_EXPECTED = [
    "sub: t.u_a 100%m",
    "named: t.u_a.named",
    "in f: t.u_a.f",
    "in tk: t.u_a.tk",
    "t.top_blk",
    "inner: t.u_a.u_in",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_scope_name_format(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_SCOPE), source_file="scope.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == _SCOPE_EXPECTED


# Format flags (2026-12-17, Icarus-checked): `%+d`, `%-0<w>` (the fewest
# digits, padded on the right), a zero-padded signed `%d` (the sign first),
# `%0<w>c`, `%E`/`%G`, `%0s` keeping a real leading space, `%-<w>s`, `%u`,
# `%v`, `%<w>m`, a missing argument or unknown specifier printed as `<%d>`,
# a `%` at the end, and a string parameter as a format. Before, `%+d` printed
# itself and shifted the arguments, `%08d` of -123 was `0000-123`, `%04c`
# was `c`, `%E` printed lowercase, `%0s` dropped `"   A"`'s spaces and a
# missing argument printed `%d`. The posedge block runs natively on compiled;
# the negedge one uses formats compiled code hands to the reference executor
# (`needs_reference_format`).
_FLAGS = """module t(input clk);
  reg [7:0] b = 8'h69; reg signed [15:0] sv = -123; reg [8*6:1] r = "  ab"; reg [8*4:1] sx;
  reg [71:0] w = 72'h80_0123456789abcdef; reg [3:0] xz = 4'b10x1; real x = 1.25;
  parameter str = "<%0d>";
  initial sx = {8'h00, 8'hxx, "AB"};
  always @(posedge clk) begin
    $display("[%0s][%s][%8s][%0s][%0s][%s]", r, r, r, "   A", sx, sx);
    $display("[%-0b][%-0h][%-0d][%-8d][%08d][%d][%-5d]", b, b, b, b, b, sv, sv);
    $display("[%d %d %y][%c]", b, b);
    $display("[%10m][%-10m] %", b);
  end
  always @(negedge clk) begin
    $display("[%-016b][%-08o][%-08h][%-8s][%-08d]", b, b, b, r, b);
    $display("[%04c][%-4c][%4c][%0c]", "c", "c", "c", "c");
    $display("[%+08d][%08d][%+d][%+0d][%-+8d][%+d][%+08d]", 123, sv, 123, 123, sv, b, xz);
    $display("[%+016.6f][%+e][%E][%G][%-10.2f|]", -x, x, 1234567890.0, 1234567890.0, x);
    $display("[%+d][%-030d][%030d]", w, w, $signed(w));
    $display("[%v][%u]", b[0], b);
    $display(str, b);
  end
endmodule
"""
_FLAGS_EXPECTED = [
    "[  ab][    ab][      ab][   A][AB][  AB]",
    "[1101001][69][105][105     ][00000105][  -123][-123 ]",
    "[105 105 <%y>][<%c>]",
    "[         t][t         ] %105",
    "[1101001         ][151     ][69      ][  ab    ][105     ]",
    "[000c][c   ][   c][c]",
    "[+0000123][-0000123][       +123][+123][-123    ][+105][+000000X]",
    "[-00000001.250000][+1.250000e+00][1.234568E+09][1.23457E+09][1.25      |]",
    "[+2361265226964039093743][2361265226964039093743        ][-00000002361101255905606119953]",
    "[St1][i\x00\x00\x00]",
    "<105>",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_format_flags(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_FLAGS), source_file="flags.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.fork(Clock(sim.signal("clk"), period=10))
    sim.run(max_time=8)
    assert list(sim.display_output) == _FLAGS_EXPECTED


# `$swrite`/`$sformat`/`$sformatf` (2026-12-17, Icarus-checked): `%m` names
# the scope (it printed `<module>`), a string parameter is a format string,
# an empty argument prints a space (the parser dropped it), and `%15.1t`'s
# precision replaces `$timeformat`'s decimals.
_SWRITE = """`timescale 1ns/1ps
module t;
  parameter str = "%s"; reg [8*16:1] r; integer val = 1000;
  initial begin
    $timeformat(-12, 4, " ps", 20);
    #1;
    $swrite(r, "%%",, val); $display("[%0s]", r);
    $swrite(r, "%m"); $display("[%0s]", r);
    $swrite(r, "%-8m|"); $display("[%0s]", r);
    $swrite(r, str, "Hello"); $display("[%0s]", r);
    $swrite(r, "%15.1t", 1); $display("[%0s]", r);
    $display("[%15.1t][%.2t][%-15.1t]", 1, $time, 1.1);
    $display("[%0s]", $sformatf("%m"));
    $sformat(r, "%s"); $display("[%0s]", r);
  end
endmodule
"""
_SWRITE_EXPECTED = [
    "[%        1000]",
    "[t]",
    "[t       |]",
    "[Hello]",
    "[      1000.0 ps]",
    "[      1000.0 ps][          1000.00 ps][1100.0 ps      ]",
    "[t]",
    "[<%s>]",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_swrite_scope_parameters_and_time_precision(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_SWRITE), source_file="swrite.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == _SWRITE_EXPECTED


# A signed enum's constants are signed (2026-12-17, Icarus-checked; ivtest
# pr3366217f): `$display(rn)` of `rn = -1` printed 255 and `rn < 0` was
# false on every engine. An enum with no base type is an `int`; `int
# unsigned` is not signed.
_ENUM = """module t;
  enum bit signed [7:0] {rn = -1, yn = -2} nl;
  typedef enum logic signed [3:0] {A = -3, B} e_t;
  typedef enum {P, Q} d_t; typedef enum int unsigned {U0, U1} u_t; typedef enum logic [1:0] {L0, L1} l_t;
  e_t v;
  initial begin
    nl = rn; v = A;
    $display("Compile: ", rn, , yn, , A, , nl, , v); $display("%d %d", rn, A);
    $display(P, , U1, , L1, , Q); $display("%0d %0d", rn < 0, A < B);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_signed_enum_constants(engine):
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_ENUM), source_file="enum.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == [
        "Compile:   -1   -2 -3   -1 -3",
        "  -1 -3",
        "          0          1 1           1",
        "1 1",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_decimal_of_negative_real_rounding_to_zero(engine):
    """`%d` of a negative real that rounds to 0 prints `-0` (Icarus; ivtest
    br1029a; it printed `0`)."""
    src = """module t; real a = -0.4, z = -0.0, p = 0.3, m = -0.5;
      initial $display("[%0d][%d][%5d][%0d][%0d][%0d]", a, a, a, z, p, m);
    endmodule
    """
    design = tree_to_design(verilog_parser(start="source_text").build_tree(src), source_file="negzero.v")
    sim = Simulator(design.modules[0], engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == ["[-0][-0][   -0][-0][0][-1]"]
