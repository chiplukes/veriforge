"""A process waiting at an event control inside its body (`initial
@(posedge clk) ...`, `always begin @(posedge clk); ... end`, `wait`, `@(ev)`)
resumes in the active region of the change that fires it, before the NBA
region, on every engine.

It used to resume after the time step's delta loop (reference: a new step at
the same time; vm/compiled: `_coro_poll_waits`), reading the `q <= ...`
results of the same edge where Icarus reads the old values (ivtest
udp_lfsr). Reference wakes such processes with the ones the change triggers
(`Scheduler._run_deltas`); vm and compiled run the step in regions: the
native clocked processes, then the coroutines whose event fired (native
logic settling with NBAs held in between), then the NBA region, whose changes
start the next region (an NBA clock, udp_lfsr's `cp <= ~cp`).

Expected values are Icarus 12's. The order of lines printed at one time is a
race (Icarus wakes waiting threads in its own order): the engines must agree
with each other on it, and with Icarus on the sorted lines.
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


# In-body `@`, `always begin @...; end`, `repeat (n) @`, `wait` against an `always @(posedge clk)` header.
_FORMS = """\
module main;
  reg clk = 0; reg q = 0;
  always @(posedge clk) q <= ~q;
  initial begin
    #1 clk = 1;
    #1 clk = 0;
    #1 clk = 1;
    #1 $finish;
  end
  initial @(posedge clk) $display("A %0t q=%b", $time, q);
  always begin @(posedge clk); $display("B %0t q=%b", $time, q); end
  always @(posedge clk) $display("C %0t q=%b", $time, q);
  initial begin repeat (2) @(posedge clk); $display("D %0t q=%b", $time, q); end
  initial begin wait(clk); $display("E %0t q=%b", $time, q); end
