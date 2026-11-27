"""Bugs ivtest's gold files found on every engine (2026-11-26; the corpus is
compared with Icarus's output, ``--corpus=ivtest``).

- An empty `$display` argument (``$display(10, , "x")``) did not parse; it
  prints one space (IEEE 1800-2017 21.2.1.1).
- `$urandom` and `$urandom_range` read x; they now give Icarus's sequence.
- A system task or function no engine implements read x or did nothing; the
  simulator now refuses the design (`system_calls.check_system_calls`).
- A positional parameter override (``m #(3) u (...)``) was dropped: Earley
  parsed it as a UDP instance.
- Instances of one module with different overrides shared the first
  instance's resolved port widths.
- A ``signed`` enum variable printed unsigned.
- Under ``run_step()`` the reference engine lost the last step's output (a
  final `$monitor` line).

The expected output is Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.model import EmptyArgument
from veriforge.model.statements import SystemTaskCall
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, *, stepped: bool = False) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    if stepped:
        sim.run(max_time=0)
        while sim.run_step(max_time=1000):
            pass
    else:
        sim.run(max_time=1000)
    return "\n".join(sim.display_output).splitlines()


_EMPTY = """\
module top;
  reg [69:0] big = 70'h3f_0123_4567_89ab_cdef;
  initial begin
    $display("%h",, big);
    $display(10, , "x");
    $display("[", , "]");
    $write("a", , "b\\n");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_empty_display_argument(engine):
    # (`%h` takes the empty argument, so `big` prints in decimal.)
    assert _run(_EMPTY, engine) == ["201162226862172918238703", "         10 x", "[ ]", "a b"]


def test_empty_argument_round_trips():
    design = parse_text(_EMPTY)
    text = emit_module(design.get_module("top"))
    assert '$display(10, , "x");' in text
    assert emit_module(parse_text(text).get_module("top")) == text
    calls = [n for n in design.get_module("top").initial_blocks[0].body.statements if isinstance(n, SystemTaskCall)]
    assert isinstance(calls[1].arguments[1], EmptyArgument)


_URANDOM = """\
module top; integer s, i; reg [31:0] u;
  initial begin
    s = 0;
    for (i = 0; i < 3; i = i + 1) begin u = $urandom; $display("urandom %h  random(s) %h", u, $random(s)); end
    s = 0;
    for (i = 0; i < 3; i = i + 1)
      $display("urange %0d %0d  random %0d", $urandom_range(16, 0), $urandom_range(2, 5), $random(s));
    s = 7; $display("seeded %h %h", $urandom(s), s);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_urandom_sequence(engine):
    assert _run(_URANDOM, engine) == [
        "urandom 92153524  random(s) 12153524",
        "urandom 40895e81  random(s) c0895e81",
        "urandom 0484d609  random(s) 8484d609",
        "urange 3 4  random 303379748",
        "urange 13 2  random -1064739199",
        "urange 0 4  random -2071669239",
        "seeded 00076200 0007609c",
    ]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("call", "name"),
    [("x = $abs(-1);", "$abs"), ('$timeformat(-9, 2, " ns", 10);', "$timeformat"), ("$nosuchtask;", "$nosuchtask")],
)
def test_unknown_system_call_is_rejected(engine, call, name):
    src = f"module top; integer x; initial begin {call} end endmodule"
    with pytest.raises(NotImplementedError, match=r"not supported by the simulator: \$" + name[1:]):
        _run(src, engine)


_OVERRIDES = """\
module top;
  reg [2:0] a = 3'd2, b = 3'd1; wire [2:0] z1, z2, z3, z4;
  reg [69:0] wa = 70'h3f_ffff_ffff_ffff_fffe, wb = 70'h3; wire [69:0] zw;
  body #(3) u1 (a, b, z1);
  body #(3, 0) u2 (a, b, z2);
  hdr #(3) u3 (a, b, z3);
  nonansi #(3) u4 (a, b, z4);
  body #(70) uw (wa, wb, zw);
  initial begin #1 $display("%0d %0d %0d %0d %h", z1, z2, z3, z4, zw); end
