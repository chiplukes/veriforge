"""Engines that disagreed on ivtest files (2026-12-12; the corpus's
"mismatch" outcome, reference against the other engines).

- (const4) Compiled code emitted a signed sized literal narrower than its
  context without sign extension: `i = 4'shf;` gave 15 and `-4'sd15` gave
  -15 (both procedural and continuous; the wide paths were right).
- (pow-const) A parameter the integer folder has no value for and with no
  x literal (`parameter P = 0**-1;`) read as an undeclared name, a 1-bit x,
  on every engine; compiled only passed by also widening `'sbx` wrongly.
- (pr3054101c/f) A variable `+:`/`-:` base below the declared lsb of an
  offset vector (`a[u +: 2]` of `[4:1]`, u = 0) read all x and its write
  was dropped on every engine: rebased to `[3:0]` modulo 2**32, the base
  was a huge unsigned number (`lower_ascending_ranges`); compiled's
  continuous assigns alone were right.
- (time1, time3) Compiled: in a design with a clocked block, a timed
  `always @(c)` took the value `assign c = a;` got from the initial blocks
  as its starting value (the t=0 data-snapshot refresh settled it before
  the coroutine suspended), so it missed the t=0 change.
- (pr2202846a) Compiled: a narrow `casex`/`casez` item (or selector)
  built by concatenation had no don't-care bits from its run-time x/z:
  `{r[3:2], 2'b11}` with r x never matched.
- (recursive_func) Compiled: a recursive function called outside an
  initial block kept every activation's ports in the one module storage,
  so `f(n - 1) * n` read the inner call's `n` (factorial(6) was 1); and an
  x argument (`(n > 1) ? f(n - 1) * n : n` evaluates both branches)
  recursed until compiled crashed on the C stack and reference hit
  Python's limit. Past `MAX_CALL_DEPTH` (256) live activations a call now
  returns x on both (Icarus itself crashes). vm and vm-fast still reject
  recursion (known_issues.md).
- (tern3) Reference: `$bits` of a `?:` was its chosen branch's width
  (`$bits(c ? "Stop" : "Start")` gave 32, not 40).
- (task3.14D/E, task_omemw2) Reference (and compiled's reference
  fallback): a task's ports were bound one at a time, so a later argument
  read an earlier port that shadows a caller signal (`tk(~in1, ~in1, ...)`
  with a port `in1`); and a port named like a module memory wrote the
  memory (`write_signal` took the memory first).
- (br884, br_gh497a/c) A range of the outer dimension of a descending
  packed array (`logic [3:0][3:0] a; a[1:0] = 8'hff;`, `a[i +: 2]`) was
  taken for a range of bits on every engine, each wrong its own way (vm
  then read the whole array as 1 bit): `packed.lower_packed_dimensions`
  now splits it into elements, as it already did for ascending arrays.
- (pr2986528) A parameter over a signed sized literal with its sign bit
  set (`64'shF333333333333392 % 3'sd3`) folded it as unsigned on every
  engine (2, not -2): `elaborate._build_param_env` now takes such a
  parameter's value from the 4-state evaluator.
- (pr2986528, pr673) vm-fast handed a 64-bit signal with its top bit set
  (or all x) to Python as a negative number, and the reference-context sync
  took that for a change, waking an `always @(period)` or `always @*` at t=0
  on vm-fast only: `_interp_fast.pyx` now returns its 64-bit words unsigned.
- (pr2029336, pr243) On vm and compiled an `always @(...)` block that runs
  as a reference coroutine (for a `$fscanf`, a `$dumpvars`) started
  waiting after the initial blocks had run, missing `clk = 0`'s t=0
  negedge: it now starts first, as on reference; an `always` with no event
  control (`always #10 ...`) still starts after them. (Such a coroutine
  still reads its edge's NBA results, pr2994193: known_issues.md.)
- (array_lval_select4a) `force`/`release` of an element of a net array
  with its own driver (`assign a[1] = 0; force a[1] = 1;`) was a one-time
  write: kept after `release` on reference and vm, never seen on compiled.
  `lower_procedural_assign` now forces it through its driver, like a net.
- (br_gh224) A parameter named like a member of an imported enum
  (`localparam C = 4;`) read the member on reference.
- (br948) A function called from a continuous assign made vm and vm-fast
  run their settling loop to the delta limit (its return variable was dirty
  after every call), repeating its `$display` 10000 times; and the Python
  vm printed that output only at the end of `run()`.
- (concat3, concat4, br948) A user function's arguments were evaluated
  twice on reference (and compiled's reference-executed blocks); compiled
  ran a wide concatenation's calls LSB first; and a continuous assign
  calling a function ran in every settling pass (to the delta limit on
  reference and vm when the function counts its calls in a module
  variable). Such an assign now runs once per change of an operand.
- (sbyte_test and its seven siblings) A variable with a continuous driver
  was forced like a variable; see `test_process_control.py`.
- (br991a) On vm and vm-fast, what an `always` block run as a reference
  coroutine printed before it waited was collected only when an iteration
  ended: never, for `always begin $display(..); @(posedge clk); end` whose
  edge doesn't come again (nothing at all at t=0 alone).

The expected output is Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, top: str = "main", max_time: int = 10_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module(top), engine=engine, design=design)
    sim.run(max_time=max_time)
    return [str(line) for line in sim.display_output]


_SIGNED_LITERALS = """\
module main;
  reg [31:0] r [0:23];
  reg [7:0] u8;
  reg signed [7:0] s8;
  reg [69:0] w70;
  wire [15:0] c1 = 4'shf + 4'd1;
  wire [15:0] c2 = 4'shf + 4'sd1;
  wire [15:0] c3 = {4'shf, 4'sh8};
  wire [15:0] c4 = u8 ? 4'sh8 : 4'sh1;
  wire [15:0] c5 = s8 ? 4'sh8 : 8'd1;
  wire [15:0] c6 = 4'sbx001;
  integer k;
  initial begin
    u8 = 8'd3; s8 = -8'sd2;
    r[0] = 4'shf + 4'd1;
    r[1] = 4'shf + 4'sd1;
    r[2] = (4'shf == 8'hff);
    r[3] = (4'shf == 8'sh ff);
    r[4] = {4'shf};
    r[5] = {4'shf, 4'sh8};
    r[6] = u8 ? 4'sh8 : 4'sh1;
    r[7] = u8 ? 4'sh8 : 8'd1;
    r[8] = 4'sh8 >>> 1;
    r[9] = 4'sh8 >> 1;
    r[10] = 4'sbx001;
    r[11] = s8 + 4'sh8;
    r[12] = u8 + 4'sh8;
    r[13] = 4'sh8 * s8;
    r[14] = 4'sh8 < 4'sh1;
    r[15] = 4'sh8 < 4'h1;
    r[16] = ~4'sh8;
    r[17] = &4'shf;
    r[18] = $unsigned(4'shf);
    r[19] = $signed(4'hf);
    r[20] = 4'sh8 - u8;
    r[21] = -4'sh8 ** 2;
    r[22] = 1'sb1;
    w70 = 4'sh8;
    s8 = 4'sh9;
    u8 = 4'sh9;
    for (k = 0; k < 23; k = k + 1) ;
  end
  initial #1 begin
    for (k = 0; k < 23; k = k + 1) $display("%0d %h", k, r[k]);
    $display("%h %h %h %h | %h %h %h %h %h %h", w70, s8, u8, 0, c1, c2, c3, c4, c5, c6);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_signed_sized_literals_extend_by_context(engine):
    # (a 70-bit target, continuous assigns, ?: branches, concatenation
    # parts (self-determined: not extended) and mixed-sign operands)
    assert _run(_SIGNED_LITERALS, engine) == [
        "0 00000010",
        "1 00000000",
        "2 00000000",
        "3 00000001",
        "4 0000000f",
        "5 000000f8",
        "6 fffffff8",
        "7 00000008",
        "8 fffffffc",
        "9 7ffffffc",
        "10 xxxxxxxX",
        "11 fffffff6",
        "12 0000000b",
        "13 00000010",
        "14 00000001",
        "15 00000000",
        "16 00000007",
        "17 00000001",
        "18 0000000f",
        "19 ffffffff",
        "20 00000005",
        "21 00000040",
        "22 ffffffff",
        "3ffffffffffffffff8 f9 f9 00000000 | 0010 0000 00f8 fff8 0008 xxxX",
    ]


_X_PARAMETERS = """\
module main;
  parameter zero_neg = 0**-1;
  parameter [69:0] Q = 0 ** -1;
  parameter S = (0**-1) + 1;
  parameter T = 3 ** -1;
  parameter signed [7:0] U = -1 ** -3;
  parameter V = S ? 1 : 2;
  localparam integer N = 1 << -1;
  reg [31:0] a;
  initial begin
    a = 'sbx;
    $display("%b|%b|%0d|%0d|%b|%b", zero_neg, Q, T, U, V, N);
    $display("%0d %0d %0d %0d", zero_neg !== 'sbx, zero_neg !== 32'bx, a !== zero_neg, $bits(zero_neg));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_parameters_folding_to_x_keep_their_width(engine):
    # (Icarus gives S 33 bits, its untyped-parameter width quirk; S is only used through V here)
    assert _run(_X_PARAMETERS, engine) == [
        "x" * 32 + "|" + "x" * 70 + "|0|-1|" + "0" * 30 + "xx|" + "0" * 32,
        "0 0 0 32",
    ]


_PART_SELECT_EDGES = """\
module main;
  wire [4:1] a = 4'h8;
  wire [0:-3] c = 4'h8;
  wire [99:0] w = {4'h9, 96'h0, 4'h6};
  reg  [4:1] ra;
  reg  [0:-3] rc;
  reg  [99:0] rw;
  reg  [2:0] u;
  reg  signed [7:0] s;
  reg  [3:0] k;
  wire [1:0] ca0 = a[u+:2];
  wire [1:0] ca1 = a[u-:2];
  wire [1:0] cc0 = c[s+:2];
  wire [1:0] cc1 = c[s-:2];
  wire [7:0] cw0 = w[k*32-:8];
  wire [7:0] cw1 = w[s+:8];
  initial begin
    u = 0; s = -1; k = 0;
    #1 $display("A %b %b %b %b %b %b | %b %b %b %b %b %b", ca0, ca1, cc0, cc1, cw0, cw1,
                a[u+:2], a[u-:2], c[s+:2], c[s-:2], w[k*32-:8], w[s+:8]);
    u = 4; s = -4; k = 4;
    #1 $display("B %b %b %b %b %b %b | %b %b %b %b %b %b", ca0, ca1, cc0, cc1, cw0, cw1,
                a[u+:2], a[u-:2], c[s+:2], c[s-:2], w[k*32-:8], w[s+:8]);
    u = 3'bx; s = 96;
    #1 $display("C %b %b %b %b | %b %b %b %b", ca0, ca1, cw1, cc0, a[u+:2], a[u-:2], w[s+:8], c[s+:2]);
    ra = 0; rc = 0; rw = 0;
    u = 0; s = -1;
    ra[u+:2] = 2'b11; rc[s+:2] = 2'b11; rw[s+:8] = 8'hff;
    $display("D %b %b %h", ra, rc, rw);
    u = 4; s = 98;
    ra[u+:2] = 2'b01; ra[u-:2] = 2'b10; rc[s-:2] = 2'b11; rw[s+:8] = 8'hff;
    $display("E %b %b %h", ra, rc, rw);
    u = 3'bx;
    ra[u+:2] = 2'b00;
    $display("F %b", ra);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_variable_part_selects_straddling_the_declared_range(engine):
    # (reads and writes, continuous and procedural, `[4:1]`, `[0:-3]` and a
    # 100-bit vector, unsigned, negative signed and x bases)
    assert _run(_PART_SELECT_EDGES, engine) == [
        "A 0x xx 10 00 0xxxxxxx 0000110x | 0x xx 10 00 0xxxxxxx 0000110x",
        "B x1 10 0x xx xxxxxxxx 0110xxxx | x1 10 0x xx xxxxxxxx 0110xxxx",
        "C xx xx xxxx0000 xx | xx xx xxxx0000 xx",
        "D 0001 1100 000000000000000000000007f",
        "E 1001 1100 c00000000000000000000007f",
        "F 1001",
    ]


_TIMED_ALWAYS_T0 = """\
module main;
  reg a, error;
  wire c;
  reg d;
  reg [69:0] wa;
  wire [69:0] wc;
  reg [69:0] wd;
  assign c = a;
  assign wc = wa;
  always @(c) begin #5 d = c; $display("%0t d=%b", $time, d); end
  always @(wc) begin #5 wd = wc; $display("%0t wd=%h", $time, wd); end
  always @(posedge d) error <= 1'b1;
  initial begin
    a = 1'b0; wa = 70'h3_0000_0000_0000_0001; error = 1'b0;
    #10 a = 1'b1; wa = 70'h2_0000_0000_0000_0000;
    #3 a = 1'b0;
    #10 $display("error=%b", error);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_timed_always_sees_the_t0_change_of_a_continuous_assign(engine):
    assert _run(_TIMED_ALWAYS_T0, engine) == [
        "5 d=0",
        "5 wd=030000000000000001",
        "15 d=0",
        "15 wd=020000000000000000",
        "error=0",
    ]


_CASEX_RUNTIME_X = """\
module main;
  reg [3:0] sel, r, z;
  reg [69:0] ws, wr;
  reg a, b, c, e, f, g;
  always @* begin
    a = 0; b = 0; c = 0;
    casex (sel)
      {r[3:2], 2'b11}: a = 1;
      {2'b0?, r[1:0]}: b = 1;
      default: c = 1;
    endcase
  end
  always @* begin
    e = 0;
    casez (sel)
      {z[3:2], 2'b10}: e = 1;
    endcase
  end
  always @* begin
    f = 0; g = 0;
    casex (ws)
      {wr[69:60], 60'h0}: f = 1;
      default: g = 1;
    endcase
  end
  reg h, k;
  always @* begin
    h = 0; k = 0;
    casex (sel)
      4'b0100, 4'b0101, 4'b0110, 4'b0111, 4'b1000, 4'b1001, {r[3:2], 2'b11}: h = 1;
      default: k = 1;
    endcase
  end
  initial begin
    r = 4'bxx01; z = 4'bzz00; sel = 4'b1011; ws = {10'h3ff, 60'h0}; wr = 70'bx;
    #1 $display("%b %b %b %b %b %b %b %b", a, b, c, e, f, g, h, k);
    sel = 4'b0001; ws = {10'h3ff, 60'h1};
    #1 $display("%b %b %b %b %b %b %b %b", a, b, c, e, f, g, h, k);
    sel = 4'b1110; r = 4'b0000;
    #1 $display("%b %b %b %b %b %b %b %b", a, b, c, e, f, g, h, k);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_casex_items_with_run_time_x_bits(engine):
    # (narrow, 70-bit, and an item list past the inline limit)
    assert _run(_CASEX_RUNTIME_X, engine) == [
        "1 0 0 0 1 0 1 0",
        "0 1 0 0 0 1 0 1",
        "0 0 1 1 0 1 0 1",
    ]


_RECURSION = """\
module main;
  function automatic [15:0] factorial(input [15:0] n);
    factorial = (n > 1) ? factorial(n - 1) * n : n;
  endfunction
  function automatic [69:0] wfact(input [69:0] n);
    if (n > 1) wfact = wfact(n - 1) * n; else wfact = n;
  endfunction
  reg [15:0] r1, sel;
  reg [69:0] w1;
  wire [15:0] r4 = factorial(6);
  wire [15:0] r5 = factorial(sel);
  wire [69:0] w2 = wfact(22);
  initial begin
    sel = 4;
    r1 = factorial(5); w1 = wfact(21);
    #1 $display("%0d %0d %0d %0d %0d", r1, r4, r5, w1, w2);
    sel = 7;
    #1 $display("%0d", r5);
  end
endmodule
"""

_RUNAWAY_RECURSION = """\
module main;
  function automatic [15:0] cnt(input [15:0] n);
    if (n == 0) cnt = 0; else cnt = cnt(n - 1) + 1;
  endfunction
  function automatic [15:0] ev(input [15:0] n);
    ev = (n == 0) ? 1 : od(n - 1);
  endfunction
  function automatic [15:0] od(input [15:0] n);
    od = (n == 0) ? 0 : ev(n - 1);
  endfunction
  function automatic [69:0] wsum(input [69:0] n);
    wsum = (n > 0) ? wsum(n - 1) + n : 0;
  endfunction
  reg [15:0] k;
  reg [69:0] wk;
  wire [15:0] a = cnt(255), b = cnt(300), c = ev(9), d = od(9), e = cnt(k);
  wire [69:0] f = wsum(wk);
  initial begin
    #1 $display("%0d %0d %0d %0d %0d %0d", a, b, c, d, e, f);
    k = 7; wk = 70'd100;
    #1 $display("%0d %0d %0d %0d %0d %0d", a, b, c, d, e, f);
  end
endmodule
"""

# (vm and vm-fast inline functions: any recursion raises RecursionError, known_issues.md)
_RECURSION_ENGINES = [e for e in ENGINES if e in ("reference", "compiled")]


@pytest.mark.parametrize("engine", _RECURSION_ENGINES)
def test_recursive_functions_keep_each_activations_arguments(engine):
    assert _run(_RECURSION, engine) == [
        "120 720 24 51090942171709440000 1124000727777607680000",
        "5040",
    ]


@pytest.mark.parametrize("engine", _RECURSION_ENGINES)
def test_runaway_recursion_returns_x_past_the_depth_limit(engine):
    # (cnt(300) is past MAX_CALL_DEPTH; an x argument recurses without end.
    # Icarus gives 300, and crashes on the x.)
    assert _run(_RUNAWAY_RECURSION, engine) == ["255 x 0 1 x x", "255 x 0 1 7 5050"]


_BITS_OF_TERNARY = """\
module main;
  reg c;
  reg [7:0] a8;
  reg [15:0] b16;
  reg [69:0] w70;
  wire [31:0] n1 = $bits(c ? a8 : b16);
  wire [31:0] n2 = $bits(c ? w70 : a8);
  wire [31:0] n3 = $bits(c ? "Stop" : "Start");
  reg [31:0] m1, m2, m3, m4;
  always_comb begin
    m1 = $bits(c ? a8 : b16);
    m2 = $bits(c ? b16 : w70);
    m3 = $bits({a8, c ? a8 : b16});
    m4 = $bits(a8 * b16);
  end
  initial begin
    c = 1;
    #1 $display("%0d %0d %0d %0d %0d %0d %0d", n1, n2, n3, m1, m2, m3, m4);
  end
  initial #2 $display("%0d %0d", $bits(c ? "Stop" : "Start"), $bits(!c ? "Start" : "Stop"));
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_bits_of_a_ternary_is_its_wider_branch(engine):
    assert _run(_BITS_OF_TERNARY, engine) == [
        "16 70 40 16 70 24 16",
        "40 40",
    ]


_TASK_SCOPES = """\
module main;
  reg a, b, in1;
  reg [69:0] w, x2;
  reg [31:0] val [1:0];
  reg [7:0] m [0:3];
  task tk(input in1, input in2, output o1, output o2);
    begin o1 = in1; o2 = in2; end
  endtask
  task wtk(input [69:0] w, input [69:0] x, output [69:0] o);
    o = w ^ x;
  endtask
  task otk(output [31:0] val);
    val = 1234;
  endtask
  function [7:0] f(input [7:0] m);
    reg [7:0] val;
    begin val = m + 1; f = val; end
  endfunction
  reg c1, c2, sel;
  reg [69:0] cw;
  always_comb begin
    tk(~in1, ~in1, c1, c2);
    wtk(~w, w, cw);
  end
  initial begin
    in1 = 0; sel = 0;
    tk(~in1, ~in1, a, b); $display("%b %b", a, b);
    tk(in1, ~in1, a, b); $display("%b %b", a, b);
    w = {6'h3f, 64'h1}; x2 = 70'h5;
    wtk(~w, w, x2); $display("%h", x2);
    otk(val[0]); otk(val[1]); $display("%0d %0d", val[0], val[1]);
    m[2] = 8'h41;
    $display("%h %h", f(m[2]), m[2]);
    #1 $display("%b %b %h", c1, c2, cw);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_task_arguments_bind_in_the_callers_scope(engine):
    # (ports shadowing caller signals and memories, a 70-bit port, a
    # function port and local named like memories, and the same calls in an
    # `always_comb`, natively compiled)
    assert _run(_TASK_SCOPES, engine) == [
        "1 1",
        "0 1",
        "3fffffffffffffffff",
        "1234 1234",
        "42 41",
        "1 1 3fffffffffffffffff",
    ]


_PACKED_OUTER_RANGES = """\
module main;
  localparam WA = 4;
  localparam WB = 4;
  logic [WA-1:0][WB-1:0] a2, a3, a4;
  logic [0:3][0:3] l2;
  logic [3:0][19:0] w;
  logic [3:0][3:0] v;
  wire [3:0][3:0] n1;
  assign n1[0+:2] = 8'h21;
  assign n1[3-:2] = 8'h43;
  integer i;
  initial begin
    a2 = 16'bx; a2[WA/2-1:0] = {WA/2*WB{1'b1}};
    a3 = 16'bx; a3[1:0] = 8'hff;
    a4 = 16'bx; a4[3:2] = {WA/2*WB+1{1'b1}};
    l2 = 16'bx; l2[0:1] = 8'hff;
    w = 80'bx; w[2:1] = 40'h12345_6789a;
    v = 16'h0; v[2:1] = 8'hab; v[3 -: 1] = 4'hc;
    #1 $display("%b %b %b %b %h %h %h", a2, a3, a4, l2, w, w[2:1], v);
    i = 2;
    $display("%h %h %h %h", n1, v[i +: 2], v[3:2], a3[i -: 2]);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_ranges_of_a_packed_arrays_outer_dimension(engine):
    # (Icarus's output with constant bases in place of `i`: it crashes on a
    # variable base here)
    assert _run(_PACKED_OUTER_RANGES, engine) == [
        "xxxxxxxx11111111 xxxxxxxx11111111 11111111xxxxxxxx 11111111xxxxxxxx xxxxx123456789axxxxx 123456789a cab0",
        "4321 ca ca xf",
    ]


_SIGNED_LITERAL_PARAMETERS = """\
module main;
  parameter p0 = 64'shF333333333333392 % 3'sd3;
  parameter p1 = -7 % 3;
  parameter p2 = 8'shF9 % 3'sd3;
  parameter p3 = 64'shF333333333333392 / 3'sd3;
  parameter p4 = 80'shF0000000000000000001 % 4'sd3;
  parameter p5 = 8'shF9 / 2'sd1;
  parameter [7:0] p6 = 8'shF9 % 3'sd3;
  reg signed [63:0] r;
  initial begin
    r = 64'shF333333333333392 % 3'sd3;
    $display("%0d %0d %0d %0d %0d %0d %0d %0d", p0, p1, p2, p3, p4, p5, p6, r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_parameters_over_negative_signed_literals(engine):
    assert _run(_SIGNED_LITERAL_PARAMETERS, engine) == [
        "-2 -1 -1 -307445734561825828 0 -7 255 -2",
    ]


_TOP_BIT_SET_AT_START = """\
module main;
  wire [63:0] b;
  wire signed [63:0] d;
  reg [63:0] m [0:1];
  reg [63:0] r;
  integer nb = 0, nd = 0, nr = 0;
  assign b = 64'hF333333333333392;
  assign d = 64'h8000000000000000;
  always @(b) nb = nb + 1;
  always @(d) nd = nd + 1;
  always @(r) nr = nr + 1;
  always @(posedge r[63]) $display("posedge r[63] at %0t", $time);
  initial begin
    r = 64'hFFFF_0000_0000_0001;
    #1 m[0] = 64'h8000_0000_0000_0005; m[1] = r;
    #1 r = m[0];
    #1 $display("%0d %0d %0d %h %h %h", nb, nd, nr, m[0], m[1], r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_64_bit_values_with_the_top_bit_set_at_start(engine):
    # A reader of a constant-driven wire wakes once at t=0, as in Icarus.
    assert _run(_TOP_BIT_SET_AT_START, engine) == [
        "posedge r[63] at 0",
        "1 1 2 8000000000000005 ffff000000000001 8000000000000005",
    ]


_COROUTINE_EDGES = """\
module main;
  reg clk;
  reg [69:0] q;
  integer f, n, v;
  always #5 clk = ~clk;
  always @(posedge clk) q <= q + (70'd1 << 64);
  always @(negedge clk) begin
    n = $fscanf(f, "%d\n", v);
    $display("neg %0t %0d", $time, v);
  end
  always @(posedge clk) begin
    n = $fscanf(f, "%d\n", v);
    $display("pos %0t %h %0d", $time, q, v);
    if (q[65:64] == 2) $finish;
  end
  initial begin
    clk = 0;
    q = 0;
    f = $fopen("{path}", "r");
  end
endmodule
"""


def _coroutine_edges(engine: str, tmp_path) -> list[str]:
    numbers = tmp_path / "nums.txt"
    numbers.write_text("7\n8\n9\n10\n")
    return _run(_COROUTINE_EDGES.replace("{path}", numbers.as_posix()), engine)


@pytest.mark.parametrize("engine", ENGINES)
def test_coroutine_always_blocks_see_t0_edges(engine, tmp_path):
    # (The initial block goes last: Icarus starts an edge-triggered block
    # after one too late for its t=0 edges -- `start_order`; so does every
    # engine since 2026-12-23. As Icarus.)
    lines = _coroutine_edges(engine, tmp_path)
    assert lines[0] == "neg 0 7"
    assert lines[1].startswith("pos 5 ") and lines[1].endswith(" 8")


@pytest.mark.parametrize("engine", ENGINES)
def test_coroutine_always_blocks_read_pre_nba_values(engine, tmp_path):
    # An `always @(posedge clk)` coroutine resumes before the edge's NBA
    # region, so it reads `q`'s old value (ivtest pr2994193), while the
    # edge-triggered native processes still run first (pr1603313). As Icarus.
    assert [line.split()[2] for line in _coroutine_edges(engine, tmp_path) if line.startswith("pos")] == [
        "000000000000000000",
        "010000000000000000",
        "020000000000000000",
    ]


_COROUTINE_NBA_AT_AN_EDGE = """\
module main;
  reg clk = 0;
  reg rst = 1;
  reg [69:0] count;
  always #5 clk = ~clk;
  always @(posedge clk)
    if (rst) count <= 70'h0;
    else count <= count + 70'h3fffffffffffffffff;
  initial begin
    @(posedge clk);
    rst <= 0;
    repeat (3) @(posedge clk);
    $finish;
  end
  always @(posedge clk) $display("%0t %b %h", $time, rst, count);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_a_coroutines_nba_at_an_edge_follows_the_edges_other_processes(engine):
    # The `initial`'s `rst <= 0` at the first edge must not reach the counter
    # at that edge: resuming the coroutine within the step and applying its
    # NBAs then (a fix tried for pr2994193) hid `rst` from it on vm. As Icarus.
    assert _run(_COROUTINE_NBA_AT_AN_EDGE, engine) == [
        "5 1 xxxxxxxxxxxxxxxxxx",
        "15 0 000000000000000000",
        "25 0 3fffffffffffffffff",
        "35 0 3ffffffffffffffffe",
    ]


_DELAY_ONLY_ALWAYS_AFTER_INITIALS = """\
module main;
  reg [69:0] state;
  reg reset;
  initial begin
    state = 70'h3fffffffffffffffff;
    reset = 0;
    #10 reset = 1;
    #10 reset = 0;
    #20 $finish;
  end
  always begin
    #10
    if (reset) state = 0;
    else state = state + 1;
    $display("%0t %h", $time, state);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_a_delay_only_always_starts_after_the_initial_blocks(engine):
    # Its `#10` ends after the initial block's, so it sees `reset` high at
    # 10 (ivtest pr243). Starting it with the `always @(...)` coroutines,
    # before the initial blocks, turned that around on vm and compiled. As
    # Icarus.
    assert _run(_DELAY_ONLY_ALWAYS_AFTER_INITIALS, engine) == [
        "10 000000000000000000",
        "20 000000000000000001",
        "30 000000000000000002",
        "40 000000000000000003",
    ]


_IMPURE_FUNCTION_CALLS = """\
module main;
  integer fres;
  reg clk = 0;
  reg in;
  reg [127:0] y_c, y_d;
  wire [31:0] var1 = {{0{ufunc(0)}}, ufunc(0)};
  wire [31:0] var2 = {ufunc(0), {0{ufunc(0)}}};
  wire [69:0] var3 = {ufunc(0), ufunc(0), 6'd0};
  wire [69:0] out = wide(in);
  always @(posedge clk) begin
    fres = 0;
    y_c = check_64({ufunc(0), ufunc(0), ufunc(0)});
    y_d = wide(ufunc(1));
  end
  initial begin
    #1 $display("cont %0d", fres);
    in = 0;
    #1 in = 1;
    #1 in = 1;
    #1 clk = 1;
    #1 $display("proc %0d %h %h", fres, y_c, y_d);
  end
  function [63:0] check_64;
    input [63:0] in;
    check_64 = in;
  endfunction
  function [69:0] wide;
    input [69:0] a;
    begin
      wide = a ^ {70{1'b1}};
      $display("wide %h", wide);
    end
  endfunction
  function integer ufunc;
    input in;
    begin
      if (fres === 32'bx) fres = 0;
      if (in) fres = fres - 1;
      else fres = fres + 1;
      ufunc = fres;
    end
  endfunction
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_impure_function_calls_run_once_each(engine):
    # A continuous assign calling a function runs once per change of an
    # operand (concat4: every settling pass ran it again, 80000 calls on
    # reference/vm; br948), and a call's argument is evaluated once (concat3:
    # twice on reference/compiled), MSB part first in a wide concatenation
    # (compiled: LSB first). As Icarus, but for its first `wide` call at t=0
    # with every bit x (the t=0 start-order race, known_issues.md).
    assert _run(_IMPURE_FUNCTION_CALLS, engine) == [
        "wide 3ffffffffffffffffX",
        "cont 6",
        "wide 3fffffffffffffffff",
        "wide 3ffffffffffffffffe",
        "wide 3ffffffffffffffffd",
        "proc 2 00000000000000000000000200000003 000000000000003ffffffffffffffffd",
    ]


_FORCED_NET_ARRAY_ELEMENTS = """\
module main;
  wire [1:0] a1[2:1];
  wire [1:0] a2[1:0];
  wire [69:0] w[2:1];
  reg [1:0] v;
  integer i;
  assign a1[1] = 2'd0;
  assign a1[2] = 2'd0;
  assign a2[0] = 2'd0;
  assign a2[1] = 2'd0;
  assign w[1] = 70'h0;
  assign w[2] = 70'h0;
  initial begin
    force a1[0] = 2'd1;
    force w[0] = {70{1'b1}};
    #1 $display("%h %h %h %h", a1[2], a1[1], w[2], w[1]);
    release a1[0];
    release w[0];
    force a1[3] = 2'd1;
    force w[3] = 70'h3;
    #1 $display("%h %h %h %h", a1[2], a1[1], w[2], w[1]);
    release a1[3];
    release w[3];
    force a2[2'bxx] = 2'd1;
    #1 $display("%h %h", a2[1], a2[0]);
    release a2[2'bxx];
    force a1[1] = 2'd1;
    force w[2] = 70'h3f_0000_0000_0000_0001;
    #1 $display("%h %h %h %h", a1[2], a1[1], w[2], w[1]);
    release a1[1];
    release w[2];
    #1 $display("%h %h %h %h", a1[2], a1[1], w[2], w[1]);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_force_and_release_of_net_array_elements(engine):
    assert _run(_FORCED_NET_ARRAY_ELEMENTS, engine) == [
        "0 0 000000000000000000 000000000000000000",
        "0 0 000000000000000000 000000000000000000",
        "0 0",
        "0 1 3f0000000000000001 000000000000000000",
        "0 0 000000000000000000 000000000000000000",
    ]


_PARAMETER_SHADOWS_IMPORTED_ENUM = """\
package MyPackage;

typedef enum logic [1:0] {
  A = 2'b00,
  B = 2'b01,
  C = 2'b10
} MyEnum;

endpackage

module main;

import MyPackage::*;

localparam MyB = B;

localparam C = 4;

initial begin
  $display("B = %0d", MyB);
  $display("C = %0d", C);
  if (MyB === 1 && C === 4)
    $display("PASSED");
  else
    $display("FAILED");
end

endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_a_parameter_shadows_an_imported_enum_member(engine):
    assert _run(_PARAMETER_SHADOWS_IMPORTED_ENUM, engine) == ["B = 1", "C = 4", "PASSED"]


_FUNCTION_IN_A_CONTINUOUS_ASSIGN = """\
module main;
  reg in;
  wire out;
  function invert;
    input in;
    begin
      invert = ~in;
      $display("f %0t %b %b", $time, invert, in);
    end
  endfunction
  assign out = invert(in);
  initial begin
    in = 0;
    #1 $display("out %b", out);
    in = 1;
    #1 $display("out %b", out);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_a_function_called_from_a_continuous_assign_settles(engine):
    # (How often it runs differs by engine -- known_issues.md -- but it
    # settles, and its output keeps its place among the rest.)
    out = _run(_FUNCTION_IN_A_CONTINUOUS_ASSIGN, engine)
    assert len(out) < 10
    assert [line for line in out if line.startswith("out")] == ["out 1", "out 0"]
    assert out.index("out 1") > out.index("f 0 1 0")
    assert out.index("out 0") > out.index("f 1 0 1") > out.index("out 1")


_ALWAYS_PRINTS_BEFORE_WAITING = """\
module main;
  reg clk;
  always begin
    $display("A %0t", $time);
    @(posedge clk);
  end
  initial begin clk = 0; #5 clk = 1; #5 clk = 0; #5 clk = 1; end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_an_always_block_prints_before_its_last_wait(engine):
    assert _run(_ALWAYS_PRINTS_BEFORE_WAITING, engine) == ["A 0", "A 5", "A 15"]
