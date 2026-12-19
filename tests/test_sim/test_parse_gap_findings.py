"""Constructs that used to fail to parse, found by ivtest (2026-12-18), on
every engine; expected output is Icarus's (``-g2012``).

Before: ``reg bool``/``reg logic``/``reg real`` (Icarus's spellings of
``bit``/``logic``/``real``), a 2-state net ``wire bit``, Icarus's binary
``~&``/``~|``, a bare parameter value ``m #345 u()``, an empty one ``#( ,
9)``, ``wait fork`` and a function with no ports or declarations were
syntax errors; and a submodule's ``wire real`` (or ``wire bit``) net lost its
type when flattened, a 1-bit net (ivtest pr1861212c).
"""

from __future__ import annotations

import logging

import pytest

from veriforge.sim.testbench import Simulator
from veriforge.transforms.tree_to_model import tree_to_design
from veriforge.verilog_parser import verilog_parser

from .engines import ENGINES

_SOURCE = """module sub(input wire bit [71:0] a, output wire bit [71:0] y);
  wire bit [71:0] t;
  assign t = a;
  assign y = t;
endmodule
module par;
  parameter P = 1, Q = 2;
endmodule
module rcv(v); input v; wire real v; endmodule
module t;
  reg bool [71:0] b;
  reg logic [3:0] l;
  reg real r;
  wire [71:0] z = {4'bzzzz, 64'h0123456789abcdef, 4'bx01z};
  wire bit [71:0] w = z;
  wire bit [71:0] y;
  reg [71:0] p, q;
  sub s(z, y);
  par #345 u1();
  par #( , 9) u2();
  wire real rv = 2.5;
  rcv k(rv);
  function void nothing;
  endfunction
  initial begin
    l = 4'b1x01; r = 1.25; p = {8'hf0, 64'hffff0000ffff0000}; q = {8'h3c, 64'h0f0f0f0f0f0f0f0f};
    #1 $display("%h %b %f", b, l, r);
    $display("%h %h", w, y);
    $display("%h %h", p ~& q, p ~| q);
    $display("%0d %0d %0d %0d %f", u1.P, u1.Q, u2.P, u2.Q, k.v);
    nothing();
    fork
      #3 $display("a %0t", $time);
      #5 $display("b %0t", $time);
    join_none
    wait fork;
    $display("done %0t", $time);
    wait fork;
    $display("again %0t", $time);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_icarus_spellings_and_small_grammar_gaps(engine: str) -> None:
    design = tree_to_design(verilog_parser(start="source_text").build_tree(_SOURCE))
    sim = Simulator(design.modules[-1], engine=engine, design=design)
    sim.run(max_time=100)
    assert sim.display_output == [
        "000000000000000000 1x01 1.250000",
        "00123456789abcdef2 00123456789abcdef2",
        "cff0f0fffff0f0ffff 030000f0f00000f0f0",
        "345 2 1 9 2.500000",
        "a 4",
        "b 6",
        "done 6",
        "again 6",
    ]


def test_specify_path_delays_are_reported_as_not_modeled(caplog) -> None:
    source = """module buf1(input a, output y);
  assign y = a;
  specify
    (a, a => y) = 1.5;
    if (a === 1'b1) (a => y) = (1, 2);
    $setuphold(posedge a, y, 0, 0, , , , dly[0]);
  endspecify
endmodule
module t; reg a; wire y; buf1 u(a, y); endmodule
"""
    design = tree_to_design(verilog_parser(start="source_text").build_tree(source))
    with caplog.at_level(logging.WARNING):
        Simulator(design.modules[-1], design=design)
    assert "Module 'buf1': specify path delays are not modeled" in caplog.text
