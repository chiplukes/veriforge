"""Intra-assignment timing controls on every engine (fixed 2026-11-22, found
by sv-tests' 9.4.5 run as a corpus).

The parser dropped them with a warning (the assignment took effect at once);
and a delay's digits ran into a following number (`q <= #10 1'b0` read delay
101 and value 'b0: `unsigned_number`'s digit tokens skip whitespace).
`sv_functions.lower_intra_assignment_timing` lowers them. The expected output
is Icarus 14's.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module tb();
  reg clk = 0;
  reg [7:0] a = 0, b = 1, c = 0;
  reg [69:0] w = 0, src = 70'h3f_0000_0000_0000_0001;
  reg [7:0] m [0:3];
  integer i, n = 2;
  real r;
  always #5 clk = ~clk;
  always @(posedge clk) c <= #12 c + 1;   // in flight across clock edges
  initial begin
    m[0] = 0; m[1] = 0; m[2] = 0; m[3] = 0;
    a = #3 b;                  $display("t=%0t a=%0d", $time, a);
    b = 5; a <= #4 b; b = 6;   $display("t=%0t a=%0d (nba pending)", $time, a);
    #5                         $display("t=%0t a=%0d (nba landed)", $time, a);
    w <= #2 src; src = 0;
    #3                         $display("t=%0t w=%h", $time, w);
    i = 1; m[i] <= #2 8'h11; i = 2;
    #3                         $display("t=%0t m=%h %h %h", $time, m[0], m[1], m[2]);
    a = @(posedge clk) b;      $display("t=%0t a=%0d (@)", $time, a);
    a = repeat (n) @(posedge clk) 8'd9; $display("t=%0t a=%0d (repeat)", $time, a);
    a = repeat (-3) @(posedge clk) 8'd4; $display("t=%0t a=%0d (repeat neg)", $time, a);
    a <= @(negedge clk) 8'd7;  $display("t=%0t a=%0d (nba @ pending)", $time, a);
    #6                         $display("t=%0t a=%0d (nba @ landed)", $time, a);
    r = #2 1.5;                $display("t=%0t r=%f", $time, r);
    #40                        $display("t=%0t c=%0d", $time, c);
    $finish;
  end
endmodule
"""


def test_delay_digits_stop_at_whitespace():
    stmts = parse_text("module m; reg a; initial begin a = #10 1'b0; #2_0 a = 1; #1.5 a = 0; end endmodule")
    body = stmts.get_module("m").initial_blocks[0].body.statements
    assert (body[0].intra.delay.value, body[0].rhs.original_text) == (10, "1'b0")
    assert (body[1].delay.value, body[2].delay.value) == (20, 1.5)


def test_intra_timing_round_trips():
    src = "module m; reg a, b; wire clk; int i; initial begin a <= #(i+1) b; a = repeat(i) @(posedge clk) b; #5; end endmodule"
    text = emit_module(parse_text(src).get_module("m"))
    assert "a <= #(i + 1) b;" in text
    assert "a = repeat (i) @(posedge clk) b;" in text
    assert "#5;" in text


@pytest.mark.parametrize("engine", ENGINES)
def test_intra_assignment_timing(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=1000)
    assert sim.display_output == [
        "t=3 a=1",
        "t=3 a=1 (nba pending)",
        "t=8 a=5 (nba landed)",
        "t=11 w=3f0000000000000001",
        "t=14 m=00 11 00",
        "t=15 a=6 (@)",
        "t=35 a=9 (repeat)",
        "t=35 a=4 (repeat neg)",
        "t=35 a=4 (nba @ pending)",
        "t=41 a=7 (nba @ landed)",
        "t=43 r=1.500000",
        "t=83 c=4",
    ]
