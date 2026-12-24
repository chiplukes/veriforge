"""``force``/``release`` and ``$deposit`` of nets, and a net read in the step
its inputs change, the same on every engine (2026-12-20); expected output
is Icarus's.

Each was wrong on every engine: a read right after ``force``, ``release``
or a write of what drives a net saw its old value (Icarus updates it at
once: `immediate_nets`); forcing a net with a pull and tri-state drivers
lost the pull; forced selects of one net didn't combine, and ``release``
of the net didn't end them; ``tri0 foo = bar`` with ``bar`` floating read
x; and ``$deposit`` to a net was refused.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(source: str, engine: str) -> list[str]:
    design = parse_text(source)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=1000)
    return sim.display_output


# Force/release of a gate-driven net, a pulled net with two tri-state
# drivers, selects of a 70-bit net (and `release` of the whole net), selects
# of a net whose driver floats a bit, a real wire, and a copy of a floating
# net into a tri0 net.
_FORCE = """module t;
  reg [3:0] drv = 4'b0101;
  wire [3:0] g; buf b[3:0] (g, drv);
  wire sig; reg en0 = 0, en1 = 1;
  pullup (sig);
  assign sig = en0 ? 1'b0 : 1'bz;
  assign sig = en1 ? 1'b1 : 1'bz;
  reg [69:0] wide = 70'h3f_0123_4567_89ab_cdef;
  wire [69:0] bus = wide;
  wire [69:0] sum = wide + 70'd1;
  reg [7:0] in = 8'h00;
  wire [7:0] nb = in;
  real a = 0.0;
  wire real f = a;
  reg d;
  wire bar; assign (weak0, weak1) bar = d;
  tri0 foo = bar;
  initial begin
    #1 force g = 4'b1010; $display("g %b", g);
    force g = 4'bzzzz; $display("g %b", g);
    release g; $display("g %b", g);
    #1 drv = 4'b0011; #1 $display("g %b", g);
    en1 = 0; #1 $display("sig %b", sig);
    force sig = 0; $display("sig %b", sig);
    release sig; $display("sig %b", sig);
    en0 = 1; #1 $display("sig %b", sig);
    force bus[67:4] = 64'hffff_0000_ffff_0000; $display("bus %h", bus);
    force bus[1] = 1'b0; $display("bus %h", bus);
    wide = 70'h0; $display("bus %h sum %h", bus, sum);
    release bus[67:4]; $display("bus %h", bus);
    force bus[69] = 1'b1; release bus; $display("bus %h", bus);
    force nb[0] = 1'b1; in[0] = 1'bz; $display("nb %b", nb);
    force nb[7:6] = 2'b10; $display("nb %b", nb);
    release nb[0]; $display("nb %b", nb);
    a = 1.5; $display("f %0.2f", f);
    force f = 2.5; a = 3.5; $display("f %0.2f", f);
    release f; $display("f %0.2f", f);
    d = 1'bz; #1 $display("bar %b foo %b", bar, foo);
    d = 1; #1 $display("bar %b foo %b", bar, foo);
  end
