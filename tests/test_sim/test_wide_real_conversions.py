"""Integral values wider than 64 bits converted to and from real, on every
engine (2026-12-21); expected output is Icarus's.

Integer to real raised NotImplementedError past 64 bits; a real into a
target wider than 64 bits was rounded as a 64-bit value, so `2.0**64` into
a 65-bit reg gave 0 (ivtest pr2913404). Both directions are now correctly
rounded: ties to even, a tie broken by a low bit, negative values, and a
real too big for its target (truncated, as in Icarus).
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SOURCE = """module t;
  reg [99:0] u;
  reg signed [69:0] s;
  reg signed [79:0] i;
  real r;
  initial begin
    u = (100'd1 << 99) | (100'd1 << 46) | 100'd1;
    r = u;
    $display("%h", $realtobits(r));
    u = (100'd1 << 99) | (100'd1 << 46);
    r = u;
    $display("%h", $realtobits(r));
    u = (100'd3 << 70) | (100'd1 << 18);
    r = u;
    $display("%h", $realtobits(r));
    u = 100'h1234;
    r = u;
    $display("%h", $realtobits(r));
    s = -((70'sd1 <<< 68) + (70'sd1 <<< 16) + 70'sd1);
    r = s;
    $display("%h", $realtobits(r));
    s = 70'sd1 <<< 69;
    r = s;
    $display("%h", $realtobits(r));
    r = 2.0**90 + 2.0**40;
    u = r;
    $display("%h", u);
    r = -(2.0**70) - 3.0 * 2.0**20;
    i = r;
    $display("%h", i);
    r = -5.5;
    i = r;
    $display("%h", i);
    r = 1.0e30;
    i = r;
    $display("%h", i);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_wide_integral_real_conversions(engine):
    design = parse_text(_SOURCE)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == [
        "4620000000000001",
        "4620000000000000",
        "4468000000000000",
        "40b2340000000000",
        "c430000000000001",
        "c440000000000000",
        "0040000000000010000000000",
        "ffbfffffffffffd00000",
        "fffffffffffffffffffa",
        "9cd04675000000000000",
    ]
