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
