"""System tasks and functions found by the 2026-11-23 sv-tests corpus run, on
every engine (expected values: Icarus 14, except where a test says why).

- vm/vm-fast refused to build any process calling a system task or function
  they have no opcode for; such a process now runs on the reference executor
  (`vm.compiler.NeedsReference`), an always block waiting on its own
  sensitivity (`event_queue.reference_always_body`). Compiled likewise for an
  always block (it skipped the task silently).
- `$strobe` never printed and `$monitor` printed once, when called, on every
  engine; both now run in the postponed region (`StatementExecutor.postponed`),
  with `$monitoroff`/`$monitoron`.
- The real math functions (`$ln` ... `$hypot`, `$pow`) returned 0 on every
  engine; they are `$__vf_real` operations now (`sim/reals.py`,
  `templates/real_ops.pxi`), bit for bit with C's libm.
- `$sscanf`, `$dist_*`, `$test$plusargs`/`$value$plusargs` read x and wrote
  nothing; `$exit` was ignored.
"""

from __future__ import annotations

import pytest

from veriforge.model.behavioral import InitialBlock
from veriforge.model.design import Module
from veriforge.model.statements import SystemTaskCall
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator
from veriforge.sim.vm.compiler import Compiler

from .engines import ENGINES


def _run(src: str, engine: str, top: str = "tb", max_time: int = 10_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module(top), engine=engine, design=design)
    sim.run(max_time=max_time)
    return sim.display_output


