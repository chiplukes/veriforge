"""``disable`` of a block another process is inside, ``disable fork``, and
``disable`` in a function (ivtest sdw_dsbl, disable_cleanup, pr987,
always3.1.9C/D, disable3.6A/B, pr540/b/c, pr718, br935, fork_join_dis,
disable_fork, disable_fork_cmd, br_gh368, disblock2, constfunc10).

Every engine rejected a ``disable`` of a block another process was inside
(a testbench stopping its watchdog). The reference executor now tracks the
named blocks each coroutine is inside (`StatementExecutor.process_coroutine`);
a ``disable`` resumes each process inside the block at once, out of it,
cancelling its wait (reference `Scheduler._apply_disables`, vm and compiled
`CoroutineMixin._coro_apply_disables`). Fork branches are wrapped in the
disabled blocks around their fork, so disabling a block stops the branches
it started, and ``disable fork`` stops every branch the process started
(`lower_fork_join`); an inlined timed task is a block named like the task
(`inline_timed_tasks`). A function's ``disable`` is lowered like a task's
(compiled rejected it).

Also (disable3.6A): on reference a timed ``always @(...)`` started after
the initial blocks and missed their t=0 edges, as vm and compiled did
before (pr2029336).

The expected output is Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 10_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return [str(line) for line in sim.display_output]


_WATCHDOG = """\
module main;
  reg [69:0] w;
  reg [69:0] seen;
  integer restarts;
  // A watchdog another process stops; it was waiting on a delay.
  initial begin : watchdog
    #50 $display("%0t watchdog fired", $time);
    w = 70'h3f_ffff_ffff_ffff_fff0;
  end
  // An always block whose body another process disables restarts.
  initial restarts = 0;
  always begin : body
    restarts = restarts + 1;
    #7 seen = seen + 70'h1;
    $display("%0t body done %h", $time, seen);
  end
  // A block waiting on a never-true wait, disabled.
  initial begin : stuck
    wait (0);
    $display("FAILED stuck");
  end
  initial begin
    w = 70'h2a_aaaa_aaaa_aaaa_aaaa;
    seen = {70{1'b1}};
    #10 disable watchdog;
    #2 disable body;
    disable stuck;
    disable nothing_running;
    #20 $display("%0t w=%h seen=%h restarts=%0d", $time, w, seen, restarts);
    $finish;
  end
  initial begin : nothing_running
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_disable_stops_a_block_another_process_is_waiting_in(engine: str) -> None:
    # (A delay, an always body -- which restarts --, a never-true wait, and a
    # block no process is inside.)
    assert _run(_WATCHDOG, engine) == [
        "7 body done 000000000000000000",
        "19 body done 000000000000000001",
        "26 body done 000000000000000002",
        "32 w=2aaaaaaaaaaaaaaaaa seen=000000000000000002 restarts=5",
    ]


_FORKS = """\
module main;
  reg [69:0] a, b, e, r;
  task automatic slow(input integer d);
    #d r = r + 70'h1_0000_0000_0000_0001;
  endtask
  task twice;
    begin
      slow(3);
      slow(3);
    end
  endtask
  initial begin
    a = 0; b = 0; e = 0; r = {70{1'b1}};
    // A named fork disabled by one of its branches.
    fork : f1
      #5 a[69] = 1'b1;
      #2 disable f1;
    join
    $display("%0t a=%h", $time, a);
    // join_any, then disabling the fork stops the branch still running.
    fork : f2
      #1 b[0] = 1'b1;
      #3 b[68] = 1'b1;
    join_any
    disable f2;
    #5 $display("%0t b=%h", $time, b);
    // A task another branch disables, and a task it calls.
    fork
      twice;
      #4 disable twice;
    join
    $display("%0t r=%h", $time, r);
  end
  // A block with a fork, disabling itself, stops the fork's branches too.
  initial begin : self_stop
    fork
      #1 e[1] = 1'b1;
      #20 e[65] = 1'b1;
    join_any
    disable self_stop;
  end
  initial #40 $display("%0t e=%h", $time, e);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_disable_of_a_fork_a_task_and_a_block_with_a_fork(engine: str) -> None:
    assert _run(_FORKS, engine) == [
        "2 a=000000000000000000",
        "8 b=000000000000000001",
        "12 r=010000000000000000",
        "40 e=000000000000000002",
    ]


_DISABLE_FORK = """\
module main;
  reg [69:0] res, tres;
  task run_both;
    begin
      fork
        begin #1 tres[0] = 1; #20 tres[66] = 1; end
        #2 tres[1] = 1;
      join_any
      disable fork;
      $display("%0t task %h", $time, tres);
    end
  endtask
  initial begin
    tres = 0;
    #100 run_both;
  end
  initial begin
    res = 0;
    fork
      #3 res[2] = 1;
      #50 res[68] = 1;
      begin #1 res[0] = 1; #40 res[1] = 1; end
    join_none
    fork
      #40 res[69] = 1;
    join_none
    #4 disable fork;
    #60 $display("%0t res=%h", $time, res);
    #60 $display("%0t tres=%h", $time, tres);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_disable_fork_stops_the_branches_a_process_started(engine: str) -> None:
    assert _run(_DISABLE_FORK, engine) == [
        "64 res=000000000000000005",
        "102 task 000000000000000003",
        "124 tres=000000000000000003",
    ]


_FUNCTION = """\
module main;
  reg [69:0] v;
  function [69:0] first_one(input [69:0] x);
    integer i;
    begin : search
      first_one = {70{1'b1}};
      for (i = 0; i < 70; i = i + 1)
        if (x[i]) begin
          first_one = i;
          disable search;
        end
    end
  endfunction
  initial begin
    v = 70'h20_0000_0000_0000_0000;
    $display("%0d %0d %h", first_one(v), first_one(70'h6), first_one(0));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_disable_in_a_function(engine: str) -> None:
    assert _run(_FUNCTION, engine) == ["69 1 3fffffffffffffffff"]


_T0_EDGE = """\
module main;
  reg clock, reset;
  reg [69:0] q;
  always @(posedge clock or posedge reset) begin : ff
    #2 q <= reset ? 70'h0 : ~q;
  end
  initial begin
    clock = 0; reset = 1;
    #4 $display("%0t q=%h", $time, q);
    reset = 0; clock = 1;
    #3 $display("%0t q=%h", $time, q);
    clock = 0;
    #3 clock = 1;
    #1 disable ff;
    #2 $display("%0t q=%h", $time, q);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_timed_always_sees_t0_edges_and_its_disable(engine: str) -> None:
    assert _run(_T0_EDGE, engine) == [
        "4 q=000000000000000000",
        "7 q=3fffffffffffffffff",
        "13 q=3fffffffffffffffff",
    ]
