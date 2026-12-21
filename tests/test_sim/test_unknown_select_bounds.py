"""Range selects with an x/z bound, the same on every engine (2026-12-20);
expected output is Icarus's.

``a[7:'dx]`` reads as x in every bit (IEEE 1364-2005 5.2.1) and a write
through it changes nothing. Every engine read ``000x``, and vm and compiled
failed at setup on the bound (ivtest pr2434688, sel_rval_part_ob).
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


_SOURCE = """module t;
  parameter [4:1] P = 4'b0001;
  reg [7:0] in; reg [3:0] out; reg [69:0] w; reg [7:0] o8; reg [1:0] part;
  wire [3:0] cw = in[7:'dx];
  initial begin
    in = 8'b10100101; w = {6'h2a, 64'hFFFF_0000_1234_5678};
    out = in[7:'dx]; $display("%b", out);
    out = in['dz:0]; $display("%b", out);
    o8 = w[69:'bx]; $display("%b", o8);
    part = P[1'bx:1]; $display("%b", part);
    o8 = 8'h0f; o8[7:'dx] = 8'hff; $display("%b", o8);
    w[69:'bz] = 0; $display("%h", w);
    #1 $display("%b", cw);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unknown_bounds(engine):
    assert _run(_SOURCE, engine) == [
        "xxxx",
        "xxxx",
        "xxxxxxxx",
        "xx",
        "00001111",
        "2affff000012345678",
        "xxxx",
    ]