endmodule
"""

# `$deposit` holds until the drivers' value changes; an undriven net keeps
# it. (Icarus cuts the 70-bit deposited value to 32 bits; all of it is kept.)
_DEPOSIT = """module t;
  reg in; wire w = in;
  reg [69:0] v; wire [69:0] wv = v;
  wire u;
  initial begin
    in = 0; v = 0;
    #1 $deposit(w, 1'b1); $display("w %b", w);
    #1 $display("w %b", w);
    in = 1'bz; #1 $display("w %b", w);
    in = 1; #1 $display("w %b", w);
    $deposit(wv, 70'h2a_5555_aaaa_5555_aaaa); $display("wv %h", wv);
    #1 v = 70'h1; #1 $display("wv %h", wv);
    $deposit(u, 1'b1); #1 $display("u %b", u);
  end
endmodule
"""

# Which nets a read sees updated at once (Icarus): copies, arithmetic,
# comparisons, reductions, a resolved net, `#0` and a forced net do; `&`,
# `?:`, a concatenation, `~`, gates and shifts don't.
_AT_ONCE = """module t;
  reg [3:0] a = 0, b = 4'b0011; reg c = 0; real r = 0.0;
  wire [3:0] w1 = a;
  wire [3:0] w2 = a & b;
  wire [3:0] w3 = a + b;
  wire [3:0] w4 = c ? a : b;
  wire [3:0] w5 = {a[1:0], a[3:2]};
  wire [3:0] w6 = ~a;
  wire [3:0] w7; buf g[3:0] (w7, a);
  wire [3:0] w8; and g2[3:0] (w8, a, b);
  wire [3:0] w9 = w1;
  wire real wr = r;
  wire [3:0] w10; assign w10 = a; assign w10 = 4'bzzzz;
  wire [3:0] w11 = a << 1;
  wire w12 = a == 4'd5;
  wire w13 = |a;
  wire [3:0] wd; assign #0 wd = a;
  wire [3:0] wf = a;
  initial begin
    #1 a = 4'd5; c = 1; r = 2.5;
    $display("%b %b %b %b %b %b %b %b %b %0.1f %b %b %b %b %b", w1, w2, w3, w4, w5, w6, w7, w8, w9, wr, w10, w11, w12, w13, wd);
    #1 force wf = 4'd9; $display("%d", wf); release wf; $display("%d", wf);
    #1 $display("%b %b %b %b %b %b %b %b %b %0.1f %b %b %b %b %b", w1, w2, w3, w4, w5, w6, w7, w8, w9, wr, w10, w11, w12, w13, wd);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_force_and_release_of_nets(engine: str) -> None:
    assert _run(_FORCE, engine) == [
        "g 1010",
        "g zzzz",
        "g 0101",
        "g 0011",
        "sig 1",
        "sig 0",
        "sig 1",
        "sig 0",
        "bus 3ffff0000ffff0000f",
        "bus 3ffff0000ffff0000d",
        "bus 0ffff0000ffff00000 sum 000000000000000001",
        "bus 000000000000000000",
        "bus 000000000000000000",
        "nb 00000001",
        "nb 10000001",
        "nb 1000000z",
        "f 1.50",
        "f 2.50",
        "f 3.50",
        "bar z foo 0",
        "bar 1 foo 1",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_deposit_to_a_net(engine: str) -> None:
    assert _run(_DEPOSIT, engine) == [
        "w 1",
        "w 1",
        "w z",
        "w 1",
        "wv 2a5555aaaa5555aaaa",
        "wv 000000000000000001",
        "u 1",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_net_read_in_the_step_its_inputs_change(engine: str) -> None:
    assert _run(_AT_ONCE, engine) == [
        "0101 0000 1000 0011 0000 1111 0000 0000 0101 2.5 0101 0000 1 1 0101",
        " 9",
        " 5",
        "0101 0001 1000 0101 0101 1010 0101 0001 0101 2.5 0101 1010 1 1 0101",
    ]


# Variables of the integer atom types (and `time`) driven by a continuous
# assign, read right after a write of their inputs: each read takes its
# kind's width (the read was 1 bit wide: ivtest sbyte_test and the like).
_ATOMS = """module t;
  byte signed a = 0; shortint sr = 0; int ir = 0; longint lr = 0; time tr = 0;
  byte signed b; shortint s; int i; longint l; time tm; reg [69:0] wide = 0;
  wire [69:0] ww = wide + 70'd1;
  assign b = a + 8'sd1;
  assign s = sr * 16'sd1000;
  assign i = -ir;
  assign l = lr * 64'sd1000000000000;
  assign tm = tr + 64'd5000000000;
  initial begin
    #1 a = -5; sr = -9; ir = 9; lr = 9; tr = 9; wide = {2'b11, 68'hf_0000_0000_ffff_ffff};
    $display("%0d %0d %0d %0d %0d %h", b, s, i, l, tm, ww);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_integer_atom_read_in_the_step_its_inputs_change(engine: str) -> None:
    assert _run(_ATOMS, engine) == ["-4 -9000 -9 9000000000000 5000000009 3f0000000100000000"]


# A force of a net nothing drives follows its expression, as one of a
# driven net does, and its release leaves z (ivtest pr245, pr1735836: it
# was a one-time assignment).
_UNDRIVEN = """module t;
  wire [69:0] w; wire [3:0] v; reg [69:0] y; integer i;
  initial begin
    y = {6'h2a, 64'h1}; i = 3;
    force w = y; force v = i;
    #1 $display("%h %0d", w, v);
    y = 70'h5; i = 7;
    #0 $display("%h %0d", w, v);
    release w;
    #1 $display("%h %0d", w, v);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_force_of_an_undriven_net_follows_its_expression(engine: str) -> None:
    assert _run(_UNDRIVEN, engine) == ["2a0000000000000001 3", "000000000000000005 7", "zzzzzzzzzzzzzzzzzz 7"]
