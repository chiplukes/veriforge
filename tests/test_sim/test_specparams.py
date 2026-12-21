"""Specparams are local parameters on every engine (2026-12-21); expected
output is Icarus's.

A module-level specparam was dropped by the parser and one in a specify
block was opaque text, so every use read x, or 0 for a real (ivtest
specparam1, pr3309391; `assign #(ta+tb)`: pr3306516). A parameter assigned
a specparam is an error (IEEE 1800-2017 6.20.5); Icarus accepts it (ivtest
specparam2). Path delays stay unmodeled.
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


_SPECPARAMS = """module t;
  specparam [69:0] W = {6'h2a, 64'h1};
  specparam s = 2'd1;
  specparam r = 3.5;
  reg a = 0;
  wire y;
  specify
    specparam d1 = 2;
    specparam d2 = d1 - 1;
  endspecify
  assign #(d1 + d2) y = a;
  initial begin
    $display("%h %0d %b %f %0d %0d", W + 1, $bits(W), s, r * 2, d2, $bits(s));
    #2 $display("%0t %b", $time, y);
    #1 a = 1;
    #1 $display("%0t %b", $time, y);
    #3 $display("%0t %b", $time, y);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_specparams_are_parameters(engine):
    assert _run(_SPECPARAMS, engine) == ["2a0000000000000002 70 01 7.000000 1 2", "2 x", "4 0", "7 1"]


_ASSIGNED = """module t;
  specparam sp = 2;
  localparam lp = {sp{1'b1}};
  initial $display("%b", lp);
endmodule
"""


def test_parameter_assigned_a_specparam_is_an_error():
    with pytest.raises(ValueError, match=r"parameter lp is assigned specparam 'sp'.*6\.20\.5"):
        _run(_ASSIGNED, "reference")
