"""ivtest files where every engine gave a silent wrong value, and the bug
families found with them.

Each case's expected output is Icarus 12's, except where noted. Sources:
unnamed_generate_block (genblk naming); pr2132552 and the scoped-parameter
family (a task/function/block `parameter` read x); br_gh277b, always_comb
and always_latch (the reads of a called function); br_gh289b/c and
sv_package5 (package parameters an imported function or `p::name` uses);
sv_default_port_value1/2 (input port defaults, and a parser bug that kept
only the last operand of a constant `a ^ b` expression); nested_impl_event1/2
and pr2470181a (a nested `@*`, `always @*` with a delay inside); br_gh337 (a
function result starts at x); lh_memcat3 (NBA to `{b, mem[1], a}`);
pr1988310 (`gen.foo_task.x`); localparam_query; array_packed; string12;
writememb1/2 and writememh1/2 (`$writemem` was not implemented).

Found with them: reference never woke an `@(mem)` wait on a word write, and
compiled woke a `mem[i]` reader after every reference-run process (it
rewrote every memory word back).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from veriforge.project import parse_file
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 1_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return "\n".join(sim.display_output).splitlines()


# unnamed generate blocks: genblk<n> per construct, a clash adds a leading zero, an else-if chain is one construct.
_UNNAMED_GEN = """\
module main;
  wire genblk1 = 1'b1;            // takes genblk1: the first construct becomes genblk01
  if (1) begin
    reg [71:0] r = 72'hab_0000_0000_0000_0001;
  end
  if (0) begin end
  else if (1) begin
    reg [7:0] q = 8'h5a;          // `else if`: directly nested, so one construct, so this is genblk2
  end
  case (2)
    1: begin reg z; end
    default: begin reg [3:0] d = 4'h9; end
  endcase
  for (genvar i = 0; i < 2; i = i + 1) begin
    if (1) begin
      reg [7:0] k = 8'h10 + i;
    end
  end
  initial #1 $display("%h %h %h %h %h", genblk01.r, genblk2.q, genblk3.d, genblk4[1].genblk1.k, genblk1);
