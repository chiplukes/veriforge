"""A net a continuous assignment of a constant drives wakes the
combinational blocks reading it at time 0, the same on every engine
(2026-12-20); expected output is Icarus's (-g2012).

On every engine ``wire w = 8'h5; always @* o = w;`` left o x: the net was
settled before the block waited, so it never saw a change (ivtest
pr2986528). Its fan-out through continuous assignments, a parameter's
value and a partly driven net wake too; an all-x or all-z net, an edge, and
a variable's initializer (Icarus wakes on one only under -g2005) don't.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SOURCE = """module t;
  parameter P = 9;
  wire [7:0] a = 8'h5; wire [7:0] b = a + 1; wire [7:0] p = P; wire [3:0] q; assign q[1:0] = 2'b11;
  wire [7:0] z = 8'bz; wire [7:0] x = 8'bx; wire c = 1'b1; reg [7:0] r = 8'h7;
  wire signed [69:0] wide = 70'sh20_0000_0000_0000_0003;
  reg [7:0] o1, o2, o3, o4; reg signed [69:0] o5;
  integer nz = 0, nx = 0, np = 0, nr = 0;
  always @* o1 = b;
  always @* o2 = p;
  always @* o3 = q;
  always @* o4 = a % 3;
  always @* o5 = wide % 70'sd7;
  always @* nz = nz + (z === 8'bz);
  always @* nx = nx + (x === 8'bx);
  always @(posedge c) np = np + 1;
  always @(r) nr = nr + 1;
  initial $display("t0 %0d %0d", a, b);
  initial #1 $display("%0d %0d %b %0d %0d %0d %0d %0d %0d", o1, o2, o3, o4, o5, nz, nx, np, nr);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_constant_driven_nets_wake_their_readers(engine: str) -> None:
    design = parse_text(_SOURCE)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=100)
    assert sim.display_output == ["t0 5 6", "6 9 0000zz11 2 -5 0 0 0 0"]


# The same through settle() alone (no run()), with and without a drive first.
_SETTLED = """module t(input [7:0] i, output reg [7:0] o1, output reg [7:0] o2, output reg [7:0] o3);
  wire [7:0] a = 8'h5; wire [7:0] b = a + 1;
  always @* o1 = b;
  always @* o2 = a % 3;
  always @* o3 = i + a;
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("drive", [False, True])
def test_constant_driven_nets_wake_their_readers_on_settle(engine: str, drive: bool) -> None:
    design = parse_text(_SETTLED)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    if drive:
        sim.drive("i", 1)
    sim.settle()
    assert (sim.read("o1").val, sim.read("o2").val) == (6, 2)
    assert sim.read("o3").val == 6 if drive else sim.read("o3").mask == 0xFF


# Any continuous assignment's first value wakes its readers, not only a
# constant's: `d = a <<< 2` of an unwritten `a` is x..x00 (ivtest pr1002a).
# One that stays all x (`~a`) doesn't, as in Icarus.
_UNWRITTEN = """module t;
  reg [3:0] a;
  wire [69:0] w = {a, 66'h1};
  wire [3:0] s = a <<< 2;
  wire [3:0] x = ~a;
  integer nw = 0, ns = 0, nx = 0;
  always @(w) nw = nw + 1;
  always @(s) ns = ns + 1;
  always @(x) nx = nx + 1;
  initial #1 $display("%0d %0d %0d %h %b", nw, ns, nx, w, s);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_partly_known_first_value_wakes_its_readers(engine: str) -> None:
    design = parse_text(_UNWRITTEN)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=100)
    assert sim.display_output == ["1 1 0 xX0000000000000001 xx00"]


# ivtest stask_sens_null_arg: the assign's first value and the initial
# block's write wake the reader once between them (Icarus: one line at t=0).
_ASSIGN_OF_WRITTEN = """
module t;
  wire [69:0] out;
  reg [69:0] in;
  assign out = in;
  always @* $display("%h %h", out, in);
  initial begin
    in = {6'h2a, 64'h1};
    #1 in = 70'h5;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assign_of_a_written_variable_wakes_its_reader_once(engine: str) -> None:
    design = parse_text(_ASSIGN_OF_WRITTEN)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=100)
    assert sim.display_output == [
        "2a0000000000000001 2a0000000000000001",
        "000000000000000005 000000000000000005",
    ]
