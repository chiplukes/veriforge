"""The order processes start in at time 0, the same on every engine
(2026-12-20); expected output is Icarus's.

The LRM leaves it open. Icarus runs an instance's processes (its own
instances' first) ahead of its parent's, instances in declaration order, a
scope's own in source order. Every engine ran the parent's first (ivtest
pr985, pr812). The VM also printed a timed initial block's output from
before its first delay after the following blocks' output.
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


_ORDER = """module t;
  initial $display("t1");
  a a1();
  b b1();
  initial $display("t2");
  a a2();
endmodule
module a;
  initial $display("a %m 1");
  c c1();
  initial $display("a %m 2");
endmodule
module b;
  reg [69:0] w;
  initial begin
    w = {6'h2a, 64'h1};
    $display("b %m %h", w);
    #1 $display("b %m later");
  end
endmodule
module c;
  initial $display("c %m");
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_children_start_first(engine):
    assert _run(_ORDER, engine) == [
        "c t.a1.c1",
        "a t.a1 1",
        "a t.a1 2",
        "b t.b1 2a0000000000000001",
        "c t.a2.c1",
        "a t.a2 1",
        "a t.a2 2",
        "t1",
        "t2",
        "b t.b1 later",
    ]


# A child's `@(posedge clk)` reads its port's copy of clk, a continuous
# assign of it: the same edge. vm-fast and compiled fired the parent's a
# delta ahead (in the order the signals changed, or ahead of the assigns);
# now every engine fires both in process order, the child's first (ivtest
# pr587). Icarus's own order changes from edge to edge -- a race.
_EDGE = """module t;
  reg clk = 0;
  reg [69:0] n = {6'h2a, 64'h0};
  always #5 clk = ~clk;
  always @(posedge clk) begin
    $display("t %h", n);
    n <= n + 1;
  end
  k k1(.clk(clk), .n(n));
  initial #22 $finish;
endmodule
module k(input clk, input [69:0] n);
  always @(posedge clk) $display("k %h", n);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_port_copy_of_clock_fires_with_parent_in_process_order(engine):
    assert _run(_EDGE, engine) == [
        "k 2a0000000000000000",
        "t 2a0000000000000000",
        "k 2a0000000000000001",
        "t 2a0000000000000001",
    ]


# An edge-triggered always block after an initial block in Icarus's start
# order misses that block's time-0 edges (ivtest pr3064375, pr1662508); one
# before it (b), one in a child instance (d1), one whose variable a later
# block (f) or a nonblocking write (g) changes catches it, and a later edge
# (h) counts.
_LATE_EDGES = """module d;
  integer m = 0;
  always @(posedge t.p) m = m + 1;
endmodule
module t;
  reg a, b, e, f, g, h, p;
  reg [69:0] w;
  integer na = 0, nb = 0, ne = 0, nf = 0, ng = 0, nh = 0;
  always @(posedge b) nb = nb + 1;
  d d1();
  initial begin
    a = 1; b = 1; e = 0; p = 1;
    w = {6'h2a, 64'h1};
    g <= 1;
    h = 0;
    #2 h = 1;
  end
  always @(posedge a) na = na + w[69:64];
  always @(negedge e) ne = ne + 1;
  always @(posedge f) nf = nf + 1;
  always @(posedge g) ng = ng + 1;
  always @(posedge h or negedge h) nh = nh + 1;
  initial f = 1;
  initial #3 $display("%0d %0d %0d %0d %0d %0d %0d %h", na, nb, ne, nf, ng, nh, d1.m, w);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_edge_block_after_an_initial_block_misses_its_edges(engine):
    assert _run(_LATE_EDGES, engine) == ["0 1 0 1 1 1 1 2a0000000000000001"]
