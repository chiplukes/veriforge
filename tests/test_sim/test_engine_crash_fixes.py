"""Four ivtest files where an engine crashed, and the bug families found
with them.

br_gh531: a constant range or part select written past either end of its
vector (``w[3:0] = a`` of ``reg [2:1] w``) crashed every engine (vm: a
negative-width resize; vm-fast: an overflow at setup; compiled: a negative
shift count, or a mask literal thousands of digits long). Range rebasing
(`lower_ascending_ranges`) gives such a select a bound below 0, a signed
32-bit literal whose raw value is 4294967295; now `clip_out_of_range_writes`
writes only the bits inside, the RHS evaluated at the whole select's width,
and a select entirely outside evaluates its RHS into a hidden variable. A
function's return variable kept its declared range, so ``f[1]`` of
``function [2:1] f`` wrote bit 1 of ``[1:0]``; the constant evaluator read
the rebased ``-1`` unsigned too, and ignored a function's ranges.

br_gh418: two void functions calling each other as statements: vm and
compiled inline such calls and never finished compiling (RecursionError).
A process calling a recursion through a call statement now runs on the
reference executor (`reference_subprograms`). Found with it: compiled lost a
module variable a reference-run block wrote only inside a called function.

sv_port_default12: a function or task argument default (``integer j =
a + b``) was dropped by the parser: a call leaving it out read x on every
engine, and compiled generated a call with too few arguments.

br_gh330 (compiled-only, a build limit; see `test_light_optimization`):
two functions of 256-way ``?:`` chains ran gcc -O3 out of memory.

The expected output is Icarus 12's, except where noted.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.compiled.compiler import _LIGHT_OPTIMIZATION_CONDITIONALS, _needs_light_optimization
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 10_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return "\n".join(sim.display_output).splitlines()


_SELECT_WRITES = """\
module main;
  reg [3:0] a;
  reg [2:1] w;
  reg [70:68] wide;
  reg [70:0] big;
  reg [2:1] ws, wn;
  // (An always @*: runs natively on compiled.)
  always @* begin
    w = 2'b11; wide = 3'b111; big = 0; ws = 2'b11;
    w[3:0] = a;                  // below and above: bits 2:1 <- a[2:1]
    wide[71:67] = {a, a[0]};     // both ends, 70-bit offset
    big[72:68] = {a, 1'b1};      // past the top of a 71-bit vector
    big[1 -: 3] = 3'b101;        // part select below 0
    ws[5:4] = a[1:0];            // entirely outside: nothing written,
    ws[0:-1] = a[3:2];           // but @* still reads a
  end
  always @(a) begin
    wn = 2'b00;
    wn[3:0] <= a + 4'd9;         // nonblocking, RHS at the select's width
  end
  initial begin
    a = 4'b0101;
    #1 $display("%b %b %h %b %b", w, wide, big, ws, wn);
    a = 4'b1010;
    #1 $display("%b %b %h %b %b", w, wide, big, ws, wn);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_select_writes_past_either_end_write_the_bits_inside(engine):
    assert _run(_SELECT_WRITES, engine) == [
        "10 101 300000000000000002 11 11",
        "01 010 500000000000000002 11 01",
    ]


_FUNCTION_RANGES = """\
module main;
  function automatic [2:1] f1(input [3:0] i);
    begin
      f1[0] = i[0]; f1[1] = i[1]; f1[2] = i[2]; f1[3] = i[3];
    end
  endfunction
  function automatic [3:0] f2(input [2:1] i);
    begin
      f2[0] = i[0]; f2[1] = i[1]; f2[2] = i[2]; f2[3] = i[3];
    end
  endfunction
  function automatic [2:1] f3(input [3:0] i);
    begin
      f3[1:0] = i[1:0]; f3[3:2] = i[3:2];
    end
  endfunction
  function automatic [2:1] f5(input [3:0] i);
    reg [2:1] tmp;
    begin
      tmp[3:0] = 4'b0000;
      tmp[3:0] |= i[3:0];
      f5 = tmp;
    end
  endfunction
  function automatic [71:70] fw(input [71:0] i);
    begin
      fw[72:69] = i[71:68];
    end
  endfunction
  localparam C1 = f1(4'b0011);
  localparam C3 = f3(4'b0011);
  reg [3:0] a = 4'b0011;
  reg [2:1] b = 2'b01;
  reg [71:0] v = {4'b1001, 68'h0};
  initial begin
    #1;
    $display("%b %b %b %b %b", f1(a), f2(b), f3(a), f5(a), fw(v));
    $display("%b %b", C1, C3);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_function_ranges_not_ending_at_zero(engine):
    # (f5: Icarus prints 00 at run time but 01 for the same call folded as
    # a constant, its gold for br_gh531; 01 is IEEE's: `tmp[3:0]` reads
    # x00x, `| 0011` keeps bits 2:1 = 01.)
    assert _run(_FUNCTION_RANGES, engine) == ["01 x01x 01 01 00", "01 01"]


_RECURSION = """\
module main;
  reg [69:0] acc = 0;
  integer n = 0;
  integer m;
  task automatic walk(input integer k, inout [69:0] a);
    begin
      a = a + (70'd1 << (60 + k));
      if (k > 0) walk(k - 1, a);
    end
  endtask
  function void bump(input integer k);
    n = n + k;
    if (k > 0) bump(k - 1);
  endfunction
  function void func1();
    n++;
    if (n < 310) func2();
  endfunction
  function void func2();
    n++;
    if (n < 310) func1();
  endfunction
  task automatic ping(input integer k);
    if (k > 0) pong(k - 1);
  endtask
  task automatic pong(input integer k);
    begin n = n + 100; if (k > 0) ping(k - 1); end
  endtask
  function void add(input integer k);
    n = n + k;
  endfunction
  reg clk = 0;
  always @(posedge clk) bump(3);
  // (Runs on the reference executor for $sscanf; `add` writes n.)
  always @(negedge clk) begin $sscanf("7", "%d", m); add(m); end
  initial begin
    walk(5, acc);
    $display("acc %h", acc);
    ping(4);
    $display("n %0d", n);
    #1 clk = 1; #1;
    $display("n %0d", n);
    #1 clk = 0; #1;
    $display("n %0d", n);
    func1();
    $display("n %0d", n);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_recursion_through_call_statements(engine):
    assert _run(_RECURSION, engine) == ["acc 03f000000000000000", "n 200", "n 206", "n 213", "n 310"]


_DEFAULTS = """\
module main;
  localparam W = 4;
  reg [69:0] base = 70'h3F_0000_0000_0000_0001;
  integer a, b;
  function automatic [69:0] f(input [69:0] x, input [69:0] y = base << 1, input integer s = 2);
    f = (x + y) >> s;
  endfunction
  task automatic t(input [69:0] p, output [69:0] o, input [69:0] q = base + 70'd5);
    o = p ^ q;
  endtask
  function integer g(input integer i, input integer j = W * 2);
    g = i + j;
  endfunction
  function integer k(integer i, integer j = a + b);
    k = i + j;
  endfunction
  wire [31:0] x = k(1);
  reg [g(2)-1:0] v;
  reg [69:0] r, q;
  initial begin
    a = 1; b = 2;
    #0;
    $display("%h %h %h", f(70'h10), f(70'h10, 70'h20), f(.x(70'h30), .s(1)));
    t(70'h7, q);
    $display("%h", q);
    base = 1;
    t(70'h7, q);
    $display("%h %h", q, f(70'h1));
    $display("%0d %0d %0d %0d", $bits(v), x, k(3), k(3, 4));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_argument_defaults(engine):
    assert _run(_DEFAULTS, engine) == [
        "0f8000000000000004 00000000000000000c 1f0000000000000019",
        "3f0000000000000001",
        "000000000000000001 000000000000000000",
        "10 4 6 7",
    ]


def test_light_optimization(tmp_path):
    # (br_gh330's functions: 1024 `a if c else b` lines each. Building the
    # whole design takes too long for a unit test.)
    def pyx(conditionals: int) -> str:
        body = "\n".join(f"    _et{i}_v = (0 if (_et{i}_m) else 1)" for i in range(conditionals))
        return f"cdef inline long long f(SimCtx *c) noexcept nogil:\n{body}\n    return 0\n"

    small, big, split = tmp_path / "small.pyx", tmp_path / "big.pyx", tmp_path / "split.pyx"
    small.write_text(pyx(_LIGHT_OPTIMIZATION_CONDITIONALS))
    big.write_text(pyx(_LIGHT_OPTIMIZATION_CONDITIONALS + 1))
    split.write_text(pyx(_LIGHT_OPTIMIZATION_CONDITIONALS) + pyx(_LIGHT_OPTIMIZATION_CONDITIONALS))
    assert not _needs_light_optimization([str(small), str(split)])
    assert _needs_light_optimization([str(small), str(big)])