endmodule
module body (P, Q, R); parameter W = 1, K = 5; input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
module hdr #(parameter W = 1) (input [W:1] P, input [W:1] Q, output [W:1] R); assign R = P + Q; endmodule
module nonansi #(parameter W = 1) (P, Q, R); input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_positional_parameter_override(engine):
    assert _run(_OVERRIDES, engine) == ["3 3 3 3 000000000000000001"]


_HASH_NUMBER = """\
module top;
  reg [69:0] wa = 70'h3f_ffff_ffff_ffff_fffe, wb = 70'h3; wire [69:0] zw; wire [2:0] z;
  body #3 u1 (wa[2:0], wb[2:0], z);
  body #70 uw (wa, wb, zw);
  initial #1 $display("%0d %h", z, zw);
endmodule
module body (P, Q, R); parameter W = 1; input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unparenthesized_override(engine):
    # (`m #3 u (...)`: the number is a token, not an expression; building it
    # raised a TypeError, which failed the parse of every UDP with a delay.)
    assert _run(_HASH_NUMBER, engine) == ["1 000000000000000001"]


def test_positional_override_round_trips():
    text = emit_module(parse_text(_OVERRIDES).get_module("top"))
    assert "body #(3, 0) u2 (a, b, z2);" in text
    assert "body #(70) uw (wa, wb, zw);" in text


_SHARED = """\
module top;
  reg [69:0] a, b; wire [69:0] z0, z1, z2, n0, n1, n2;
  addp #(.W(70)) u2 (.P(a), .Q(b), .R(z2)); addn #(.W(70)) m2 (.P(a), .Q(b), .R(n2));
  addp #(.W(3)) u1 (.P(a), .Q(b), .R(z1)); addn #(.W(3)) m1 (.P(a), .Q(b), .R(n1));
  addp u0 (.P(a), .Q(b), .R(z0)); addn m0 (.P(a), .Q(b), .R(n0));
  initial begin
    a = 70'h3f_ffff_ffff_ffff_fff6; b = 70'd3;
    #1 $display("%0d %0d %h / %0d %0d %h", z0, z1, z2, n0, n1, n2);
  end
endmodule
module addp #(parameter W = 1) (input [W-1:0] P, input [W-1:0] Q, output [W-1:0] R); assign R = P + Q; endmodule
module addn (P, Q, R); parameter W = 1; input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_instances_with_different_overrides_have_their_own_widths(engine):
    assert _run(_SHARED, engine) == ["1 1 3ffffffffffffffff9 / 1 1 3ffffffffffffffff9"]


_SIGNED_ENUM = """\
module top;
  typedef enum bit signed [7:0] {rn = -1, yn = -2} e_t;
  enum logic signed [69:0] {wa = -70'sd3, wb = 5} w;
  enum int {ia = -4, ib} iv;
  e_t nl;
  initial begin
    nl = rn; w = wa; iv = ia;
    $display("%d %0d %0d %0d", nl, w, iv, nl < 0);
    nl = nl.next; $display("%0d", nl);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_signed_enum_variable(engine):
    assert _run(_SIGNED_ENUM, engine) == ["  -1 -3 -4 1", "-2"]


_MONITOR = """\
module top;
  reg [69:0] a;
  initial begin
    a = 0;
    #1 a = 70'h20_0000_0000_0000_0001;
    #1 a = 70'h3f_ffff_ffff_ffff_ffff;
  end
  initial $monitor("t=%0d a=%h", $time, a);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stepped", [False, True])
def test_last_monitor_line(engine, stepped):
    assert _run(_MONITOR, engine, stepped=stepped) == [
        "t=0 a=000000000000000000",
        "t=1 a=200000000000000001",
        "t=2 a=3fffffffffffffffff",
    ]
