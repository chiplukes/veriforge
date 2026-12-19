"""Nets with several continuous drivers (sim/net_drivers.py), on every engine
(values wider than 64 bits). Expected output: Icarus 12, with z shown as x
(``Value`` has no z of its own).

Each engine used to keep whichever driver ran last, so the answer depended
on source order and differed between engines (``ivltests/br_gh307.v``: a
child's partly driven output port plus the parent's own ``assign`` of the
connected wire gave 1x on reference/compiled, 10 on vm).
"""

from __future__ import annotations

import logging

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

# Literal z, a net's undriven bit, part and whole drivers in both orders.
_ORDERS = """\
module top;
  reg a = 1'b1, b = 1'b0;
  wire [1:0] p, q, r, s, u, w1, w2;
  wire [69:0] w4;
  wire [1:0] n;
  assign n[1] = a;                          // n[0] undriven: z
  assign p[0] = b; assign p = 2'b1x;
  assign q[0] = b; assign q = 2'b1z;
  assign r = 2'b1x; assign r[0] = b;
  assign s = 2'b1z; assign s[0] = b;
  assign u[1] = 1'b1;
  assign w1 = 2'bz1; assign w1[1] = b;
  assign w2 = n; assign w2[0] = b;
  assign w4 = {1'b1, 69'bz}; assign w4[0] = b;
  initial #1 $display("%b %b %b %b %b %b %b %b %h", p, q, r, s, u, w1, w2, w4[69], w4[3:0]);
endmodule
"""

# A child's output port that drives one bit, the parent's assign the other.
_PORT = """\
typedef struct packed { logic b; } single_bit;
typedef struct packed { single_bit b1; single_bit b2; } two_bits;
module simple(input two_bits b2in, output two_bits b2out);
  assign b2out.b1.b = b2in.b1.b;
endmodule
module wide(input [99:0] i, output wire [99:0] o);
  assign o[99:40] = i[99:40];
endmodule
module top;
  two_bits src;
  wire two_bits dst;
  wire [1:0] plain;
  wire [99:0] big;
  reg [99:0] bv = {4'h9, 96'h0123456789abcdef01234567};
  simple c1(src, dst);
  simple c2(src, plain);
  wide c3(bv, big);
  assign dst.b2.b = src.b2.b;
  assign plain[0] = src[0];
  assign big[39:0] = ~bv[39:0];
  initial begin
    src = 2'b10;
    #1 $display("%b %b %h", dst, plain, big);
  end
endmodule
"""

# Tri-state buses (also through an inout port), wand/wor, tri0/tri1.
_TRI = """\
module pad(inout wire [3:0] io, input oe, input [3:0] d, output [3:0] q);
  assign io = oe ? d : 4'bz;
  assign q = io;
endmodule
module top;
  reg oe_a = 0, oe_b = 0; reg [3:0] da = 4'h5, db = 4'ha;
  wire [3:0] bus, qa;
  pad pa(.io(bus), .oe(oe_a), .d(da), .q(qa));
  assign bus = oe_b ? db : 'z;
  wand [1:0] wa; wor [1:0] wo; tri0 [1:0] t0; tri1 [1:0] t1;
  reg [1:0] x1 = 2'b10, x2 = 2'b11;
  assign wa = x1; assign wa = x2;
  assign wo = x1; assign wo = 2'b01;
  assign t0[1] = 1'b1;
  assign t1[0] = 1'b0;
  wire [99:0] big2; reg e2 = 0; reg [99:0] bv = {4'h9, 96'h0123456789abcdef01234567};
  assign big2 = e2 ? bv : 'z;
  assign big2 = ~e2 ? ~bv : 100'bz;
  wire c; assign c = 1'b1; assign c = 1'b0;
  initial begin
    #1 $display("%b %b", bus, qa);
    oe_a = 1; #1 $display("%b %b", bus, qa);
    oe_b = 1; #1 $display("%b %b", bus, qa);
    oe_a = 0; #1 $display("%b %b", bus, qa);
    $display("%b %b %b %b", wa, wo, t0, t1);
    $display("%h", big2); e2 = 1; #1 $display("%h", big2);
    $display("%b", c);
  end
endmodule
"""


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=20)
    return sim.display_output


@pytest.mark.parametrize("engine", ENGINES)
def test_driver_order_and_z(engine):
    # (Icarus; z was printed as x before 2026-12-18)
    assert _run(_ORDERS, engine) == ["1x 10 1x 10 1z 01 10 1 Z"]


@pytest.mark.parametrize("engine", ENGINES)
def test_partly_driven_output_port(engine):
    # The parent's plain `wire [1:0]` lost the child's struct member write
    # as well (the port's layout came only from the parent's signal).
    assert _run(_PORT, engine) == ["10 10 90123456789abcd10fedcba98"]


