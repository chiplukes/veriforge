"""`foreach` and `do ... while` (sim/loops.py) on every engine (expected
values: Icarus 14), and their parse/emit/format round trip.

Found 2026-11-25: neither parsed. Also: a `while` loop in a function didn't
build on compiled (the loop-limit guard emitted a bare `return` in a
function returning `long long`).
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.model import DoWhileLoop, ForeachLoop
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=100)
    return sim.display_output


_LOOPS = """\
module top;
  parameter N = 3;
  int a [2][N];
  logic [7:0] m [5:2];
  reg [69:0] w [0:2];
  bit [3:0] pk;
  int i, n, s;
  function automatic int sum4(input int k);
    int r = 0, t = 0;
    do begin r += t; t++; end while (t < k);
    return r;
  endfunction
  reg clk = 0;
  always #5 clk = ~clk;
  int cnt = 0;
  always @(posedge clk) foreach (m[q]) cnt <= cnt + q;
  initial begin
    foreach (a[x, y]) a[x][y] = x * 10 + y;
    $display("%0d %0d %0d %0d", a[0][0], a[0][2], a[1][1], a[1][2]);
    foreach (m[k]) m[k] = k;
    s = 0; foreach (m[k]) s = s * 10 + m[k];
    $display("desc %0d", s);
    foreach (w[k]) w[k] = 70'h3f_0000_0000_0000_0000 + k;
    foreach (w[k]) $display("%h", w[k]);
    foreach (pk[b]) pk[b] = b[0];
    $display("pk %b", pk);
    foreach (a[, y]) a[0][y] = -y;
    $display("skip %0d %0d %0d", a[0][1], a[0][2], a[1][2]);
    i = 5; n = 0;
    do begin : blk n++; end while (i < 3);
    $display("once %0d", n);
    i = 0;
    do i++; while (i < 4);
    $display("i %0d", i);
    do begin
      foreach (a[x, y]) n = n + 1;
      i--;
    end while (i > 2);
    $display("nest %0d %0d", n, i);
    $display("sum %0d %0d", sum4(4), sum4(0));
    #21 $display("cnt %0d", cnt);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_foreach_and_do_while(engine):
    assert _run(_LOOPS, engine) == [
        "0 2 11 12",
        "desc 5432",
        "3f0000000000000000",
        "3f0000000000000001",
        "3f0000000000000002",
        "pk 1010",
        "skip -1 -2 12",
        "once 1",
        "i 4",
        "nest 13 2",
        "sum 6 0",
        "cnt 4",
    ]


_WHILE_IN_FUNCTION = """\
module top;
  function automatic int f(input int k);
    int r = 0;
    while (r < k) r++;
    return r;
  endfunction
  reg clk = 0; int q;
  always #5 clk = ~clk;
  always @(posedge clk) q <= f(3);
  initial begin #12 $display("%0d", q); $finish; end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_while_loop_in_a_function(engine):
    assert _run(_WHILE_IN_FUNCTION, engine) == ["3"]


_ROUND_TRIP = """\
module t;
  int a[2][3]; int i;
  initial begin
    foreach (a[k, j]) a[k][j] = k + j;
    foreach (a[, j]) begin a[0][j] = j; end
    do i++; while (i < 3);
    do begin i = i - 1; end while (i > 0);
    if (i) do i--; while (i); else i = 1;
  end
endmodule
"""


def test_parse_and_round_trip():
    design = parse_text(_ROUND_TRIP)
    stmts = design.get_module("t").initial_blocks[0].body.statements
    assert isinstance(stmts[0], ForeachLoop) and stmts[0].loop_vars == ["k", "j"]
    assert isinstance(stmts[1], ForeachLoop) and stmts[1].loop_vars == [None, "j"]
    assert isinstance(stmts[2], DoWhileLoop)
    for emit in (emit_design, format_design):
        text = emit(design)
        assert "foreach (a[k, j])" in text and "foreach (a[, j])" in text and "while (i < 3);" in text
        assert emit(parse_text(text)) == text
