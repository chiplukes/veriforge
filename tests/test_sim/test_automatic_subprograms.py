"""Automatic tasks and functions: their storage, on every engine.

- A task that waits, inlined into each caller (`inline_timed_tasks`), gets
  storage of its own per call when automatic: two processes inside it at
  once used to share its ports and locals (ivtest automatic_task,
  automatic_events, br_gh165, real_events, string_events, pr2169870).
- An automatic subprogram's locals start at their default on every call
  (`lower_automatic_local_defaults`): they kept the last call's values.
- A wait on an expression net (`@(m[j])`, `lower_event_expressions`) compares
  against the expression's value when it arms, not the net's, which a
  process that changes `j` and then waits runs ahead of (automatic_task3).

Expected values are Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 1_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return "\n".join(sim.display_output).splitlines()


# Two forked calls of one automatic task that waits: each has its own ports
# (a 72-bit input and output), locals and local event.
_CONCURRENT = """\
module main;
  task automatic foo(input integer id, input [71:0] v, output [71:0] o);
    reg [71:0] acc;
    event step;
    begin
      acc = v;
      fork
        begin #10 acc = acc ^ {id[7:0], 64'h0}; -> step; end
        @step $display("S %0d %0t acc=%h", id, $time, acc);
      join
      #(id) o = acc;
    end
  endtask
  reg [71:0] o1, o2;
  initial begin
    fork
      #1 foo(1, 72'hf0_0000_0000_0000_0001, o1);
      #2 foo(2, 72'h0f_0000_0000_0000_0002, o2);
    join
    $display("D %0t o1=%h o2=%h", $time, o1, o2);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_concurrent_calls_of_an_automatic_timed_task_have_their_own_storage(engine: str) -> None:
    assert _run(_CONCURRENT, engine) == [
        "S 1 11 acc=f10000000000000001",
        "S 2 12 acc=0d0000000000000002",
        "D 14 o1=f10000000000000001 o2=0d0000000000000002",
    ]


_DEFAULTS = """\
module main;
  task automatic t(input integer n);
    integer k; reg [71:0] w; real r; int b;
    begin
      $display("T %0d k=%0d w=%h r=%f b=%0d", n, k, w, r, b);
      k = n; w = {72{1'b1}}; r = 1.5; b = n;
      #1;
    end
  endtask
  task automatic u(input integer n);
    integer k;
    begin
      $display("U %0d k=%0d", n, k);
      k = n;
    end
  endtask
  function automatic integer f(input integer n);
    integer k; reg [71:0] w;
    begin
      $display("F %0d k=%0d w=%h", n, k, w);
      k = n; w = 0; f = n;
    end
  endfunction
  integer q;
  initial begin
    repeat (2) t(7);
    repeat (2) u(8);
    q = f(1); q = f(2);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_automatic_locals_start_at_their_default_each_call(engine: str) -> None:
    assert _run(_DEFAULTS, engine) == [
        "T 7 k=x w=xxxxxxxxxxxxxxxxxx r=0.000000 b=0",
        "T 7 k=x w=xxxxxxxxxxxxxxxxxx r=0.000000 b=0",
        "U 8 k=x",
        "U 8 k=x",
        "F 1 k=x w=xxxxxxxxxxxxxxxxxx",
        "F 2 k=x w=xxxxxxxxxxxxxxxxxx",
    ]


# `j` changes, then `@(m[j])` arms: m[j+1] differs from m[j], but that is no
# change after the wait armed.
_MEMORY_WORD_WAIT = """\
module main;
  reg [71:0] m [0:3];
  integer i, j;
  initial begin
    for (i = 0; i < 4; i = i + 1) #10 m[i] = {8'hff, i[63:0]};
  end
  initial begin
    for (j = 0; j < 4; j = j + 1) begin
      @(m[j]) $display("W %0t %0d %h", $time, j, m[j]);
    end
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_wait_on_a_memory_word_compares_against_its_value_when_armed(engine: str) -> None:
    assert _run(_MEMORY_WORD_WAIT, engine) == [
        "W 10 0 ffxxxxxxxx00000000",
        "W 20 1 ffxxxxxxxx00000001",
        "W 30 2 ffxxxxxxxx00000002",
        "W 40 3 ffxxxxxxxx00000003",
    ]
