"""Variable initializers that aren't constants, on every engine (expected
values: Icarus 14).

Found 2026-11-23 (sv-tests 6.16.1, `int b = a.len();`): the grammar only took
a constant expression after `=`, so a method call didn't parse; and vm/vm-fast
and compiled only fold constant initializers, so `integer j = i + 1;` read x
(reference evaluated it). Now `sv_functions.lower_dynamic_initializers` makes
such an initializer the first initial block's assignment. Reference also read
x for an enum constant initializer (`st_t s = RUN;`): it registered the enum
members after evaluating the initializers.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module tb;
  integer i = 5, j = i + 1;
  reg [69:0] w = 70'h3f_0000_0000_0000_0001, w2 = w << 1;
  string a = "Test";
  int b = a.len();
  string c = a.substr(1, 2);
  logic [7:0] m [3] = '{1, 2, 3};
  typedef enum logic [1:0] {IDLE, RUN} st_t;
  st_t s = RUN;
  parameter P = 4;
  int pp = P * 2;
  initial #1 $display("%0d %h %0d [%s] %0d %0d %0d", j, w2, b, c, m[2], s, pp);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_initializers_reading_signals(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["6 3e0000000000000002 4 [es] 3 1 8"]