@pytest.mark.parametrize("engine", ENGINES)
def test_tri_state_wired_and_pull_nets(engine):
    # (Icarus; undriven bits z)
    assert _run(_TRI, engine) == [
        "zzzz zzzz",
        "0101 0101",
        "xxxx xxxx",
        "1010 1010",
        "10 11 10 10",
        "6fedcba9876543210fedcba98",
        "90123456789abcdef01234567",
        "x",
    ]


# `inout` ports narrower/wider than their signal (ivltests/br_gh127b.v: the
# extra bits are unconnected, not driven with a zero extension), and a test
# bench's bus driver holding z (ivltests/inout2.v: a variable's z is stored
# as x, so an unknown bit of a driver reading variables only drives nothing).
_INOUT_AND_VARIABLE_Z = """\
module copy(inout [1:0] out, inout [1:0] in);
  assign out = in;
endmodule
module bi(inout [69:0] a, input en);
  reg [69:0] val = {6'h2a, 64'h0123456789abcdef};
  assign a = en ? val : 'z;
endmodule
module top;
  reg [2:0] r = 3'b101;
  wire [0:0] i1; wire [2:0] i3; wire [1:0] o1, o3;
  assign i1 = r; assign i3 = r;
  copy c1(o1, i1);
  copy c3(o3, i3);
  reg [69:0] drv = 'z;
  reg en = 0;
  wire [69:0] bus = drv;
  bi dut(bus, en);
  initial begin
    #1 $display("%b %b %b %b %h", i1, o1, i3, o3, bus);
    en = 1; #1 $display("%h", bus);
    en = 0; drv = {6'h15, 64'hfedcba9876543210}; #1 $display("%h", bus);
    drv[3:0] = 4'bzzzz; en = 1; #1 $display("%h", bus);
  end
endmodule
"""

# SV fill literals: every bit (a 70-bit `reg r = 'z;` had only its low 32 bits x).
_FILL = """\
module top;
  reg [69:0] a = 'z;
  reg [69:0] b = 'x;
  reg [69:0] c; initial c = 'z;
  initial #1 $display("%h %h %h", a, b, c);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_inout_widths_and_variable_z(engine):
    # (Icarus; the last with bits 69:4 x)
    assert _run(_INOUT_AND_VARIABLE_Z, engine) == [
        "1 z1 101 01 zzzzzzzzzzzzzzzzzz",
        "2a0123456789abcdef",
        "15fedcba9876543210",
        "xxxxxxxxxxxxxxxxxf",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_fill_literals_fill_every_bit(engine):
    # (Icarus; z was printed as x before 2026-12-18)
    assert _run(_FILL, engine) == ["zzzzzzzzzzzzzzzzzz xxxxxxxxxxxxxxxxxx zzzzzzzzzzzzzzzzzz"]


def test_conflicts_are_reported(caplog):
    design = parse_text(_TRI)
    with caplog.at_level(logging.WARNING, logger="veriforge.sim.testbench"):
        sim = Simulator(design.get_module("top"), engine="reference", design=design)
    assert [(c.signal, c.bits) for c in sim.driver_conflicts] == [("c", [0])]
    assert "'c'[0] has 2 conflicting drivers: assign c = 1'b1; (line 19); assign c = 1'b0; (line 19)" in caplog.text


# A transceiver (74245) whose drivers nest the tri-state idiom: `nOE ? 'z :
# dir ? 'z : B` is enabled by `!nOE && !dir`. The inner ternary used to be
# taken for a driven x: A and B both x (ivtest br_gh315).
_NESTED_ENABLES = """\
module xcvr(input dir, input nOE, inout [71:0] A, inout [71:0] B);
  assign A = nOE ? {72{1'bz}} : dir ? {72{1'bz}} : B;
  assign B = nOE ? {72{1'bz}} : dir ? A : {72{1'bz}};
endmodule
module top;
  tri [71:0] A, B;
  reg [71:0] Va, Vb;
  reg dir, nOE;
  assign A = Va;
  assign B = Vb;
  xcvr u(.dir(dir), .nOE(nOE), .A(A), .B(B));
  initial begin
    dir = 1; nOE = 1; Va = 72'hf0_0123_4567_89ab_cdef; Vb = {72{1'bz}};
    #1 $display("%h %h", A, B);
    nOE = 0;
    #1 $display("%h %h", A, B);
    dir = 0; Va = {72{1'bz}}; Vb = 72'h0f_fedc_ba98_7654_3210;
    #1 $display("%h %h", A, B);
    nOE = 1;
    #1 $display("%h %h", A, B);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_nested_tri_state_enables(engine):
    # (Icarus)
    assert _run(_NESTED_ENABLES, engine) == [
        "f00123456789abcdef zzzzzzzzzzzzzzzzzz",
        "f00123456789abcdef f00123456789abcdef",
        "0ffedcba9876543210 0ffedcba9876543210",
        "zzzzzzzzzzzzzzzzzz 0ffedcba9876543210",
    ]