endmodule
"""
_FORMS_OUT = ["A 1 q=0", "B 1 q=0", "B 3 q=1", "C 1 q=0", "C 3 q=1", "D 3 q=1", "E 1 q=0"]

# A clock through an assign; a 72-bit register and a memory written by NBAs;
# a woken process's `-> ev` and `clk2 = 1` (waking `@(ev)`, clocking an
# `always @(posedge clk2)`) before the edge's NBAs; `@(q)` on an NBA result;
# `#0` after the edge.
_CHAINS = """\
module main;
  reg clk = 0; reg q = 0; reg [71:0] w = 72'h0;
  reg [7:0] mem [0:3];
  wire gclk = clk;
  reg clk2 = 0; reg q2 = 0;
  event ev;
  always @(posedge clk) begin
    q <= ~q;
    w <= {w[70:0], 1'b1} ^ 72'hf00000000000000000;
    mem[1] <= mem[1] + 1;
    q2 <= q;
  end
  always @(posedge clk2) $display("F %0t q=%b q2=%b", $time, q, q2);
  initial begin mem[1] = 0; #1 clk = 1; #1 clk = 0; #1 clk = 1; #1 $finish; end
  initial begin @(posedge gclk) $display("G %0t q=%b w=%h m=%0d", $time, q, w, mem[1]); end
  initial begin @(posedge clk); clk2 = 1; end
  initial begin @(q); $display("Q %0t q=%b", $time, q); end
  initial begin @(posedge clk); -> ev; end
  initial begin @(ev); $display("E %0t q=%b w=%h", $time, q, w); end
  initial begin @(negedge clk); #0 $display("Z %0t q=%b", $time, q); end
  always begin @(posedge clk); @(posedge clk); $display("B %0t q=%b w=%h m=%0d", $time, q, w, mem[1]); end
endmodule
"""
_CHAINS_OUT = [
    "B 3 q=1 w=f00000000000000001 m=1",
    "E 1 q=0 w=000000000000000000",
    "F 1 q=0 q2=0",
    "G 1 q=0 w=000000000000000000 m=0",
    "Q 1 q=1",
    "Z 2 q=1",
]

# A UDP flop chain clocked by a blocking assignment ripples before the NBA
# region (ivtest udp_sched: `@(dclk)` after `dclk <= 1`); a waiter on a clock
# an NBA drives reads that edge's pre-NBA 72-bit register (udp_lfsr's second
# half). (Whether a waiter at the edge sees a UDP output the edge changes is a
# race -- Icarus differs between a blocking and an NBA clock -- so the UDP
# flops are sampled at the other edge.)
_UDPS = """\
primitive u_dff(q, d, c);
  output q; reg q; input d, c;
  table
    0 p : ? : 0 ;
    1 p : ? : 1 ;
    ? n : ? : - ;
    * ? : ? : - ;
  endtable
endprimitive
module main;
  reg rclk = 0; reg dclk = 0; reg cp = 0;
  wire clk = rclk;
  wire q0, q1, q2, s0, s1;
  reg [71:0] w = 72'h0;
  u_dff f0(q0, 1'b1, clk), f1(q1, 1'b1, q0), f2(q2, 1'b1, q1);
  u_dff g0(s0, 1'b1, cp), g1(s1, s0, cp);
  always @(posedge cp) w <= {w[70:0], 1'b1} ^ 72'h800000000000000000;
  initial begin
    #1 rclk = 1; dclk <= 1;
    @(dclk) $display("R %0t %b%b%b", $time, q0, q1, q2);
    #1 cp <= 1; #1 cp <= 0; #1 cp <= 1; #1 cp <= 0; #1 cp <= 1; #1 $finish;
  end
  initial repeat (3) begin
    @(posedge cp) $display("P %0t w=%h", $time, w);
    @(negedge cp) $display("N %0t s=%b%b", $time, s0, s1);
  end
endmodule
"""
_UDPS_OUT = [
    "N 3 s=1x",
    "N 5 s=11",
    "P 2 w=000000000000000000",
    "P 4 w=800000000000000001",
    "P 6 w=800000000000000003",
    "R 1 111",
]

# An edge on a bit select waits on a generated net (`assign __vf_ev0 = neg[71];`,
# `lower_event_expressions`): a waiter forked right after `neg = 0` reads it
# settled, not the x before -- no x -> 0 negedge at t=1 (compiled used to
# fire one; ivtest automatic_events).
_EXPR_EDGES = """\
module main;
  reg [2:1] any;
  task automatic w(input integer n);
    reg [71:1] pos; reg [71:1] neg;
    begin
      #n;
      pos = 0;
      neg = 0;
      fork
        begin #10 neg[71] = 1; #10 pos[1] = 1; #10 neg[71] = 0; end
        repeat (2) begin
          @(any[1] or posedge pos[1] or negedge neg[71] or any[2] or posedge pos[71] or negedge neg[1]);
          $display("T %0t pos=%h neg=%h", $time, pos, neg);
        end
      join
    end
  endtask
  initial begin
    any = 0;
    w(1);
  end
endmodule
"""
_EXPR_EDGES_OUT = [
    "T 21 pos=000000000000000001 neg=400000000000000000",
    "T 31 pos=000000000000000001 neg=000000000000000000",
]

CASES = {
    "forms": (_FORMS, _FORMS_OUT),
    "chains": (_CHAINS, _CHAINS_OUT),
    "udps": (_UDPS, _UDPS_OUT),
    "expr_edges": (_EXPR_EDGES, _EXPR_EDGES_OUT),
}


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("name", list(CASES))
def test_resumes_before_nba(name: str, engine: str) -> None:
    src, expected = CASES[name]
    assert sorted(_run(src, engine)) == expected


@pytest.mark.parametrize("name", list(CASES))
def test_engines_agree_on_order(name: str) -> None:
    src, _expected = CASES[name]
    outputs = {engine: _run(src, engine) for engine in ENGINES}
    assert all(out == outputs["reference"] for out in outputs.values()), outputs
