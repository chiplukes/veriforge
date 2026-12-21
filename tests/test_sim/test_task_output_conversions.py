"""Task output arguments assigned as a blocking assignment would, the same
on every engine (2026-12-20); expected output is Icarus's.

An output port is copied into its argument converted as an assignment
converts: a real port into an integral argument rounds, an integral port
into a real argument converts (both raised ``NotImplementedError``), a
signed port narrower than its argument sign-extends, and a 4-state port
into a 2-state argument clears x/z bits (both were copied raw; ivtest
implicit_cast11). Timed tasks, inlined, already did.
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


_OUTPUTS = """module t;
  task cp_r(output real d, input real s); d = s; endtask
  task cp_s(output logic signed [7:0] d, input logic signed [7:0] s); d = s; endtask
  task cp_u(output logic [7:0] d, input logic [7:0] s); d = s; endtask
  task cp_w(output logic signed [69:0] d, input logic signed [69:0] s); d = s; endtask
  task cp_i(output integer d, input integer s); d = s; endtask
  real r; logic [3:0] n; logic signed [11:0] l; bit [11:0] b; logic [79:0] w; bit [71:0] bw; integer i;
  initial begin
    cp_r(n, -7.0); $display("%d", n);
    cp_r(l, 2.5); $display("%0d", l);
    cp_s(r, -8'sd7); $display("%g", r);
    cp_u(r, 8'd200); $display("%g", r);
    cp_s(l, -8'sd7); $display("%0d", l);
    cp_u(l, 8'd200); $display("%0d", l);
    cp_u(b, 8'bx0z00111); $display("%b", b);
    cp_w(w, -70'sd7); $display("%h", w);
    cp_w(bw, {70{1'bx}}); $display("%h", bw);
    cp_i(i, -3); $display("%0d", i);
  end
endmodule
"""

_TIMED = """module t;
  task cp_r(output real d, input real s); #1 d = s; endtask
  task cp_s(output logic signed [7:0] d, input logic signed [7:0] s); #1 d = s; endtask
  logic [3:0] n; logic [11:0] l; bit [11:0] b; real r;
  initial begin
    cp_r(n, -7.0); $display("%d", n);
    cp_s(l, -8'sd7); $display("%0d", l);
    cp_s(r, -8'sd7); $display("%g", r);
    cp_s(b, 8'bx0z00111); $display("%b", b);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_outputs_convert_like_assignments(engine):
    assert _run(_OUTPUTS, engine) == [
        " 9",
        "3",
        "-7",
        "200",
        "-7",
        "200",
        "000000000111",
        "fffffffffffffffffff9",
        "000000000000000000",
        "-3",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_timed_task_outputs(engine):
    assert _run(_TIMED, engine) == [" 9", "4089", "-7", "000000000111"]
