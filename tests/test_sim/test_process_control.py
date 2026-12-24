"""`wait`, `@(...)` in a timed process, `fork`/`join`, `disable`, procedural
`assign`/`deassign` and `force`/`release` on every engine (fixed 2026-11-22,
found by sv-tests' chapters 9 and 10 run as a corpus).

- `wait (c);` (a null body) parsed as a call of a task `wait`; and a false
  `wait` never resumed (reference) -- nor did an `@(...)` in an `initial`
  block on vm, vm-fast and compiled (`CoroutineMixin` only resumed delays).
- Every engine ran a fork's branches one after another;
  `sv_functions.lower_fork_join` runs each as a process.
- Only reference ran `disable`; `lower_disable` turns it into a flag.
- Procedural `assign`/`force` ran once and `deassign`/`release` wrote x;
  `lower_procedural_assign` gives them their continuous meaning.

The expected output is Icarus 14's.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.model.statements import ProceduralContinuousAssign, WaitStatement
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, top: str = "tb", max_time: int = 10_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module(top), engine=engine, design=design)
    sim.run(max_time=max_time)
    return sim.display_output


_WAIT = """\
module tb();
  integer go = 0;
  reg f = 0;
  reg clk = 0;
  reg [3:0] n = 0;
  always #5 clk = ~clk;
  initial begin
    wait (go == 1); $display("t=%0t A go=%0d", $time, go);
    wait (f); $display("t=%0t B f=%0d", $time, f);
    @(posedge clk); $display("t=%0t C", $time);
    @(posedge clk); @(posedge clk); $display("t=%0t D", $time);
    @(n); $display("t=%0t E n=%0d", $time, n);
    $finish;
  end
  initial begin #10 go = 1; #10 f = 1; #30 n = 3; end
endmodule
"""


def test_wait_with_null_body_parses_as_wait():
    body = parse_text(_WAIT).get_module("tb").initial_blocks[0].body
    assert isinstance(body.statements[0], WaitStatement)


@pytest.mark.parametrize("engine", ENGINES)
def test_wait_and_event_controls_resume(engine):
    assert _run(_WAIT, engine) == ["t=10 A go=1", "t=20 B f=1", "t=25 C", "t=45 D", "t=50 E n=3"]


_FORK = """\
module tb();
  reg [3:0] a = 0;
  reg [69:0] w = 0;
  integer i;
  initial begin
    fork
      #200 a = 'h1;
      #150 a = 'h2;
      #100 a = 'h3;
      #50  a = 'h4;
    join
    $display("t=%0t join a=%0d", $time, a);
    fork
      begin #10 w = {6'h3f, 64'h1}; $display("t=%0t w set", $time); end
      #30 a = 9;
    join_any
    $display("t=%0t join_any a=%0d w=%h", $time, a, w);
    fork
      #5 a = 7;
    join_none
    $display("t=%0t join_none a=%0d", $time, a);
    #40 $display("t=%0t later a=%0d", $time, a);
    for (i = 0; i < 2; i = i + 1) begin
      fork
        begin #3 $display("t=%0t loop i=%0d A", $time, i); end
        begin #1 $display("t=%0t loop i=%0d B", $time, i); fork #1 $display("t=%0t nested", $time); join end
      join
    end
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_fork_join_variants(engine):
    assert _run(_FORK, engine) == [
        "t=200 join a=1",
        "t=210 w set",
        "t=210 join_any a=1 w=3f0000000000000001",
        "t=210 join_none a=1",
        "t=250 later a=9",
        "t=251 loop i=0 B",
        "t=252 nested",
        "t=253 loop i=0 A",
        "t=254 loop i=1 B",
        "t=255 nested",
        "t=256 loop i=1 A",
    ]


def test_join_kind_round_trips():
    src = "module m; reg a; initial begin fork a = 1; #5 a = 0; join_any fork : f a = 1; join_none end endmodule"
    text = emit_module(parse_text(src).get_module("m"))
    assert "join_any" in text and "join_none" in text


