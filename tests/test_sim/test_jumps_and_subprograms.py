"""`return`, `break`, `continue` (sim/jumps.py), tasks that wait
(sim/timed_tasks.py) and the subprogram gaps found with them, on every
engine (expected values: Icarus 14).

Found 2026-11-25:

- a `return` anywhere but a function's top level was dropped (`if (c)
  return 1;` lost the return and the next statement became the if's body);
  `break`/`continue` did not parse;
- a task with a delay or event control ended its process silently
  (reference) or raised SuspendExecution (vm, vm-fast, compiled);
- a void function called as a statement was skipped silently;
- a function declared in a generate block, or imported from a package, was
  dropped, and a call of it read x silently;
- a constant function with an `int` local evaluated to x;
- `input bit [3:0] a` in a task/function port list did not parse, and
  `output bit` lost its type.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.model import BreakStatement, ContinueStatement, ReturnStatement
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 100) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return sim.display_output


_JUMPS = """\
module top;
  function automatic int first_set(input logic [15:0] v);
    for (int i = 0; i < 16; i++)
      if (v[i]) return i;
    return -1;
  endfunction
  function automatic int log2c(input int n);
    int r;
    r = 0;
    while (1) begin
      if ((1 << r) >= n) break;
      r++;
    end
    return r;
  endfunction
  localparam int L = log2c(37);
  function automatic logic [69:0] wide(input logic [69:0] a, input int k);
    if (k == 0) return a;
    begin
      for (int j = 0; j < 4; j++) begin
        if (j == k) return a + 70'h1_0000_0000_0000_0000 * j;
      end
    end
    return '1;
  endfunction
  function int odd_sum(input int n);  // static
    int s;
    s = 0;
    for (int i = 0; i < n; i++) begin
      if (i % 2 == 0) continue;
      if (i > 7) break;
      s += i;
    end
    return s;
  endfunction
  function void show(input int v);
    if (v < 0) begin $display("neg"); return; end
    $display("pos %0d", v);
  endfunction
  int cnt, i, k, outer;
  int cnt_arr [6] = '{1, 2, 4, 8, 16, 32};
  task automatic waiter(input int n);
    repeat (n) begin
      #1;
      if (cnt >= 3) return;
      cnt++;
    end
  endtask
  generate if (1) begin : g
    function automatic int pick(input int a);
      case (a)
        0: return 10;
        1: begin if (a == 1) return 11; end
        default: ;
      endcase
      return 99;
    endfunction
    initial #50 $display("pick %0d %0d %0d", pick(0), pick(1), pick(2));
  end endgenerate
  initial begin
    $display("fs %0d %0d %0d", first_set(16'h0000), first_set(16'h0010), first_set(16'h8001));
    $display("L %0d %0d", L, log2c(1024));
    $display("wide %h %h %h", wide(70'h5, 0), wide(70'h5, 2), wide(70'h5, 7));
    $display("odd %0d %0d", odd_sum(5), odd_sum(20));
    show(-1); show(4);
    k = 0;
    for (i = 0; i < 10; i = i + 1) begin
      if (i == 6) break;
      k = k + i;
    end
    $display("for-break i=%0d k=%0d", i, k);
    k = 0;
    for (i = 0; i < 6; i = i + 1) begin
      if (i == 2) continue;
      k = k * 10 + i;
    end
    $display("for-cont i=%0d k=%0d", i, k);
    i = 0; k = 0;
    while (i < 100) begin
      i++;
      if (i % 3) continue;
      k += i;
      if (k > 20) break;
    end
    $display("while i=%0d k=%0d", i, k);
    i = 0;
    forever begin i += 5; if (i > 12) break; end
    $display("forever %0d", i);
    k = 0;
    repeat (10) begin k++; if (k == 4) break; end
    $display("repeat %0d", k);
    outer = 0;
    for (int a = 0; a < 4; a++) begin
      for (int b = 0; b < 4; b++) begin
        if (b > a) break;
        if (b == 1) continue;
        outer = outer * 10 + b;
      end
      if (a == 2) continue;
      outer = outer * 10 + 9;
    end
    $display("nested %0d", outer);
    k = 0;
    do begin k++; if (k == 2) continue; if (k == 5) break; end while (k < 10);
    $display("do %0d", k);
    k = 0;
    foreach (cnt_arr[q]) begin if (q == 3) break; k += cnt_arr[q]; end
    $display("foreach %0d", k);
    cnt = 0;
    waiter(10);
    $display("task %0d t=%0t", cnt, $time);
  end
endmodule
"""

_JUMPS_EXPECTED = [
    "fs -1 4 0",
    "L 6 10",
    "wide 000000000000000005 020000000000000005 3fffffffffffffffff",
    "odd 4 16",
    "neg",
    "pos 4",
    "for-break i=6 k=15",
    "for-cont i=6 k=1345",
    "while i=12 k=30",
    "forever 15",
    "repeat 4",
    "nested 909020239",
    "do 5",
    "foreach 7",
    "task 3 t=4",
    "pick 10 11 99",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_return_break_continue(engine):
    assert _run(_JUMPS, engine) == _JUMPS_EXPECTED


_TIMED_TASKS = """\
module top;
  reg clk = 0;
  always #5 clk = ~clk;
  reg [69:0] d;
  bit [3:0] got;
  task send(input [69:0] v, output bit [3:0] echo);
    begin
      @(posedge clk);
      d = v;
      echo = v[3:0];
    end
  endtask
  task send2(input [69:0] v);
    reg [3:0] e;
    send(v, e);
    #2 send(v + 1, e);
    got = e;
  endtask
  task automatic pulse(input int n);
    repeat (n) begin
      #1;
      if (n > 2 && $time > 29) return;
    end
    $display("pulse %0d done t=%0t", n, $time);
  endtask
  initial begin
    d = 0;
    send(70'h3f_0000_0000_0000_0007, got);
    $display("d %h got %0d t=%0t", d, got, $time);
    send2(70'h2a);
    $display("d %h got %0d t=%0t", d, got, $time);
    pulse(2);
    pulse(5);
    $display("end t=%0t", $time);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_tasks_that_wait(engine):
    assert _run(_TIMED_TASKS, engine) == [
        "d 3f0000000000000007 got 7 t=5",
        "d 00000000000000002b got 11 t=25",
        "pulse 2 done t=27",
        "end t=30",
    ]


_PACKAGE_FUNCTION = """\
package pk;
  function automatic int clamp(input int v);
    if (v > 9) return 9;
    if (v < 0) return 0;
    return v;
  endfunction
endpackage
module top;
  import pk::*;
  generate if (1) begin : g
    function [7:0] twice(input [7:0] a);
      twice = a * 2;
    endfunction
  end endgenerate
  initial $display("clamp %0d %0d %0d twice %0d", clamp(-3), clamp(4), clamp(30), g.twice(21));
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_package_and_generate_block_functions(engine):
    assert _run(_PACKAGE_FUNCTION, engine) == ["clamp 0 4 9 twice 42"]


_PORT_TYPES = """\
module top;
  bit [3:0] q;
  logic [3:0] r;
  task get(input bit [3:0] a, output bit [3:0] b, output logic [3:0] c);
    if (a > 3) begin b = a; c = a; end
  endtask
  initial begin
    get(4'd2, q, r);
    $display("%b", q);
    get(4'd5, q, r);
    $display("%b %b", q, r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_bit_task_ports(engine):
    # (An unwritten `output bit` reads 0. An unwritten `output logic` reads 0
    # too on every engine, not x: known_issues.md.)
    assert _run(_PORT_TYPES, engine) == ["0000", "0101 0101"]


@pytest.mark.parametrize(
    ("src", "message"),
    [
        ("module top; initial begin nosuch(1); end endmodule", "undeclared task 'nosuch'"),
        ("module top; int y; initial y = nosuch(1); endmodule", "undeclared function 'nosuch'"),
        ("module top; initial begin break; end endmodule", "`break` outside a loop"),
        ("module top; initial begin return; end endmodule", "`return` outside a function"),
    ],
)
def test_rejected(src, message):
    with pytest.raises((ValueError, NotImplementedError), match=message):
        _run(src, "reference")


def test_jump_statements_parse_and_round_trip():
    design = parse_text(_JUMPS)
    kinds = {type(n) for n in design.modules[0].walk()}
    assert {ReturnStatement, BreakStatement, ContinueStatement} <= kinds
    emitted = emit_design(design)
    assert "return -1;" in emitted and "break;" in emitted and "continue;" in emitted
    assert emit_design(parse_text(emitted)) == emitted
    assert emit_design(parse_text(format_design(design))) == emitted


@pytest.mark.parametrize("engine", ENGINES)
def test_immediate_assertion(engine):
    # (`assert (e);` parses as a call of a task named `assert`: every engine
    # skipped it silently. An x result fails, as in Icarus.)
    src = (
        "module top; reg [3:0] a = 3; reg [3:0] u;\n"
        '  initial begin assert(a == 3); assert(a == 0); assert(u == 1); $display("after"); end\n'
        "endmodule\n"
    )
    out = _run(src, engine)
    assert [line.split(":")[0] for line in out] == ["ERROR", "ERROR", "after"]
