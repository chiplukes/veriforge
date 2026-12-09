"""Assertions in simulation (IEEE 1800-2017 16), on every engine.

Immediate assertions run: a failing ``assert``/``assume`` without an else
branch reports a bare ``$error`` (Icarus' report), an x result fails, a
``cover`` runs its statement when the condition holds. Concurrent
assertions, in a module or in procedural code, are parsed and not checked.
The expected output is Icarus 12's where Icarus runs the code (ivtest
sv_immediate_assert).
"""

from __future__ import annotations

import logging

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=1000)
    return "\n".join(sim.display_output).splitlines()


_IMMEDIATE = """\
module top;
  integer i = 1;
  reg [99:0] w = 100'h8_0000_0000_0000_0000_0000_0001;
  reg [3:0] x4 = 4'bx;
  initial begin
    assert (i == 1);
    assert (i == 0);
    assert (i == 1) else $display("3 not shown");
    assert (i == 0) else $display("4 shown");
    assert (i == 1) $display("5 shown");
    a6: assert (i == 0) $display("6 not shown");
    assert (i == 1) $display("7 shown"); else $display("7 not shown");
    assume (w[99]) $display("wide shown"); else $display("wide not shown");
    assume (w[98] || w[0] == 0) $display("wide2 not shown"); else $display("wide2 shown");
    assert (x4 == 4'b0) else $display("x fails");
    cover (w[99:96] == 4'h8) $display("cover hit");
    cover (i == 0) $display("cover not hit");
    assert #0 (i == 1) $display("deferred shown");
    assert final (i == 1) else $display("final not shown");
    assert (i == 1) assert (i == 0) else $display("nested shown");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_immediate_assertions(engine):
    out = _run(_IMMEDIATE, engine)
    assert [line.split(":")[0] if line.startswith("ERROR") else line for line in out] == [
        "ERROR",
        "       Time: 0  Scope: top",
        "4 shown",
        "5 shown",
        "ERROR",
        "       Time: 0  Scope: top",
        "7 shown",
        "wide shown",
        "wide2 shown",
        "x fails",
        "cover hit",
        "deferred shown",
        "nested shown",
    ]


_IN_ALWAYS = """\
module top;
  reg clk = 0;
  reg [69:0] q = 0;
  integer fails = 0;
  always #5 clk = ~clk;
  always @(posedge clk) begin
    q <= q + 70'h1_0000_0000_0000_0000;
    chk: assert (q[69:64] != 6'd2) else fails = fails + 1;
    assert property (q != 0 |=> q[69:64] > 0);
  end
  assert property (@(posedge clk) q[69:64] < 6'd3) else $display("never checked");
  initial begin
    #40 $display("fails=%0d q=%h", fails, q);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assertions_in_clocked_code(engine, caplog):
    with caplog.at_level(logging.INFO, logger="veriforge.sim.jumps"):
        out = _run(_IN_ALWAYS, engine)
    assert out == ["fails=1 q=040000000000000000"]
    assert "concurrent assertions are parsed but not checked" in caplog.text


_DEFERRED_ITEMS = """\
module top;
  logic [69:0] w = 70'h20_0000_0000_0000_0000;
  c0: cover #0 (w[69]) $display("cover");
  assert final (w[69] == 0) else $display("bad w");
  assume #0 (w != 0);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_deferred_assertion_module_items(engine):
    # (`assert final (e);` as a module item checks e as an always_comb would; IEEE 1800-2017 16.4.)
    assert _run(_DEFERRED_ITEMS, engine) == ["cover", "bad w"]