_DISABLE = """\
module tb();
  integer i, j, n, k;
  reg [69:0] w;
  task t(input integer x);
    begin
      $display("t start %0d", x);
      if (x > 1) disable t;
      $display("t end %0d", x);
    end
  endtask
  initial begin : outer
    n = 0;
    begin : brk
      for (i = 0; i < 10; i = i + 1) begin : cont
        if (i == 2) disable cont;
        if (i == 5) disable brk;
        n = n + 1;
        $display("i=%0d n=%0d", i, n);
      end
    end
    $display("after brk i=%0d n=%0d", i, n);
    j = 0;
    begin : wl
      forever begin
        #1 j = j + 1;
        if (j == 3) disable wl;
      end
    end
    $display("t=%0t after forever j=%0d", $time, j);
    w = 0;
    begin : rp
      repeat (5) begin
        w = {w[68:0], 1'b1};
        case (w[2:0]) 3'b111: disable rp; default: ; endcase
      end
    end
    $display("w=%h", w);
    t(1); t(2);
    k = 0;
    while (k < 4) begin : inner
      k = k + 1;
      if (k % 2) disable inner;
      $display("even k=%0d", k);
    end
    disable outer;
    $display("never");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_disable_enclosing_blocks_and_tasks(engine):
    assert _run(_DISABLE, engine) == [
        "i=0 n=1",
        "i=1 n=2",
        "i=3 n=3",
        "i=4 n=4",
        "after brk i=5 n=4",
        "t=3 after forever j=3",
        "w=000000000000000007",
        "t start 1",
        "t end 1",
        "t start 2",
        "even k=2",
        "even k=4",
    ]


_PCA = """\
module tb();
  reg clk = 0, d = 0, clr = 0, set = 0;
  reg [69:0] q;
  reg [69:0] src = 70'h2a_0000_0000_0000_0005;
  wire [7:0] n = src[7:0] + 1;
  always #5 clk = ~clk;
  always @(clr or set)
    if (clr) assign q = 0;
    else if (set) assign q = src;
    else deassign q;
  always @(posedge clk) q <= {69'b0, d};
  initial begin
    #1 d = 1;
    #10 $display("t=%0t q=%h (d)", $time, q);
    clr = 1;
    #1 $display("t=%0t q=%h (clr)", $time, q);
    #10 $display("t=%0t q=%h (clr held)", $time, q);
    clr = 0; set = 1;
    #1 $display("t=%0t q=%h (set)", $time, q);
    src = 70'h3f_ffff_0000_0000_0001;
    #1 $display("t=%0t q=%h (set follows src)", $time, q);
    force q = 70'h1234;
    #1 $display("t=%0t q=%h (forced)", $time, q);
    #10 $display("t=%0t q=%h (forced held)", $time, q);
    release q;
    #1 $display("t=%0t q=%h (released: assign again)", $time, q);
    set = 0;
    #1 $display("t=%0t q=%h (deassigned)", $time, q);
    #10 $display("t=%0t q=%h (clocked again)", $time, q);
    force n = 8'h77;
    #1 $display("t=%0t n=%h (net forced)", $time, n);
    src = 0;
    #1 $display("t=%0t n=%h (net still forced)", $time, n);
    release n;
    #1 $display("t=%0t n=%h (net released)", $time, n);
    $finish;
  end
endmodule
"""


def test_procedural_continuous_assignments_parse_and_emit():
    src = "module m; wire w; reg r; initial begin force w = 1; release w; assign r = 0; deassign r; end endmodule"
    module = parse_text(src).get_module("m")
    kinds = [s.kind for s in module.initial_blocks[0].body.statements if isinstance(s, ProceduralContinuousAssign)]
    assert kinds == ["force", "release", "assign", "deassign"]
    text = emit_module(module)
    assert "force w = 1;" in text and "release w;" in text and "deassign r;" in text


@pytest.mark.parametrize("engine", ENGINES)
def test_assign_deassign_force_release(engine):
    assert _run(_PCA, engine) == [
        "t=11 q=000000000000000001 (d)",
        "t=12 q=000000000000000000 (clr)",
        "t=22 q=000000000000000000 (clr held)",
        "t=23 q=2a0000000000000005 (set)",
        "t=24 q=3fffff000000000001 (set follows src)",
        "t=25 q=000000000000001234 (forced)",
        "t=35 q=000000000000001234 (forced held)",
        "t=36 q=3fffff000000000001 (released: assign again)",
        "t=37 q=3fffff000000000001 (deassigned)",
        "t=47 q=000000000000000001 (clocked again)",
        "t=48 n=77 (net forced)",
        "t=49 n=77 (net still forced)",
        "t=50 n=01 (net released)",
    ]


_FORK_IN_FUNCTION = """\
module tb;
  function int fun(int val);
    fork
      $display("abc");
      $display("def");
    join_none
    return val + 2;
  endfunction
  initial $display("$d", fun(2));
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_fork_in_a_function_runs_in_order(engine):
    # (sv-tests 13.4.4: compiled raised on the ParBlock left in the function.)
    assert _run(_FORK_IN_FUNCTION, engine) == ["abc", "def", "$d          4"]


@pytest.mark.parametrize("engine", ENGINES)
def test_disable_fork_stops_the_branch_still_running(engine):
    # (It parsed with an empty target and raised a bare DisableBlock; vm
    # refused to build; then every engine rejected it. See also
    # test_disable_processes.py.)
    src = """\
module tb; reg a = 0;
  initial begin fork #50 a = 1; #100 a = 0; join_any disable fork; end
  initial #200 $display("%0t a=%b", $time, a);
endmodule
"""
    assert _run(src, engine) == ["200 a=1"]


_ASSIGN_RACE = """\
module tb;
  reg clk = 0, clr = 0, set = 0, d = 1;
  reg [69:0] q;
  always @(clr or set)
    if (clr) assign q = 0;
    else if (set) assign q = {70{1'b1}};
    else deassign q;
  always @(posedge clk) q <= {69'd0, d};
  initial begin
    #1 clk = 1; clr = 1;
    #1 $display("a q=%h", q);
    clr = 0; clk = 0;
    #1 clk = 1;
    #1 $display("b q=%h", q);
    set = 1; clk = 0;
    #1 clk = 1;
    #1 $display("c q=%h", q);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assign_wins_over_a_clocked_write_in_the_same_step(engine):
    # (sv-tests 10.6.1: the clocked `q <= d` passed its guard before `assign`
    # took effect in the same step, and compiled kept d.)
    assert _run(_ASSIGN_RACE, engine) == [
        "a q=000000000000000000",
        "b q=000000000000000001",
        "c q=3fffffffffffffffff",
    ]


_FORCE_DRIVEN = """\
module sub(input [7:0] a, output byte o);
  assign o = a + 8'd1;
endmodule
module tb;
  reg [7:0] a;
  reg [99:0] wa;
  reg [63:0] la;
  byte pb;
  bit [99:0] wv;
  longint lv;
  int iv;
  byte sb;
  wire [7:0] w;
  integer npb = 0, nwv = 0, nsb = 0, nw = 0;
  assign wv = wa;
  assign lv = la;
  assign iv = {24'd0, a};
  assign sb = a;
  assign w = a;
  sub u(.a(a), .o(pb));
  always @(pb) npb = npb + 1;
  always @(wv) nwv = nwv + 1;
  always @(sb) nsb = nsb + 1;
  always @(w) nw = nw + 1;
  initial begin
    a = 8'h10; wa = {4'hA, 96'h1234_5678_9abc_def0_1111_2222}; la = 64'hFEDC_BA98_7654_3210;
    #1 force pb = 8'h77; force wv = {100{1'b1}}; force lv = 64'h8000_0000_0000_0001; force iv = 32'bx;
       force sb[3:0] = 4'h5; force w = 8'h66;
    #1 $display("forced pb=%h wv=%h lv=%h iv=%h sb=%h w=%h", pb, wv, lv, iv, sb, w);
    a = 8'h9a; wa = 100'h3;
    #1 $display("driver changed pb=%h wv=%h lv=%h iv=%h sb=%h w=%h", pb, wv, lv, iv, sb, w);
    release pb; release wv; release lv; release iv; release sb[3:0]; release w;
    #1 $display("released pb=%h wv=%h lv=%h iv=%h sb=%h w=%h", pb, wv, lv, iv, sb, w);
    force sb = 8'hc3;
    #1 release sb;
    #1 $display("sb=%h changes: pb=%0d wv=%0d sb=%0d w=%0d", sb, npb, nwv, nsb, nw);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_release_of_a_variable_with_a_continuous_driver_restores_it(engine):
    # (ivtest sbyte_test and its seven siblings: a released `byte` with
    # `assign b = a;` kept the forced value until `a` changed, and compiled
    # showed `a` between writes while forced. Each force also briefly showed
    # the old holder value -- one extra change on every forced net. A port
    # connection, a 100-bit `bit`, `longint`, `int` forced to x (2-state: 0)
    # and a select of a `byte`.)
    assert _run(_FORCE_DRIVEN, engine) == [
        "forced pb=77 wv=fffffffffffffffffffffffff lv=8000000000000001 iv=00000000 sb=15 w=66",
        "driver changed pb=77 wv=fffffffffffffffffffffffff lv=8000000000000001 iv=00000000 sb=95 w=66",
        "released pb=9b wv=0000000000000000000000003 lv=fedcba9876543210 iv=0000009a sb=9a w=9a",
        "sb=9a changes: pb=3 wv=3 sb=6 w=3",
    ]


_ASSIGN_LOGIC_PORT = """\
module top(clk, q, d, clr, set);
  input clk, d, clr, set;
  output q;
  logic q;
  always @(clr or set)
    if (clr) assign q = 0;
    else if (set) assign q = 1;
    else deassign q;
  always @(posedge clk) q <= d;
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assign_of_a_logic_output_port_holds_through_clock_edges(engine):
    # (sv-tests 10.6.1 under the corpus harness: `logic q;` is a net in the
    # model, so the lowering fell back to a one-time `q = 0`, and a clock
    # edge with `clr` high overwrote it.)
    from veriforge.sim.value import Value

    design = parse_text(_ASSIGN_LOGIC_PORT)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    for name in ("clk", "d", "clr", "set"):
        sim.drive(name, Value(0, width=1))
    sim.run(max_time=0)
    seen = []
    for clr, set_, d in ((0, 1, 0), (1, 0, 1), (1, 1, 1), (0, 0, 1), (0, 0, 0)):
        sim.drive("clr", Value(clr, width=1))
        sim.drive("set", Value(set_, width=1))
        sim.drive("d", Value(d, width=1))
        sim.settle()
        sim.drive("clk", Value(1, width=1))
        sim.settle()
        sim.drive("clk", Value(0, width=1))
        sim.settle()
        seen.append(int(sim.read("q")))
    # set -> 1; clr -> 0 through both edges; clr wins over set; deassign keeps 0
    # until the edge clocks d in; then d.
    assert seen == [1, 0, 0, 1, 0]


_FINISH_AT_ZERO = """\
module top;
  reg clk;
  integer n = 0;
  always @(posedge clk) begin n = n + 1; $display("PASSED %0t", $time); $finish(0); end
  initial begin clk = 1'b1; #3 forever #10 clk = ~clk; end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_time_stays_after_finish(engine):
    # (ivtest pr841: `$finish` at t=0 from `run()`; the next `run_step()`
    # moved vm/vm-fast/compiled's time to the next event, t=3, without
    # running it. The always block goes first: after the initial block it
    # misses its t=0 edge, as in Icarus -- pr841 itself passes at t=23.)
    design = parse_text(_FINISH_AT_ZERO)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=0)
    assert sim.run_step(max_time=100) is False
    assert (sim.time, sim.display_output, int(sim.read("n"))) == (0, ["PASSED 0"], 1)


# `$finish` stops only the process calling it: the rest of its time step
# still runs -- the other processes due then, the delta cycles, NBAs, the
# `$monitor` -- and the simulation then ends (Icarus; reference did this
# already). vm, vm-fast and compiled dropped the step's other events, so a
# process waking at that time never ran (ivtest pr243). Each case runs
# through `run()` and through `run_step()`.
_FINISH_STEP_CASES = {
    "t0_other_initial": (
        """\
module top;
  reg [69:0] a = 0; wire [69:0] b = a + 70'h1;
  initial begin a = 70'h3f_ffff_ffff_ffff_fffe; $finish(0); end
  initial begin $display("second %h", a); #1 $display("never"); end
  always #1 $display("never either");
  initial $monitor("b=%h", b);
endmodule
""",
        ["second 3ffffffffffffffffe", "b=3fffffffffffffffff"],
    ),
    "same_time_initial": (
        """\
module top;
  initial #5 $finish(0);
  initial #5 $display("same %0t", $time);
  initial #6 $display("later");
endmodule
""",
        ["same 5"],
    ),
    "same_time_always": (
        """\
module top;
  reg [69:0] s;
  initial begin
    $monitor("t=%0d s=%h", $time, s);
    s = 70'h3f_ffff_ffff_ffff_fffe;
    #20 $finish(0);
  end
  always #10 s = s + 1;
  initial #30 $display("not reached");
endmodule
""",
        ["t=0 s=3ffffffffffffffffe", "t=10 s=3fffffffffffffffff", "t=20 s=000000000000000000"],
    ),
    "nba_and_fanout": (
        """\
module top;
  reg [69:0] q = 0; reg [69:0] r = 1;
  initial $monitor("t=%0t q=%h r=%h", $time, q, r);
  initial begin #5 q <= 70'h20_0000_0000_0000_0001; $finish(0); end
  always @(q) r = q + 1;
endmodule
""",
        ["t=0 q=000000000000000000 r=000000000000000001", "t=5 q=200000000000000001 r=200000000000000002"],
    ),
}


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stepped", [False, True])
@pytest.mark.parametrize("case", sorted(_FINISH_STEP_CASES))
def test_finish_completes_its_time_step(case, stepped, engine):
    src, expected = _FINISH_STEP_CASES[case]
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    if stepped:
        sim.run(max_time=0)
        while sim.run_step(max_time=1000):
            pass
    else:
        sim.run(max_time=1000)
    assert "\n".join(sim.display_output).splitlines() == expected
    sim.run(max_time=2000)  # (and a later run does nothing)
    assert "\n".join(sim.display_output).splitlines() == expected