_STROBE = """\
module tb;
  reg [69:0] a = 0;
  initial begin
    $strobe("strobe a=%h t=%0t", a, $time);
    a = 70'h1;
    $display("display a=%h", a);
    a = 70'h2a_0000_0000_0000_0002;
    #5 a = 3;
    $strobe("strobe2 a=%0d", a);
    a = 4;
    #1 $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_strobe_prints_at_the_end_of_the_step(engine):
    assert _run(_STROBE, engine) == [
        "display a=000000000000000001",
        "strobe a=2a0000000000000002 t=0",
        "strobe2 a=4",
    ]


_MONITOR = """\
module tb;
  reg [7:0] a = 0, b = 0;
  initial begin
    $monitor("mon t=%0t a=%0d b=%0d", $time, a, b);
    #1 a = 1;
    #1 b = 2;
    #1 $monitoroff;
    #1 a = 5;
    #1 $monitoron;
    #1 b = 7;
    #1 a = 7; a = 8;
    #1 $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_monitor_prints_each_changed_step_and_monitoroff(engine):
    # ($time changing alone doesn't print; $monitoron prints at once; t=7 prints
    # the step's last value.)
    assert _run(_MONITOR, engine) == [
        "mon t=0 a=0 b=0",
        "mon t=1 a=1 b=0",
        "mon t=2 a=1 b=2",
        "mon t=5 a=5 b=2",
        "mon t=6 a=5 b=7",
        "mon t=7 a=8 b=7",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_postponed_region_runs_at_finish(engine):
    src = """\
module tb; reg [3:0] a = 0;
  initial begin $monitor("m a=%0d", a); #1 a = 1; $strobe("s a=%0d", a); a = 2; $finish; end
endmodule
"""
    assert _run(src, engine) == ["m a=0", "m a=2", "s a=2"]


_ALWAYS_TASKS = """\
module tb;
  reg clk = 0;
  reg [69:0] q = 0, d = 70'h3f_0000_0000_0000_0005;
  reg [7:0] c = 0, e;
  always #5 clk = ~clk;
  always @(posedge clk) begin
    q <= d;
    $strobe("t=%0t q=%h", $time, q);
  end
  always @* begin
    e = c + 1;
    $strobe("comb c=%0d e=%0d", c, e);
  end
  initial begin
    #7 c = 3;
    #5 d = 70'h1;
    c = 4;
    #10 $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_untimed_always_blocks_with_strobe(engine):
    # (vm/vm-fast refused to build these; compiled skipped the $strobe. An
    # `always @*` doesn't run at time 0.)
    assert _run(_ALWAYS_TASKS, engine) == [
        "t=5 q=3f0000000000000005",
        "comb c=3 e=4",
        "comb c=4 e=5",
        "t=15 q=000000000000000001",
    ]


def test_vm_marks_a_monitor_process_reference_only():
    m = Module("mon_test", variables=[])
    m.initial_blocks.append(InitialBlock(SystemTaskCall("$monitor", [])))
    c = Compiler()
    c.compile_module(m)
    assert c.processes[0].reference_only


_MATH = """\
module tb;
  real x, r;
  initial begin
    x = 2.0;
    $display("%h %h %h %h", $realtobits($ln(x)), $realtobits($log10(x)), $realtobits($exp(x)), $realtobits($sqrt(x)));
    $display("%h %h %h %h", $realtobits($sin(x)), $realtobits($cos(x)), $realtobits($tan(x)), $realtobits($atan(x)));
    $display("%h %h %h %h", $realtobits($sinh(x)), $realtobits($cosh(x)), $realtobits($tanh(x)), $realtobits($asinh(x)));
    $display("%h %h %h %h", $realtobits($acosh(x)), $realtobits($atan2(x, 3.0)), $realtobits($hypot(x, 3.0)),
             $realtobits($pow(x, 0.5)));
    x = 0.5;
    $display("%h %h %h", $realtobits($asin(x)), $realtobits($acos(x)), $realtobits($atanh(x)));
    $display("%h %h %h %h", $realtobits($floor(-2.5)), $realtobits($ceil(-2.5)), $realtobits($floor(2.5)),
             $realtobits($ceil(2.5)));
    x = 0.0;
    $display("ln0 %h log0 %h", $realtobits($ln(x)), $realtobits($log10(x)));
    x = -1.0;
    $display("lnneg %h sqrtneg %h asin2 %h", $realtobits($ln(x)), $realtobits($sqrt(x)), $realtobits($asin(2.0)));
    $display("exp big %h sinh -big %h", $realtobits($exp(1000.0)), $realtobits($sinh(-1000.0)));
    $display("atanh1 %h", $realtobits($atanh(1.0)));
    r = $sqrt(16) + $ln(1);
    $display("int arg %f", r);
  end
  always @* r = $sqrt(x * x);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_real_math_functions(engine):
    # Icarus's bits, except `$sqrt(-1.0)`: every NaN is reals.CANONICAL_NAN
    # here (Icarus keeps x86's negative NaN, fff8...).
    assert _run(_MATH, engine) == [
        "3fe62e42fefa39ef 3fd34413509f79ff 401d8e64b8d4ddae 3ff6a09e667f3bcd",
        "3fed18f6ead1b446 bfdaa22657537205 c0017af62e0950f8 3ff1b6e192ebbe44",
        "400d03cf63b6e1a0 400e18fa0df2d9bc 3feed9505e1bc3d4 3ff719218313d087",
        "3ff5124271980435 3fe2d0ead6066395 400cd82b446159f3 3ff6a09e667f3bcd",
        "3fe0c152382d7366 3ff0c152382d7366 3fe193ea7aad030b",
        "c008000000000000 c000000000000000 4000000000000000 4008000000000000",
        "ln0 fff0000000000000 log0 fff0000000000000",
        "lnneg 7ff8000000000000 sqrtneg 7ff8000000000000 asin2 7ff8000000000000",
        "exp big 7ff0000000000000 sinh -big fff0000000000000",
        "atanh1 7ff0000000000000",
        "int arg 4.000000",
    ]


_SCAN = """\
module tb;
  integer n, v, w;
  reg [69:0] wide;
  reg [8*6-1:0] s;
  real r;
  initial begin
    n = $sscanf("12 ab", "%d %h", v, w);
    $display("n=%0d v=%0d w=%0d", n, v, w);
    n = $sscanf("-7,3fx_0123456789abcdef0 word 2.5e1", "%d,%h %s %f", v, wide, s, r);
    $display("n=%0d v=%0d wide=%h s=%s r=%f", n, v, wide, s, r);
    n = $sscanf("", "%d", v);
    $display("empty n=%0d", n);
    n = $sscanf("abc", "%d", v);
    $display("nomatch n=%0d v=%0d", n, v);
    if ($test$plusargs("NOPE")) $display("plus yes"); else $display("plus no");
    if ($value$plusargs("N=%d", v)) $display("val yes"); else $display("val no %0d", v);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_sscanf_and_plusargs(engine):
    assert _run(_SCAN, engine) == [
        "n=2 v=12 w=171",
        "n=4 v=-7 wide=x0123456789abcdef0 s=  word r=25.000000",
        "empty n=-1",
        "nomatch n=0 v=-7",
        "plus no",
        "val no -7",
    ]


_DIST = """\
module tb;
  integer seed, r, i;
  initial begin
    seed = 5;
    for (i = 0; i < 3; i = i + 1) begin
      r = $dist_uniform(seed, 0, 100);
      $display("u=%0d seed=%0d", r, seed);
    end
    r = $dist_normal(seed, 50, 10); $display("n=%0d", r);
    r = $dist_exponential(seed, 20); $display("e=%0d", r);
    r = $dist_poisson(seed, 20); $display("p=%0d", r);
    r = $dist_chi_square(seed, 4); $display("c=%0d", r);
    r = $dist_t(seed, 4); $display("t=%0d", r);
    r = $dist_erlang(seed, 3, 20); $display("er=%0d", r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_dist_functions(engine):
    assert _run(_DIST, engine) == [
        "u=0 seed=345346",
        "u=55 seed=-1917100901",
        "u=37 seed=1599604512",
        "n=55",
        "e=4",
        "p=22",
        "c=2",
        "t=-2",
        "er=14",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_exit_ends_the_simulation(engine):
    # ($exit with no program blocks is $finish; Icarus has no $exit.)
    src = 'module tb; initial begin $display("a"); #1 $exit; $display("b"); end initial #5 $display("c"); endmodule\n'
    assert _run(src, engine) == ["a"]