endmodule
"""


# parameters in a task, a function and named/unnamed blocks; a block variable shadowing one.
_SCOPED_PARAMS = """\
module sub #(parameter W = 4);
  function [W-1:0] g(input [W-1:0] a);
    localparam [W-1:0] M = {W{1'b1}};
    g = a ^ M;
  endfunction
  task show;
    parameter [99:0] BIG = 100'h8_0000_0000_0000_0000_0000_0001;
    begin
      $display("%m W=%0d g=%h BIG=%h", W, g(5), BIG);
    end
  endtask
  initial #1 show;
endmodule
module main;
  localparam N = cf(3);
  function integer cf(input integer x);
    localparam integer K = 10;
    cf = x * K;
  endfunction
  sub #(8) u8();
  sub #(72) u72();
  integer K = 77;
  initial begin
    begin
      localparam integer U = 5;
      reg [U:0] r;
      r = 0; r = ~r;
      $display("U=%0d r=%b K=%0d", U, r, K);
    end
    begin : outer
      localparam A = 3;
      begin : inner
        localparam B = A + 1;
        integer A;
        A = 100;
        $display("A=%0d B=%0d", A, B);
      end
    end
    $display("N=%0d outer.A=%0d outer.inner.B=%0d cf.K=%0d", N, outer.A, outer.inner.B, cf.K);
  end
endmodule
"""


# block, function and task parameters inside generate blocks.
_GEN_SCOPED_PARAMS = """\
module main;
  for (genvar i = 0; i < 2; i++) begin : g
    initial begin : blk
      localparam [7:0] Q = 8'h10 + i;
      #1 $display("%m Q=%h", Q);
    end
    function [7:0] f; input x; localparam [7:0] R = 8'h20 + i; f = R; endfunction
    initial #2 $display("%m f=%h", f(0));
  end
  if (1) begin
    task tk; localparam S = 9; $display("S=%0d", S); endtask
    initial #3 tk;
  end
  initial #4 $display("%0d %0d", g[1].blk.Q, genblk2.tk.S);
endmodule
"""


# a sized localparam in a generate loop keeps its width.
_GEN_PARAM_WIDTH = """\
module main;
  for (genvar i = 0; i < 2; i++) begin : g
    localparam [7:0] Q = 8'h10 + i;
    localparam [7:0] P = 8'h10;
    initial #1 $display("%m Q=%h P=%h %0d", Q, P, $bits(Q));
  end
endmodule
"""


# %m in blocks, tasks and functions inside generate blocks.
_GEN_PERCENT_M = """\
module leaf; initial #5 $display("leaf %m"); endmodule
module main;
  for (genvar i = 0; i < 2; i++) begin : g
    initial begin : blk
      #1 $display("%m");
    end
    task tk; $display("tk %m"); endtask
    function integer f(input x); begin $display("f %m"); f = 1; end endfunction
    initial #2 begin tk; if (f(0)) ; end
    for (genvar j = 0; j < 1; j++) begin : h
      initial #3 $display("%m");
      leaf u();
    end
  end
endmodule
"""


# package parameters an imported function uses; p::a beside the module's own a.
_PACKAGE_BIND = """\
package p;
  localparam a = 1;
  localparam b = a + 10;
  localparam [71:0] w = {a[0], 71'h5};
  function integer f(input integer x); f = x + b; endfunction
endpackage
module main;
  localparam a = 3;
  import p::f;
  initial $display("%0d %0d %0d %0d %h", a, p::a, p::b, f(100), p::w);
endmodule
"""


# input port defaults, where an instance leaves the port unconnected.
_PORT_DEFAULT = """\
module dut #(parameter W = 72) (input wire [W-1:0] i = {W{1'b1}} ^ W, input [3:0] j = 4'd3, output wire [W-1:0] o, output [3:0] q);
  assign o = i;
  assign q = j;
endmodule
module main;
  wire [71:0] r1, r2, r3; wire [3:0] q1, q2, q3;
  reg [3:0] jj = 9;
  dut a(, , r1, q1);
  dut b(.o(r2), .q(q2), .j(jj));
  dut #(.W(72)) c(.i(72'h5), .j(), .o(r3), .q(q3));
  initial #1 $display("%h %0d | %h %0d | %h %0d", r1, q1, r2, q2, r3, q3);
endmodule
"""


# always_comb/always_latch wake on the module variables a called function reads.
_COMB_FUNC = """\
module main;
  reg [71:0] g;
  reg [3:0] s;
  reg [71:0] y;
  reg [71:0] l;
  function [71:0] f(input [3:0] x);
    f = g + x;                    // reads g: always_comb is sensitive to it
  endfunction
  always_comb y = f(s);
  always_latch if (s[0]) l = f(4'd1);
  initial begin
    g = 72'hff_0000_0000_0000_0000; s = 1;
    #1 $display("%h %h", y, l);
    g = 72'h01_0000_0000_0000_0000;
    #1 $display("%h %h", y, l);
  end
endmodule
"""


# a nested @* and a timed always @* wait on what they read; mem[i] wakes on any word.
_NESTED_IMPL = """\
module main;
  reg [71:0] a;
  reg [7:0] mem [0:3];
  reg [1:0] i;
  initial forever @* $display("woke %0t %h", $time, a);
  initial forever @(*) $display("mem %0t %h", $time, mem[i]);
  always @* begin #1 $display("timed %0t %h", $time, a); end
  initial begin
    #2 a = 72'h1_0000_0000_0000_0000;
    #3 i = 1;
    #1 mem[1] = 5;
    #1 mem[2] = 6;
    #5 $finish(0);
  end
endmodule
"""


# a function that never assigns its 4-state result returns x.
_UNKNOWN_RESULT = """\
module main;
  integer x4;
  function integer y4(integer x);
  endfunction
  function [7:0] f8(input a);
    if (a) f8 = 1;
  endfunction
  function [71:0] f72(input a);
    if (a) f72 = 1;
  endfunction
  function int i2(input a);
    if (a) i2 = 1;
  endfunction
  wire integer w4 = y4(x4);
  wire [7:0] w8 = f8(1'b0);
  initial begin
    #1;
    $display("%0d %0d %h %h %h %0d", w4, y4(x4), w8, f8(0), f72(0), i2(0));
  end
endmodule
"""


# NBA and blocking writes to a concatenation with a memory word.
_MEMCAT = """\
module main;
   reg [3:0] mem [2:0];
   reg [71:0] wm [1:0];
   reg a, b;
   initial begin
      mem[0] = 0; mem[1] = 0; mem[2] = 0;
      {b, mem[1], a} <= 6'b0_0000_1;
      #1 $display("%b %b %b", b, mem[1], a);
      {b, mem[1], a} <= 6'b0_1111_0;
      #1 $display("%b %b %b", b, mem[1], a);
      {b, mem[1], a} = 6'b1_1010_1;
      $display("%b %b %b", b, mem[1], a);
      {a, wm[1]} <= {1'b0, 72'hab_0000_0000_0000_0001};
      #1 $display("%b %h", a, wm[1]);
   end
endmodule
"""


# the same NBA from a clocked block.
_MEMCAT_CLOCKED = """\
module main;
   reg [3:0] mem [2:0];
   reg [71:0] wm [1:0];
   reg a, b, clk = 0;
   reg [5:0] v = 6'b0_1111_0;
   always @(posedge clk) begin
      {b, mem[1], a} <= v;
      {a, wm[1]} <= {1'b0, 72'hab_0000_0000_0000_0001};
   end
   initial begin
      mem[1] = 0;
      #1 clk = 1;
      #1 $display("%b %b %b %h", b, mem[1], a, wm[1]);
   end
endmodule
"""


# a task's variables read hierarchically (tk.x) from another process.
_TASK_STORAGE = """\
module main;
  task tk; reg x; begin x = 0; #10; x = 1; end endtask
  task tz; reg [71:0] y; begin y = 72'hff_0000_0000_0000_0001; end endtask
  initial begin tk; end
  initial begin tz; #9 $display("%b %h", tk.x, tz.y); #2 $display("%b", tk.x); end
endmodule
"""


# $left/$right/$size/... of an unranged parameter.
_RANGE_QUERY = """\
module main;
  localparam cp = 16'b0001110111001111;
  localparam big = 72'h1;
  localparam integer ip = 5;
  initial $display("%0d %0d %0d %0d %0d %0d | %0d %0d | %0d %0d", $left(cp), $right(cp), $high(cp), $low(cp),
                   $increment(cp), $size(cp), $left(big), $size(big), $left(ip), $size(ip));
endmodule
"""


# a time member of a packed struct is 64 bits.
_STRUCT_TIME = """\
module main;
typedef struct packed { longint x; } S1;
typedef struct packed { time t; logic [3:0] y; } ST;
typedef struct packed { S1 s; } SS;
ST b; SS c;
initial begin
  b.t = 64'hffff_0000_0000_0001; b.y = 4'h5;
  $display("%0d %0d %h %h %h", $bits(b), $bits(c), b, b.t, b.y);
end
endmodule
"""


CASES = [
    pytest.param(_UNNAMED_GEN, ["ab0000000000000001 5a 9 11 1"], id="unnamed_gen"),
    pytest.param(
        _SCOPED_PARAMS,
        [
            "U=5 r=111111 K=77",
            "A=100 B=4",
            "N=30 outer.A=3 outer.inner.B=4 cf.K=10",
            "main.u8.show W=8 g=fa BIG=8000000000000000000000001",
            "main.u72.show W=72 g=fffffffffffffffffa BIG=8000000000000000000000001",
        ],
        id="scoped_params",
    ),
    pytest.param(
        _GEN_SCOPED_PARAMS,
        ["main.g[0].blk Q=10", "main.g[1].blk Q=11", "main.g[0] f=20", "main.g[1] f=21", "S=9", "17 9"],
        id="gen_scoped_params",
    ),
    pytest.param(_GEN_PARAM_WIDTH, ["main.g[0] Q=10 P=10 8", "main.g[1] Q=11 P=10 8"], id="gen_param_width"),
    pytest.param(
        _GEN_PERCENT_M,
        [
            "main.g[0].blk",
            "main.g[1].blk",
            "tk main.g[0].tk",
            "f main.g[0].f",
            "tk main.g[1].tk",
            "f main.g[1].f",
            "main.g[0].h[0]",
            "main.g[1].h[0]",
            "leaf main.g[0].h[0].u",
            "leaf main.g[1].h[0].u",
        ],
        id="gen_percent_m",
    ),
    pytest.param(_PACKAGE_BIND, ["3 1 11 111 800000000000000005"], id="package_bind"),
    pytest.param(
        _PORT_DEFAULT, ["ffffffffffffffffb7 3 | ffffffffffffffffb7 9 | 000000000000000005 3"], id="port_default"
    ),
    pytest.param(
        _COMB_FUNC, ["ff0000000000000001 ff0000000000000001", "010000000000000001 010000000000000001"], id="comb_func"
    ),
    pytest.param(
        _NESTED_IMPL,
        ["woke 2 010000000000000000", "timed 3 010000000000000000", "mem 5 xx", "mem 6 05", "mem 7 05"],
        id="nested_impl",
    ),
    pytest.param(_UNKNOWN_RESULT, ["x x xx xx xxxxxxxxxxxxxxxxxx 0"], id="unknown_result"),
    pytest.param(_MEMCAT, ["0 0000 1", "0 1111 0", "1 1010 1", "0 ab0000000000000001"], id="memcat"),
    pytest.param(_MEMCAT_CLOCKED, ["0 1111 0 ab0000000000000001"], id="memcat_clocked"),
    pytest.param(_TASK_STORAGE, ["0 ff0000000000000001", "1"], id="task_storage"),
    pytest.param(_RANGE_QUERY, ["15 0 15 0 1 16 | 71 72 | 31 32"], id="range_query"),
    pytest.param(_STRUCT_TIME, ["68 64 ffff0000000000015 ffff000000000001 5"], id="struct_time"),
]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("src", "expected"), CASES)
def test_matches_icarus(src: str, expected: list[str], engine: str) -> None:
    assert _run(src, engine) == expected


# Both always blocks start waiting at time 0 and wake there. Icarus prints
# woke1 first (source order); the time-0 start order isn't modeled (br991a).
_START_ORDER = """\
module main;
  reg a, c;
  always begin @(a) $display("woke1 %0t", $time); end
  always @(c) $display("woke2 %0t", $time);
  initial begin a = 1; c = 1; end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_always_starting_with_event_control_waits_before_initial_blocks(engine: str) -> None:
    assert sorted(_run(_START_ORDER, engine)) == ["woke1 0", "woke2 0"]


# Nothing writes mem: its reader never runs. (Compiled ran it after the
# reference-run initial block, at t=0 and t=5. Icarus also prints `M 5 xx`,
# with no write -- not replicated.)
_UNWRITTEN_MEMORY_READER = """\
module main;
  reg [7:0] mem [0:3];
  reg [71:0] wide [0:1];
  reg [1:0] i;
  always @* $display("M %0t %h", $time, mem[i]);
  always @* $display("W %0t %h", $time, wide[i]);
  initial #5 $display("end");
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unwritten_memory_reader_never_wakes(engine: str) -> None:
    assert _run(_UNWRITTEN_MEMORY_READER, engine) == ["end"]


def test_string_backslash_newline(tmp_path: Path) -> None:
    """A backslash before a newline in a string continues it (IEEE 1800-2017
    5.9); the preprocessor joined the lines as for a `define, so the string
    kept the newline."""
    src = tmp_path / "s.v"
    src.write_text(
        "module main;\n"
        "  initial begin\n"
        '    if ("this matches" == "this\\\n matches") $display("PASSED");\n'
        '    else $display("FAILED");\n'
        '    $display("%h", "ab\\\ncd");\n'
        "  end\n"
        "endmodule\n"
        "`define TWO_LINES 1 + \\\n  2\n"
    )
    design = parse_file(src, preprocess=True)
    for engine in ENGINES:
        sim = Simulator(design.get_module("main"), engine=engine, design=design)
        sim.run(max_time=10)
        assert sim.display_output == ["PASSED", "61626364"], engine


_WRITEMEM = """\
module main;
  reg [7:0] a [0:7];
  reg [71:0] w [3:0];
  integer i;
  initial begin
    for (i = 0; i < 8; i = i + 1) a[i] = 1 << i;
    a[1] = 8'bx0x0x0x0; a[6] = 8'hxx; a[7] = 8'h1x;
    for (i = 0; i < 4; i = i + 1) w[i] = {i[7:0], 64'h0123456789abcdef};
    $writememh("OUT/h.dat", a);
    $writememb("OUT/rev.dat", a, 6, 1);
    $writememh("OUT/w.dat", w, 3, 0);
    $writememh("OUT/w2.dat", w);
  end
endmodule
"""

# (Icarus 12's files.)
_WRITEMEM_EXPECTED = {
    "h.dat": ["01", "XX", "04", "08", "10", "20", "xx", "1x"],
    "rev.dat": ["xxxxxxxx", "00100000", "00010000", "00001000", "00000100", "x0x0x0x0"],
    "w.dat": [f"0{n}0123456789abcdef" for n in (3, 2, 1, 0)],
    "w2.dat": [f"0{n}0123456789abcdef" for n in (0, 1, 2, 3)],
}


@pytest.mark.parametrize("engine", ENGINES)
def test_writemem(engine: str, tmp_path: Path) -> None:
    _run(_WRITEMEM.replace("OUT", tmp_path.as_posix()), engine)
    for name, words in _WRITEMEM_EXPECTED.items():
        assert (tmp_path / name).read_text().splitlines() == ["// 0x00000000", *words], name
