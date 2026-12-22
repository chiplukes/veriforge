"""A hierarchical name that starts at another top-level module, on every
engine (2026-12-21); expected output is Icarus's.

`other.show(...)` from the simulated top named a module nothing
instantiates: an unresolved-task error (ivtest mhead_task, pr2076425). Such
a root is now elaborated alongside the top, its own processes running too,
as Icarus elaborates every root (`instantiate_referenced_roots`).
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SOURCE = """module t;
  initial begin
    other.show(70'h2a_0000_0000_0000_0001);
    #2 $display("t %h", other.v);
    other.later;
  end
endmodule
module other;
  reg [69:0] v = 0;
  task show(input [69:0] x);
    begin
      v = x + 1;
      $display("show %h", x);
    end
  endtask
  task later;
    #1 $display("later %0t %h", $time, v);
  endtask
  initial #1 $display("other at %0t", $time);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_reference_into_another_root(engine):
    design = parse_text(_SOURCE)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == [
        "show 2a0000000000000001",
        "other at 1",
        "t 2a0000000000000002",
        "later 3 2a0000000000000002",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_instantiated_module_naming_its_root(engine):
    # Simulating `sub` alone: the root it names contains it, so it isn't
    # added (instantiating `top` inside `sub` recursed without end; ivtest
    # pr1723367's m2..m23). The name stays unresolved: x.
    source = """module top; sub s(); reg [3:0] r = 5; endmodule
module sub; reg [3:0] q = 3; initial #1 $display("%h %h", q, top.r); endmodule
"""
    design = parse_text(source)
    sim = Simulator(design.get_module("sub"), engine=engine, design=design)
    sim.run(max_time=5)
    assert sim.display_output == ["3 x"]
